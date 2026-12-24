"""分组运行的实际机器和目录；提交规格保持不可变。"""

import json
import zlib
import sqlite3
from ipaddress import ip_address, ip_network
from typing import Any
from urllib.parse import urlsplit

from workflow_resources import acquire
from workflow_jira import compatible_agent


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS workflow_allocations (
        workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id),
        group_id TEXT NOT NULL, supervisor_id TEXT, executor_id TEXT, cwd TEXT,
        assigned_at TEXT, waiting_reason TEXT NOT NULL DEFAULT '等待空闲监督机和执行机。'
    )""")


def decode(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(zlib.decompress(row["spec_zlib"]).decode()) if row["spec_zlib"] is not None else json.loads(row["spec_json"])


def matches_selection(candidate, selected: str | None) -> bool:
    if selected is None:
        return not candidate["debug_mode"]
    return bool(candidate["debug_mode"]) and candidate["id"] == selected


INTRANET_NETWORKS = tuple(ip_network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7'))


def intranet_ip(host):
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in INTRANET_NETWORKS)


def profile_blocker(agent, profile):
    cwd = profile['workingDirectory']
    if cwd and cwd != agent.cwd and not agent.allow_cwd_override:
        return '执行机不允许使用项目资料指定的目录。'
    if profile['mode'] == 'standard':
        return '项目目录需要执行机写入权限。' if cwd and not agent.allow_write else ''
    if not (agent.token_env or agent.token_file):
        return 'Jira 任务需要配置执行机连接认证。'
    if not agent.allow_write or not agent.allow_full_access:
        return 'Jira 任务需要执行机写入和完全访问权限。'
    if agent.url.startswith('wss://'):
        return ''
    if not agent.url.startswith('ws://') or not intranet_ip(urlsplit(agent.url).hostname):
        return 'Jira 任务需要使用内网 IP 的 WS 连接或 WSS 连接。'
    return ''


def supports_profile(agent, profile):
    return not profile_blocker(agent, profile)


def select_executor(db: sqlite3.Connection, workflow_id: str, supervisor_id: str, timestamp: str, eligible: set[str] | None = None) -> bool:
    """在领取监督租约的同一个事务中完成整项资源分配。"""
    from agent_registry import AgentRegistry
    allocation = db.execute("SELECT * FROM workflow_allocations WHERE workflow_id=?", (workflow_id,)).fetchone()
    if allocation is None:
        return True
    if allocation["executor_id"]:
        return allocation["supervisor_id"] == supervisor_id
    supervisor = db.execute("SELECT * FROM registered_agents WHERE id=? AND deleted_at IS NULL", (supervisor_id,)).fetchone()
    if supervisor is None or supervisor["test_status"] != "passed":
        return False
    supervisor_config = AgentRegistry.config_from_row(supervisor_id, supervisor)
    if not supervisor_config.enabled or "supervisor" not in supervisor_config.capabilities:
        return False
    row = db.execute("SELECT spec_json,spec_zlib FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
    spec = decode(row)
    if spec.get("jira") and not spec.get("projectProfile") and not compatible_agent(supervisor_config):
        return False
    candidates = db.execute("""SELECT * FROM registered_agents WHERE group_id=?
        AND deleted_at IS NULL AND test_status='passed' AND id<>? ORDER BY id""",
                            (allocation["group_id"], supervisor_id)).fetchall()
    compatible = False
    blockers = set()
    selected = spec.get("debugExecutorId")
    for candidate in candidates:
        if not matches_selection(candidate, selected):
            continue
        agent = AgentRegistry.config_from_row(candidate["id"], candidate)
        if not agent.enabled or "executor" not in agent.capabilities:
            continue
        if spec.get("jira") and not spec.get("projectProfile") and not compatible_agent(agent):
            continue
        profiles = agent.public_dict()["permission_profiles"]
        profile = spec.get('projectProfile')
        cwd = (profile or {}).get('workingDirectory') or agent.cwd
        blocker = profile_blocker(agent, profile) if profile else ''
        if blocker:
            blockers.add(blocker)
            continue
        if any(node["permissionProfile"] not in profiles for node in spec["nodes"]):
            blockers.add('执行机权限不满足全部步骤要求。')
            continue
        compatible = True
        if eligible is not None and candidate["id"] not in eligible:
            continue
        if not acquire(db, workflow_id, [supervisor_id, candidate["id"]], timestamp):
            continue
        db.execute("""UPDATE workflow_allocations SET supervisor_id=?,executor_id=?,cwd=?,assigned_at=?,waiting_reason=''
            WHERE workflow_id=?""", (supervisor_id, candidate["id"], cwd, timestamp, workflow_id))
        db.execute("UPDATE workflows SET supervisor_agent_id=? WHERE workflow_id=?", (supervisor_id, workflow_id))
        db.execute("UPDATE workflow_nodes SET agent_id=?,cwd=?,executor_type='remote' WHERE workflow_id=?",
                   (candidate["id"], cwd, workflow_id))
        return True
    reason = "等待本组满足全部步骤要求的空闲执行机。" if compatible else "组内没有已启用、检测通过且满足步骤权限的执行机。"
    if selected:
        reason = "等待所选调试执行机空闲并满足任务要求。"
    if not compatible and len(blockers) == 1:
        reason = next(iter(blockers))
    changed = db.execute("UPDATE workflow_allocations SET waiting_reason=? WHERE workflow_id=? AND waiting_reason<>?", (reason, workflow_id, reason)).rowcount
    if changed:
        db.execute("UPDATE workflows SET state_version=state_version+1 WHERE workflow_id=?", (workflow_id,))
    return False


def resolve(db: sqlite3.Connection, spec: dict[str, Any]) -> dict[str, Any]:
    if spec.get("dispatchMode") != "group":
        return spec
    row = db.execute("SELECT * FROM workflow_allocations WHERE workflow_id=?", (spec["workflowId"],)).fetchone()
    if row and row["executor_id"]:
        spec["supervisorAgentId"] = row["supervisor_id"]
        for node in spec["nodes"]:
            node.update(agentId=row["executor_id"], cwd=row["cwd"], executorType="remote")
    return spec


def snapshot(db: sqlite3.Connection, workflow_id: str) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM workflow_allocations WHERE workflow_id=?", (workflow_id,)).fetchone()
    if row is None:
        return None
    agents = {item["id"]: item for item in db.execute(
        "SELECT id,remark,deleted_at FROM registered_agents WHERE id IN (?,?)",
        (row["supervisor_id"], row["executor_id"]))}
    deleted = {key for key, agent in agents.items() if agent["deleted_at"] is not None}
    return {"supervisorRemark": agents[row["supervisor_id"]]["remark"] if row["supervisor_id"] in agents else "",
            "executorRemark": agents[row["executor_id"]]["remark"] if row["executor_id"] in agents else "",
            "supervisorDeleted": row["supervisor_id"] in deleted,
            "executorDeleted": row["executor_id"] in deleted,
            "groupId": row["group_id"], "supervisorAgentId": row["supervisor_id"],
            "executorAgentId": row["executor_id"], "workingDirectory": row["cwd"],
            "assignedAt": row["assigned_at"], "waitingReason": row["waiting_reason"]}
