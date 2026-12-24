from reasoning_effort import normalize_effort
from workflow_monitor import monitor_event

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import uuid
import zlib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator


TERMINAL_NODE_STATUSES = {"completed", "failed", "cancelled", "interrupted", "skipped"}
ACTIVE_NODE_STATUSES = {"queued", "running", "cancelling"}
CHAT_PENDING_STATUSES = {"accepted", "processing"}
RESULT_LIMIT = 20_000
DEPENDENCY_RESULTS_LIMIT = 40_000
REVISION_INSTRUCTION_LIMIT = 4_000
REVISION_CONTEXT_LIMIT = 20_000
PROMPT_LIMIT = 100_000
TRUNCATION_NOTICE = "\n\n【内容过长，已在此处省略】"
EVENT_PAYLOAD_LIMIT = 262_144
ARTIFACT_LIMIT = 20_000_000
ARTIFACTS_PER_WORKFLOW_LIMIT = 50
IMAGE_ARTIFACT_LIMIT = ARTIFACT_LIMIT
IMAGE_ARTIFACTS_PER_WORKFLOW_LIMIT = ARTIFACTS_PER_WORKFLOW_LIMIT
ADVANCE_TIMEOUT_SEC = 120
MAX_SUPERVISOR_TIMEOUT_SEC = 43_200
LEGACY_IMAGE_LINK_PATTERN = re.compile(
    r"\[[^\]]*\]\((?P<path>[^)]+\.(?:png|jpe?g|gif|webp))\)", re.IGNORECASE
)
PERMISSION_PROFILES = {"read_only", "workspace_write", "auto_review", "full_access"}
MONITOR_EVENTS_SQL = """(source = 'chat' OR event_type IN (
    'workflow.created', 'workflow.completed', 'workflow.failed', 'workflow.cancelled',
    'node.started', 'node.failed', 'node.cancelled', 'node.timed_out',
    'step.advance.waiting', 'step.advance.held'))"""
