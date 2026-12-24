"""中央机器登记；只保存配置和凭据引用，不保存令牌内容。"""

import ipaddress
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from workflow_service_config import setting
from typing import Any, TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from codex_orchestrator_mcp import AgentConfig
    from workflow_store import WorkflowStore


class AgentRegistry:
    def __init__(self, store: "WorkflowStore") -> None:
        self.store = store
        with store._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agent_groups (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS registered_agents (
                    id TEXT PRIMARY KEY, group_id TEXT REFERENCES agent_groups(id),
                    ip TEXT NOT NULL, port INTEGER NOT NULL, config TEXT NOT NULL,
                    test_status TEXT NOT NULL DEFAULT 'untested', tested_at TEXT);
                CREATE TABLE IF NOT EXISTS agent_mcp_settings (
                    agent_id TEXT PRIMARY KEY REFERENCES registered_agents(id), settings TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_skill_settings (
                    agent_id TEXT PRIMARY KEY REFERENCES registered_agents(id),
                    enabled INTEGER NOT NULL DEFAULT 0, root TEXT NOT NULL DEFAULT '',
                    checked_at TEXT, check_message TEXT);
            """)
            # Serialize additive upgrades when the gateway and local MCP start together.
            db.execute("BEGIN IMMEDIATE")
            if "remark" not in {row["name"] for row in db.execute("PRAGMA table_info(registered_agents)")}:
                db.execute("ALTER TABLE registered_agents ADD COLUMN remark TEXT NOT NULL DEFAULT ''")
            if "deleted_at" not in {row["name"] for row in db.execute("PRAGMA table_info(registered_agents)")}:
                db.execute("ALTER TABLE registered_agents ADD COLUMN deleted_at TEXT")
            if "deleted_at" not in {row["name"] for row in db.execute("PRAGMA table_info(agent_groups)")}:
                db.execute("ALTER TABLE agent_groups ADD COLUMN deleted_at TEXT")
            if "debug_mode" not in {row["name"] for row in db.execute("PRAGMA table_info(registered_agents)")}:
                db.execute("ALTER TABLE registered_agents ADD COLUMN debug_mode INTEGER NOT NULL DEFAULT 0")
            # 旧部署授权仅导入一次；此后网页保存的数据库记录是唯一事实来源。
            legacy = setting("skill_deployment", {}).get("agents", {})
            for row in db.execute("SELECT id FROM registered_agents").fetchall():
                rule = legacy.get(row["id"], {})
                db.execute("INSERT OR IGNORE INTO agent_skill_settings(agent_id,enabled,root) VALUES(?,?,?)",
                           (row["id"], int(rule.get("enabled") is True), rule.get("root", "")))
        # SQLite 需重建表移除旧 NOT NULL 或全表地址唯一约束；保留编号和外键引用。
        with store._connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"]: row for row in db.execute("PRAGMA table_info(registered_agents)")}
            endpoint_unique = any(
                index["unique"] and not index["partial"]
                and [column["name"] for column in db.execute(f"PRAGMA index_info('{index['name']}')")] == ["ip", "port"]
                for index in db.execute("PRAGMA index_list(registered_agents)")
            )
            if columns["group_id"]["notnull"] or endpoint_unique:
                db.execute("""CREATE TABLE registered_agents_new (
                    id TEXT PRIMARY KEY, group_id TEXT REFERENCES agent_groups(id),
                    ip TEXT NOT NULL, port INTEGER NOT NULL, config TEXT NOT NULL,
                    test_status TEXT NOT NULL DEFAULT 'untested', tested_at TEXT,
                    remark TEXT NOT NULL DEFAULT '', deleted_at TEXT, debug_mode INTEGER NOT NULL DEFAULT 0)""")
                db.execute("""INSERT INTO registered_agents_new
                    SELECT id,group_id,ip,port,config,test_status,tested_at,remark,deleted_at,debug_mode FROM registered_agents""")
                db.execute("DROP TABLE registered_agents")
                db.execute("ALTER TABLE registered_agents_new RENAME TO registered_agents")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("机器登记升级的关联完整性检查失败。")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS registered_agents_active_endpoint ON registered_agents(ip,port) WHERE deleted_at IS NULL")
            db.commit()
            db.execute("PRAGMA foreign_keys=ON")

    def mcp_settings(self, agent_id):
        from mcp_packages import installation_settings
        with self.store._connect() as db:
            row = db.execute("SELECT settings FROM agent_mcp_settings WHERE agent_id=?", (agent_id,)).fetchone()
        return json.loads(row[0]) if row else installation_settings({})

    def skill_settings(self, agent_id: str) -> dict[str, Any]:
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM agent_skill_settings WHERE agent_id=?", (agent_id,)).fetchone()
        return {"enabled": bool(row["enabled"]), "root": row["root"],
                "checkedAt": row["checked_at"], "checkMessage": row["check_message"]} if row else {
                    "enabled": False, "root": "", "checkedAt": None, "checkMessage": None}

    def record_skill_check(self, agent_id, expected_config, expected_root, message):
        with self.store._connect() as db:
            db.execute("""UPDATE agent_skill_settings SET checked_at=?, check_message=?
                WHERE agent_id=? AND root=? AND EXISTS
                (SELECT 1 FROM registered_agents WHERE id=? AND config=?)""",
                (datetime.now(timezone.utc).isoformat(), message, agent_id, expected_root, agent_id, expected_config))

    def groups(self) -> list[dict[str, Any]]:
        with self.store._connect() as db:
            rows = [dict(row) for row in db.execute("SELECT id, name FROM agent_groups WHERE deleted_at IS NULL ORDER BY name")]
            available = db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_group_packages'").fetchone()
            mcp_available = db.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_package_groups'").fetchone()
            for row in rows:
                row["skillCount"] = db.execute("SELECT COUNT(*) FROM skill_group_packages WHERE group_id=?", (row["id"],)).fetchone()[0] if available else 0
                row["mcpCount"] = db.execute("SELECT COUNT(*) FROM mcp_package_groups WHERE group_id=?", (row["id"],)).fetchone()[0] if mcp_available else 0
            return rows

    def save_group(self, body: dict[str, Any], group_id: str | None = None) -> dict[str, str]:
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError("分组名称必须为 1–100 个字符。")
        with self.store._connect() as db:
            try:
                if group_id:
                    if not db.execute("UPDATE agent_groups SET name=? WHERE id=? AND deleted_at IS NULL", (name.strip(), group_id)).rowcount:
                        raise ValueError("找不到分组。")
                else:
                    group_id = str(uuid.uuid4())
                    db.execute("INSERT INTO agent_groups(id, name) VALUES (?, ?)", (group_id, name.strip()))
            except sqlite3.IntegrityError as error:
                raise ValueError("分组名称已存在。") from error
        return {"id": group_id, "name": name.strip()}

    def delete_group(self, group_id: str) -> None:
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT deleted_at FROM agent_groups WHERE id=?", (group_id,)).fetchone()
            if row is None:
                raise ValueError("找不到分组。")
            if row["deleted_at"] is not None:
                return
            for table, label in (("skill_group_packages", "Skill"), ("mcp_package_groups", "MCP")):
                if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                    if db.execute(f"SELECT 1 FROM {table} WHERE group_id=? LIMIT 1", (group_id,)).fetchone():
                        raise ValueError(f"分组仍有 {label} 包收录，不能删除。")
            if db.execute("SELECT 1 FROM jira_accounts WHERE group_id=? AND deleted_at IS NULL", (group_id,)).fetchone():
                raise ValueError("分组仍有 Jira 账号，不能删除。")
            if db.execute("SELECT 1 FROM registered_agents WHERE group_id=? AND deleted_at IS NULL", (group_id,)).fetchone():
                raise ValueError("分组内仍有机器，不能删除。")
            db.execute("UPDATE agent_groups SET deleted_at=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(), group_id))

    def rows(self) -> dict[str, dict[str, Any]]:
        with self.store._connect() as db:
            return {row["id"]: dict(row) for row in db.execute("SELECT * FROM registered_agents WHERE deleted_at IS NULL ORDER BY id")}

    def configs(self) -> dict[str, "AgentConfig"]:
        return {key: self.config_from_row(key, row) for key, row in self.rows().items()}

    def sidecar_configs(self) -> list["AgentConfig"]:
        # 每次读取仍有效的登记，只取配置了编排模式的机器。模式规范化和权限校验沿用 AgentConfig。
        with self.store._connect() as db:
            rows = db.execute("""SELECT id,config FROM registered_agents
                WHERE deleted_at IS NULL AND json_extract(config,'$.orchestration_mode') IS NOT NULL""").fetchall()
        return [self.config_from_row(row["id"], row) for row in rows]

    @staticmethod
    def config_from_row(agent_id: str, row: dict[str, Any]) -> "AgentConfig":
        return AgentRegistry._parse_config(agent_id, row["config"])

    @staticmethod
    @lru_cache(maxsize=256)
    def _parse_config(agent_id: str, encoded: str) -> "AgentConfig":
        # 缓存不可变的配置和凭据引用；配置变化即更换键，令牌本身仍逐次解析。
        from codex_orchestrator_mcp import AgentConfig
        # 登记目录是默认值，节点可以指定目录；同样适用于此前登记的机器。
        config = json.loads(encoded)
        config["allow_cwd_override"] = True
        return AgentConfig.from_dict(agent_id, config)

    def public(self) -> list[dict[str, Any]]:
        return [{"agentId": key, "name": row["ip"], "remark": row["remark"], "ip": row["ip"], "port": row["port"],
                 "debugMode": bool(row["debug_mode"]), "groupId": row["group_id"], "testStatus": row["test_status"], "testedAt": row["tested_at"],
                 "defaultCwd": json.loads(row["config"])["cwd"],
                 "enabled": json.loads(row["config"]).get("enabled", True),
                 "skillInstallation": self.skill_settings(key),
                 "mcpInstallation": self.mcp_settings(key),
                 "capabilities": json.loads(row["config"]).get("capabilities", [])}
                for key, row in self.rows().items()]

    def delete_agent(self, agent_id: str) -> dict[str, bool]:
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT deleted_at FROM registered_agents WHERE id=?", (agent_id,)).fetchone()
            if row is None:
                raise ValueError("找不到机器。")
            if row["deleted_at"] is not None:
                return {"deleted": True}
            from workflow_jira import pending_credentials
            if pending_credentials(db, agent_id):
                raise ValueError("此机器的运行专属 Jira 账号尚未确认清理，请保持连接，清理后再删除。")
            if db.execute("""SELECT 1 FROM workflows w WHERE w.status IN ('queued','running','cancelling')
                AND (w.supervisor_agent_id=? OR EXISTS
                (SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id AND n.agent_id=?))
                LIMIT 1""", (agent_id, agent_id)).fetchone():
                raise ValueError("机器仍有关联任务运行，请结束运行后再删除。")
            from mcp_store import ensure_available
            from workflow_resources import claimed
            if claimed(db, agent_id):
                raise ValueError("机器仍被任务占用或执行状态待核实，请结束后再修改。")
            ensure_available(db, [agent_id])
            for table, states in (("skill_tasks", ("queued", "running")),
                                  ("mcp_tasks", ("queued", "transferring", "installing", "registering", "verifying", "review"))):
                if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                    marks = ",".join("?" for _ in states)
                    if db.execute(f"SELECT 1 FROM {table} WHERE agent_id=? AND state IN ({marks}) LIMIT 1",
                                  (agent_id, *states)).fetchone():
                        raise ValueError("机器仍有未完成的安装任务，请处理后再删除。")
            db.execute("UPDATE registered_agents SET deleted_at=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(), agent_id))
        return {"deleted": True}

    def save_debug_mode(self, body: dict[str, Any], agent_id: str) -> dict[str, Any]:
        if set(body) != {"debugMode"} or type(body.get("debugMode")) is not bool:
            raise ValueError("调试模式必须为开关值。")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT config FROM registered_agents WHERE id=? AND deleted_at IS NULL", (agent_id,)).fetchone()
            if row is None:
                raise ValueError("找不到机器。")
            if "executor" not in json.loads(row["config"]).get("capabilities", []):
                raise ValueError("只有执行机可以设置调试模式。")
            db.execute("UPDATE registered_agents SET debug_mode=? WHERE id=?", (int(body["debugMode"]), agent_id))
        return {"agentId": agent_id, "debugMode": body["debugMode"]}

    def save_remark(self, body: dict[str, Any], agent_id: str) -> dict[str, str]:
        if set(body) != {"remark"} or not isinstance(body.get("remark"), str) or len(body["remark"].strip()) > 100:
            raise ValueError("请只提交机器备注，必须是最多 100 个字符的文本。")
        remark = body["remark"].strip()
        with self.store._connect() as db:
            if not db.execute("UPDATE registered_agents SET remark=? WHERE id=? AND deleted_at IS NULL", (remark, agent_id)).rowcount:
                raise ValueError("找不到机器。")
        return {"agentId": agent_id, "remark": remark}

    def save_agent(self, body: dict[str, Any], agent_id: str | None = None) -> dict[str, Any]:
        from codex_orchestrator_mcp import AgentConfig, is_absolute_remote_path
        if "workingDirectory" in body and (not isinstance(body["workingDirectory"], str)
                or len(body["workingDirectory"]) > 1000
                or not is_absolute_remote_path(body["workingDirectory"])
                or any(c in body["workingDirectory"] for c in "\r\n\0")):
            raise ValueError("工作目录必须是执行机上的绝对路径，最多 1000 个字符。")
        if "remark" in body and (not isinstance(body["remark"], str) or len(body["remark"].strip()) > 100):
            raise ValueError("机器备注必须是最多 100 个字符的文本。")
        if not isinstance(body.get("ip"), str) or "%" in body["ip"]:
            raise ValueError("请输入有效的 IP 地址，不支持域名。")
        try:
            ip = str(ipaddress.ip_address(body.get("ip", "")))
        except ValueError as error:
            raise ValueError("请输入有效的 IP 地址，不支持域名。") from error
        port = body.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("端口必须为 1–65535 的整数。")
        capabilities = body.get("capabilities")
        if not isinstance(capabilities, list) or len(capabilities) != 1 or any(not isinstance(c, str) or c not in ("supervisor", "executor") for c in capabilities):
            raise ValueError("每台机器只能选择主监督或执行机中的一种职责。")
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("启用状态必须是布尔值。")
        group_id = body.get("groupId") or None
        if "executor" in capabilities and not isinstance(group_id, str):
            raise ValueError("请选择有效分组。")
        body = {**body, "groupId": group_id}
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if group_id is not None and not db.execute("SELECT 1 FROM agent_groups WHERE id=? AND deleted_at IS NULL", (group_id,)).fetchone():
                raise ValueError("请选择有效分组。")
            old = db.execute("SELECT * FROM registered_agents WHERE id=?", (agent_id,)).fetchone() if agent_id else None
            if agent_id and (old is None or old["deleted_at"] is not None):
                raise ValueError("找不到机器。")
            from workflow_jira import pending_credentials
            if old and (old["ip"] != ip or old["port"] != port) and pending_credentials(db, agent_id):
                raise ValueError("此机器的运行专属 Jira 账号尚未确认清理，暂不能变更连接地址。")
            remark = body["remark"].strip() if "remark" in body else (old["remark"] if old else "")
            if old is not None and old["group_id"] != body["groupId"]:
                active = db.execute("""SELECT 1 FROM workflows w
                    WHERE w.status IN ('queued','running','cancelling') AND
                    (w.supervisor_agent_id=? OR EXISTS
                     (SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id AND n.agent_id=?))
                    LIMIT 1""", (agent_id, agent_id)).fetchone()
                if active:
                    raise ValueError("机器仍有关联任务运行，请结束运行后再改组。")
            agent_id = agent_id or "machine-" + uuid.uuid4().hex
            if db.execute("SELECT 1 FROM registered_agents WHERE ip=? AND port=? AND id<>? AND deleted_at IS NULL", (ip, port, agent_id)).fetchone():
                raise ValueError("该 IP 和端口已登记为有效机器。")
            from mcp_store import ensure_available
            from mcp_packages import installation_settings
            from workflow_resources import claimed
            if claimed(db, agent_id):
                raise ValueError("机器仍被任务占用或执行状态待核实，请结束后再修改。")
            ensure_available(db, [agent_id])
            previous_mcp = db.execute("SELECT settings FROM agent_mcp_settings WHERE agent_id=?", (agent_id,)).fetchone()
            mcp_rule = installation_settings(body.get("mcpInstallation", json.loads(previous_mcp[0]) if previous_mcp else {}))
            if mcp_rule["enabled"] and "executor" not in capabilities:
                raise ValueError("只有执行机可以授权 MCP 安装。")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_tasks'").fetchone():
                if db.execute("SELECT 1 FROM mcp_tasks WHERE agent_id=? AND state='queued'", (agent_id,)).fetchone():
                    raise ValueError("机器仍有待处理 MCP 安装，请完成后修改。")
            config = json.loads(old["config"]) if old else defaults(body.get("workingDirectory"))
            directory_changed = "workingDirectory" in body and body["workingDirectory"] != config["cwd"]
            if directory_changed:
                config["cwd"] = body["workingDirectory"]
            previous = db.execute("SELECT * FROM agent_skill_settings WHERE agent_id=?", (agent_id,)).fetchone()
            skill_enabled = bool(previous["enabled"]) if previous else False
            skill_root = previous["root"] if previous else ""
            if "skillInstallation" in body:
                from skill_packages import SkillError, remote_root
                rule = body["skillInstallation"]
                if (not isinstance(rule, dict) or not {"enabled", "root"} <= set(rule)
                        or set(rule) - {"enabled", "root", "checkedAt", "checkMessage"}
                        or not isinstance(rule["enabled"], bool) or not isinstance(rule["root"], str)):
                    raise ValueError("Skill 安装设置必须包含启用开关和目录。")
                skill_enabled, skill_root = rule["enabled"], rule["root"].strip()
                try:
                    if skill_root or skill_enabled:
                        skill_root = str(remote_root(skill_root))
                except SkillError as error:
                    raise ValueError(str(error)) from error
                if skill_enabled and "executor" not in capabilities:
                    raise ValueError("只有执行机可以授权 Skill 安装。")
            if "executor" not in capabilities:
                skill_enabled = False
            settings_changed = previous is None or (skill_enabled, skill_root) != (bool(previous["enabled"]), previous["root"])
            if old and (settings_changed or old["ip"] != ip or old["port"] != port or old["group_id"] != body["groupId"]):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_tasks'").fetchone():
                    if db.execute("SELECT 1 FROM skill_tasks WHERE agent_id=? AND state IN ('queued','running') LIMIT 1", (agent_id,)).fetchone():
                        raise ValueError("这台机器仍有待处理的 Skill 下发，请结束后再修改分组、安装设置或连接地址。")
            remark_only = (not directory_changed and old is not None and remark != old["remark"]
                           and (ip, port, body["groupId"], set(capabilities), enabled)
                           == (old["ip"], old["port"], old["group_id"], set(config.get("capabilities", [])), config.get("enabled", True))
                           and not settings_changed
                           and mcp_rule == installation_settings(json.loads(previous_mcp[0]) if previous_mcp else {}))
            credentials_changed = False
            if not remark_only:
                previous_credentials = (config.get("token_env"), config.get("token_file"))
                # 保存时同步部署凭据引用；切换来源时移除旧引用，不能同时保留两种来源。
                for credential_key in ("token_env", "token_file"):
                    config.pop(credential_key, None)
                    value = setting("machine_defaults." + credential_key)
                    if value:
                        config[credential_key] = value
                credentials_changed = previous_credentials != (config.get("token_env"), config.get("token_file"))
                # 未提供目录默认值时保留历史登记。
                artifact_root = setting("machine_defaults.artifact_root")
                if artifact_root is not None:
                    config["artifact_root"] = artifact_root
                parsed = urlparse(config.get("url", ""))
                protocol = parsed.scheme or setting("machine_defaults.protocol", "ws")
                url = config["url"] if old and old["ip"] == ip and old["port"] == port else f"{protocol}://{'[' + ip + ']' if ':' in ip else ip}:{port}{parsed.path}"
                config.update(url=url,
                              capabilities=list(dict.fromkeys(capabilities)), enabled=enabled,
                              allow_cwd_override=True,
                              allow_write=setting("machine_defaults.allow_write", False),
                              allow_full_access=setting("machine_defaults.allow_full_access", False))
                if "supervisor" in capabilities:
                    config["capacity"] = 1
                    was_supervisor = old is not None and "supervisor" in json.loads(old["config"]).get("capabilities", [])
                    if not was_supervisor:
                        config["orchestration_mode"] = setting("machine_defaults.orchestration_mode", "remote_sidecar")
                    if config["orchestration_mode"] == "remote_sidecar":
                        endpoint_changed = old is None or old["ip"] != ip or old["port"] != port
                        if endpoint_changed or not was_supervisor:
                            config["sidecar_token_file"] = sidecar_token_path(ip, port)
                else:
                    for key in ("capacity", "sidecar_token_env", "sidecar_token_file"):
                        config.pop(key, None)
                    config.pop("orchestration_mode", None)
            AgentConfig.from_dict(agent_id, config)
            if config.get("orchestration_mode") == "remote_sidecar":
                reference = (config.get("sidecar_token_env"), config.get("sidecar_token_file"))
                for row in db.execute("SELECT config FROM registered_agents WHERE id<>? AND deleted_at IS NULL", (agent_id,)):
                    other = json.loads(row["config"])
                    if other.get("orchestration_mode") == "remote_sidecar" and reference == (other.get("sidecar_token_env"), other.get("sidecar_token_file")):
                        raise ValueError("主监督凭据引用重复，请在部署路径模板中使用 IP 和端口区分机器。")
            changed = old is None or credentials_changed or (old["ip"], old["port"], old["group_id"], json.loads(old["config"]).get("capabilities")) != (ip, port, body["groupId"], config["capabilities"])
            try:
                db.execute("""INSERT INTO registered_agents
                    (id, group_id, ip, port, config, test_status, tested_at, remark) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET group_id=excluded.group_id, ip=excluded.ip,
                    port=excluded.port, config=excluded.config, test_status=excluded.test_status,
                    tested_at=excluded.tested_at, remark=excluded.remark""", (agent_id, body["groupId"], ip, port, json.dumps(config),
                    "untested" if changed else old["test_status"], None if changed else old["tested_at"], remark))
            except sqlite3.IntegrityError as error:
                raise ValueError("该 IP 和端口已登记为有效机器。") from error
            if "executor" not in config["capabilities"]:
                db.execute("UPDATE registered_agents SET debug_mode=0 WHERE id=?", (agent_id,))
            db.execute("""INSERT INTO agent_skill_settings(agent_id,enabled,root) VALUES(?,?,?)
                ON CONFLICT(agent_id) DO UPDATE SET enabled=excluded.enabled,root=excluded.root""",
                (agent_id, int(skill_enabled), skill_root))
            db.execute("INSERT INTO agent_mcp_settings VALUES(?,?) ON CONFLICT(agent_id) DO UPDATE SET settings=excluded.settings",
                       (agent_id, json.dumps(mcp_rule)))
            if settings_changed or changed:
                db.execute("UPDATE agent_skill_settings SET checked_at=NULL,check_message=NULL WHERE agent_id=?", (agent_id,))
        return next(row for row in self.public() if row["agentId"] == agent_id)

    def record_test(self, agent_id: str, passed: bool, *, expected: dict[str, Any] | None = None) -> bool:
        with self.store._connect() as db:
            params = ["passed" if passed else "failed", datetime.now(timezone.utc).isoformat(), agent_id]
            condition = ""
            if expected is not None:
                # 检测期间编辑、删除或已有更新结果时，不写回旧连接的结果。
                condition = " AND config=? AND group_id IS ? AND tested_at IS ?"
                params.extend([expected["config"], expected["group_id"], expected["tested_at"]])
            updated = db.execute("UPDATE registered_agents SET test_status=?, tested_at=? WHERE id=? AND deleted_at IS NULL" + condition,
                                 params).rowcount
            if not updated and expected is None:
                raise ValueError("找不到机器。")
            return bool(updated)

    def validate(self, supervisor_id: str, executor_ids: list[str], *, require_test: bool = False, group_id: str | None = None, global_supervisor: bool = False) -> None:
        if group_id is not None:
            try:
                uuid.UUID(group_id)
            except (ValueError, TypeError, AttributeError):
                raise ValueError("请选择有效分组。") from None
        rows = self.rows()
        configs = {key: self.config_from_row(key, row) for key, row in rows.items()}
        for key, capability in [(supervisor_id, "supervisor")] + [(key, "executor") for key in executor_ids]:
            if key not in rows:
                raise ValueError("请选择已登记的机器。")
            if group_id is not None and not (global_supervisor and capability == "supervisor") and rows[key]["group_id"] != group_id:
                raise ValueError("所选机器必须属于工作流的分组。")
            if capability not in configs[key].capabilities:
                raise ValueError("机器能力与所选职责不匹配。")
            if not global_supervisor and rows[key]["group_id"] != rows[supervisor_id]["group_id"]:
                raise ValueError("主监督只能使用同一分组的执行机。")
            if require_test and (not configs[key].enabled or rows[key]["test_status"] != "passed"):
                raise ValueError("机器必须启用并通过连接检测后才能运行。")


def sidecar_token_path(ip: str, port: int) -> str:
    template = setting("machine_defaults.sidecar_token_template", "")
    if not template:
        raise ValueError("请先配置统一的主监督凭据路径模板。")
    return template.replace("{ip}", ip.replace(":", "_")).replace("{port}", str(port))


def defaults(cwd: str | None = None) -> dict[str, Any]:
    cwd = cwd or setting("machine_defaults.cwd", "")
    if not cwd:
        raise ValueError("请先在服务配置中设置 machine_defaults.cwd。")
    result = {"cwd": cwd, "model": setting("machine_defaults.model", "gpt-5.6-sol"),
              "allow_write": setting("machine_defaults.allow_write", False),
              "allow_cwd_override": True,
              "allow_full_access": setting("machine_defaults.allow_full_access", False)}
    for key in ("token_env", "token_file", "artifact_root"):
        value = setting("machine_defaults." + key)
        if value:
            result[key] = value
    return result