BOT_EVENTS_SQL = """event_type IN (
    'appserver.item/started', 'appserver.item/completed',
    'chat.assistant.completed', 'chat.assistant.progress', 'chat.message.failed',
    'node.started', 'node.completed', 'node.failed', 'node.cancelled', 'node.timed_out',
    'step.advance.waiting', 'step.advance.held', 'step.advance.confirmed',
    'step.advance.resumed', 'step.advance.timed_out',
    'workflow.completed', 'workflow.failed', 'workflow.cancelled')"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


from workflow_input_images import InputImageStore
from workflow_waits import WaitStore, normalize_policy
from workflow_jira import JiraStore


class WorkflowStore(InputImageStore, WaitStore, JiraStore):
    """跨 HTTP 网关和 MCP 子进程共享的 SQLite 工作流状态库。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS workflows (
                    workflow_id TEXT PRIMARY KEY,
                    name TEXT,
                    status TEXT NOT NULL,
                    failure_policy TEXT NOT NULL,
                    supervisor_agent_id TEXT NOT NULL,
                    supervisor_job_id TEXT,
                    supervisor_thread_id TEXT,
                    supervisor_turn_id TEXT,
                    supervisor_status TEXT NOT NULL,
                    supervisor_last_message TEXT,
                    assistant_job_id TEXT,
                    assistant_thread_id TEXT,
                    assistant_turn_id TEXT,
                    assistant_status TEXT NOT NULL DEFAULT 'idle',
                    advance_mode TEXT NOT NULL DEFAULT 'automatic',
                    max_retry_count INTEGER NOT NULL DEFAULT 10,
                    used_retry_count INTEGER NOT NULL DEFAULT 0,
                    handoff_mode TEXT NOT NULL DEFAULT 'legacy_text',
                    response TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    state_version INTEGER NOT NULL DEFAULT 0,
                    spec_json TEXT NOT NULL,
                    spec_zlib BLOB
                );

                CREATE TABLE IF NOT EXISTS supervisor_leases (
                    supervisor_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL UNIQUE,
                    leased_at TEXT NOT NULL,
                    lease_token TEXT,
                    sidecar_instance_id TEXT,
                    renewed_at TEXT,
                    expires_at TEXT,
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS supervisor_sidecars (
                    supervisor_id TEXT PRIMARY KEY,
                    instance_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    last_heartbeat_at TEXT NOT NULL,
                    last_online_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS supervisor_sidecar_instances (
                    supervisor_id TEXT NOT NULL,
                    instance_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    retired_at TEXT,
                    PRIMARY KEY (supervisor_id, instance_id)
                );

                CREATE TABLE IF NOT EXISTS workflow_nodes (
                    workflow_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    agent_id TEXT NOT NULL,
                    executor_type TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    display_name TEXT,
                    role_name TEXT,
                    original_prompt TEXT,
                    actual_prompt TEXT,
                    depends_on_json TEXT NOT NULL,
                    cwd TEXT,
                    write_enabled INTEGER NOT NULL,
                    permission_profile TEXT NOT NULL DEFAULT 'read_only',
                    model TEXT,
                    timeout_sec INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    job_id TEXT,
                    thread_id TEXT,
                    turn_id TEXT,
                    response TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (workflow_id, node_id),
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS workflow_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    node_id TEXT,
                    source TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    external_event_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS workflow_events_lookup
                    ON workflow_events(workflow_id, sequence);

                CREATE TABLE IF NOT EXISTS workflow_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    source_item_id TEXT,
                    media_type TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content BLOB NOT NULL,
                    byte_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (workflow_id, node_id)
                        REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE,
                    UNIQUE (workflow_id, node_id, source_item_id),
                    UNIQUE (workflow_id, node_id, sha256)
                );

                CREATE INDEX IF NOT EXISTS workflow_artifacts_lookup
                    ON workflow_artifacts(workflow_id, node_id, created_at);

                CREATE TABLE IF NOT EXISTS workflow_chat_messages (
                    message_id TEXT NOT NULL,
                    workflow_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reply_to_message_id TEXT,
                    workflow_status_at_acceptance TEXT,
                    state_version_at_acceptance INTEGER,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, message_id),
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS workflow_chat_queue
                    ON workflow_chat_messages(workflow_id, role, status, created_at);

                CREATE TABLE IF NOT EXISTS workflow_control_actions (
                    action_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    node_id TEXT,
                    status TEXT NOT NULL,
                    proposed_by_message_id TEXT NOT NULL,
                    confirmed_by_message_id TEXT,
                    proposed_state_version INTEGER NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    retry_ordinal INTEGER,
                    revision_instruction TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS workflow_control_pending
                    ON workflow_control_actions(workflow_id, status, created_at);

                CREATE TABLE IF NOT EXISTS workflow_node_revision_instructions (
                    workflow_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    retry_ordinal INTEGER NOT NULL,
                    action_id TEXT,
                    source_message_id TEXT,
                    instruction TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, node_id, retry_ordinal),
                    FOREIGN KEY (workflow_id, node_id)
                        REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE,
                    FOREIGN KEY (action_id)
                        REFERENCES workflow_control_actions(action_id) ON DELETE SET NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS workflow_node_revision_action
                    ON workflow_node_revision_instructions(action_id)
                    WHERE action_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS workflow_advance_gates (
                    gate_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    completed_node_id TEXT NOT NULL,
                    next_node_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    held_at TEXT,
                    confirmed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS workflow_advance_gate_lookup
                    ON workflow_advance_gates(workflow_id, next_node_id, status, created_at);

                CREATE TABLE IF NOT EXISTS workflow_node_attempts (
                    workflow_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    dispatch_token TEXT,
                    job_id TEXT,
                    thread_id TEXT,
                    turn_id TEXT,
                    response TEXT,
                    error TEXT,
                    actual_prompt TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    archived_at TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, node_id, attempt_number),
                    FOREIGN KEY (workflow_id, node_id)
                        REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS workflow_node_runtime (
                    workflow_id TEXT NOT NULL, node_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL, cwd TEXT, model TEXT,
                    PRIMARY KEY(workflow_id, node_id, attempt_number),
                    FOREIGN KEY(workflow_id, node_id)
                        REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS workflow_attempt_artifacts (
                    artifact_id TEXT NOT NULL,
                    workflow_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    source_item_id TEXT,
                    media_type TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content BLOB NOT NULL,
                    byte_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    archived_at TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, node_id, attempt_number, artifact_id),
                    FOREIGN KEY (workflow_id, node_id)
                        REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE
                );
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(workflow_nodes)").fetchall()
            }
            event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(workflow_events)")}
            if "payload_zlib" not in event_columns:
                connection.execute("ALTER TABLE workflow_events ADD COLUMN payload_zlib BLOB")
            connection.execute("""CREATE TABLE IF NOT EXISTS workflow_task_bindings (
                workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
                task_definition_id TEXT NOT NULL)""")
            connection.execute("CREATE INDEX IF NOT EXISTS workflow_task_binding_lookup "
                               "ON workflow_task_bindings(task_definition_id, workflow_id)")
            for view, predicate in (("monitor", MONITOR_EVENTS_SQL), ("bot", BOT_EVENTS_SQL)):
                index_name = "monitor_lifecycle" if view == "monitor" else view
                connection.execute(f"CREATE INDEX IF NOT EXISTS workflow_events_{index_name} "
                                   f"ON workflow_events(workflow_id, sequence) WHERE {predicate}")
            connection.execute("CREATE TABLE IF NOT EXISTS workflow_revisions ("
                               "workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) "
                               "ON DELETE CASCADE, revision INTEGER NOT NULL DEFAULT 0)")
            connection.execute("INSERT OR IGNORE INTO workflow_revisions(workflow_id) "
                               "SELECT workflow_id FROM workflows")
            from workflow_documents import initialize as initialize_documents
            initialize_documents(connection)
            connection.execute("CREATE TABLE IF NOT EXISTS workflow_node_revisions ("
                               "workflow_id TEXT NOT NULL, node_id TEXT NOT NULL, revision INTEGER NOT NULL, "
                               "PRIMARY KEY(workflow_id, node_id), FOREIGN KEY(workflow_id, node_id) "
                               "REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE)")
            connection.execute("INSERT OR IGNORE INTO workflow_node_revisions "
                               "SELECT workflow_id, node_id, 0 FROM workflow_nodes")
            for table in ("workflow_nodes", "workflow_artifacts"):
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    row = "OLD" if operation == "DELETE" else "NEW"
                    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS node_revision_{table}_{operation}
                        AFTER {operation} ON {table}
                        WHEN EXISTS (SELECT 1 FROM workflow_nodes WHERE workflow_id = {row}.workflow_id
                                     AND node_id = {row}.node_id)
                        BEGIN
                          INSERT INTO workflow_node_revisions VALUES ({row}.workflow_id, {row}.node_id, 1)
                          ON CONFLICT(workflow_id, node_id) DO UPDATE SET revision = revision + 1;
                        END""")
            for table in ("workflows", "workflow_nodes", "workflow_artifacts",
                          "workflow_chat_messages", "workflow_control_actions", "workflow_advance_gates"):
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    if table == "workflows" and operation == "DELETE":
                        continue
                    row = "OLD" if operation == "DELETE" else "NEW"
                    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{operation}
                        AFTER {operation} ON {table}
                        WHEN EXISTS (SELECT 1 FROM workflows WHERE workflow_id = {row}.workflow_id)
                        BEGIN
                          INSERT INTO workflow_revisions(workflow_id, revision) VALUES ({row}.workflow_id, 1)
                          ON CONFLICT(workflow_id) DO UPDATE SET revision = revision + 1;
                        END""")
            for name, definition in {
                "display_name": "TEXT",
                "role_name": "TEXT",
                "original_prompt": "TEXT",
                "actual_prompt": "TEXT",
                "attempt_count": "INTEGER NOT NULL DEFAULT 0",
                "reasoning_effort": "TEXT",
                "permission_profile": "TEXT NOT NULL DEFAULT 'read_only'",
                "dispatch_token": "TEXT",
                "notification_context_id": "TEXT",
            }.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE workflow_nodes ADD COLUMN {name} {definition}"
                    )
            connection.execute(
                """
                UPDATE workflow_nodes
                SET permission_profile = CASE
                    WHEN write_enabled = 1 THEN 'workspace_write'
                    ELSE 'read_only'
                END
                WHERE permission_profile IS NULL
                   OR permission_profile = ''
                   OR permission_profile = 'read_only' AND write_enabled = 1
                """
            )
            attempt_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(workflow_node_attempts)")
            }
            if "dispatch_token" not in attempt_columns:
                connection.execute(
                    "ALTER TABLE workflow_node_attempts ADD COLUMN dispatch_token TEXT"
                )
            workflow_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(workflows)").fetchall()
            }
            if "state_version" not in workflow_columns:
                connection.execute(
                    "ALTER TABLE workflows ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0"
                )
            if "spec_zlib" not in workflow_columns:
                connection.execute("ALTER TABLE workflows ADD COLUMN spec_zlib BLOB")
            for name, definition in {
                "assistant_job_id": "TEXT",
                "assistant_thread_id": "TEXT",
                "assistant_turn_id": "TEXT",
                "assistant_status": "TEXT NOT NULL DEFAULT 'idle'",
                "advance_mode": "TEXT NOT NULL DEFAULT 'automatic'",
                "max_retry_count": "INTEGER NOT NULL DEFAULT 10",
                "used_retry_count": "INTEGER NOT NULL DEFAULT 0",
                "handoff_mode": "TEXT NOT NULL DEFAULT 'legacy_text'",
                "termination_json": "TEXT",
                "jira_context_json": "TEXT",
                "notification_recipient_json": "TEXT",
                "result_protocol_version": "INTEGER NOT NULL DEFAULT 0",
                "wait_policy_json": "TEXT",
            }.items():
                if name not in workflow_columns:
                    connection.execute(f"ALTER TABLE workflows ADD COLUMN {name} {definition}")
            wait_columns = {row["name"] for row in connection.execute("PRAGMA table_info(workflow_advance_gates)")}
            for name, definition in {"notification_context_id": "TEXT", "result_notification_context_id": "TEXT", "kind": "TEXT NOT NULL DEFAULT 'legacy'", "business_result_json": "TEXT", "execution_started": "INTEGER NOT NULL DEFAULT 0", "execution_job_id": "TEXT", "execution_turn_id": "TEXT"}.items():
                if name not in wait_columns:
                    connection.execute(f"ALTER TABLE workflow_advance_gates ADD COLUMN {name} {definition}")
            connection.execute("CREATE INDEX IF NOT EXISTS workflow_wait_due ON workflow_advance_gates(status,expires_at)")
            artifact_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(workflow_artifacts)").fetchall()
            }
            if "attempt_number" not in artifact_columns:
                connection.execute(
                    "ALTER TABLE workflow_artifacts ADD COLUMN attempt_number INTEGER NOT NULL DEFAULT 0"
                )
            self.initialize_input_images(connection)
            control_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(workflow_control_actions)"
                ).fetchall()
            }
            if "retry_ordinal" not in control_columns:
                connection.execute(
                    "ALTER TABLE workflow_control_actions ADD COLUMN retry_ordinal INTEGER"
                )
            if "revision_instruction" not in control_columns:
                connection.execute(
                    "ALTER TABLE workflow_control_actions ADD COLUMN revision_instruction TEXT"
                )
            advance_gate_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(workflow_advance_gates)"
                ).fetchall()
            }
            if "held_at" not in advance_gate_columns:
                connection.execute(
                    "ALTER TABLE workflow_advance_gates ADD COLUMN held_at TEXT"
                )
            if "notified_at" not in advance_gate_columns:
                connection.execute("ALTER TABLE workflow_advance_gates ADD COLUMN notified_at TEXT")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS workflow_input_observations (
                    workflow_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    gate_id TEXT, control_allowed INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, message_id)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS workflow_discussions (
                    workflow_id TEXT NOT NULL, message_id TEXT NOT NULL, gate_id TEXT NOT NULL,
                    node_id TEXT NOT NULL, attempt INTEGER NOT NULL, agent_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL, turn_id TEXT, job_id TEXT,
                    state TEXT NOT NULL, response TEXT,
                    PRIMARY KEY (workflow_id, message_id)
                )
            """)
            observation_columns = {row["name"] for row in connection.execute("PRAGMA table_info(workflow_input_observations)")}
            if "receiving" not in observation_columns:
                connection.execute("ALTER TABLE workflow_input_observations ADD COLUMN receiving INTEGER NOT NULL DEFAULT 0")
            lease_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(supervisor_leases)"
                ).fetchall()
            }
            for name, definition in {
                "lease_token": "TEXT",
                "sidecar_instance_id": "TEXT",
                "renewed_at": "TEXT",
                "expires_at": "TEXT",
            }.items():
                if name not in lease_columns:
                    connection.execute(
                        f"ALTER TABLE supervisor_leases ADD COLUMN {name} {definition}"
                    )

        with self._connect() as connection:
            # 网关和本机编排进程可能同时启动，在同一写事务内核对和迁移。
            connection.execute("BEGIN IMMEDIATE")
            event_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(workflow_events)"
                ).fetchall()
            }
            if "external_event_id" not in event_columns:
                connection.execute(
                    "ALTER TABLE workflow_events ADD COLUMN external_event_id TEXT"
                )
            # 幂等键只在一个工作流内唯一，避免另一工作流复用相同键时误命中。
            index_sql = (
                "CREATE UNIQUE INDEX workflow_events_external_id "
                "ON workflow_events(workflow_id, external_event_id) "
                "WHERE external_event_id IS NOT NULL"
            )
            existing = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='workflow_events' "
                "AND name='workflow_events_external_id'"
            ).fetchone()
            if existing is None or existing["sql"] != index_sql:
                if existing is not None:
                    connection.execute("DROP INDEX workflow_events_external_id")
                connection.execute(index_sql)
            connection.execute(
                """
                UPDATE workflow_nodes
                SET original_prompt = COALESCE(original_prompt, prompt)
                WHERE original_prompt IS NULL
                """
            )

        with self._connect() as connection:
            from workflow_resources import initialize
            initialize(connection)
            from workflow_allocation import initialize as initialize_allocations
            initialize_allocations(connection)
            from jira_pool import initialize as initialize_pool
            initialize_pool(connection)
            from jira_accounts import initialize as initialize_accounts
            initialize_accounts(connection)
            from workflow_jira import initialize as initialize_jira
            initialize_jira(connection)
        with self._connect() as connection:
            from workflow_resources import protect_existing_executions
            protect_existing_executions(connection)

    @staticmethod
    def normalize_spec(value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("工作流请求必须是 JSON 对象。")
        dispatch_mode = value.get("dispatchMode", "fixed")
        if dispatch_mode not in {"fixed", "group"}:
            raise ValueError("调度方式无效。")
        grouped = dispatch_mode == "group"
        if "debugExecutorId" in value and (not grouped or not isinstance(value["debugExecutorId"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value["debugExecutorId"])):
            raise ValueError("请选择有效的组内调试执行机。")
        if grouped and not value.get("groupId"):
            raise ValueError("按组调度必须指定分组。")
        raw_nodes = value.get("nodes")
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise ValueError("nodes 必须是非空数组。")
        if len(raw_nodes) > 100:
            raise ValueError("单个工作流最多允许 100 个节点。")

        workflow_id = str(value.get("workflowId") or uuid.uuid4().hex).strip()
        task_id = value.get("taskDefinitionId")
        if task_id is not None and (
            not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128
        ):
            raise ValueError("taskDefinitionId 必须是 1 到 128 个字符。")
        if not workflow_id or len(workflow_id) > 128:
            raise ValueError("workflowId 必须是 1 到 128 个字符。")
        if "groupId" in value:
            group_id = value["groupId"]
            if not isinstance(group_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", group_id):
                raise ValueError("groupId 必须是有效的分组编号。")
        supervisor_agent_id = str(
            value.get("supervisorAgentId") or value.get("supervisor_agent_id") or ("" if grouped else "local")
        ).strip()
        if (not grouped and not supervisor_agent_id) or len(supervisor_agent_id) > 128:
            raise ValueError("supervisorAgentId 必须是 1 到 128 个字符。")

        nodes: list[dict[str, Any]] = []
        node_ids: set[str] = set()
        for position, raw_node in enumerate(raw_nodes):
            if not isinstance(raw_node, dict):
                raise ValueError(f"nodes[{position}] 必须是对象。")
            node_id = str(raw_node.get("id") or raw_node.get("nodeId") or "").strip()
            if not node_id or len(node_id) > 128:
                raise ValueError(f"nodes[{position}].id 必须是 1 到 128 个字符。")
            if node_id in node_ids:
                raise ValueError(f"节点 id 重复：{node_id}")
            node_ids.add(node_id)

            executor = raw_node.get("executor") or {}
            if not isinstance(executor, dict):
                raise ValueError(f"节点 {node_id} 的 executor 必须是对象。")
            executor_type = str(executor.get("type") or "local").strip().lower()
            if executor_type not in {"local", "remote"}:
                raise ValueError(f"节点 {node_id} 的 executor.type 只能是 local 或 remote。")
            agent_id = str(
                raw_node.get("agentId")
                or raw_node.get("agent_id")
                or executor.get("agentId")
                or executor.get("agent_id")
                or ("local" if executor_type == "local" and not grouped else "")
            ).strip()
            if not grouped and not agent_id:
                raise ValueError(f"远程节点 {node_id} 必须指定 executor.agentId。")
            if len(agent_id) > 128:
                raise ValueError(f"节点 {node_id} 的 agentId 不能超过 128 个字符。")

            prompt = str(raw_node.get("prompt") or "").strip()
            if not prompt:
                raise ValueError(f"节点 {node_id} 的 prompt 不能为空。")
            if len(prompt) > 100_000:
                raise ValueError(f"节点 {node_id} 的 prompt 不能超过 100000 个字符。")

            depends_on = raw_node.get("dependsOn", raw_node.get("depends_on", []))
            if not isinstance(depends_on, list) or not all(
                isinstance(item, str) and item.strip() for item in depends_on
            ):
                raise ValueError(f"节点 {node_id} 的 dependsOn 必须是字符串数组。")
            normalized_dependencies = [item.strip() for item in depends_on]
            if len(set(normalized_dependencies)) != len(normalized_dependencies):
                raise ValueError(f"节点 {node_id} 的 dependsOn 包含重复项。")

            timeout_sec = int(raw_node.get("timeoutSec", raw_node.get("timeout_sec", 1800)))
            if not 10 <= timeout_sec <= 7200:
                raise ValueError(f"节点 {node_id} 的 timeoutSec 必须在 10 到 7200 之间。")

            raw_profile = raw_node.get(
                "permissionProfile", raw_node.get("permission_profile")
            )
            has_legacy_write = "write" in raw_node
            legacy_write = bool(raw_node.get("write", False))
            if raw_profile is None:
                permission_profile = (
                    "workspace_write" if legacy_write else "read_only"
                )
            else:
                permission_profile = str(raw_profile).strip().lower()
                if permission_profile not in PERMISSION_PROFILES:
                    raise ValueError(
                        f"节点 {node_id} 的 permissionProfile 只能是 "
                        "read_only、workspace_write、auto_review 或 full_access。"
                    )
                profile_write = permission_profile != "read_only"
                if has_legacy_write and legacy_write != profile_write:
                    raise ValueError(
                        f"节点 {node_id} 的 permissionProfile 与 write 字段矛盾。"
                    )

            nodes.append(
                {
                    "id": node_id,
                    "position": position,
                    "agentId": agent_id,
                    "executorType": executor_type,
                    "prompt": prompt,
                    "displayName": str(raw_node.get("displayName") or f"第{position + 1}步").strip(),
                    "roleName": str(raw_node.get("roleName") or "未指定角色").strip(),
                    "dependsOn": normalized_dependencies,
                    "cwd": raw_node.get("cwd"),
                    "write": permission_profile != "read_only",
                    "permissionProfile": permission_profile,
                    "model": raw_node.get("model"),
                    "reasoningEffort": normalize_effort(raw_node.get("reasoningEffort")),
                    "timeoutSec": timeout_sec,
                }
            )

        for node in nodes:
            for dependency in node["dependsOn"]:
                if dependency not in node_ids:
                    raise ValueError(f"节点 {node['id']} 依赖不存在的节点 {dependency}。")
                if dependency == node["id"]:
                    raise ValueError(f"节点 {node['id']} 不能依赖自身。")
        WorkflowStore._validate_acyclic(nodes)
        if grouped:
            parents = [parent for node in nodes for parent in node["dependsOn"]]
            if (sum(not node["dependsOn"] for node in nodes) != 1
                    or any(len(node["dependsOn"]) > 1 for node in nodes)
                    or len(set(parents)) != len(parents)):
                raise ValueError("按组调度只支持严格串行步骤。")

        failure_policy = str(value.get("failurePolicy") or "stop").strip().lower()
        if grouped and failure_policy != "stop":
            raise ValueError("按组调度的失败策略必须为 stop。")
        if failure_policy not in {"stop", "continue"}:
            raise ValueError("failurePolicy 只能是 stop 或 continue。")
        supervisor_timeout_sec = int(value.get("supervisorTimeoutSec", 7200))
        if not 10 <= supervisor_timeout_sec <= MAX_SUPERVISOR_TIMEOUT_SEC:
            raise ValueError(f"supervisorTimeoutSec 必须在 10 到 {MAX_SUPERVISOR_TIMEOUT_SEC} 之间。")
        advance_mode = str(value.get("advanceMode") or "automatic").strip().lower()
        if advance_mode not in {"automatic", "semi_automatic"}:
            raise ValueError("advanceMode 只能是 automatic 或 semi_automatic。")
        if advance_mode == "semi_automatic":
            for position, node in enumerate(nodes):
                expected = [] if position == 0 else [nodes[position - 1]["id"]]
                if node["dependsOn"] != expected:
                    raise ValueError("semi_automatic 只支持严格串行工作流。")
        policy = normalize_policy(value.get("waitPolicy"))
        if policy and advance_mode != "semi_automatic":
            raise ValueError("等待策略仅支持半自动流程。")
        from workflow_jira import normalize_config
        jira = normalize_config(value.get("jira"))
        profile = value.get("projectProfile")
        if profile is not None:
            if (not grouped or not task_id or not isinstance(profile,dict) or set(profile) != {'id', 'mode', 'revision', 'workingDirectory'}
                    or not isinstance(profile['id'], str)
                    or profile['mode'] not in ('standard', 'business', 'collector') or not isinstance(profile['revision'],str)
                    or not isinstance(profile['workingDirectory'],str) or len(profile['workingDirectory']) > 1000):
                raise ValueError("项目资料快照无效。")
            if (profile['mode']=='business' and jira!={'source':'sop','connectionId':profile['revision']}
                    or profile['mode'] != 'business' and jira is not None):
                raise ValueError("项目运行用途与 Jira 配置不符。")
        elif jira and jira.get('source')=='sop':
            raise ValueError("缺少项目资料快照。")
        if jira and not grouped:
            raise ValueError("监督机统一领取 Jira 仅支持按组调度。")
        delivery_version = value.get("jiraDeliveryVersion", 1)
        if type(delivery_version) is not int or delivery_version not in (1, 2, 3) or (not jira and "jiraDeliveryVersion" in value):
            raise ValueError("Jira 交付协议版本无效。")
        binding = value.get("jiraReservation")
        if binding is not None:
            from workflow_jira import ISSUE_KEY, server_key
            if (not jira or not isinstance(binding, dict) or set(binding) - {"title", "people", "connectionId", "accountAlias"} != {"reservationId", "issueKey", "server", "accountId"}
                    or not isinstance(binding["reservationId"], str) or not re.fullmatch(r"[0-9a-f-]{36}", binding["reservationId"])
                    or not isinstance(binding["issueKey"], str) or not ISSUE_KEY.fullmatch(binding["issueKey"])
                    or not isinstance(binding["accountId"], str) or not 1 <= len(binding["accountId"]) <= 256):
                raise ValueError("Jira 预约格式无效。")
            if "title" in binding and (not isinstance(binding["title"], str) or len(binding["title"]) > 1000):
                raise ValueError("Jira 工单标题必须是不超过 1000 个字符的文本。")
            if "people" in binding:
                from jira_pool import validate_people
                validate_people(binding["people"])
            server_key(binding["server"])
            if jira.get("connectionId") and (binding.get("connectionId") != jira["connectionId"]
                    or not isinstance(binding.get("accountAlias"), str) or not 1 <= len(binding["accountAlias"]) <= 128
                    or any(ord(c) < 32 for c in binding["accountAlias"])):
                raise ValueError("Jira 预约账号快照无效。")
        retry_of = value.get("jiraRetryOf")
        if retry_of is not None and (not jira or not isinstance(retry_of, str) or not 1 <= len(retry_of) <= 128 or retry_of == workflow_id):
            raise ValueError("Jira 重试来源无效。")
        from jira_sop import identity
        sop_id, sop_name = identity(value)
        if "requireUnassignedSop" in value and (value["requireUnassignedSop"] is not True
                or not grouped or not sop_id or jira or profile):
            raise ValueError("仅未挂载资料的分组流程可要求直接执行。")
        return {
            **({"requireUnassignedSop": True} if value.get("requireUnassignedSop") else {}),
            **({"sopId": sop_id, "sopName": sop_name} if sop_id else {}),
            **({"projectProfile":profile} if profile else {}),
            **({"jira": jira, "jiraDeliveryVersion": delivery_version} if jira else {}),
            **({"jiraReservation": binding} if binding else {}),
            **({"jiraRetryOf": retry_of} if retry_of else {}),
            **({"waitPolicy": policy} if policy else {}),
            **({"debugExecutorId": value["debugExecutorId"]} if "debugExecutorId" in value else {}),
            **({"dispatchMode": "group"} if grouped else {}),
            "workflowId": workflow_id,
            "taskDefinitionId": task_id.strip() if task_id is not None else None,
            "name": value.get("name"),
            "failurePolicy": failure_policy,
            **({"resultProtocolVersion": value["resultProtocolVersion"]} if "resultProtocolVersion" in value else {}),
            **({"groupId": value["groupId"]} if "groupId" in value else {}),
            "supervisorAgentId": supervisor_agent_id,
            "supervisorCwd": value.get("supervisorCwd"),
            "supervisorWrite": bool(value.get("supervisorWrite", False)),
            "supervisorModel": value.get("supervisorModel"),
            "supervisorTimeoutSec": supervisor_timeout_sec,
            "advanceMode": advance_mode,
            "nodes": nodes,
        }

    @staticmethod
    def _validate_acyclic(nodes: list[dict[str, Any]]) -> None:
        dependencies = {node["id"]: set(node["dependsOn"]) for node in nodes}
        ready = [node_id for node_id, deps in dependencies.items() if not deps]
        visited = 0
        while ready:
            completed = ready.pop()
            visited += 1
            for node_id, deps in dependencies.items():
                if completed in deps:
                    deps.remove(completed)
                    if not deps:
                        ready.append(node_id)
        if visited != len(nodes):
            raise ValueError("工作流节点依赖存在环。")

    def create_workflow(self, value: dict[str, Any]) -> dict[str, Any]:
        spec = self.normalize_spec(value)
        version = value.get("resultProtocolVersion", 2)
        if type(version) is not int or version not in (1, 2, 3, 4, 5, 6, 7):
            raise ValueError("步骤结果协议版本无效。")
        if version in (3, 6) and spec["advanceMode"] != "automatic":
            raise ValueError(f"版本{version}仅适用于全自动运行。")
        if version in (4, 5, 7) and spec["advanceMode"] != "semi_automatic":
            raise ValueError(f"版本{version}仅适用于半自动运行。")
        if version == 7 and spec.setdefault("waitPolicy", {"version": 2})["version"] != 2:
            raise ValueError("新版半自动运行须使用人工确认等待策略。")
        spec["resultProtocolVersion"] = version
        grouped = spec.get("dispatchMode") == "group"
        if grouped:
            if spec["supervisorAgentId"] or any(n["agentId"] or n["cwd"] is not None for n in spec["nodes"]):
                raise ValueError("按组调度由平台选择机器和目录，不能指定步骤执行机或目录。")
        timestamp = utc_now()
        encoded_spec = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
        compressed_spec = zlib.compress(encoded_spec.encode("utf-8"), level=6)
        compact_spec = json.dumps(
            {"workflowId": spec["workflowId"], "compressed": True},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if spec.get("requireUnassignedSop") and connection.execute(
                    "SELECT 1 FROM project_issue_sops WHERE group_id=? AND sop_id=?",
                    (spec["groupId"], spec["sopId"])).fetchone():
                raise ValueError("流程已转为自动接单，请按最新配置重新运行。")
            from mcp_store import ensure_available
            if not grouped:
                ensure_available(connection, [spec["supervisorAgentId"], *(node["agentId"] for node in spec["nodes"])])
            # Serialize deletion against new submissions, including old snapshots without a group.
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='registered_agents'").fetchone():
                for agent_id in {spec["supervisorAgentId"], *(node["agentId"] for node in spec["nodes"])}:
                    if connection.execute("SELECT 1 FROM registered_agents WHERE id=? AND deleted_at IS NOT NULL", (agent_id,)).fetchone():
                        raise ValueError("所选机器已删除，请重新选择机器。")
            if spec.get("taskDefinitionId"):
                self._require_task_idle(connection, spec["taskDefinitionId"], spec["workflowId"], parallel_jira=bool(spec.get("jira")))
            if grouped and not connection.execute("SELECT 1 FROM agent_groups WHERE id=? AND deleted_at IS NULL", (spec["groupId"],)).fetchone():
                raise ValueError("请选择有效分组。")
            if "debugExecutorId" in spec:
                selected = connection.execute("""SELECT * FROM registered_agents WHERE id=? AND group_id=?
                    AND debug_mode=1 AND deleted_at IS NULL AND test_status='passed'""",
                    (spec["debugExecutorId"], spec["groupId"])).fetchone()
                if selected is None:
                    raise ValueError("请选择本组已启用、检测通过的调试执行机。")
                from agent_registry import AgentRegistry
                agent = AgentRegistry.config_from_row(selected["id"], selected)
                if not agent.enabled or "executor" not in agent.capabilities:
                    raise ValueError("所选调试执行机不可用。")
            if spec.get("groupId") and not grouped:
                # 与机器改组使用同一 SQLite 写事务，关闭网关预检之后的并发窗口。
                for agent_id in {spec["supervisorAgentId"], *(node["agentId"] for node in spec["nodes"])}:
                    registered = connection.execute(
                        "SELECT group_id,debug_mode FROM registered_agents WHERE id=?", (agent_id,)
                    ).fetchone()
                    if registered is None or registered["group_id"] != spec["groupId"]:
                        raise ValueError("所选机器必须属于工作流的分组。")
                    if registered["debug_mode"]:
                        raise ValueError("固定执行机已开启调试模式，请手动选择调试机或关闭调试模式。")
            try:
                connection.execute(
                    """
                    INSERT INTO workflows (
                        workflow_id, name, status, failure_policy,
                        supervisor_agent_id, supervisor_status, created_at,
                        advance_mode,
                        spec_json, spec_zlib
                    ) VALUES (?, ?, 'queued', ?, ?, 'queued', ?, ?, ?, ?)
                    """,
                    (
                        spec["workflowId"],
                        spec["name"],
                        spec["failurePolicy"],
                        spec["supervisorAgentId"],
                        timestamp,
                        spec["advanceMode"],
                        compact_spec,
                        compressed_spec,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(f"工作流已存在：{spec['workflowId']}") from error
            if spec.get('projectProfile'):
                from project_profiles import frozen
                profile = spec['projectProfile']
                profile_version = frozen(connection, profile['revision'], spec['groupId'])
                if profile['mode'] != 'standard':
                    from project_profiles import require_jira
                    require_jira(profile_version)
                if (profile_version['profile_id'], profile_version['cwd']) != (profile['id'], profile['workingDirectory']):
                    raise ValueError('资料编号或工程目录与冻结版本不符。')
            if grouped:
                connection.execute("INSERT INTO workflow_allocations(workflow_id,group_id) VALUES(?,?)", (spec["workflowId"], spec["groupId"]))
            if spec.get("jira"):
                connection.execute("INSERT INTO workflow_jira_runs(workflow_id,delivery_version) VALUES(?,?)", (spec["workflowId"], spec.get("jiraDeliveryVersion", 1)))
                from jira_pool import bind
                bind(connection, spec)
            connection.execute("UPDATE workflows SET result_protocol_version=? WHERE workflow_id=?", (version, spec["workflowId"]))
            if spec.get("waitPolicy"):
                connection.execute("UPDATE workflows SET wait_policy_json=? WHERE workflow_id=?", (json.dumps(spec["waitPolicy"]), spec["workflowId"]))
            if spec.get("taskDefinitionId"):
                connection.execute("INSERT INTO workflow_task_bindings VALUES (?, ?)",
                                   (spec["workflowId"], spec["taskDefinitionId"]))
            from jira_sop import register
            register(connection, spec["workflowId"], spec)
            for node in spec["nodes"]:
                connection.execute(
                    """
                    INSERT INTO workflow_nodes (
                        workflow_id, node_id, position, agent_id, executor_type,
                        prompt, display_name, role_name, original_prompt,
                        depends_on_json, cwd, write_enabled, permission_profile, model,
                        timeout_sec, reasoning_effort, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        spec["workflowId"],
                        node["id"],
                        node["position"],
                        node["agentId"],
                        node["executorType"],
                        "",
                        node["displayName"],
                        node["roleName"],
                        node["prompt"],
                        json.dumps(node["dependsOn"], ensure_ascii=False),
                        node["cwd"],
                        int(node["write"]),
                        node["permissionProfile"],
                        node["model"],
                        node["timeoutSec"],
                        node.get("reasoningEffort"),
                        timestamp,
                    ),
                )
            self._add_event_with_connection(
                connection,
                spec["workflowId"],
                None,
                "gateway",
                "workflow.created",
                {"workflowId": spec["workflowId"], "nodeCount": len(spec["nodes"])},
                timestamp,
            )
        return self.get_workflow(spec["workflowId"])

    @staticmethod
    def _require_task_idle(connection: sqlite3.Connection, task_id: str, workflow_id: str, *, parallel_jira: bool = False) -> None:
        active = connection.execute(
            "SELECT 1 FROM workflow_task_bindings b JOIN workflows w USING(workflow_id) "
            "WHERE b.task_definition_id = ? AND w.workflow_id <> ? "
            "AND (?=0 OR NOT EXISTS (SELECT 1 FROM workflow_jira_runs j WHERE j.workflow_id=w.workflow_id)) "
            "AND (w.status IN ('queued', 'running', 'cancelling') OR EXISTS "
            "(SELECT 1 FROM workflow_machine_claims c WHERE c.workflow_id=w.workflow_id)) LIMIT 1",
            (task_id, workflow_id, int(parallel_jira)),
        ).fetchone()
        if active is not None:
            raise ValueError("当前任务已有其他运行，暂不能启动或返工。")

    def register_task_bindings(self, task_id: str, workflow_ids: list[str], sop_contexts=None) -> list[str]:
        """配置中心升级时补齐历史归属，不修改冻结快照，也不复活已丢失的运行。"""
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128:
            raise ValueError("taskDefinitionId 必须是 1 到 128 个字符。")
        if not isinstance(workflow_ids, list) or not 1 <= len(workflow_ids) <= 200:
            raise ValueError("每批必须包含 1 到 200 个工作流编号。")
        if any(not isinstance(value, str) or not value.strip() or len(value) > 128
               for value in workflow_ids):
            raise ValueError("工作流编号必须是 1 到 128 个字符。")
        if sop_contexts is not None and (not isinstance(sop_contexts, dict) or not set(sop_contexts) <= set(workflow_ids)):
            raise ValueError("SOP 归属必须对应本批运行。")
        confirmed = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for workflow_id in workflow_ids:
                existing = connection.execute(
                    "SELECT task_definition_id FROM workflow_task_bindings WHERE workflow_id = ?",
                    (workflow_id,),
                ).fetchone()
                if existing is not None and existing[0] != task_id:
                    raise ValueError("运行的任务归属不能修改。")
                connection.execute(
                    "INSERT OR IGNORE INTO workflow_task_bindings "
                    "SELECT workflow_id, ? FROM workflows WHERE workflow_id = ?",
                    (task_id, workflow_id),
                )

                if sop_contexts and workflow_id in sop_contexts:
                    from jira_sop import register
                    register(connection, workflow_id, sop_contexts[workflow_id])
                    if connection.execute(
                        "SELECT 1 FROM workflow_sop_context WHERE workflow_id = ?",
                        (workflow_id,),
                    ).fetchone():
                        confirmed.append(workflow_id)
        return confirmed

    def recover_active_workflows_after_restart(self) -> list[str]:
        """阶段 A 不重新附着旧会话，网关重启后直接终止遗留运行。"""
        timestamp = utc_now()
        error = "工作流网关已重启，任务已中断。"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE machine_check_claims SET state='review' WHERE state='occupied'")
            rows = connection.execute(
                "SELECT workflow_id, termination_json FROM workflows "
                "WHERE status IN ('running', 'cancelling') "
                "ORDER BY created_at, workflow_id"
            ).fetchall()
            workflow_ids = [str(row["workflow_id"]) for row in rows]
            terminations = {row["workflow_id"]: json.loads(row["termination_json"]) for row in rows if row["termination_json"]}
            for workflow_id in workflow_ids:
                self._supersede_pending_advances(
                    connection, workflow_id, "gateway_restarted", timestamp
                )
                connection.execute(
                    "UPDATE workflow_nodes SET status = 'interrupted', "
                    "error = COALESCE(error, ?), finished_at = COALESCE(finished_at, ?) "
                    "WHERE workflow_id = ? "
                    "AND status IN ('queued', 'running', 'cancelling')",
                    (error, timestamp, workflow_id),
                )
                termination = terminations.get(workflow_id)
                if termination:
                    self._finish_business_termination_with_connection(connection, workflow_id, termination, timestamp)
                    continue
                connection.execute(
                    "UPDATE workflows SET status = 'failed', "
                    "supervisor_status = 'failed', error = ?, finished_at = ?, "
                    "state_version = state_version + 1 WHERE workflow_id = ?",
                    (error, timestamp, workflow_id),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    None,
                    "gateway",
                    "workflow.failed",
                    {"status": "failed", "reason": "gateway_restarted", "error": error},
                    timestamp,
                )
            connection.execute("DELETE FROM supervisor_leases")
            from workflow_resources import release_if_stopped
            for workflow_id in workflow_ids:
                release_if_stopped(connection, workflow_id)
        return workflow_ids

    def claim_next_workflow(
        self,
        supervisor_id: str,
        *,
        sidecar_instance_id: str | None = None,
        lease_timeout_sec: int | None = None,
        eligible_executors: dict[str, set[str]] | None = None,
        allow_group: bool = True,
    ) -> dict[str, Any] | None:
        """以固定 FIFO 顺序为一个主监督领取至多一个工作流。"""
        timestamp = utc_now()
        if (sidecar_instance_id is None) != (lease_timeout_sec is None):
            raise ValueError("远程租约必须同时提供 Sidecar 实例和超时时间。")
        if lease_timeout_sec is not None and lease_timeout_sec < 5:
            raise ValueError("远程租约超时时间不能小于 5 秒。")
        with self._connect() as connection:
            # 只读预检查避免忙碌主监督争用写锁；领取仍由下面的事务复查保护。
            active_lease = connection.execute(
                "SELECT 1 FROM supervisor_leases l "
                "JOIN workflows w ON w.workflow_id = l.workflow_id "
                "WHERE l.supervisor_id = ? "
                "AND w.status NOT IN ('completed', 'failed', 'cancelled')",
                (supervisor_id,),
            ).fetchone()
            if active_lease is not None:
                return None
            connection.execute("BEGIN IMMEDIATE")
            lease = connection.execute(
                "SELECT l.workflow_id, w.status FROM supervisor_leases l "
                "JOIN workflows w ON w.workflow_id = l.workflow_id "
                "WHERE l.supervisor_id = ?",
                (supervisor_id,),
            ).fetchone()
            if lease is not None and lease["status"] in {
                "completed",
                "failed",
                "cancelled",
            }:
                connection.execute(
                    "DELETE FROM supervisor_leases WHERE supervisor_id = ?",
                    (supervisor_id,),
                )
                lease = None
            if lease is not None:
                return None

            sidecar_renewed_at: str | None = None
            sidecar_expires_at: str | None = None
            if sidecar_instance_id is not None:
                sidecar = connection.execute(
                    "SELECT instance_id, last_heartbeat_at FROM supervisor_sidecars "
                    "WHERE supervisor_id = ?",
                    (supervisor_id,),
                ).fetchone()
                if sidecar is None or str(sidecar["instance_id"]) != sidecar_instance_id:
                    return None
                heartbeat_at = datetime.fromisoformat(str(sidecar["last_heartbeat_at"]))
                sidecar_deadline = heartbeat_at + timedelta(seconds=lease_timeout_sec)
                if datetime.now(UTC) > sidecar_deadline:
                    return None
                sidecar_renewed_at = str(sidecar["last_heartbeat_at"])
                sidecar_expires_at = sidecar_deadline.isoformat()

            rows = connection.execute(
                "SELECT workflow_id FROM workflows "
                "WHERE (supervisor_agent_id = ? OR (? AND supervisor_agent_id = '')) AND status = 'queued' "
                "ORDER BY created_at, workflow_id", (supervisor_id, int(allow_group)),
            ).fetchall()
            from workflow_allocation import select_executor
            from workflow_resources import acquire
            from mcp_store import workflow_agents
            workflow_id = None
            for row in rows:
                candidate_id = str(row["workflow_id"])
                eligible = eligible_executors.get(candidate_id, set()) if eligible_executors is not None else None
                if not select_executor(connection, candidate_id, supervisor_id, timestamp, eligible):
                    continue
                if not acquire(connection, candidate_id, workflow_agents(connection, candidate_id), timestamp):
                    continue
                workflow_id = candidate_id
                break
            if workflow_id is None:
                return None
            lease_token = uuid.uuid4().hex if sidecar_instance_id else None
            expires_at = sidecar_expires_at
            connection.execute(
                "INSERT INTO supervisor_leases ("
                "supervisor_id, workflow_id, leased_at, lease_token, "
                "sidecar_instance_id, renewed_at, expires_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    supervisor_id,
                    workflow_id,
                    timestamp,
                    lease_token,
                    sidecar_instance_id,
                    sidecar_renewed_at,
                    expires_at,
                ),
            )
            connection.execute(
                "UPDATE workflows SET status = 'running', supervisor_status = 'queued', "
                "started_at = COALESCE(started_at, ?), finished_at = NULL, "
                "state_version = state_version + 1 WHERE workflow_id = ?",
                (timestamp, workflow_id),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                None,
                "gateway",
                "supervisor.lease_acquired",
                {
                    "supervisorAgentId": supervisor_id,
                    "leasedAt": timestamp,
                    "remoteSidecar": sidecar_instance_id is not None,
                },
                timestamp,
            )
        return self.get_spec(workflow_id)

    def record_sidecar_heartbeat(
        self,
        supervisor_id: str,
        instance_id: str,
        started_at: str,
        *,
        lease_timeout_sec: int,
    ) -> dict[str, Any]:
        """登记 Sidecar 实例、续租，并返回只属于该主监督的活动租约。"""
        if not supervisor_id or not instance_id:
            raise ValueError("Sidecar 身份和实例 ID 不能为空。")
        if lease_timeout_sec < 5:
            raise ValueError("租约超时时间不能小于 5 秒。")
        failed_workflow_id: str | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT instance_id, started_at FROM supervisor_sidecars "
                "WHERE supervisor_id = ?",
                (supervisor_id,),
            ).fetchone()
            incoming_started_at = self._parse_sidecar_started_at(started_at)
            if current is not None:
                current_instance_id = str(current["instance_id"])
                current_started_at = self._parse_sidecar_started_at(
                    str(current["started_at"])
                )
                if current_instance_id == instance_id:
                    if incoming_started_at != current_started_at:
                        raise RuntimeError("Sidecar 实例的启动时间与已登记信息不一致。")
                else:
                    known_instance = connection.execute(
                        "SELECT retired_at FROM supervisor_sidecar_instances "
                        "WHERE supervisor_id = ? AND instance_id = ?",
                        (supervisor_id, instance_id),
                    ).fetchone()
                    if known_instance is not None:
                        raise RuntimeError("旧 Sidecar 实例已经失效，不能重新登记。")
            # 取得写锁后按同一时刻续租，避免并发心跳将过期时间写回旧值。
            now = datetime.now(UTC)
            timestamp = now.isoformat()
            expires_at = (now + timedelta(seconds=lease_timeout_sec)).isoformat()
            if current is not None and str(current["instance_id"]) != instance_id:
                connection.execute(
                    "INSERT OR IGNORE INTO supervisor_sidecar_instances ("
                    "supervisor_id, instance_id, started_at, first_seen_at, "
                    "last_seen_at, retired_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        supervisor_id,
                        str(current["instance_id"]),
                        str(current["started_at"]),
                        timestamp,
                        timestamp,
                        timestamp,
                    ),
                )
                connection.execute(
                    "UPDATE supervisor_sidecar_instances SET retired_at = ? "
                    "WHERE supervisor_id = ? AND instance_id = ?",
                    (timestamp, supervisor_id, str(current["instance_id"])),
                )
                lease = connection.execute(
                    "SELECT workflow_id, sidecar_instance_id FROM supervisor_leases "
                    "WHERE supervisor_id = ?",
                    (supervisor_id,),
                ).fetchone()
                if lease is not None and lease["sidecar_instance_id"] is not None:
                    failed_workflow_id = str(lease["workflow_id"])
                    self._fail_workflow_with_connection(
                        connection,
                        failed_workflow_id,
                        "主监督 Sidecar 已重启，旧任务已中断。",
                        "sidecar_instance_replaced",
                        timestamp,
                    )
            connection.execute(
                """
                INSERT INTO supervisor_sidecars (
                    supervisor_id, instance_id, started_at,
                    last_heartbeat_at, last_online_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(supervisor_id) DO UPDATE SET
                    instance_id = excluded.instance_id,
                    started_at = excluded.started_at,
                    last_heartbeat_at = excluded.last_heartbeat_at,
                    last_online_at = excluded.last_online_at
                """,
                (supervisor_id, instance_id, started_at, timestamp, timestamp),
            )
            connection.execute(
                """
                INSERT INTO supervisor_sidecar_instances (
                    supervisor_id, instance_id, started_at,
                    first_seen_at, last_seen_at, retired_at
                ) VALUES (?, ?, ?, ?, ?, NULL)
                ON CONFLICT(supervisor_id, instance_id) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at
                """,
                (supervisor_id, instance_id, started_at, timestamp, timestamp),
            )
            connection.execute(
                "UPDATE supervisor_leases SET renewed_at = ?, expires_at = ? "
                "WHERE supervisor_id = ? AND sidecar_instance_id = ?",
                (timestamp, expires_at, supervisor_id, instance_id),
            )
            lease = connection.execute(
                "SELECT workflow_id, lease_token, expires_at "
                "FROM supervisor_leases WHERE supervisor_id = ? "
                "AND sidecar_instance_id = ?",
                (supervisor_id, instance_id),
            ).fetchone()
        return {
            "supervisorId": supervisor_id,
            "instanceId": instance_id,
            "heartbeatAt": timestamp,
            "failedWorkflowId": failed_workflow_id,
            "lease": (
                {
                    "workflowId": str(lease["workflow_id"]),
                    "leaseToken": str(lease["lease_token"]),
                    "expiresAt": str(lease["expires_at"]),
                }
                if lease is not None
                else None
            ),
        }

    @staticmethod
    def _parse_sidecar_started_at(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("Sidecar 启动时间必须是 ISO-8601 时间。") from error
        if parsed.tzinfo is None:
            raise ValueError("Sidecar 启动时间必须包含时区。")
        return parsed.astimezone(UTC)

    def sidecar_status(
        self, supervisor_id: str, *, timeout_sec: int
    ) -> dict[str, Any]:
        """读取持久化心跳，并按当前时间计算远程主监督在线状态。"""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM supervisor_sidecars WHERE supervisor_id = ?",
                (supervisor_id,),
            ).fetchone()
        if row is None:
            return {
                "connectionStatus": "offline",
                "checkedAt": None,
                "lastOnlineAt": None,
                "instanceId": None,
            }
        checked_at = str(row["last_heartbeat_at"])
        deadline = datetime.fromisoformat(checked_at) + timedelta(seconds=timeout_sec)
        return {
            "connectionStatus": (
                "online" if datetime.now(UTC) <= deadline else "offline"
            ),
            "checkedAt": checked_at,
            "lastOnlineAt": str(row["last_online_at"]),
            "instanceId": str(row["instance_id"]),
        }

    def fail_next_queued_for_offline_sidecar(self, supervisor_id: str) -> str | None:
        """远程主监督离线时立即失败最早排队项，不创建租约。"""
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT workflow_id FROM workflows "
                "WHERE supervisor_agent_id = ? AND status = 'queued' "
                "ORDER BY created_at, workflow_id LIMIT 1",
                (supervisor_id,),
            ).fetchone()
            if row is None:
                return None
            workflow_id = str(row["workflow_id"])
            self._fail_workflow_with_connection(
                connection,
                workflow_id,
                "主监督 Sidecar 当前离线，任务无法启动。",
                "sidecar_offline",
                timestamp,
            )
        return workflow_id

    def expire_sidecar_leases(self) -> list[dict[str, str]]:
        """终止已超过心跳期限的远程租约，并拒绝旧实例继续写入。"""
        timestamp = utc_now()
        expired: list[dict[str, str]] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT supervisor_id, workflow_id FROM supervisor_leases "
                "WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (timestamp,),
            ).fetchall()
            for row in rows:
                workflow_id = str(row["workflow_id"])
                supervisor_id = str(row["supervisor_id"])
                self._fail_workflow_with_connection(
                    connection,
                    workflow_id,
                    "主监督 Sidecar 心跳超时，任务已中断。",
                    "sidecar_heartbeat_timeout",
                    timestamp,
                )
                expired.append(
                    {"workflowId": workflow_id, "supervisorId": supervisor_id}
                )
        return expired

    def sidecar_agent_ids(self, supervisor_id, lease_token):
        from mcp_store import workflow_agents
        with self._connect() as connection:
            lease = connection.execute("SELECT workflow_id FROM supervisor_leases WHERE supervisor_id=?", (supervisor_id,)).fetchone()
            if not lease:
                return {supervisor_id}
            self._validate_sidecar_access_with_connection(connection, supervisor_id, lease["workflow_id"],
                lease_token=lease_token, require_lease=True)
            return set(workflow_agents(connection, lease["workflow_id"]))

    def validate_sidecar_access(
        self,
        supervisor_id: str,
        workflow_id: str,
        *,
        lease_token: str | None = None,
        require_lease: bool = False,
    ) -> None:
        """限制 Sidecar 只能访问自己的工作流，写操作必须持有当前租约。"""
        with self._connect() as connection:
            self._validate_sidecar_access_with_connection(
                connection,
                supervisor_id,
                workflow_id,
                lease_token=lease_token,
                require_lease=require_lease,
            )

    @staticmethod
    def _validate_sidecar_access_with_connection(
        connection: sqlite3.Connection,
        supervisor_id: str,
        workflow_id: str,
        *,
        lease_token: str | None,
        require_lease: bool,
    ) -> None:
        workflow = connection.execute(
            "SELECT supervisor_agent_id FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if workflow is None:
            raise ValueError(f"找不到工作流：{workflow_id}")
        if str(workflow["supervisor_agent_id"]) != supervisor_id:
            raise PermissionError("Sidecar 无权访问其他主监督的工作流。")
        if not require_lease:
            return
        lease = connection.execute(
            "SELECT l.lease_token, l.expires_at, l.sidecar_instance_id, "
            "s.instance_id AS current_instance_id "
            "FROM supervisor_leases l "
            "LEFT JOIN supervisor_sidecars s ON s.supervisor_id = l.supervisor_id "
            "WHERE l.supervisor_id = ? AND l.workflow_id = ?",
            (supervisor_id, workflow_id),
        ).fetchone()
        if (
            lease is None
            or not lease_token
            or str(lease["lease_token"] or "") != lease_token
            or lease["expires_at"] is None
            or str(lease["expires_at"]) <= utc_now()
            or not lease["sidecar_instance_id"]
            or lease["sidecar_instance_id"] != lease["current_instance_id"]
        ):
            raise RuntimeError("Sidecar 租约不存在、已过期或已被替换。")

    def _fail_workflow_with_connection(
        self,
        connection: sqlite3.Connection,
        workflow_id: str,
        error: str,
        reason: str,
        timestamp: str,
    ) -> None:
        self._supersede_pending_advances(connection, workflow_id, reason, timestamp)
        connection.execute(
            "UPDATE workflow_nodes SET status = 'interrupted', error = COALESCE(error, ?), "
            "finished_at = COALESCE(finished_at, ?) WHERE workflow_id = ? "
            "AND status IN ('queued', 'running', 'cancelling')",
            (error, timestamp, workflow_id),
        )
        decision = connection.execute("SELECT termination_json FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
        if decision and decision[0]:
            self._finish_business_termination_with_connection(connection, workflow_id, json.loads(decision[0]), timestamp)
            return
        connection.execute(
            "UPDATE workflows SET status = 'failed', supervisor_status = 'failed', "
            "error = ?, finished_at = ?, state_version = state_version + 1 "
            "WHERE workflow_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')",
            (error, timestamp, workflow_id),
        )
        connection.execute(
            "DELETE FROM supervisor_leases WHERE workflow_id = ?", (workflow_id,)
        )
        from workflow_resources import release_if_stopped
        release_if_stopped(connection, workflow_id)
        self._add_event_with_connection(
            connection,
            workflow_id,
            None,
            "gateway",
            "workflow.failed",
            {"status": "failed", "reason": reason, "error": error},
            timestamp,
        )

    def has_supervisor_lease(self, workflow_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM supervisor_leases WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
        return row is not None

    def leased_supervisor_ids(self) -> set[str]:
        """返回当前持有活动工作流租约的主监督 ID。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT supervisor_id FROM supervisor_leases"
            ).fetchall()
        return {str(row["supervisor_id"]) for row in rows}

    def release_supervisor_claim(self, workflow_id: str) -> None:
        """仅用于主监督任务尚未创建成功时，将领取恢复为排队。"""
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            lease = connection.execute(
                "SELECT supervisor_id FROM supervisor_leases WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if lease is None:
                return
            connection.execute(
                "DELETE FROM supervisor_leases WHERE workflow_id = ?", (workflow_id,)
            )
            connection.execute(
                "UPDATE workflows SET status = 'queued', supervisor_status = 'queued', "
                "started_at = NULL, state_version = state_version + 1 "
                "WHERE workflow_id = ? AND status = 'running'",
                (workflow_id,),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                None,
                "gateway",
                "supervisor.lease_released",
                {
                    "supervisorAgentId": lease["supervisor_id"],
                    "reason": "task_start_failed",
                },
                timestamp,
            )

    def get_spec(self, workflow_id: str) -> dict[str, Any]:
        from workflow_allocation import decode, resolve
        with self._connect() as connection:
            row = connection.execute("SELECT spec_json,spec_zlib FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            if row is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            return resolve(connection, decode(row))

    def poll_workflow(self, workflow_id: str, known_revision: str | None = None,
                      known_results: list[int] | None = None, *, monitor: bool = False) -> dict[str, Any]:
        """无变化时只查询版本与事件游标，不加载步骤正文及附件元数据。"""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT r.revision, (SELECT COALESCE(MAX(sequence), 0) FROM workflow_events "
                "WHERE workflow_id = r.workflow_id) FROM workflow_revisions r WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
        if row is None:
            raise ValueError("找不到工作流。")
        if known_results is not None and (not isinstance(known_results, list)
            or len(known_results) > 100 or any(type(value) is not int or value < 0 for value in known_results)):
            raise ValueError("步骤结果版本无效。")
        revision = str(row[0])
        if revision == known_revision:
            return {"unchanged": True, "revision": revision, "lastEventSequence": row[1]}
        # 先读版本再读快照；并发写入最多导致下一次多取一次，不会遗漏变化。
        snapshot = self.get_workflow(workflow_id, known_results=known_results, monitor=monitor)
        snapshot["revision"] = revision
        return snapshot

    def workflow_statuses(self, workflow_ids: list[str]) -> dict[str, str]:
        if not isinstance(workflow_ids, list) or not 1 <= len(workflow_ids) <= 200:
            raise ValueError("每批必须包含 1 到 200 个工作流编号。")
        if any(not isinstance(value, str) or not value or len(value) > 128 for value in workflow_ids):
            raise ValueError("工作流编号无效。")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT workflow_id, status FROM workflows WHERE workflow_id IN ("
                + ",".join("?" for _ in workflow_ids) + ")", workflow_ids,
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    def get_workflow(self, workflow_id: str, *, known_results: list[int] | None = None,
                     monitor: bool = False) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN")
            workflow = connection.execute(
                """
                SELECT workflow_id, name, status, failure_policy,
                       supervisor_agent_id, supervisor_job_id,
                       supervisor_thread_id, supervisor_turn_id,
                       supervisor_status, supervisor_last_message,
                       response, error, created_at, started_at, finished_at,
                       state_version, assistant_job_id, assistant_thread_id,
                       assistant_turn_id, assistant_status, advance_mode,
                       termination_json, result_protocol_version, jira_context_json, notification_recipient_json
                FROM workflows WHERE workflow_id = ?
                """,
                (workflow_id,),
            ).fetchone()
            if workflow is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            jira_context = json.loads(workflow["jira_context_json"]) if workflow["jira_context_json"] else None
            if jira_context and not monitor:
                # 仅使用本轮领取的同一工单地址，不从步骤正文或当前账号配置推断。
                claimed = connection.execute(
                    "SELECT server_key, issue_key FROM workflow_jira_runs WHERE workflow_id=? AND issue_key=?",
                    (workflow_id, jira_context["issueKey"]),
                ).fetchone()
                if claimed and claimed["server_key"]:
                    jira_context["issueUrl"] = f"{claimed['server_key']}/browse/{claimed['issue_key']}"
            from workflow_allocation import snapshot as allocation_snapshot
            from workflow_resources import snapshot as resource_snapshot
            allocation = allocation_snapshot(connection, workflow_id)
            resources = resource_snapshot(connection, workflow_id)
            from workflow_document_chat import resumable_steps
            chat_positions = resumable_steps(connection, workflow_id, workflow["status"])
            node_rows = connection.execute(
                """
                SELECT workflow_id, node_id, position, agent_id, executor_type,
                       display_name, role_name, depends_on_json, status, job_id,
                       thread_id, turn_id,
                       CASE WHEN ? THEN NULL ELSE response END AS response,
                       CASE WHEN ? THEN NULL ELSE error END AS error, started_at,
                       finished_at, attempt_count
                FROM workflow_nodes
                WHERE workflow_id = ? ORDER BY position
                """,
                (known_results is not None, known_results is not None, workflow_id),
            ).fetchall()
            executor_ips = {}
            if monitor and workflow["status"] in ("running", "cancelling"):
                executor_ips = dict(connection.execute(
                    """SELECT n.node_id,e.ip FROM workflow_nodes n
                       JOIN registered_agents e ON e.id=n.agent_id AND e.deleted_at IS NULL
                       WHERE n.workflow_id=? AND n.status IN ('queued','running','cancelling')""",
                    (workflow_id,)))
            revisions = {row["node_id"]: row["revision"] for row in connection.execute(
                "SELECT node_id, revision FROM workflow_node_revisions WHERE workflow_id = ?", (workflow_id,)
            ).fetchall()}
            unchanged = {row["node_id"] for row in node_rows if known_results is not None
                         and row["position"] < len(known_results)
                         and known_results[row["position"]] == revisions.get(row["node_id"], 0)}
            changed = [row["node_id"] for row in node_rows if row["node_id"] not in unchanged]
            placeholders = ",".join("?" for _ in changed) or "NULL"
            bodies = {}
            if known_results is not None and changed:
                bodies = {row["node_id"]: row for row in connection.execute(
                    f"SELECT node_id, response, error FROM workflow_nodes WHERE workflow_id = ? "
                    f"AND node_id IN ({placeholders})", (workflow_id, *changed),
                ).fetchall()}
            artifact_rows = connection.execute(
                f"""
                SELECT artifact_id, node_id, media_type, filename, byte_size, created_at
                FROM workflow_artifacts
                WHERE workflow_id = ? AND node_id IN ({placeholders}) ORDER BY created_at, artifact_id
                """,
                (workflow_id, *changed),
            ).fetchall()
            from workflow_documents import view as document_view, METADATA_COLUMNS
            document_views = {}
            document_summary = []
            if workflow["advance_mode"] == "automatic" and workflow["result_protocol_version"] in (3, 6):
                from workflow_documents import automatic_views
                document_views, document_summary = automatic_views(connection, workflow_id, node_rows)
            if workflow["advance_mode"] == "semi_automatic":
                document_nodes = node_rows if workflow["result_protocol_version"] in (5, 7) else node_rows[:1] if len(node_rows) > 1 else []
                for document_node in document_nodes:
                    rows = connection.execute(
                        f"SELECT {METADATA_COLUMNS} FROM workflow_documents WHERE workflow_id=? AND node_id=? AND removed=0 "
                        "ORDER BY CASE WHEN source_key='@main' THEN 0 ELSE 1 END, rowid"
                        + ("" if workflow["result_protocol_version"] in (4, 5, 7) else " LIMIT 1"),
                        (workflow_id, document_node["node_id"])).fetchall()
                    document_views[document_node["node_id"]] = [document_view(row) for row in rows]
            last_sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM workflow_events WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()[0]
            pending_chat_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM workflow_chat_messages
                    WHERE workflow_id = ? AND role = 'user'
                      AND status IN ('accepted', 'processing')
                    """,
                    (workflow_id,),
                ).fetchone()[0]
            )
            discussion_busy = connection.execute(
                "SELECT 1 FROM workflow_discussions WHERE workflow_id=? AND state IN ('starting','running','finished') LIMIT 1",
                (workflow_id,)).fetchone() is not None
            discussion_busy = discussion_busy or connection.execute(
                "SELECT 1 FROM workflow_input_observations WHERE workflow_id=? AND gate_id IS NOT NULL AND receiving=1 LIMIT 1",
                (workflow_id,)).fetchone() is not None
            pending_advance_row = connection.execute(
                """
                SELECT gate_id, completed_node_id, next_node_id, status,
                       expires_at, held_at, confirmed_at, notified_at, kind, result_notification_context_id,
                       json_extract(business_result_json, '$.reasonCategory') AS reason_category
                FROM workflow_advance_gates
                WHERE workflow_id = ?
                  AND ((status = 'pending' AND (expires_at > ? OR kind != 'legacy')) OR status IN ('held','executing','closing','finishing'))
                ORDER BY created_at DESC LIMIT 1
                """,
                (workflow_id, utc_now()),
            ).fetchone()

        artifacts_by_node: dict[str, list[dict[str, Any]]] = {}
        for row in artifact_rows:
            artifacts_by_node.setdefault(str(row["node_id"]), []).append(
                self._artifact_snapshot(row)
            )
        nodes = [self._node_snapshot(row) for row in node_rows]
        for row, node in zip(node_rows, nodes):
            if node["id"] in executor_ips:
                node["executorIp"] = executor_ips[node["id"]]
            node["canContinueChat"] = row["position"] in chat_positions
            node["documents"] = document_views.get(node["id"], [])
            node["resultRevision"] = revisions.get(node["id"], 0)
            if node["id"] in unchanged:
                node.pop("response", None)
                node.pop("error", None)
                node["resultUnchanged"] = True
            else:
                if node["id"] in bodies:
                    node["response"] = bodies[node["id"]]["response"]
                    node["error"] = bodies[node["id"]]["error"]
                node["artifacts"] = artifacts_by_node.get(str(node["id"]), [])
        current_nodes = [node["id"] for node in nodes if node["status"] in ACTIVE_NODE_STATUSES]
        completed_count = sum(node["status"] == "completed" for node in nodes)
        return {
            "allocation": allocation,
            "resources": resources,
            "workflowId": workflow["workflow_id"],
            "name": workflow["name"],
            "status": workflow["status"],
            "termination": json.loads(workflow["termination_json"]) if workflow["termination_json"] else None,
            "notificationRecipient": json.loads(workflow["notification_recipient_json"]) if workflow["notification_recipient_json"] else None,
            "jiraContext": jira_context,
            "failurePolicy": workflow["failure_policy"],
            "advanceMode": workflow["advance_mode"],
            "pendingAdvance": self._advance_gate_snapshot(pending_advance_row),
            "currentNodes": current_nodes,
            "progress": {"completed": completed_count, "total": len(nodes)},
            "supervisor": {
                "agentId": workflow["supervisor_agent_id"],
                "jobId": workflow["supervisor_job_id"],
                "threadId": workflow["supervisor_thread_id"],
                "turnId": workflow["supervisor_turn_id"],
                "status": workflow["supervisor_status"],
                "lastMessage": workflow["supervisor_last_message"],
            },
            "assistant": {
                "jobId": workflow["assistant_job_id"],
                "threadId": workflow["assistant_thread_id"],
                "turnId": workflow["assistant_turn_id"],
                "status": workflow["assistant_status"],
            },
            "response": workflow["response"],
            "error": workflow["error"],
            "createdAt": workflow["created_at"],
            "startedAt": workflow["started_at"],
            "finishedAt": workflow["finished_at"],
            "stateVersion": int(workflow["state_version"] or 0),
            "lastEventSequence": last_sequence,
            "pendingChatCount": pending_chat_count,
            "pendingControl": None,
            "documents": document_summary,
            "discussionBusy": discussion_busy or pending_chat_count > 0,
            "nodes": nodes,
        }

    @staticmethod
    def _image_type(content: bytes) -> tuple[str, str] | None:
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png", "png"
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg", "jpg"
        if content.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif", "gif"
        if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            return "image/webp", "webp"
        return None

    @staticmethod
    def _artifact_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["artifact_id"],
            "mediaType": row["media_type"],
            "filename": row["filename"],
            "byteSize": int(row["byte_size"]),
            "createdAt": row["created_at"],
        }

    def save_image_artifact(
        self,
        workflow_id: str,
        node_id: str,
        source_item_id: str,
        encoded_result: str,
    ) -> dict[str, Any]:
        """验证并持久化图片生成结果，返回不包含图片正文的附件元数据。"""
        source_item_id = str(source_item_id or "").strip()
        if not source_item_id or len(source_item_id) > 200:
            raise ValueError("图片来源编号无效。")
        encoded_result = str(encoded_result or "").strip()
        if encoded_result.startswith("data:"):
            marker = encoded_result.find(",")
            if marker < 0 or ";base64" not in encoded_result[:marker].lower():
                raise ValueError("图片数据格式无效。")
            encoded_result = encoded_result[marker + 1 :]
        try:
            content = base64.b64decode(encoded_result, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("图片数据不是有效的 Base64。") from error
        return self.save_image_bytes(
            workflow_id, node_id, source_item_id, content
        )

    def save_image_bytes(
        self,
        workflow_id: str,
        node_id: str,
        source_item_id: str,
        content: bytes,
    ) -> dict[str, Any]:
        """保存经过签名识别的有限大小图片，并按来源和内容保持幂等。"""
        image_type = self._image_type(content)
        if image_type is None:
            raise ValueError("仅支持 PNG、JPEG、GIF 和 WebP 图片。")
        media_type, extension = image_type
        source_item_id = str(source_item_id or "").strip()
        filename_seed = hashlib.sha256(
            f"{workflow_id}:{node_id}:{source_item_id}".encode("utf-8")
        ).hexdigest()[:8]
        return self.save_artifact_bytes(
            workflow_id,
            node_id,
            source_item_id,
            f"generated-image-{filename_seed}.{extension}",
            content,
            media_type,
        )

    @staticmethod
    def _safe_artifact_filename(filename: str) -> str:
        normalized = str(filename or "").replace("\\", "/").split("/")[-1].strip()
        normalized = "".join(
            "_" if ord(character) < 32 or character in '<>:"|?*' else character
            for character in normalized
        )
        if normalized in {"", ".", ".."}:
            normalized = "artifact.bin"
        return normalized[:240]

    def save_artifact_bytes(
        self,
        workflow_id: str,
        node_id: str,
        source_item_id: str,
        filename: str,
        content: bytes,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        """保存任意格式的托管文件，并按来源和 SHA-256 保持幂等。"""
        source_item_id = str(source_item_id or "").strip()
        if not source_item_id or len(source_item_id) > 200:
            raise ValueError("文件来源编号无效。")
        if not isinstance(content, bytes) or not content:
            raise ValueError("文件内容不能为空。")
        if len(content) > ARTIFACT_LIMIT:
            raise ValueError("单个文件大小不能超过 20 MB。")
        filename = self._safe_artifact_filename(filename)
        media_type = str(media_type or "").strip().lower()
        if not re.fullmatch(r"[\w!#$&^_.+-]+/[\w!#$&^_.+-]+", media_type):
            media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        digest = hashlib.sha256(content).hexdigest()
        now = utc_now()
        with self._connect() as connection:
            node = connection.execute(
                "SELECT attempt_count FROM workflow_nodes WHERE workflow_id = ? AND node_id = ?",
                (workflow_id, node_id),
            ).fetchone()
            if node is None:
                raise ValueError(f"找不到步骤：{node_id}")
            attempt_number = int(node["attempt_count"] or 0)
            artifact_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    "codex-workflow-artifact:"
                    f"{workflow_id}:{node_id}:{attempt_number}:{source_item_id}:{digest}",
                )
            )
            existing = connection.execute(
                """
                SELECT artifact_id, node_id, media_type, filename, byte_size, created_at
                FROM workflow_artifacts
                WHERE workflow_id = ? AND node_id = ?
                  AND (source_item_id = ? OR sha256 = ?)
                LIMIT 1
                """,
                (workflow_id, node_id, source_item_id, digest),
            ).fetchone()
            if existing is not None:
                return self._artifact_snapshot(existing)
            count = int(
                connection.execute(
                    "SELECT (SELECT COUNT(*) FROM workflow_artifacts WHERE workflow_id = ?) "
                    "+ (SELECT COUNT(*) FROM workflow_attempt_artifacts WHERE workflow_id = ?) "
                    "+ (SELECT COUNT(*) FROM workflow_input_images WHERE workflow_id = ?) "
                    "+ (SELECT COUNT(*) FROM document_chat_files WHERE workflow_id = ?)",
                    (workflow_id, workflow_id, workflow_id, workflow_id),
                ).fetchone()[0]
            )
            if count >= ARTIFACTS_PER_WORKFLOW_LIMIT:
                raise ValueError("单个工作流最多保存 50 个文件。")
            connection.execute(
                """
                INSERT INTO workflow_artifacts (
                    artifact_id, workflow_id, node_id, source_item_id,
                    media_type, filename, content, byte_size, sha256,
                    attempt_number, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    workflow_id,
                    node_id,
                    source_item_id,
                    media_type,
                    filename,
                    content,
                    len(content),
                    digest,
                    attempt_number,
                    now,
                ),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                node_id,
                "worker",
                "artifact.created",
                {
                    "artifactId": artifact_id,
                    "mediaType": media_type,
                    "byteSize": len(content),
                },
                now,
            )
            row = connection.execute(
                """
                SELECT artifact_id, node_id, media_type, filename, byte_size, created_at
                FROM workflow_artifacts WHERE artifact_id = ?
                """,
                (artifact_id,),
            ).fetchone()
        assert row is not None
        return self._artifact_snapshot(row)

    def document_enabled(self, workflow_id: str, node_id: str) -> bool:
        with self._connect() as connection:
            from workflow_documents import enabled
            return enabled(connection, workflow_id, node_id)

    def documents(self, workflow_id: str, node_id: str | None = None, document_id: str | None = None) -> Any:
        from workflow_documents import view, METADATA_COLUMNS
        for value in (workflow_id, node_id, document_id):
            if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 128 or any(ord(c) < 32 for c in value)):
                raise ValueError("文档查询编号无效。")
        with self._connect() as connection:
            if not connection.execute("SELECT 1 FROM workflows WHERE workflow_id=?",(workflow_id,)).fetchone():
                raise ValueError("找不到工作流。")
            if document_id:
                row = connection.execute("SELECT * FROM workflow_documents WHERE workflow_id=? AND document_id=?", (workflow_id,document_id)).fetchone()
                if row is None:
                    raise ValueError("找不到文档。")
                result = view(row, body=True)
                step = connection.execute("SELECT display_name,position FROM workflow_nodes WHERE workflow_id=? AND node_id=?", (workflow_id,row["node_id"])).fetchone()
                result.update(stepName=step["display_name"], stepNumber=step["position"] + 1)
                if connection.execute("SELECT 1 FROM workflows WHERE workflow_id=? AND result_protocol_version IN (3,6)", (workflow_id,)).fetchone():
                    from workflow_documents import ordered_nodes
                    nodes = connection.execute("SELECT node_id,depends_on_json FROM workflow_nodes WHERE workflow_id=? ORDER BY position", (workflow_id,)).fetchall()
                    result['stepNumber'] = next(index for index, node in enumerate(ordered_nodes(nodes), 1) if node['node_id'] == row['node_id'])
                return result
            if not connection.execute("SELECT 1 FROM workflow_nodes WHERE workflow_id=? AND node_id=?", (workflow_id,node_id)).fetchone():
                raise ValueError("找不到步骤。")
            return [view(row) for row in connection.execute(f"SELECT {METADATA_COLUMNS} FROM workflow_documents WHERE workflow_id=? AND node_id=? ORDER BY rowid",(workflow_id,node_id))]

    def get_artifact(self, workflow_id: str, artifact_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT artifact_id, node_id, media_type, filename, content,
                       byte_size, created_at
                FROM workflow_artifacts
                WHERE workflow_id = ? AND artifact_id = ?
                """,
                (workflow_id, artifact_id),
            ).fetchone()
        if row is None:
            raise ValueError("找不到工作流图片或文件。")
        result = self._artifact_snapshot(row)
        result["content"] = bytes(row["content"])
        result["nodeId"] = row["node_id"]
        return result

    def update_node_actual_prompt(
        self,
        workflow_id: str,
        node_id: str,
        actual_prompt: str,
        *,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
    ) -> None:
        """在远程文件路径已确定后保存本次真正派发的提示词。"""
        if len(actual_prompt) > PROMPT_LIMIT:
            raise ValueError("实际提示词不能超过 100000 个字符。")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if sidecar_supervisor_id is not None:
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
            cursor = connection.execute(
                "UPDATE workflow_nodes SET actual_prompt = ? "
                "WHERE workflow_id = ? AND node_id = ?",
                (actual_prompt, workflow_id, node_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"找不到步骤：{node_id}")

    def count_current_artifacts(self, workflow_id: str, node_id: str) -> int:
        with self._connect() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM workflow_artifacts "
                    "WHERE workflow_id = ? AND node_id = ?",
                    (workflow_id, node_id),
                ).fetchone()[0]
            )

    def import_legacy_generated_images(self, generated_images_root: Path | None = None) -> int:
        """从历史步骤文本中回填仍位于受信生成目录内的图片。"""
        root = generated_images_root
        if root is None:
            codex_home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
            root = codex_home / "generated_images"
        try:
            trusted_root = root.expanduser().resolve(strict=True)
        except (FileNotFoundError, OSError):
            return 0
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT workflow_id, node_id, response FROM workflow_nodes
                WHERE response IS NOT NULL AND response <> ''
                """
            ).fetchall()
        imported = 0
        for row in rows:
            for match in LEGACY_IMAGE_LINK_PATTERN.finditer(str(row["response"])):
                raw_path = match.group("path").replace(r"\_", "_").strip()
                try:
                    candidate = Path(raw_path).expanduser().resolve(strict=True)
                    if not candidate.is_file() or not candidate.is_relative_to(trusted_root):
                        continue
                    if candidate.stat().st_size > IMAGE_ARTIFACT_LIMIT:
                        continue
                    source_item_id = "legacy:" + hashlib.sha256(
                        str(candidate).encode("utf-8")
                    ).hexdigest()
                    with self._connect() as connection:
                        exists = connection.execute(
                            """
                            SELECT 1 FROM workflow_artifacts
                            WHERE workflow_id = ? AND node_id = ? AND source_item_id = ?
                            """,
                            (row["workflow_id"], row["node_id"], source_item_id),
                        ).fetchone()
                    if exists is not None:
                        continue
                    content = candidate.read_bytes()
                    self.save_image_bytes(
                        str(row["workflow_id"]), str(row["node_id"]), source_item_id, content
                    )
                    imported += 1
                except (OSError, ValueError):
                    continue
        return imported

    def get_workflow_spec(self, workflow_id: str) -> dict[str, Any]:
        return self.get_spec(workflow_id)

    def accept_chat_message(
        self, workflow_id: str, message_id: str, text: str,
        image_ids: list[str] | None = None, actor_id: str | None = None,
        expected_action_id: str | None = None,
    ) -> dict[str, Any]:
        text = text.strip()
        image_ids = [] if image_ids is None else image_ids
        for value, limit in ((actor_id, 512), (expected_action_id, 128)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > limit):
                raise ValueError("调用者或操作编号无效。")
        try:
            parsed = uuid.UUID(message_id)
        except (ValueError, AttributeError) as error:
            raise ValueError("messageId 必须是有效的 UUID。") from error
        if str(parsed) != message_id.lower():
            message_id = str(parsed)
        if not text:
            raise ValueError("text 去除首尾空格后不能为空。")
        if len(text) > 4_000:
            raise ValueError("text 不能超过 4000 个字符。")

        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.validate_message_images(connection, workflow_id, image_ids)
            existing = connection.execute(
                "SELECT * FROM workflow_chat_messages WHERE workflow_id = ? AND message_id = ?",
                (workflow_id, message_id),
            ).fetchone()
            if existing is not None:
                if (existing["content"] != text or json.loads(existing["image_ids_json"]) != image_ids
                        or existing["actor_id"] != actor_id or existing["expected_action_id"] != expected_action_id):
                    raise RuntimeError("同一 messageId 不能提交不同内容。")
                if existing["status"] == "failed":
                    connection.execute(
                        "UPDATE workflow_chat_messages SET status = 'accepted', error = NULL, updated_at = ? "
                        "WHERE workflow_id = ? AND message_id = ?",
                        (now, workflow_id, message_id),
                    )
                    self._add_event_with_connection(
                        connection, workflow_id, None, "chat", "chat.user.accepted",
                        {"messageId": message_id, "text": text, "retry": True}, now,
                    )
                    existing = connection.execute(
                        "SELECT * FROM workflow_chat_messages WHERE workflow_id = ? AND message_id = ?",
                        (workflow_id, message_id),
                    ).fetchone()
                return self._chat_snapshot(existing)

            workflow = connection.execute(
                "SELECT status, state_version FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if workflow is None:
                raise LookupError(f"找不到工作流：{workflow_id}")
            self._observe_input(connection, workflow_id, message_id, now)
            connection.execute("UPDATE workflow_input_observations SET receiving=0 WHERE workflow_id=? AND message_id=?", (workflow_id, message_id))
            workflow = connection.execute(
                "SELECT status, state_version FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            connection.execute(
                """
                INSERT INTO workflow_chat_messages (
                    message_id, workflow_id, role, content, status,
                    workflow_status_at_acceptance, state_version_at_acceptance,
                    created_at, updated_at
                ) VALUES (?, ?, 'user', ?, 'accepted', ?, ?, ?, ?)
                """,
                (
                    message_id, workflow_id, text, workflow["status"],
                    workflow["state_version"], now, now,
                ),
            )
            connection.execute("UPDATE workflow_chat_messages SET image_ids_json = ?, actor_id = ?, expected_action_id = ? WHERE workflow_id = ? AND message_id = ?",
                (json.dumps(image_ids), actor_id, expected_action_id, workflow_id, message_id))
            self._add_event_with_connection(
                connection, workflow_id, None, "chat", "chat.user.accepted",
                {
                    "messageId": message_id,
                    "text": text,
                    "imageIds": image_ids,
                    "workflowStatusAtAcceptance": workflow["status"],
                    "stateVersionAtAcceptance": workflow["state_version"],
                },
                now,
            )
            row = connection.execute(
                "SELECT * FROM workflow_chat_messages WHERE workflow_id = ? AND message_id = ?",
                (workflow_id, message_id),
            ).fetchone()
        return self._chat_snapshot(row)

    @staticmethod
    def _chat_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "messageId": row["message_id"],
            "workflowId": row["workflow_id"],
            "role": row["role"],
            "text": row["content"],
            "imageIds": json.loads(row["image_ids_json"]),
            "actorId": row["actor_id"],
            "expectedActionId": row["expected_action_id"],
            "status": row["status"],
            "replyToMessageId": row["reply_to_message_id"],
            "workflowStatusAtAcceptance": row["workflow_status_at_acceptance"],
            "stateVersionAtAcceptance": row["state_version_at_acceptance"],
            "error": row["error"],
            "acceptedAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def claim_next_chat_message(self, workflow_id: str) -> dict[str, Any] | None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM workflow_chat_messages
                WHERE workflow_id = ? AND role = 'user' AND status = 'accepted'
                ORDER BY created_at, rowid LIMIT 1
                """,
                (workflow_id,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE workflow_chat_messages SET status = 'processing', updated_at = ? "
                "WHERE workflow_id = ? AND message_id = ? AND status = 'accepted'",
                (now, workflow_id, row["message_id"]),
            )
            refreshed = connection.execute(
                "SELECT * FROM workflow_chat_messages WHERE workflow_id = ? AND message_id = ?",
                (workflow_id, row["message_id"]),
            ).fetchone()
        return self._chat_snapshot(refreshed)

    def mark_chat_forwarded(self, workflow_id: str, message_id: str) -> None:
        self.add_event(
            workflow_id, node_id=None, source="chat", event_type="chat.user.forwarded",
            payload={"messageId": message_id},
        )

    def add_chat_delta(
        self, workflow_id: str, message_id: str, assistant_message_id: str, delta: str
    ) -> None:
        if not delta:
            return
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO workflow_chat_messages (
                    message_id, workflow_id, role, content, status, reply_to_message_id,
                    created_at, updated_at
                ) VALUES (?, ?, 'assistant', ?, 'processing', ?, ?, ?)
                ON CONFLICT(workflow_id, message_id) DO UPDATE SET
                    content = content || excluded.content, updated_at = excluded.updated_at
                """,
                (assistant_message_id, workflow_id, delta, message_id, now, now),
            )
            self._add_event_with_connection(
                connection, workflow_id, None, "chat", "chat.assistant.delta",
                {"messageId": message_id, "assistantMessageId": assistant_message_id, "delta": delta},
                now,
            )

    def complete_chat_message(
        self, workflow_id: str, message_id: str, assistant_message_id: str, content: str,
        *, discussion: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            metadata = {}
            if discussion is not None:
                target = self._discussion_target(connection, workflow_id, message_id)
                if target is None:
                    raise RuntimeError("原等待已经结束，交接总结未更新。")
                record = connection.execute("SELECT * FROM workflow_discussions WHERE workflow_id=? AND message_id=?",
                    (workflow_id, message_id)).fetchone()
                if record is None or record["state"] not in {"finished", "completed"}:
                    raise RuntimeError("讨论尚未确认完成。")
                if record["state"] == "completed":
                    return
                if discussion.get("documentResults") is not None:
                    from workflow_documents import save_many
                    save_many(connection, workflow_id, target["nodeId"], "discussion:" + message_id, discussion["documentResults"], now)
                if discussion.get("documentResult") is not None:
                    from workflow_documents import save as save_documents
                    save_documents(connection, workflow_id, target["nodeId"], "discussion:" + message_id, discussion["documentResult"], now)
                from workflow_document_chat import bind
                bind(connection, workflow_id, target['nodeId'], None, {'cwd': target['cwd'], 'model': target['model'], 'thread_id': target['threadId']}, discussion)
                summary = discussion["summary"]
                if summary is not None:
                    if not isinstance(summary, str) or not summary.strip() or len(summary) > RESULT_LIMIT:
                        raise ValueError("交接总结为空或超过容量限制。")
                    connection.execute("UPDATE workflow_nodes SET response=? WHERE workflow_id=? AND node_id=?",
                        (summary, workflow_id, target["nodeId"]))
                metadata = {"nodeId": target["nodeId"], "stepNumber": target["stepNumber"],
                            "gateId": target["gateId"], "summaryUpdated": summary is not None}
                connection.execute("UPDATE workflow_discussions SET state='completed' WHERE workflow_id=? AND message_id=?",
                    (workflow_id, message_id))
            connection.execute(
                """
                INSERT INTO workflow_chat_messages (
                    message_id, workflow_id, role, content, status, reply_to_message_id,
                    created_at, updated_at
                ) VALUES (?, ?, 'assistant', ?, 'completed', ?, ?, ?)
                ON CONFLICT(workflow_id, message_id) DO UPDATE SET
                    content = excluded.content, status = 'completed', updated_at = excluded.updated_at
                """,
                (assistant_message_id, workflow_id, content, message_id, now, now),
            )
            connection.execute(
                "UPDATE workflow_chat_messages SET status = 'completed', error = NULL, updated_at = ? "
                "WHERE workflow_id = ? AND message_id = ?",
                (now, workflow_id, message_id),
            )
            self._add_event_with_connection(
                connection, workflow_id, metadata.get("nodeId"), "chat", "chat.assistant.completed",
                {"messageId": message_id, "assistantMessageId": assistant_message_id, "text": content,
                 "actionId": None, **metadata},
                now,
            )

    def _discussion_target(self, connection, workflow_id, message_id):
        observed = connection.execute("SELECT gate_id FROM workflow_input_observations WHERE workflow_id=? AND message_id=?",
            (workflow_id, message_id)).fetchone()
        if observed is None or not observed["gate_id"]:
            return None
        gate = connection.execute("SELECT * FROM workflow_advance_gates WHERE workflow_id=? AND gate_id=?",
            (workflow_id, observed["gate_id"])).fetchone()
        workflow = connection.execute("SELECT status FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
        if gate is None or gate["status"] != "held" or workflow["status"] != "running":
            raise RuntimeError("这条消息对应的步骤等待已结束，不能修改或转交其他步骤。")
        node = connection.execute("SELECT * FROM workflow_nodes WHERE workflow_id=? AND node_id=?",
            (workflow_id, gate["completed_node_id"])).fetchone()
        if node is None or node["status"] not in {"completed", "waiting"}:
            raise RuntimeError("原步骤结果已变化，不能继续讨论。")
        record = connection.execute("SELECT attempt FROM workflow_discussions WHERE workflow_id=? AND message_id=?",
            (workflow_id, message_id)).fetchone()
        if record and record[0] != node["attempt_count"]:
            raise RuntimeError("原步骤执行版本已变化。")
        runtime = connection.execute("SELECT cwd, model FROM workflow_node_runtime WHERE workflow_id=? AND node_id=? AND attempt_number=?",
            (workflow_id, node["node_id"], node["attempt_count"])).fetchone()
        target = self._node_dispatch_spec(node, already_dispatched=True)
        target.update(nodeId=node["node_id"], gateId=gate["gate_id"], attempt=node["attempt_count"], response=node["response"])
        if runtime:
            target["cwd"] = runtime["cwd"] or target["cwd"]
            target["model"] = runtime["model"] or target["model"]
        return target

    def discussion_target(self, workflow_id, message_id):
        with self._connect() as connection:
            return self._discussion_target(connection, workflow_id, message_id)

    def get_discussion(self, workflow_id, message_id):
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM workflow_discussions WHERE workflow_id=? AND message_id=?",
                (workflow_id, message_id)).fetchone()
            return dict(row) if row else None

    def unresolved_discussions(self, workflow_id):
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM workflow_discussions WHERE workflow_id=? AND state IN ('starting','running','finished')",
                (workflow_id,)).fetchall()]

    def start_discussion(self, workflow_id, message_id, target):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._discussion_target(connection, workflow_id, message_id)
            if current is None or current["threadId"] != target["threadId"]:
                raise RuntimeError("原步骤会话已变化。")
            if connection.execute("SELECT 1 FROM workflow_discussions WHERE workflow_id=? AND state IN ('starting','running','finished')",
                                  (workflow_id,)).fetchone():
                raise RuntimeError("上一条讨论尚未确认处理完成，请先重试该消息。")
            connection.execute("INSERT INTO workflow_discussions(workflow_id,message_id,gate_id,node_id,attempt,agent_id,thread_id,state) VALUES(?,?,?,?,?,?,?,'starting')",
                (workflow_id, message_id, target["gateId"], target["nodeId"], target["attempt"], target["agentId"], target["threadId"]))
            self._add_event_with_connection(connection, workflow_id, target["nodeId"], "chat", "chat.assistant.progress",
                {"messageId": message_id, "nodeId": target["nodeId"], "stepNumber": target["stepNumber"],
                 "text": "正在处理"}, utc_now())

    def update_discussion(self, workflow_id, message_id, **values):
        if not values or set(values) - {"state", "turn_id", "job_id", "response"}:
            raise ValueError("讨论更新字段无效。")
        with self._connect() as connection:
            connection.execute("UPDATE workflow_discussions SET " + ",".join(f"{key}=?" for key in values)
                + " WHERE workflow_id=? AND message_id=? AND state != 'completed'",
                (*values.values(), workflow_id, message_id))

    def complete_discussion(self, workflow_id, message_id, decision):
        suffix = "\n\n已更新交接总结。" if decision["summary"] is not None else "\n\n交接总结未改变。"
        self.complete_chat_message(workflow_id, message_id,
            str(uuid.uuid5(uuid.NAMESPACE_URL, workflow_id + ':' + message_id)),
            decision["text"] + suffix, discussion=decision)

    @staticmethod
    def _require_discussion_idle(connection, workflow_id):
        receiving = connection.execute("SELECT 1 FROM workflow_input_observations WHERE workflow_id=? AND gate_id IS NOT NULL AND receiving=1 LIMIT 1", (workflow_id,)).fetchone()
        pending = connection.execute("SELECT 1 FROM workflow_chat_messages m JOIN workflow_input_observations o "
            "ON o.workflow_id=m.workflow_id AND o.message_id=m.message_id "
            "WHERE m.workflow_id=? AND m.role='user' AND m.status IN ('accepted','processing') AND o.gate_id IS NOT NULL LIMIT 1",
            (workflow_id,)).fetchone()
        unresolved = connection.execute("SELECT 1 FROM workflow_discussions WHERE workflow_id=? AND state IN ('starting','running','finished') LIMIT 1",
            (workflow_id,)).fetchone()
        if receiving or pending or unresolved:
            raise RuntimeError("执行者仍在处理消息或修改尚未确认完成，请稍后继续。")

    def fail_chat_message(self, workflow_id: str, message_id: str, error: str) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                "UPDATE workflow_chat_messages SET status = 'failed', error = ?, updated_at = ? "
                "WHERE workflow_id = ? AND message_id = ?",
                (error, now, workflow_id, message_id),
            )
            connection.execute(
                "UPDATE workflow_chat_messages SET status = 'failed', error = ?, updated_at = ? "
                "WHERE workflow_id = ? AND role = 'assistant' AND reply_to_message_id = ? "
                "AND status = 'processing'",
                (error, now, workflow_id, message_id),
            )
            self._add_event_with_connection(
                connection, workflow_id, None, "chat", "chat.message.failed",
                {"messageId": message_id, "error": error}, now,
            )

    def pending_chat_count(self, workflow_id: str) -> int:
        with self._connect() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM workflow_chat_messages WHERE workflow_id = ? "
                "AND role = 'user' AND status IN ('accepted', 'processing')",
                (workflow_id,),
            ).fetchone()[0])

    def list_chat_workflows(self) -> list[str]:
        with self._connect() as connection:
            return [str(row[0]) for row in connection.execute(
                "SELECT DISTINCT workflow_id FROM workflow_chat_messages "
                "WHERE role = 'user' AND status IN ('accepted', 'processing')"
            ).fetchall()]

    def recover_processing_chat_messages(self) -> None:
        with self._connect() as connection:
            now = utc_now()
            connection.execute(
                "UPDATE workflow_chat_messages SET status = 'accepted', updated_at = ? "
                "WHERE role = 'user' AND status = 'processing'",
                (now,),
            )
            connection.execute(
                "UPDATE workflows SET assistant_status = 'idle' "
                "WHERE assistant_status = 'running'"
            )


    def cancel_workflow(
        self,
        workflow_id: str,
        *,
        reason: str = "用户已取消任务。",
        source: str = "gateway",
        event_reason: str = "user_requested",
        gate_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if gate_id is not None:
                old = connection.execute("SELECT status FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
                if old and old[0] == "cancelled":
                    return self.get_workflow(workflow_id)
                self._check_policy_wait(connection, workflow_id, gate_id)
            if connection.execute("SELECT 1 FROM workflows WHERE workflow_id=? AND termination_json IS NOT NULL", (workflow_id,)).fetchone():
                raise RuntimeError("流程正在按已保存的原因结束，无需重复取消。")
            if event_reason in {"user_requested", "chat_control"}:
                self._require_control_idle(connection, workflow_id)
                if connection.execute("SELECT 1 FROM workflow_advance_gates WHERE workflow_id=? AND status IN ('executing','closing','finishing')", (workflow_id,)).fetchone():
                    raise RuntimeError("等待操作正在处理，暂不能取消，请稍后查看结果。")
            workflow = connection.execute(
                "SELECT status FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if workflow is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            if workflow["status"] not in {"completed", "failed", "cancelled"}:
                self._supersede_pending_advances(connection, workflow_id, "stop", now)
                connection.execute(
                    "UPDATE workflow_nodes SET status = 'cancelled', "
                    "error = COALESCE(error, ?), "
                    "finished_at = COALESCE(finished_at, ?) WHERE workflow_id = ? "
                    "AND status NOT IN "
                    "('completed', 'skipped', 'failed', 'cancelled', 'interrupted')",
                    (reason, now, workflow_id),
                )
                connection.execute(
                    "UPDATE workflows SET status = 'cancelled', "
                    "supervisor_status = 'cancelled', error = ?, finished_at = ?, "
                    "state_version = state_version + 1 WHERE workflow_id = ?",
                    (reason, now, workflow_id),
                )
                self._release_supervisor_lease_with_connection(
                    connection, workflow_id, event_reason, now
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    None,
                    source,
                    "workflow.cancelled",
                    {"status": "cancelled", "reason": event_reason},
                    now,
                )
        return self.get_workflow(workflow_id)

    @staticmethod
    def _node_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["node_id"],
            "displayName": row["display_name"] or row["node_id"],
            "roleName": row["role_name"] or "未指定角色",
            "agentId": row["agent_id"],
            "executorType": row["executor_type"],
            "dependsOn": json.loads(row["depends_on_json"]),
            "status": row["status"],
            "jobId": row["job_id"],
            "threadId": row["thread_id"],
            "turnId": row["turn_id"],
            "response": row["response"],
            "error": row["error"],
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
            "attemptCount": int(row["attempt_count"] or 0),
        }

    @staticmethod
    def _advance_gate_snapshot(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "gateId": row["gate_id"],
            "completedNodeId": row["completed_node_id"],
            "nextNodeId": row["next_node_id"] or None,
            "state": ("busy" if row["status"] in {"executing", "closing", "finishing"} else "held" if row["status"] == "held" else "countdown"),
            "kind": row["kind"],
            **({"reasonCategory": row["reason_category"]} if row["reason_category"] else {}),
            "nodeId": row["completed_node_id"],
            "availableActions": (["confirm", "hold"] if row["kind"] == "legacy" else ["retry", "hold", "stop"] if row["kind"] == "blocked" else ["confirm", "hold", "stop"]) if row["status"] in {"pending", "held"} else [],
            "expiresAt": row["expires_at"],
            "heldAt": row["held_at"],
            "notifiedAt": row["notified_at"],
            "notificationContextId": row["result_notification_context_id"],
        }

    @staticmethod
    def _require_control_idle(
        connection: sqlite3.Connection, workflow_id: str
    ) -> None:
        active = connection.execute(
            "SELECT 1 FROM workflow_nodes WHERE workflow_id = ? "
            "AND status IN ('queued', 'running', 'cancelling') LIMIT 1", (workflow_id,)
        ).fetchone()
        if active:
            raise RuntimeError("当前步骤正在执行，执行期间不能取消。请在步骤结束后重新提出操作。")

    def _observe_input(
        self, connection: sqlite3.Connection, workflow_id: str, message_id: str, now: str,
        hold: bool = True,
    ) -> dict[str, Any]:
        existing = connection.execute(
            "SELECT * FROM workflow_input_observations WHERE workflow_id = ? AND message_id = ?",
            (workflow_id, message_id),
        ).fetchone()
        if existing is not None:
            return {"gateId": existing["gate_id"], "controlAllowed": bool(existing["control_allowed"])}
        legacy = connection.execute(
            "SELECT created_at FROM workflow_chat_messages WHERE workflow_id = ? AND message_id = ?",
            (workflow_id, message_id),
        ).fetchone()
        if legacy is not None:
            # 升级前已接收的消息不能在重试时取得当前新等待的操作许可。
            connection.execute("INSERT INTO workflow_input_observations(workflow_id,message_id,gate_id,control_allowed,created_at) VALUES (?, ?, NULL, 0, ?)",
                (workflow_id, message_id, legacy["created_at"]))
            return {"gateId": None, "controlAllowed": False}
        if connection.execute("SELECT 1 FROM workflows WHERE workflow_id = ?", (workflow_id,)).fetchone() is None:
            raise LookupError("找不到对应任务。")
        active = connection.execute(
            "SELECT 1 FROM workflow_nodes WHERE workflow_id = ? "
            "AND status IN ('queued', 'running', 'cancelling') LIMIT 1", (workflow_id,)
        ).fetchone()
        gate = connection.execute(
            "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? "
            "AND (status = 'held' OR (status = 'pending' AND expires_at > ?)) "
            "ORDER BY created_at DESC LIMIT 1", (workflow_id, now)
        ).fetchone()
        if hold and gate is not None and gate["status"] == "pending" and not active:
            connection.execute(
                "UPDATE workflow_advance_gates SET status = 'held', held_at = ?, updated_at = ? WHERE gate_id = ?",
                (now, now, gate["gate_id"]),
            )
            connection.execute("UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?", (workflow_id,))
            self._add_event_with_connection(connection, workflow_id, gate["completed_node_id"], "gateway",
                "step.advance.held", {"gateId": gate["gate_id"], "nextNodeId": gate["next_node_id"]}, now)
        gate_id = gate["gate_id"] if gate is not None and not active else None
        connection.execute(
            "INSERT INTO workflow_input_observations(workflow_id,message_id,gate_id,control_allowed,created_at) VALUES (?, ?, ?, ?, ?)",
            (workflow_id, message_id, gate_id, int(not active), now),
        )
        return {"gateId": gate_id, "controlAllowed": not bool(active)}

    def observe_input(self, workflow_id: str, message_id: str, hold: bool = True, receiving: bool | None = None) -> dict[str, Any]:
        if not isinstance(hold, bool):
            raise ValueError("hold 必须是布尔值。")
        if receiving is not None and not isinstance(receiving, bool):
            raise ValueError("receiving 必须是布尔值。")
        try:
            message_id = str(uuid.UUID(message_id))
        except (ValueError, AttributeError, TypeError) as error:
            raise ValueError("messageId 必须是有效的 UUID。") from error
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = self._observe_input(connection, workflow_id, message_id, utc_now(), hold)
            if receiving is not None:
                changed = connection.execute("UPDATE workflow_input_observations SET receiving=? WHERE workflow_id=? AND message_id=? AND receiving != ? AND NOT EXISTS (SELECT 1 FROM workflow_chat_messages m WHERE m.workflow_id=? AND m.message_id=?)",
                    (int(receiving), workflow_id, message_id, int(receiving), workflow_id, message_id)).rowcount
                if changed:
                    connection.execute("UPDATE workflows SET state_version=state_version+1 WHERE workflow_id=?", (workflow_id,))
            return result

    def mark_advance_notified(self, workflow_id: str, gate_id: str, sent_at: str) -> dict[str, Any]:
        if self.policy_wait(workflow_id, gate_id):
            return {"updated": False}
        try:
            # Java Instant 可以携带纳秒；归一到微秒以兼容 Python 3.10。
            normalized = re.sub(r"(\.\d{6})\d+", r"\1", sent_at.replace("Z", "+00:00"))
            sent = datetime.fromisoformat(normalized)
            if sent.tzinfo is None or sent > datetime.now(UTC):
                raise ValueError()
            sent_at = sent.astimezone(UTC).isoformat()
        except (ValueError, AttributeError, TypeError) as error:
            raise ValueError("发送时间必须是有效且不晚于当前时间的带时区时间。") from error
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            row = connection.execute("SELECT * FROM workflow_advance_gates WHERE workflow_id = ? AND gate_id = ?", (workflow_id, gate_id)).fetchone()
            if row is None:
                raise ValueError("找不到对应的步骤确认请求。")
            if (row["status"] != "pending" or row["notified_at"] is not None
                    or row["expires_at"] <= now or sent_at < row["created_at"]):
                return {"updated": False}
            expires = (sent.astimezone(UTC) + timedelta(seconds=ADVANCE_TIMEOUT_SEC)).isoformat()
            connection.execute("UPDATE workflow_advance_gates SET notified_at = ?, expires_at = ?, updated_at = ? WHERE gate_id = ?", (sent_at, expires, now, gate_id))
            connection.execute("UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?", (workflow_id,))
            self._add_event_with_connection(connection, workflow_id, row["completed_node_id"], "gateway",
                "step.advance.notified", {"gateId": gate_id, "expiresAt": expires}, now)
            return {"updated": True, "expiresAt": expires}

    def pending_advance_for_node(
        self, workflow_id: str, node_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT gate_id, completed_node_id, next_node_id, status,
                       expires_at, held_at, confirmed_at, notified_at, kind, result_notification_context_id,
                       json_extract(business_result_json, '$.reasonCategory') AS reason_category
                FROM workflow_advance_gates
                WHERE workflow_id = ? AND next_node_id = ?
                  AND status IN ('pending', 'held')
                ORDER BY created_at DESC LIMIT 1
                """,
                (workflow_id, node_id),
            ).fetchone()
        return self._advance_gate_snapshot(row)

    def hold_advance(self, workflow_id: str, gate_id: str) -> dict[str, Any]:
        if self.policy_wait(workflow_id, gate_id):
            return self.hold_policy_wait(workflow_id, gate_id)
        now = utc_now()
        expired = False
        stale = False
        result: dict[str, Any] | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? AND gate_id = ?",
                (workflow_id, gate_id),
            ).fetchone()
            if row is None:
                raise ValueError("找不到对应的步骤确认请求。")
            if row["status"] == "held":
                return {
                    "gateId": gate_id,
                    "status": "held",
                    "heldAt": row["held_at"],
                }
            if row["status"] != "pending":
                raise RuntimeError("这次步骤确认已经失效，请刷新页面。")
            workflow = connection.execute(
                "SELECT status FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            next_node = connection.execute(
                "SELECT status FROM workflow_nodes WHERE workflow_id = ? AND node_id = ?",
                (workflow_id, row["next_node_id"]),
            ).fetchone()
            if (
                workflow is None
                or workflow["status"] in {"completed", "failed", "cancelled"}
                or next_node is None
                or next_node["status"] != "pending"
            ):
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'superseded', updated_at = ? "
                    "WHERE gate_id = ?",
                    (now, gate_id),
                )
                stale = True
            elif row["expires_at"] <= now:
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'timed_out', updated_at = ? "
                    "WHERE gate_id = ?",
                    (now, gate_id),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    row["completed_node_id"],
                    "gateway",
                    "step.advance.timed_out",
                    {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                    now,
                )
                connection.execute(
                    "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                    (workflow_id,),
                )
                expired = True
            else:
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'held', held_at = ?, "
                    "updated_at = ? WHERE gate_id = ?",
                    (now, now, gate_id),
                )
                connection.execute(
                    "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                    (workflow_id,),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    row["completed_node_id"],
                    "gateway",
                    "step.advance.held",
                    {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                    now,
                )
                result = {"gateId": gate_id, "status": "held", "heldAt": now}
        if stale:
            raise RuntimeError("任务状态已经变化，请刷新页面。")
        if expired:
            raise RuntimeError("两分钟倒计时已经结束，系统正在自动进入下一步。")
        assert result is not None
        return result

    def confirm_advance(self, workflow_id: str, gate_id: str, notification_context_id: str | None = None) -> dict[str, Any]:
        if self.policy_wait(workflow_id, gate_id):
            return self.claim_policy_wait(workflow_id, gate_id, "confirm", notification_context_id=notification_context_id)
        now = utc_now()
        expired = False
        stale = False
        result: dict[str, Any] | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? AND gate_id = ?",
                (workflow_id, gate_id),
            ).fetchone()
            if row is None:
                raise ValueError("找不到对应的步骤确认请求。")
            if connection.execute("SELECT 1 FROM workflows WHERE workflow_id=? AND termination_json IS NOT NULL", (workflow_id,)).fetchone():
                raise RuntimeError("流程已报告提前结束，确认按钮已失效。")
            if row["status"] == "confirmed":
                return {
                    "gateId": gate_id,
                    "status": "confirmed",
                    "confirmedAt": row["confirmed_at"],
                    "notificationContextId": row["notification_context_id"],
                    "resumedFromHold": row["held_at"] is not None,
                }
            if row["status"] not in {"pending", "held"}:
                raise RuntimeError("这次步骤确认已经失效，请刷新页面。")
            self._require_discussion_idle(connection, workflow_id)
            was_held = row["status"] == "held"
            workflow = connection.execute(
                "SELECT status FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            next_node = connection.execute(
                "SELECT status FROM workflow_nodes WHERE workflow_id = ? AND node_id = ?",
                (workflow_id, row["next_node_id"]),
            ).fetchone()
            if (
                workflow is None
                or workflow["status"] in {"completed", "failed", "cancelled"}
                or next_node is None
                or next_node["status"] != "pending"
            ):
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'superseded', updated_at = ? "
                    "WHERE gate_id = ?",
                    (now, gate_id),
                )
                stale = True
            elif not was_held and row["expires_at"] <= now:
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'timed_out', updated_at = ? "
                    "WHERE gate_id = ?",
                    (now, gate_id),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    row["completed_node_id"],
                    "gateway",
                    "step.advance.timed_out",
                    {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                    now,
                )
                connection.execute(
                    "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                    (workflow_id,),
                )
                expired = True
            else:
                self._bind_wait_notification(connection, workflow_id, gate_id, row["next_node_id"], notification_context_id)
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'confirmed', confirmed_at = ?, "
                    "updated_at = ? WHERE gate_id = ?",
                    (now, now, gate_id),
                )
                connection.execute(
                    "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                    (workflow_id,),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    row["completed_node_id"],
                    "gateway",
                    "step.advance.confirmed",
                    {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                    now,
                )
                if was_held:
                    self._add_event_with_connection(
                        connection,
                        workflow_id,
                        row["completed_node_id"],
                        "gateway",
                        "step.advance.resumed",
                        {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                        now,
                    )
                result = {
                    "gateId": gate_id,
                    "status": "confirmed",
                    "confirmedAt": now,
                    "resumedFromHold": was_held,
                    "notificationContextId": notification_context_id,
                }
        if stale:
            raise RuntimeError("任务状态已经变化，请刷新页面。")
        if expired:
            raise RuntimeError("两分钟倒计时已经结束，系统正在自动进入下一步。")
        assert result is not None
        return result

    def release_timed_out_advance(
        self,
        workflow_id: str,
        gate_id: str,
        *,
        node_id: str | None = None,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
    ) -> bool:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if sidecar_supervisor_id is not None:
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
            row = connection.execute(
                "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? AND gate_id = ?",
                (workflow_id, gate_id),
            ).fetchone()
            if row is None or row["kind"] != "legacy" or row["status"] != "pending" or row["expires_at"] > now:
                return False
            if node_id is not None and node_id != row["next_node_id"]:
                raise ValueError("等待与目标步骤不一致。")
            connection.execute(
                "UPDATE workflow_advance_gates SET status = 'timed_out', updated_at = ? "
                "WHERE gate_id = ?",
                (now, gate_id),
            )
            connection.execute(
                "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                (workflow_id,),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                row["completed_node_id"],
                "gateway",
                "step.advance.timed_out",
                {"gateId": gate_id, "nextNodeId": row["next_node_id"]},
                now,
            )
            return True

    def _supersede_pending_advances(
        self, connection: sqlite3.Connection, workflow_id: str, reason: str, now: str
    ) -> None:
        rows = connection.execute(
            "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? "
            "AND status IN ('pending', 'held', 'executing', 'closing', 'finishing')",
            (workflow_id,),
        ).fetchall()
        if not rows:
            return
        connection.execute(
            "UPDATE workflow_advance_gates SET status = 'superseded', updated_at = ? "
            "WHERE workflow_id = ? AND status IN ('pending', 'held', 'executing', 'closing', 'finishing')",
            (now, workflow_id),
        )
        for row in rows:
            self._add_event_with_connection(
                connection,
                workflow_id,
                row["completed_node_id"],
                "gateway",
                "step.advance.superseded",
                {"gateId": row["gate_id"], "reason": reason},
                now,
            )

    def get_node(self, workflow_id: str, node_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT workflow_id, node_id, position, agent_id, executor_type,
                       display_name, role_name, depends_on_json, status, job_id,
                       thread_id, turn_id, response, error, started_at,
                       finished_at, attempt_count
                FROM workflow_nodes
                WHERE workflow_id = ? AND node_id = ?
                """,
                (workflow_id, node_id),
            ).fetchone()
        if row is None:
            raise ValueError(f"找不到节点：{node_id}")
        return self._node_snapshot(row)

    def prepare_node_dispatch(
        self,
        workflow_id: str,
        node_id: str,
        *,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
        sidecar_dispatch_id: str | None = None,
    ) -> dict[str, Any]:
        from agent_registry import AgentRegistry
        spec = self.normalize_spec(self.get_spec(workflow_id))
        node = next((value for value in spec["nodes"] if value["id"] == node_id), None)
        if node is None:
            raise ValueError("找不到步骤。")
        AgentRegistry(self).validate(spec["supervisorAgentId"], [node["agentId"]], require_test=True,
                                     group_id=spec.get("groupId"), global_supervisor=spec.get("dispatchMode") == "group")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            from mcp_store import ensure_available
            ensure_available(connection, [spec["supervisorAgentId"], node["agentId"]])
            if sidecar_supervisor_id is not None:
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
            workflow = connection.execute(
                "SELECT status, termination_json FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if workflow is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            if workflow["status"] in {"completed", "failed", "cancelled"}:
                raise ValueError(f"工作流已结束，不能派发节点：{workflow['status']}")
            if workflow["termination_json"]:
                raise ValueError("工作流已报告提前结束，不能启动后续步骤。")
            self._require_discussion_idle(connection, workflow_id)
            if connection.execute("SELECT 1 FROM workflow_advance_gates WHERE workflow_id=? AND kind!='legacy' AND status IN ('pending','held','executing','closing','finishing')", (workflow_id,)).fetchone():
                raise RuntimeError("任务正在等待人工确认或处理，不能派发步骤。")
            row = connection.execute(
                """
                SELECT * FROM workflow_nodes
                WHERE workflow_id = ? AND node_id = ?
                """,
                (workflow_id, node_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"找不到节点：{node_id}")
            if row["status"] != "pending":
                same_remote_prepare = (
                    sidecar_dispatch_id is not None
                    and row["status"] == "queued"
                    and row["job_id"] is None
                    and row["dispatch_token"] == sidecar_dispatch_id
                )
                result = self._node_dispatch_spec(
                    row, already_dispatched=not same_remote_prepare
                )
                return result

            advance_gate = connection.execute(
                "SELECT * FROM workflow_advance_gates WHERE workflow_id = ? "
                "AND next_node_id = ? AND status IN ('pending', 'held') "
                "ORDER BY created_at DESC LIMIT 1",
                (workflow_id, node_id),
            ).fetchone()
            if advance_gate is not None:
                timestamp = utc_now()
                if advance_gate["status"] == "held":
                    raise RuntimeError("任务已暂停，正在等待用户决定是否进入下一步。")
                if advance_gate["expires_at"] > timestamp:
                    raise RuntimeError("正在等待用户确认进入下一步。")
                connection.execute(
                    "UPDATE workflow_advance_gates SET status = 'timed_out', updated_at = ? "
                    "WHERE gate_id = ?",
                    (timestamp, advance_gate["gate_id"]),
                )
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    advance_gate["completed_node_id"],
                    "gateway",
                    "step.advance.timed_out",
                    {"gateId": advance_gate["gate_id"], "nextNodeId": node_id},
                    timestamp,
                )

            dependencies = json.loads(row["depends_on_json"])
            dependency_rows: list[sqlite3.Row] = []
            if dependencies:
                placeholders = ",".join("?" for _ in dependencies)
                dependency_rows = connection.execute(
                    f"""
                    SELECT node_id, position, status, response FROM workflow_nodes
                    WHERE workflow_id = ? AND node_id IN ({placeholders})
                    """,
                    (workflow_id, *dependencies),
                ).fetchall()
                statuses = {item["node_id"]: item["status"] for item in dependency_rows}
                incomplete = [
                    item for item in dependencies
                    if statuses.get(item) not in {"completed", "skipped"}
                ]
                if incomplete:
                    raise ValueError(
                        f"节点 {node_id} 的依赖尚未完成：{', '.join(incomplete)}"
                    )

            original_prompt = row["original_prompt"] or row["prompt"]
            from workflow_jira import node_instruction
            jira_instruction = node_instruction(connection, workflow_id, spec)
            revision_rows = connection.execute(
                """
                SELECT retry_ordinal, instruction
                FROM workflow_node_revision_instructions
                WHERE workflow_id = ? AND node_id = ?
                ORDER BY retry_ordinal, created_at
                """,
                (workflow_id, node_id),
            ).fetchall()
            actual_prompt = self._build_actual_prompt(
                original_prompt,
                dependencies,
                dependency_rows,
                revision_rows,
            )
            if jira_instruction:
                budget = PROMPT_LIMIT - len(jira_instruction)
                if len(actual_prompt) > budget:
                    actual_prompt = actual_prompt[:budget - len(TRUNCATION_NOTICE)] + TRUNCATION_NOTICE
                actual_prompt += jira_instruction
            if row["thread_id"]:
                prompt_body = actual_prompt
                suffix = "\n\n用户已确认新一轮返工。请基于本会话上一版产物完成本次修改，未要求改变的内容保留。"
                if len(prompt_body) + len(suffix) > PROMPT_LIMIT:
                    prompt_body = (
                        prompt_body[: max(0, PROMPT_LIMIT - len(suffix) - len(TRUNCATION_NOTICE))]
                        + TRUNCATION_NOTICE
                    )
                actual_prompt = prompt_body + suffix

            timestamp = utc_now()
            from workflow_resources import acquire, prepare_execution
            from mcp_store import workflow_agents
            if not acquire(connection, workflow_id, workflow_agents(connection, workflow_id), timestamp):
                raise RuntimeError("执行机正在处理其他任务，请等待资源释放。")
            prepare_execution(connection, workflow_id, "node:" + node_id, row["agent_id"])
            connection.execute(
                """
                UPDATE workflow_nodes
                SET status = 'queued', started_at = ?, actual_prompt = ?,
                    dispatch_token = ?
                WHERE workflow_id = ? AND node_id = ?
                """,
                (
                    timestamp,
                    actual_prompt,
                    sidecar_dispatch_id,
                    workflow_id,
                    node_id,
                ),
            )
            connection.execute(
                """
                UPDATE workflows
                SET status = 'running', started_at = COALESCE(started_at, ?),
                    state_version = state_version + 1
                WHERE workflow_id = ?
                """,
                (timestamp, workflow_id),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                node_id,
                "supervisor",
                "node.dispatch_requested",
                {"nodeId": node_id, "agentId": row["agent_id"]},
                timestamp,
            )
            refreshed = connection.execute(
                """
                SELECT * FROM workflow_nodes
                WHERE workflow_id = ? AND node_id = ?
                """,
                (workflow_id, node_id),
            ).fetchone()
            result = self._node_dispatch_spec(refreshed, already_dispatched=False)
            return result

    @staticmethod
    def _build_actual_prompt(
        original_prompt: str,
        dependencies: list[str],
        dependency_rows: list[sqlite3.Row],
        revision_rows: list[sqlite3.Row],
    ) -> str:
        dependency_suffix = WorkflowStore._build_dependency_suffix(dependencies, dependency_rows)
        revision_suffix = WorkflowStore._build_revision_suffix(revision_rows)
        suffix = dependency_suffix + revision_suffix
        available = PROMPT_LIMIT - len(suffix)
        if available < len(original_prompt):
            base = original_prompt[: max(0, available - len(TRUNCATION_NOTICE))] + TRUNCATION_NOTICE
        else:
            base = original_prompt
        return (base + suffix)[:PROMPT_LIMIT]

    @staticmethod
    def _build_dependency_suffix(
        dependencies: list[str], dependency_rows: list[sqlite3.Row]
    ) -> str:
        if not dependencies:
            return ""
        responses = {
            row["node_id"]: (
                int(row["position"]) + 1,
                "该前置步骤已跳过，没有可用结果。"
                if row["status"] == "skipped"
                else str(row["response"] or ""),
            )
            for row in dependency_rows
        }
        blocks: list[str] = []
        remaining = DEPENDENCY_RESULTS_LIMIT
        for dependency in dependencies:
            step_number, result = responses.get(dependency, (1, ""))
            item_limit = min(RESULT_LIMIT, remaining)
            if len(result) > item_limit:
                result = (
                    result[: max(0, item_limit - len(TRUNCATION_NOTICE))]
                    + TRUNCATION_NOTICE
                )
            block = f"【第{step_number}步结果】\n{result}"
            if len(block) > remaining:
                block = (
                    block[: max(0, remaining - len(TRUNCATION_NOTICE))]
                    + TRUNCATION_NOTICE
                )
            blocks.append(block)
            remaining -= len(block)
            if remaining <= 0:
                break
        return (
            "\n\n前一步已经完成，下面是它提供的结果：\n\n"
            + "\n\n".join(blocks)
            + "\n\n请基于以上结果完成你当前负责的步骤。"
        )

    @staticmethod
    def _build_revision_suffix(revision_rows: list[sqlite3.Row]) -> str:
        if not revision_rows:
            return ""
        header = (
            "\n\n【本次及历史返工要求】\n"
            "以下要求按确认顺序排列；较新要求与较早要求冲突时，以较新要求为准。\n\n"
        )
        remaining = REVISION_CONTEXT_LIMIT - len(header)
        selected: list[str] = []
        omitted = False
        for row in reversed(revision_rows):
            block = f"【第{int(row['retry_ordinal'])}次返工】\n{row['instruction']}"
            required = len(block) + (2 if selected else 0)
            if required > remaining:
                omitted = True
                break
            selected.append(block)
            remaining -= required
        selected.reverse()
        if omitted:
            notice = "【较早返工要求因内容过长已省略】"
            required = len(notice) + (2 if selected else 0)
            while len(selected) > 1 and required > remaining:
                removed = selected.pop(0)
                remaining += len(removed) + 2
            if required <= remaining:
                selected.insert(0, notice)
        return header + "\n\n".join(selected)

    def _node_dispatch_spec(self, row: sqlite3.Row, *, already_dispatched: bool) -> dict[str, Any]:
        spec = self.get_spec(row["workflow_id"])
        return {
            "resultProtocolVersion": spec.get("resultProtocolVersion", 0),
            "advanceMode": spec.get("advanceMode", "automatic"),
            "jiraEnabled": bool(spec.get("jira")),
            "jiraDeliveryVersion": spec.get("jiraDeliveryVersion", 1),
            "waitPolicy": spec.get("waitPolicy"),
            "workflowId": row["workflow_id"],
            "nodeId": row["node_id"],
            "stepNumber": int(row["position"]) + 1,
            "agentId": row["agent_id"],
            "prompt": row["actual_prompt"] or row["original_prompt"] or row["prompt"],
            "cwd": row["cwd"],
            "write": bool(row["write_enabled"]),
            "captureDocument": self.document_enabled(row["workflow_id"], row["node_id"]),
            "permissionProfile": row["permission_profile"],
            "model": row["model"],
            "reasoningEffort": row["reasoning_effort"],
            "timeoutSec": row["timeout_sec"],
            "status": row["status"],
            "jobId": row["job_id"],
            "alreadyDispatched": already_dispatched,
            "threadId": row["thread_id"],
        }

    @staticmethod
    def _save_node_runtime(connection, workflow_id, node_id, snapshot):
        if snapshot.get("cwd") or snapshot.get("model"):
            connection.execute(
                "INSERT INTO workflow_node_runtime(workflow_id,node_id,attempt_number,cwd,model) "
                "SELECT workflow_id,node_id,attempt_count,?,? FROM workflow_nodes "
                "WHERE workflow_id=? AND node_id=? ON CONFLICT(workflow_id,node_id,attempt_number) "
                "DO UPDATE SET cwd=COALESCE(excluded.cwd,cwd),model=COALESCE(excluded.model,model)",
                (snapshot.get("cwd"), snapshot.get("model"), workflow_id, node_id),
            )

    def attach_node_job(
        self,
        workflow_id: str,
        node_id: str,
        snapshot: dict[str, Any],
        *,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
    ) -> None:
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if sidecar_supervisor_id is not None:
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
            if connection.execute(
                "SELECT 1 FROM workflows WHERE workflow_id=? AND status IN ('completed','failed','cancelled')",
                (workflow_id,),
            ).fetchone():
                raise RuntimeError("工作流已结束，不能绑定新的步骤执行。")
            from workflow_resources import observe_execution
            from jira_pool import record_rework
            if snapshot.get("status") in {"running", "completed"}:
                record_rework(connection, workflow_id, timestamp)
            observe_execution(connection, workflow_id, "node:" + node_id, snapshot)
            connection.execute(
                """
                UPDATE workflow_nodes
                SET job_id = ?, thread_id = ?, turn_id = ?, status = ?,
                    dispatch_token = NULL
                WHERE workflow_id = ? AND node_id = ?
                """,
                (
                    snapshot.get("job_id"),
                    snapshot.get("thread_id"),
                    snapshot.get("turn_id"),
                    snapshot.get("status", "queued"),
                    workflow_id,
                    node_id,
                ),
            )
            self._save_node_runtime(connection, workflow_id, node_id, snapshot)
            connection.execute(
                "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                (workflow_id,),
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                node_id,
                "worker",
                "node.started",
                {"nodeId": node_id, "jobId": snapshot.get("job_id"),
                 "attemptNumber": connection.execute(
                     "SELECT attempt_count FROM workflow_nodes WHERE workflow_id=? AND node_id=?",
                     (workflow_id, node_id),
                 ).fetchone()["attempt_count"]},
                timestamp,
            )

    @staticmethod
    def _apply_notification_recipient(connection: sqlite3.Connection, workflow_id: str, recipient: dict[str, Any] | None) -> None:
        if recipient is not None:
            frozen = None if recipient["status"] == "clear" else json.dumps(recipient, ensure_ascii=False)
            connection.execute("UPDATE workflows SET notification_recipient_json=? WHERE workflow_id=? AND termination_json IS NULL",
                               (frozen, workflow_id))

    def sync_node_job(
        self,
        workflow_id: str,
        node_id: str,
        snapshot: dict[str, Any],
        *,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
    ) -> None:
        status = str(snapshot.get("status") or "running")
        finished_at = snapshot.get("finished_at") if status in TERMINAL_NODE_STATUSES else None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if sidecar_supervisor_id is not None:
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
            old = connection.execute(
                """
                SELECT status, job_id, thread_id, turn_id, response, error, finished_at, attempt_count
                FROM workflow_nodes
                WHERE workflow_id = ? AND node_id = ?
                """,
                (workflow_id, node_id),
            ).fetchone()
            if old is None:
                return
            if old["status"] == "queued" and old["job_id"] is None and connection.execute(
                "SELECT 1 FROM workflow_advance_gates WHERE workflow_id=? AND completed_node_id=? AND status='executing' AND execution_started=1", (workflow_id, node_id)).fetchone():
                return  # 等待操作已领取，但新执行尚未绑定；拒绝上一轮迟到结果。
            if old["job_id"] and snapshot.get("job_id") and old["job_id"] != snapshot["job_id"]:
                raise RuntimeError("步骤执行版本已变化。")
            workflow = connection.execute("SELECT status, termination_json, result_protocol_version FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            from workflow_resources import observe_execution, release_if_stopped
            observe_execution(connection, workflow_id, "node:" + node_id, snapshot)
            if workflow["status"] in {"completed", "failed", "cancelled"}:
                release_if_stopped(connection, workflow_id)
                return
            if workflow["result_protocol_version"] in (1, 2, 3, 4, 5, 6, 7) and old["status"] in TERMINAL_NODE_STATUSES | {"waiting"}:
                return
            if workflow["result_protocol_version"] in (1, 2, 3, 4, 5, 6, 7) and status == "completed":
                if old["job_id"] and snapshot.get("job_id") != old["job_id"]:
                    raise RuntimeError("步骤执行版本缺失或已变化。")
                for key in ("thread_id", "turn_id"):
                    if old[key] and snapshot.get(key) and old[key] != snapshot[key]:
                        raise RuntimeError("步骤执行版本已变化。")
            if status in {"running", "completed"} and (old["job_id"] or snapshot.get("job_id")):
                from jira_pool import record_rework
                record_rework(connection, workflow_id, utc_now())
            outcome = None
            if status == "completed" and workflow["result_protocol_version"] in (1, 2, 3, 4, 5, 6, 7):
                from workflow_outcomes import validate
                try:
                    jira = connection.execute("SELECT issue_key FROM workflow_jira_runs WHERE workflow_id=?", (workflow_id,)).fetchone()
                    spec = self.get_spec(workflow_id)
                    outcome = validate(snapshot.get("businessResult"), workflow["result_protocol_version"], jira=jira is not None, delivery_version=spec.get("jiraDeliveryVersion", 1))
                    if jira is not None and outcome["jiraComment"]["issueKey"].strip() != jira["issue_key"]:
                        raise ValueError("步骤返回的工单与本轮领取编号不一致。")
                except (ValueError, TypeError, KeyError):
                    outcome = None
                    status = "failed"
                    snapshot = {**snapshot, "error": "步骤业务结果格式无效。"}
                if outcome is not None and spec.get("projectProfile"):
                    from project_intake import completion_error
                    error = completion_error(connection, spec, node_id, outcome["outcome"])
                    if error:
                        status, outcome = "failed", None
                        snapshot = {**snapshot, "error":error}
                if outcome is not None:
                    if jira is not None:
                        delivery = outcome["jiraDelivery"]
                        connection.execute("INSERT INTO workflow_jira_deliveries (workflow_id,node_id,attempt,status,reference,summary,recorded_at,submission_type,commits_json) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(workflow_id,node_id,attempt) DO NOTHING",
                            (workflow_id, node_id, old["attempt_count"], delivery["status"], delivery["reference"], delivery["summary"], utc_now(), delivery.get("submissionType"), json.dumps(delivery.get("commits", []), ensure_ascii=False)))
                    snapshot = {**snapshot, "response": outcome["summary"]}
                    if outcome["outcome"] == "blocked":
                        status = "failed"
                        snapshot["error"] = outcome["reason"]
            if outcome is not None and workflow["result_protocol_version"] in (4, 5, 7) and outcome["documents"] and not self.document_enabled(workflow_id, node_id):
                raise ValueError("当前步骤不采集文档。")
            if outcome is not None and outcome["jiraComment"]["issueKey"].strip():
                # 与正式结果同一事务保存展示信息；不从总结猜测，也不改变流程决定。
                issue_key = outcome["jiraComment"]["issueKey"].strip()
                previous = connection.execute(
                    "SELECT jira_context_json FROM workflows WHERE workflow_id=?", (workflow_id,)
                ).fetchone()[0]
                if not previous or json.loads(previous)["issueKey"] != issue_key:
                    context = {"issueKey": issue_key, "developerStatus": "not_applicable", "developerName": ""}
                    connection.execute("UPDATE workflows SET jira_context_json=? WHERE workflow_id=?",
                                       (json.dumps(context, ensure_ascii=False), workflow_id))
            if outcome is not None and (workflow["result_protocol_version"] in (3, 6) or
                    (workflow["result_protocol_version"] in (4, 5, 7) and self.document_enabled(workflow_id, node_id))):
                from workflow_documents import save_many
                if outcome['documents'] and not snapshot.get('documents'):
                    raise ValueError('步骤已交付文档，但缺少文档采集结果。')
                if workflow["result_protocol_version"] in (4, 5, 7):
                    items = snapshot.get("documents", [])
                    if sorted((d["name"], d["primary"]) for d in outcome["documents"]) != sorted((d.get("name", ""), d.get("primary", False)) for d in items):
                        raise ValueError("文档采集结果与交付清单不一致。")
                save_many(connection, workflow_id, node_id,
                          "job:" + str(snapshot.get("job_id") or old["job_id"]), snapshot.get("documents", []), utc_now())
            if outcome is not None:
                from workflow_document_chat import bind
                bind(connection, workflow_id, node_id, old, snapshot, outcome)
            if outcome is not None and outcome["outcome"] == "blocked" and self._wait_policy(connection, workflow_id):
                self._save_node_runtime(connection, workflow_id, node_id, snapshot)
                connection.execute("UPDATE workflow_nodes SET status='waiting',response=?,error=?,finished_at=?,thread_id=COALESCE(?,thread_id),turn_id=COALESCE(?,turn_id) WHERE workflow_id=? AND node_id=?",
                    (outcome["summary"], outcome["reason"], finished_at or utc_now(), snapshot.get("thread_id"), snapshot.get("turn_id"), workflow_id, node_id))
                self._create_policy_wait(connection, workflow_id, node_id, outcome)
                return
            if outcome is not None:
                self._apply_notification_recipient(connection, workflow_id, outcome.get("notificationRecipient"))
            if outcome is not None and outcome["outcome"] != "success" and not workflow["termination_json"]:
                termination = {key: outcome[key] for key in ("outcome", "reason", "jiraComment", "reasonCategory") if key in outcome}
                termination["nodeId"] = node_id
                from workflow_outcomes import message
                text = message(termination)
                now = utc_now()
                connection.execute("UPDATE workflows SET termination_json=?, response=?, supervisor_last_message=?, state_version=state_version+1 WHERE workflow_id=?",
                    (json.dumps(termination, ensure_ascii=False), text, text, workflow_id))
                self._supersede_pending_advances(connection, workflow_id, "business_termination", now)
                connection.execute("UPDATE workflow_nodes SET status='skipped', error='流程提前结束，本步骤未执行。', finished_at=? WHERE workflow_id=? AND node_id<>? AND status='pending'", (now, workflow_id, node_id))
            if old["status"] == "completed" and status == "completed" and connection.execute(
                "SELECT 1 FROM workflow_discussions d JOIN workflow_nodes n "
                "ON d.workflow_id=n.workflow_id AND d.node_id=n.node_id AND d.attempt=n.attempt_count "
                "WHERE d.workflow_id=? AND d.node_id=? AND d.state='completed' LIMIT 1",
                (workflow_id, node_id),
            ).fetchone():
                # 原业务任务的迟到轮询不能覆盖等待期间已保存的新总结。
                return
            if snapshot.get("job_id") and old["job_id"] and snapshot["job_id"] != old["job_id"]:
                raise RuntimeError("步骤执行版本已变化。")
            if status == "completed" and "document" in snapshot:
                if old["status"] in {"failed", "cancelled", "interrupted"}:
                    return
                from workflow_documents import save as save_documents
                save_documents(connection, workflow_id, node_id, "job:" + str(snapshot.get("job_id") or old["job_id"]), snapshot["document"], utc_now())
                if outcome is not None:
                    from workflow_document_chat import bind
                    bind(connection, workflow_id, node_id, old, snapshot, outcome)
            self._save_node_runtime(connection, workflow_id, node_id, snapshot)
            values = {
                "status": status,
                "job_id": snapshot.get("job_id") or old["job_id"],
                "thread_id": snapshot.get("thread_id") or old["thread_id"],
                "turn_id": snapshot.get("turn_id") or old["turn_id"],
                "response": snapshot.get("response"),
                "error": snapshot.get("error"),
                "finished_at": finished_at or old["finished_at"],
            }
            if all(old[key] == value for key, value in values.items()):
                return
            connection.execute(
                """
                UPDATE workflow_nodes SET status = ?, job_id = ?, thread_id = ?,
                    turn_id = ?, response = ?, error = ?, finished_at = ?
                WHERE workflow_id = ? AND node_id = ?
                """,
                (
                    values["status"],
                    values["job_id"],
                    values["thread_id"],
                    values["turn_id"],
                    values["response"],
                    values["error"],
                    values["finished_at"],
                    workflow_id,
                    node_id,
                ),
            )
            if old["status"] != status:
                connection.execute(
                    "UPDATE workflows SET state_version = state_version + 1 WHERE workflow_id = ?",
                    (workflow_id,),
                )
                event_type = "node.completed" if status == "completed" else f"node.{status}"
                self._add_event_with_connection(
                    connection,
                    workflow_id,
                    node_id,
                    "worker",
                    event_type,
                    {
                        "nodeId": node_id,
                        "status": status,
                        "response": snapshot.get("response"),
                        "error": snapshot.get("error"),
                    },
                    utc_now(),
                )
                if status == "completed" and (outcome is None or outcome["outcome"] == "success"):
                    self._create_advance_gate_with_connection(
                        connection, workflow_id, node_id
                    )

    def _create_advance_gate_with_connection(
        self, connection: sqlite3.Connection, workflow_id: str, node_id: str
    ) -> None:
        workflow = connection.execute(
            "SELECT status, advance_mode, termination_json FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if (
            workflow is None
            or workflow["termination_json"]
            or workflow["status"] in {"completed", "failed", "cancelled"}
            or workflow["advance_mode"] != "semi_automatic"
        ):
            return
        if self._create_policy_wait(connection, workflow_id, node_id):
            return
        completed = connection.execute(
            "SELECT position FROM workflow_nodes WHERE workflow_id = ? AND node_id = ?",
            (workflow_id, node_id),
        ).fetchone()
        if completed is None:
            return
        next_node = connection.execute(
            "SELECT node_id, status, depends_on_json FROM workflow_nodes "
            "WHERE workflow_id = ? AND position > ? ORDER BY position LIMIT 1",
            (workflow_id, completed["position"]),
        ).fetchone()
        if (
            next_node is None
            or next_node["status"] != "pending"
            or json.loads(next_node["depends_on_json"]) != [node_id]
        ):
            return
        now = utc_now()
        self._supersede_pending_advances(connection, workflow_id, "new_gate", now)
        gate_id = uuid.uuid4().hex
        expires_at = (datetime.now(UTC) + timedelta(seconds=ADVANCE_TIMEOUT_SEC)).isoformat()
        connection.execute(
            """
            INSERT INTO workflow_advance_gates (
                gate_id, workflow_id, completed_node_id, next_node_id, status,
                expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (gate_id, workflow_id, node_id, next_node["node_id"], expires_at, now, now),
        )
        self._inherit_wait_notification(connection, workflow_id, node_id, gate_id)
        self._add_event_with_connection(
            connection,
            workflow_id,
            node_id,
            "gateway",
            "step.advance.waiting",
            {
                "gateId": gate_id,
                "completedNodeId": node_id,
                "nextNodeId": next_node["node_id"],
                "expiresAt": expires_at,
            },
            now,
        )

    def prepare_supervisor_execution(self, workflow_id: str) -> None:
        from workflow_resources import acquire, prepare_execution
        from mcp_store import workflow_agents
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT supervisor_agent_id,status FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            if row is None or row["status"] not in {"queued", "running"}:
                raise RuntimeError("任务已结束，不能启动监督执行。")
            if not acquire(connection, workflow_id, workflow_agents(connection, workflow_id), utc_now()):
                raise RuntimeError("机器正在处理其他任务，请等待资源释放。")
            prepare_execution(connection, workflow_id, "supervisor", row["supervisor_agent_id"])

    def prepare_resource_execution(self, workflow_id, execution_key, agent_id):
        from workflow_resources import prepare_execution
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM workflow_machine_claims WHERE workflow_id=? AND agent_id=? AND state='occupied'", (workflow_id, agent_id)).fetchone():
                raise RuntimeError("任务未持有机器占用，不能启动执行。")
            prepare_execution(connection, workflow_id, execution_key, agent_id)

    def observe_resource_execution(self, workflow_id, execution_key, snapshot):
        from workflow_resources import observe_execution, release_if_stopped
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            observe_execution(connection, workflow_id, execution_key, snapshot)
            release_if_stopped(connection, workflow_id)

    def unresolved_resource_executions(self, after: tuple[str, str] = ("", "")):
        with self._connect() as connection:
            return [dict(row) for row in connection.execute("""SELECT g.* FROM workflow_execution_guards g
                JOIN workflows w USING(workflow_id) WHERE g.stopped=0 AND g.thread_id IS NOT NULL
                AND g.turn_id IS NOT NULL AND w.status IN ('completed','failed','cancelled')
                AND NOT EXISTS (SELECT 1 FROM document_chat_messages d WHERE d.workflow_id=g.workflow_id AND g.execution_key='document:' || d.message_id AND d.state='running')
                AND (g.workflow_id,g.execution_key)>(?,?)
                ORDER BY g.workflow_id,g.execution_key LIMIT 16""", after)]

    def confirm_resource_stopped(self, execution):
        from workflow_resources import release_if_stopped
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""UPDATE workflow_execution_guards SET stopped=1
                WHERE workflow_id=? AND execution_key=? AND job_id IS ? AND thread_id=? AND turn_id=?""",
                (execution["workflow_id"], execution["execution_key"], execution["job_id"], execution["thread_id"], execution["turn_id"]))
            release_if_stopped(connection, execution["workflow_id"])

    def confirm_machine_restarted(self, agent_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """人工确认整机重启，仅处理页面所见的终态运行占用。"""
        from workflow_resources import release_if_stopped, snapshot
        if set(body) != {"workflowId", "acquiredAt", "confirmation"} or body.get("confirmation") != "machine_restarted":
            raise ValueError("请明确确认已重启这台机器，旧执行及其子进程均已停止。")
        for key in ("workflowId", "acquiredAt"):
            if not isinstance(body.get(key), str) or not body[key].strip() or len(body[key]) > 128:
                raise ValueError("占用信息无效，请刷新机器列表。")
        workflow_id, acquired_at = body["workflowId"], body["acquiredAt"]
        event_id = "machine-restart:" + hashlib.sha256(
            json.dumps([agent_id, workflow_id, acquired_at]).encode("utf-8")
        ).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            workflow = connection.execute("SELECT status FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            if not workflow or workflow["status"] not in {"completed", "failed", "cancelled"}:
                raise ValueError("只能确认已结束运行的遗留占用；运行中的任务请先取消。")
            claim = connection.execute("""SELECT * FROM machine_execution_usage WHERE agent_id=?
                ORDER BY kind='workflow' DESC LIMIT 1""", (agent_id,)).fetchone()
            if claim and (claim["workflow_id"] != workflow_id or claim["acquired_at"] != acquired_at or claim["state"] != "review"):
                raise ValueError("机器占用已变化，请刷新列表后核实，不能释放新的运行。")
            confirmed = connection.execute("SELECT 1 FROM workflow_events WHERE workflow_id=? AND external_event_id=?", (workflow_id, event_id)).fetchone()
            if confirmed:
                return {"confirmed": True, "alreadyConfirmed": True, "resources": snapshot(connection, workflow_id)}
            if not claim:
                raise ValueError("未找到对应的待核实占用，请刷新机器列表。")
            changed = connection.execute("""UPDATE workflow_execution_guards SET stopped=1
                WHERE workflow_id=? AND agent_id=? AND stopped=0""", (workflow_id, agent_id)).rowcount
            if not changed:
                raise ValueError("这台机器的旧执行已确认停止，请核实同轮其他机器。")
            released = release_if_stopped(connection, workflow_id)
            if not released:
                connection.execute("UPDATE workflows SET state_version=state_version+1 WHERE workflow_id=?", (workflow_id,))
            self._add_event_with_connection(connection, workflow_id, None, "gateway",
                "workflow.machine_restart_confirmed", {
                    "agentId": agent_id, "acquiredAt": acquired_at,
                    "confirmationSource": "user_confirmed_machine_reboot",
                    "reason": "用户确认已重启该机器，旧执行及其子进程均已停止。仅确认该机器，全部旧执行确认停止后释放整轮占用。",
                    "released": released,
                }, utc_now(), external_event_id=event_id)
            return {"confirmed": True, "alreadyConfirmed": False, "resources": snapshot(connection, workflow_id)}

    def pending_allocation_specs(self):
        from workflow_allocation import decode
        with self._connect() as connection:
            return [decode(row) for row in connection.execute("""SELECT w.spec_json,w.spec_zlib
                FROM workflows w JOIN workflow_allocations a USING(workflow_id)
                WHERE w.status='queued' AND a.executor_id IS NULL ORDER BY w.created_at,w.workflow_id""")]

    def machine_claims(self) -> dict[str, Any]:
        with self._connect() as connection:
            # 调度只看独占或待核实的机器；并存时展示整机占用，避免新任务被误释放。
            claims = {row["agent_id"]: {"workflowId": row["workflow_id"], "state": row["state"], "acquiredAt": row["acquired_at"],
                        "stopConfirmationRequired": row["state"] == "review" and bool(row["unconfirmed"])}
                    for row in connection.execute("""SELECT c.*, EXISTS (
                        SELECT 1 FROM workflow_execution_guards g WHERE g.workflow_id=c.workflow_id
                        AND g.agent_id=c.agent_id AND g.stopped=0) AS unconfirmed
                        FROM machine_execution_usage c WHERE c.kind='workflow' OR c.state='review'
                        ORDER BY c.kind='workflow'""")}
            claims.update({row["agent_id"]: {"workflowId": None, "state": row["state"], "acquiredAt": row["acquired_at"], "kind": "jira_collection" if row["operation_id"].startswith("jira") else "schedule_check"}
                           for row in connection.execute("SELECT * FROM machine_check_claims")})
            return claims

    def reconcile_machine_claims(self) -> None:
        from workflow_resources import release_if_stopped
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for row in connection.execute("SELECT DISTINCT workflow_id FROM workflow_machine_claims").fetchall():
                release_if_stopped(connection, row[0])

    def update_supervisor(self, workflow_id: str, snapshot: dict[str, Any]) -> None:
        status = str(snapshot.get("status") or "running")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            from workflow_resources import observe_execution, release_if_stopped
            observe_execution(connection, workflow_id, "supervisor", snapshot)
            release_if_stopped(connection, workflow_id)
            connection.execute(
                """
                UPDATE workflows
                SET supervisor_job_id = COALESCE(?, supervisor_job_id),
                    supervisor_thread_id = COALESCE(?, supervisor_thread_id),
                    supervisor_turn_id = COALESCE(?, supervisor_turn_id),
                    supervisor_status = ?,
                    status = CASE WHEN status = 'queued' THEN 'running' ELSE status END,
                    started_at = COALESCE(started_at, ?),
                    response = COALESCE(?, response), error = COALESCE(?, error),
                    state_version = state_version + CASE
                        WHEN supervisor_status <> ? THEN 1 ELSE 0 END
                WHERE workflow_id = ? AND termination_json IS NULL AND status NOT IN ('completed','failed','cancelled')
                  AND (supervisor_job_id IS NOT COALESCE(?1, supervisor_job_id)
                    OR supervisor_thread_id IS NOT COALESCE(?2, supervisor_thread_id)
                    OR supervisor_turn_id IS NOT COALESCE(?3, supervisor_turn_id)
                    OR supervisor_status IS NOT ?4 OR status = 'queued'
                    OR started_at IS NULL
                    OR response IS NOT COALESCE(?6, response)
                    OR error IS NOT COALESCE(?7, error))
                """,
                (
                    snapshot.get("job_id"),
                    snapshot.get("thread_id"),
                    snapshot.get("turn_id"),
                    status,
                    snapshot.get("started_at") or utc_now(),
                    snapshot.get("response"),
                    snapshot.get("error"),
                    status,
                    workflow_id,
                ),
            )

    def update_assistant(self, workflow_id: str, snapshot: dict[str, Any]) -> None:
        status = str(snapshot.get("status") or "idle")
        if status in {"completed", "failed", "cancelled", "interrupted"}:
            status = "idle"
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE workflows
                SET assistant_job_id = COALESCE(?, assistant_job_id),
                    assistant_thread_id = COALESCE(?, assistant_thread_id),
                    assistant_turn_id = COALESCE(?, assistant_turn_id),
                    assistant_status = ?
                WHERE workflow_id = ?
                  AND (assistant_job_id IS NOT COALESCE(?1, assistant_job_id)
                    OR assistant_thread_id IS NOT COALESCE(?2, assistant_thread_id)
                    OR assistant_turn_id IS NOT COALESCE(?3, assistant_turn_id)
                    OR assistant_status IS NOT ?4)
                """,
                (
                    snapshot.get("job_id"),
                    snapshot.get("thread_id"),
                    snapshot.get("turn_id"),
                    status,
                    workflow_id,
                ),
            )

    def set_supervisor_message(self, workflow_id: str, message: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE workflows SET supervisor_last_message = ?
                WHERE workflow_id = ? AND termination_json IS NULL AND supervisor_last_message IS NOT ?
                """,
                (message, workflow_id, message),
            )

    def finish_workflow(
        self,
        workflow_id: str,
        *,
        supervisor_status: str,
        response: str | None,
        error: str | None,
    ) -> None:
        snapshot = self.get_workflow(workflow_id)
        if snapshot.get("termination"):
            # 提前结束只由网关在确认执行会话退出后提交，异常路径不得提前释放名额。
            return
        if snapshot["status"] == "cancelled":
            return
        nodes = snapshot["nodes"]
        all_completed = bool(nodes) and all(
            node["status"] in {"completed", "skipped"} for node in nodes
        )
        if supervisor_status == "completed" and all_completed:
            status = "completed"
        elif supervisor_status in {"cancelled", "interrupted"}:
            status = "cancelled"
        else:
            status = "failed"
            if error is None and not all_completed:
                incomplete = [node["id"] for node in nodes if node["status"] != "completed"]
                error = f"主监督线程已结束，但节点未全部完成：{', '.join(incomplete)}"
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT status, termination_json FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if current is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            if current["status"] in {"completed", "failed", "cancelled"}:
                return
            if current["termination_json"]:
                return
            if connection.execute("SELECT 1 FROM workflow_advance_gates WHERE workflow_id=? AND kind!='legacy' AND status IN ('pending','held','executing','closing','finishing')", (workflow_id,)).fetchone():
                return
            self._supersede_pending_advances(
                connection, workflow_id, "workflow_finished", timestamp
            )
            connection.execute(
                """
                UPDATE workflows
                SET status = ?, supervisor_status = ?, response = ?, error = ?, finished_at = ?,
                    state_version = state_version + 1
                WHERE workflow_id = ?
                """,
                (status, supervisor_status, response, error, timestamp, workflow_id),
            )
            if status != "completed":
                unfinished = connection.execute(
                    "SELECT node_id, status FROM workflow_nodes WHERE workflow_id=? "
                    "AND status IN ('pending', 'queued', 'running', 'cancelling', 'waiting')",
                    (workflow_id,),
                ).fetchall()
                for node in unfinished:
                    node_status = "skipped" if node["status"] == "pending" else "interrupted"
                    node_error = (
                        "工作流已结束，本步骤未执行。" if node_status == "skipped" else
                        "工作流异常结束，本步骤已中断跟踪；执行端是否停止及外部操作结果需核实。"
                    )
                    connection.execute(
                        "UPDATE workflow_nodes SET status=?, error=COALESCE(error, ?), "
                        "finished_at=COALESCE(finished_at, ?) WHERE workflow_id=? AND node_id=?",
                        (node_status, node_error, timestamp, workflow_id, node["node_id"]),
                    )
                    self._add_event_with_connection(connection, workflow_id, node["node_id"],
                        "gateway", f"node.{node_status}",
                        {"status": node_status, "error": node_error}, timestamp)
            self._release_supervisor_lease_with_connection(
                connection, workflow_id, f"workflow_{status}", timestamp
            )
            self._add_event_with_connection(
                connection,
                workflow_id,
                None,
                "supervisor",
                f"workflow.{status}",
                {"status": status, "response": response, "error": error},
                timestamp,
            )

    def has_business_termination(self, workflow_id: str) -> bool:
        with self._connect() as connection:
            return connection.execute("SELECT 1 FROM workflows WHERE workflow_id=? AND termination_json IS NOT NULL", (workflow_id,)).fetchone() is not None

    def finish_business_termination(self, workflow_id: str) -> bool:
        """网关确认主监督已退出后调用；业务步骤仍活动时保留名额。"""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status, termination_json FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            if row is None or not row["termination_json"]:
                return False
            if row["status"] in {"completed", "failed", "cancelled"}:
                return True
            if connection.execute("SELECT 1 FROM workflow_nodes WHERE workflow_id=? AND status IN ('queued','running','cancelling')", (workflow_id,)).fetchone():
                return False
            self._finish_business_termination_with_connection(connection, workflow_id, json.loads(row["termination_json"]), utc_now())
            return True

    def _finish_business_termination_with_connection(
        self, connection: sqlite3.Connection, workflow_id: str,
        termination: dict[str, Any], now: str,
    ) -> None:
        from workflow_outcomes import message
        status = "failed" if termination["outcome"] == "blocked" else "completed"
        text = message(termination)
        connection.execute(
            "UPDATE workflows SET status=?, supervisor_status=?, response=?, supervisor_last_message=?, "
            "error=?, finished_at=?, state_version=state_version+1 WHERE workflow_id=?",
            (status, status, text, text, termination["reason"] if status == "failed" else None, now, workflow_id),
        )
        self._release_supervisor_lease_with_connection(connection, workflow_id, "business_termination", now)
        self._add_event_with_connection(
            connection, workflow_id, None, "supervisor", f"workflow.{status}",
            {"status": status, "response": text, "termination": termination}, now,
        )

    def workflow_terminations(self, workflow_ids: list[str]) -> dict[str, Any]:
        self.workflow_statuses(workflow_ids)
        with self._connect() as connection:
            rows = connection.execute("SELECT workflow_id, termination_json FROM workflows WHERE workflow_id IN (" + ",".join("?" for _ in workflow_ids) + ")", workflow_ids).fetchall()
            return {row[0]: json.loads(row[1]) if row[1] else None for row in rows}

    def _release_supervisor_lease_with_connection(
        self,
        connection: sqlite3.Connection,
        workflow_id: str,
        reason: str,
        timestamp: str,
    ) -> str | None:
        from workflow_resources import release_if_stopped
        release_if_stopped(connection, workflow_id)
        lease = connection.execute(
            "SELECT supervisor_id FROM supervisor_leases WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if lease is None:
            return None
        supervisor_id = str(lease["supervisor_id"])
        connection.execute(
            "DELETE FROM supervisor_leases WHERE workflow_id = ?", (workflow_id,)
        )
        self._add_event_with_connection(
            connection,
            workflow_id,
            None,
            "gateway",
            "supervisor.lease_released",
            {"supervisorAgentId": supervisor_id, "reason": reason},
            timestamp,
        )
        return supervisor_id

    def add_event(
        self,
        workflow_id: str,
        *,
        node_id: str | None,
        source: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        with self._connect() as connection:
            return self._add_event_with_connection(
                connection, workflow_id, node_id, source, event_type, payload, utc_now()
            )

    def event_attempt(self, workflow_id: str, node_id: str, turn_id: str) -> int | None:
        with self._connect() as connection:
            return self._event_attempt(connection, workflow_id, node_id, turn_id)

    @staticmethod
    def _event_attempt(connection: sqlite3.Connection, workflow_id: str, node_id: str, turn_id: str) -> int | None:
        row = connection.execute(
            "SELECT attempt_count AS number FROM workflow_nodes WHERE workflow_id=? AND node_id=? AND turn_id=? "
            "UNION ALL SELECT attempt_number AS number FROM workflow_node_attempts "
            "WHERE workflow_id=? AND node_id=? AND turn_id=? LIMIT 1",
            (workflow_id, node_id, turn_id, workflow_id, node_id, turn_id),
        ).fetchone()
        return int(row["number"]) if row else None

    def add_events(
        self,
        events: list[dict[str, Any]],
        *,
        sidecar_supervisor_id: str | None = None,
        lease_token: str | None = None,
    ) -> list[int]:
        if not events:
            return []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if sidecar_supervisor_id is not None:
                workflow_ids = {str(event["workflow_id"]) for event in events}
                if len(workflow_ids) != 1:
                    raise ValueError("Sidecar 事件批次只能属于一个工作流。")
                workflow_id = next(iter(workflow_ids))
                self._validate_sidecar_access_with_connection(
                    connection,
                    sidecar_supervisor_id,
                    workflow_id,
                    lease_token=lease_token,
                    require_lease=True,
                )
                for node_id in dict.fromkeys(str(e["node_id"]) for e in events if e.get("node_id") is not None):
                    node = connection.execute(
                        "SELECT 1 FROM workflow_nodes "
                        "WHERE workflow_id = ? AND node_id = ?",
                        (workflow_id, node_id),
                    ).fetchone()
                    if node is None:
                        raise ValueError(f"找不到节点：{node_id}")
            # 同一事务中轮次归属不变，未匹配也只查一次；下一批重新确认。
            attempts: dict[tuple[str, str, str], int | None] = {}
            return [
                self._add_event_with_connection(
                    connection,
                    str(event["workflow_id"]),
                    event.get("node_id"),
                    str(event["source"]),
                    str(event["event_type"]),
                    event["payload"],
                    str(event.get("created_at") or utc_now()),
                    (
                        str(event["external_event_id"])
                        if event.get("external_event_id")
                        else None
                    ),
                    sidecar_turn_id=event.get("turn_id") if sidecar_supervisor_id is not None else None,
                    attempts=attempts,
                )
                for event in events
            ]

    @staticmethod
    def _add_event_with_connection(
        connection: sqlite3.Connection,
        workflow_id: str,
        node_id: str | None,
        source: str,
        event_type: str,
        payload: dict[str, Any],
        created_at: str,
        external_event_id: str | None = None,
        *,
        sidecar_turn_id: str | None = None,
        attempts: dict[tuple[str, str, str], int | None] | None = None,
    ) -> int:
        turn_id = sidecar_turn_id
        if turn_id is None and node_id and event_type.startswith("appserver."):
            message = payload.get("message")
            params = message.get("params") if isinstance(message, dict) else None
            turn_id = params.get("turnId") if isinstance(params, dict) else None
        if node_id and isinstance(turn_id, str) and turn_id:
            # 轮次匹配后才附加版本，避免迟到事件被归到返工的新尝试。
            key = (workflow_id, node_id, turn_id)
            if attempts is None:
                attempts = {}
            if key not in attempts:
                attempts[key] = WorkflowStore._event_attempt(connection, *key)
            if attempts[key] is not None:
                payload = {**payload, "attemptNumber": attempts[key]}
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        if len(encoded) > EVENT_PAYLOAD_LIMIT:
            compact: dict[str, Any] = {"truncated": True}
            if type(payload.get("attemptNumber")) is int:
                compact["attemptNumber"] = payload["attemptNumber"]
            message = payload.get("message")
            params = message.get("params") if isinstance(message, dict) else None
            item = params.get("item") if isinstance(params, dict) else None
            if event_type in {"appserver.item/started", "appserver.item/completed"} and isinstance(item, dict):
                # 原图和大工具输出可以截断，生命周期和公开摘要不能随之丢失。
                kept = {key: item[key] for key in ("type", "id", "status", "tool", "phase", "success", "exitCode")
                        if key in item and isinstance(item[key], (str, bool, int, type(None)))}
                kept = {key: value[:512] if isinstance(value, str) else value for key, value in kept.items()}
                if item.get("error") is not None:
                    kept["error"] = {"message": "工具执行未成功。"}
                if isinstance(item.get("text"), str):
                    kept["text"] = item["text"][:20_000] + (TRUNCATION_NOTICE if len(item["text"]) > 20_000 else "")
                if isinstance(item.get("summary"), list):
                    summary = []
                    remaining = 20_000
                    for part in item["summary"]:
                        text = part if isinstance(part, str) else part.get("text", "") if isinstance(part, dict) else ""
                        if not isinstance(text, str) or not text:
                            continue
                        summary.append(text[:remaining])
                        remaining -= len(summary[-1])
                        if remaining <= 0:
                            summary.append(TRUNCATION_NOTICE)
                            break
                    kept["summary"] = summary
                compact["message"] = {"params": {"item": kept}}
                if isinstance(params.get("turnId"), str):
                    # 大结果截断不能丢失轮次，否则详情中的开始/完成无法归为同一条。
                    compact["message"]["params"]["turnId"] = params["turnId"][:512]
                if isinstance(payload.get("messageId"), str):
                    compact["messageId"] = payload["messageId"][:512]
            else:
                compact["preview"] = encoded[:200_000]
            encoded = json.dumps(compact, ensure_ascii=False)
        compressed = zlib.compress(encoded.encode("utf-8"), level=3) if len(encoded) >= 1024 else None
        if compressed is not None and len(compressed) >= len(encoded.encode("utf-8")) * 0.75:
            compressed = None
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO workflow_events (
                workflow_id, node_id, source, event_type, external_event_id,
                payload_json, created_at, payload_zlib
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workflow_id,
                node_id,
                source,
                event_type,
                external_event_id,
                "{}" if compressed is not None else encoded,
                created_at,
                compressed,
            ),
        )
        if cursor.rowcount == 0 and external_event_id:
            existing = connection.execute(
                "SELECT sequence FROM workflow_events "
                "WHERE workflow_id = ? AND external_event_id = ?",
                (workflow_id, external_event_id),
            ).fetchone()
            if existing is not None:
                return int(existing["sequence"])
        return int(cursor.lastrowid)

    def event_page(
        self, workflow_id: str, *, after: int = 0, limit: int = 200,
        view: str = "all", before: int | None = None, tail: bool = False,
    ) -> dict[str, Any]:
        if view not in {"all", "monitor", "monitor_details", "bot"}:
            raise ValueError("事件视图无效。")
        if after < 0 or not 1 <= limit <= 1000 or (before is not None and before <= 0):
            raise ValueError("事件游标或分页大小无效。")
        if (tail or before is not None) and after:
            raise ValueError("向前和向后游标不能同时使用。")
        predicate = {"all": "1 = 1", "monitor": MONITOR_EVENTS_SQL, "bot": BOT_EVENTS_SQL,
                     "monitor_details": f"({MONITOR_EVENTS_SQL} OR event_type IN ('appserver.item/started', 'appserver.item/completed'))"}[view]
        descending = tail or before is not None
        with self._connect() as connection:
            connection.execute("BEGIN")
            if connection.execute("SELECT 1 FROM workflows WHERE workflow_id = ?", (workflow_id,)).fetchone() is None:
                raise ValueError("找不到工作流。")
            watermark = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM workflow_events WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()[0]
            rows = connection.execute(
                f"SELECT * FROM workflow_events WHERE workflow_id = ? AND {predicate} "
                f"AND sequence > ? AND sequence <= ? AND sequence < ? ORDER BY sequence "
                f"{'DESC' if descending else 'ASC'} LIMIT ?",
                (workflow_id, after, watermark, before if before is not None else watermark + 1, limit + 1),
            ).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        if descending:
            rows.reverse()
        events = [self._event_snapshot(row) for row in rows]
        if view == "monitor_details":
            events = [visible for event in events if (visible := monitor_event(event)) is not None]
        next_cursor = (rows[-1]["sequence"] if more and not descending and rows else watermark)
        return {"events": events, "nextCursor": next_cursor,
                "hasMore": more if not descending else False,
                "hasOlder": more if descending else False,
                "oldestCursor": rows[0]["sequence"] if rows else before}

    @staticmethod
    def _event_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {"sequence": row["sequence"], "workflowId": row["workflow_id"],
                "nodeId": row["node_id"], "source": row["source"], "type": row["event_type"],
                "payload": json.loads(zlib.decompress(row["payload_zlib"]).decode("utf-8")
                                      if row["payload_zlib"] is not None else row["payload_json"]),
                "createdAt": row["created_at"]}

    def compact_terminal_events(self, before: str, *, after: int = 0, limit: int = 100) -> dict[str, int]:
        """分批无损压缩已结束运行的旧事件，游标和公开查询结果保持不变。"""
        parsed = datetime.fromisoformat(before)
        if parsed.tzinfo is None or after < 0 or not 1 <= limit <= 100:
            raise ValueError("压缩截止时间、游标或批量大小无效。")
        before = parsed.astimezone(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT e.sequence, e.payload_json FROM workflow_events e JOIN workflows w USING(workflow_id) "
                "WHERE e.sequence > ? AND e.payload_zlib IS NULL AND LENGTH(e.payload_json) >= 1024 "
                "AND w.status IN ('completed', 'failed', 'cancelled') AND w.finished_at < ? "
                "ORDER BY e.sequence LIMIT ?", (after, before, limit),
            ).fetchall()
            saved = 0
            compacted = 0
            for row in rows:
                original = row["payload_json"].encode("utf-8")
                packed = zlib.compress(original, level=3)
                if len(packed) < len(original) * 0.75:
                    connection.execute("UPDATE workflow_events SET payload_json = '{}', payload_zlib = ? "
                                       "WHERE sequence = ?", (packed, row["sequence"]))
                    compacted += 1
                    saved += len(original) - len(packed) - 2
        return {"scanned": len(rows), "compacted": compacted, "savedBytes": saved,
                "nextCursor": rows[-1]["sequence"] if rows else after}

    def list_events(
        self, workflow_id: str, *, after: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间。")
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"找不到工作流：{workflow_id}")
            rows = connection.execute(
                """
                SELECT * FROM workflow_events
                WHERE workflow_id = ? AND sequence > ?
                ORDER BY sequence LIMIT ?
                """,
                (workflow_id, after, limit),
            ).fetchall()
        return [self._event_snapshot(row) for row in rows]
