import asyncio
import base64
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.registry_fixtures import FixtureWorkflowStore as WorkflowStore
from workflow_event_batcher import AsyncEventBatcher
from workflow_store import utc_now


def serial_workflow() -> dict:
    return {
        "workflowId": "serial-demo",
        "name": "a-b-c",
        "supervisorAgentId": "local",
        "nodes": [
            {"id": "a", "prompt": "只写一个 a", "timeoutSec": 10},
            {
                "id": "b",
                "prompt": "只写一个 b",
                "dependsOn": ["a"],
                "timeoutSec": 10,
            },
            {
                "id": "c",
                "prompt": "只写一个 c",
                "dependsOn": ["b"],
                "timeoutSec": 10,
            },
        ],
    }


class WorkflowStoreTests(unittest.TestCase):
    def test_dispatch_preserves_frozen_advance_mode_including_legacy_default(self):
        for mode in (None, "automatic", "semi_automatic"):
            with self.subTest(mode=mode):
                spec = serial_workflow()
                spec["workflowId"] = "mode-" + str(mode)
                if mode is not None:
                    spec["advanceMode"] = mode
                self.store.create_workflow(spec)
                node = self.store.prepare_node_dispatch(spec["workflowId"], "a")
                self.assertEqual(node["advanceMode"], mode or "automatic")
                self.assertEqual(node["prompt"], "只写一个 a")

    def test_supervisor_failure_closes_steps_and_rejects_late_results(self):
        self.store.create_workflow(serial_workflow())
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job("serial-demo", "a", {"status": "completed", "response": "保留结果"})
        self.store.prepare_node_dispatch("serial-demo", "b")
        self.store.attach_node_job("serial-demo", "b", {"job_id": "job-b", "status": "running"})
        self.store.finish_workflow("serial-demo", supervisor_status="failed", response=None, error="429")
        snapshot = self.store.get_workflow("serial-demo")
        self.assertEqual([n["status"] for n in snapshot["nodes"]], ["completed", "interrupted", "skipped"])
        self.assertEqual(snapshot["nodes"][0]["response"], "保留结果")
        self.assertIn("需核实", snapshot["nodes"][1]["error"])
        self.assertTrue(snapshot["nodes"][1]["finishedAt"])
        self.assertEqual(snapshot["error"], "429")
        self.store.sync_node_job("serial-demo", "b", {"job_id": "job-b", "status": "completed"})
        with self.assertRaisesRegex(RuntimeError, "已结束"):
            self.store.attach_node_job("serial-demo", "b", {"job_id": "late", "status": "running"})
        self.store.finish_workflow("serial-demo", supervisor_status="failed", response=None, error="late")
        after = self.store.get_workflow("serial-demo")
        self.assertEqual(after["resources"]["state"], "released")
        self.assertGreater(after["stateVersion"], snapshot["stateVersion"])
        # 已确认停止的迟到结果只能释放机器，不能改写已冻结的业务终态。
        for key in snapshot.keys() - {"resources", "stateVersion"}:
            self.assertEqual(after[key], snapshot[key], key)

    def test_effort_survives_storage_and_old_schema_upgrade(self):
        # Simulate a database created before the nullable column existed.
        with self.store._connect() as db:
            db.execute("ALTER TABLE workflow_nodes DROP COLUMN reasoning_effort")
        upgraded = WorkflowStore(self.store.path)
        spec = serial_workflow()
        spec["nodes"][0]["reasoningEffort"] = "high"
        upgraded.create_workflow(spec)
        reloaded = WorkflowStore(self.store.path)
        self.assertEqual(reloaded.get_spec(spec["workflowId"])["nodes"][0]["reasoningEffort"], "high")
        self.assertEqual(reloaded.prepare_node_dispatch(spec["workflowId"], "a")["reasoningEffort"], "high")
        self.assertIsNone(reloaded.get_spec(spec["workflowId"])["nodes"][1]["reasoningEffort"])
        for value in ("", "bogus", [], 1, True):
            spec["nodes"][0]["reasoningEffort"] = value
            with self.assertRaisesRegex(ValueError, "思考强度"):
                WorkflowStore.normalize_spec(spec)

    def test_supervisor_timeout_supports_twelve_hours_without_extending_steps(self) -> None:
        value = serial_workflow()
        self.assertEqual(WorkflowStore.normalize_spec(value)["supervisorTimeoutSec"], 7200)
        for timeout in (10, 7200, 7201, 43200):
            with self.subTest(timeout=timeout):
                value["workflowId"] = f"timeout-{timeout}"
                value["supervisorTimeoutSec"] = timeout
                self.store.create_workflow(value)
                reloaded = WorkflowStore(self.store.path)
                self.assertEqual(reloaded.get_spec(value["workflowId"])["supervisorTimeoutSec"], timeout)
        for timeout in (9, 43201):
            value["supervisorTimeoutSec"] = timeout
            with self.assertRaisesRegex(ValueError, "supervisorTimeoutSec"):
                WorkflowStore.normalize_spec(value)
        value["supervisorTimeoutSec"] = 43200
        value["nodes"][0]["timeoutSec"] = 7201
        with self.assertRaisesRegex(ValueError, "timeoutSec.*7200"):
            WorkflowStore.normalize_spec(value)

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = WorkflowStore(Path(self.directory.name, "workflows.db"))

    def test_concurrent_starts_migrate_event_index_once(self):
        with self.store._connect() as db:
            db.execute("DROP INDEX workflow_events_external_id")
            db.execute("CREATE UNIQUE INDEX workflow_events_external_id "
                       "ON workflow_events(external_event_id) WHERE external_event_id IS NOT NULL")
            version = db.execute("PRAGMA schema_version").fetchone()[0]

        barrier = threading.Barrier(2)

        def reopen():
            barrier.wait(timeout=5)
            WorkflowStore(self.store.path)

        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(reopen) for _ in range(2)]
            for start in starts:
                start.result()
        with self.store._connect() as db:
            # 在已初始化的库中，只有一次 DROP 和一次 CREATE 会改变 schema_version。
            self.assertEqual(db.execute("PRAGMA schema_version").fetchone()[0], version + 2)
            columns = db.execute("PRAGMA index_info(workflow_events_external_id)")
            self.assertEqual([column["name"] for column in columns], ["workflow_id", "external_event_id"])

    def test_failed_event_index_migration_preserves_index_and_events(self):
        self.store.create_workflow(serial_workflow())
        old_sql = "CREATE INDEX workflow_events_external_id ON workflow_events(external_event_id)"
        with self.store._connect() as db:
            db.execute("DROP INDEX workflow_events_external_id")
            db.execute(old_sql)
        event = {"workflow_id": "serial-demo", "source": "worker", "event_type": "progress",
                 "payload": {}, "external_event_id": "duplicate"}
        self.store.add_events([event, event])

        with self.assertRaises(sqlite3.IntegrityError):
            WorkflowStore(self.store.path)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='workflow_events_external_id'")
                             .fetchone()[0], old_sql)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow_events WHERE external_event_id='duplicate'")
                             .fetchone()[0], 2)

    def waiting_gate(self) -> dict:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job("serial-demo", "a", {"status": "completed", "finished_at": utc_now()})
        return self.store.get_workflow("serial-demo")["pendingAdvance"]



    def test_notification_extends_once_and_survives_reload(self) -> None:
        gate = self.waiting_gate()
        initial = datetime.fromisoformat(gate["expiresAt"])
        self.assertAlmostEqual((initial - datetime.now(timezone.utc)).total_seconds(), 120, delta=2)
        sent = utc_now()
        self.assertTrue(self.store.mark_advance_notified("serial-demo", gate["gateId"], sent)["updated"])
        reloaded = WorkflowStore(self.store.path)
        current = reloaded.get_workflow("serial-demo")["pendingAdvance"]
        self.assertEqual(current["notifiedAt"], sent)
        self.assertEqual(datetime.fromisoformat(current["expiresAt"]), datetime.fromisoformat(sent) + timedelta(seconds=120))
        self.assertFalse(reloaded.mark_advance_notified("serial-demo", gate["gateId"], utc_now())["updated"])
        self.assertEqual(reloaded.get_workflow("serial-demo")["pendingAdvance"]["expiresAt"], current["expiresAt"])

    def test_notification_does_not_revive_expired_or_held_wait(self) -> None:
        gate = self.waiting_gate()
        self.store.hold_advance("serial-demo", gate["gateId"])
        self.assertFalse(self.store.mark_advance_notified("serial-demo", gate["gateId"], utc_now())["updated"])
        self.store.confirm_advance("serial-demo", gate["gateId"])
        self.assertFalse(self.store.mark_advance_notified("serial-demo", gate["gateId"], utc_now())["updated"])
        self.store.prepare_node_dispatch("serial-demo", "b")
        self.store.sync_node_job("serial-demo", "b", {"status": "completed", "finished_at": utc_now()})
        gate = self.store.get_workflow("serial-demo")["pendingAdvance"]
        with patch("workflow_store.utc_now", return_value=(datetime.now(timezone.utc) + timedelta(seconds=121)).isoformat()):
            self.assertFalse(self.store.mark_advance_notified("serial-demo", gate["gateId"], utc_now())["updated"])
            self.assertTrue(self.store.release_timed_out_advance("serial-demo", gate["gateId"]))

    def test_input_holds_before_assistant_and_duplicate_does_not_hold_next_gate(self) -> None:
        gate = self.waiting_gate()
        message = str(uuid.uuid4())
        self.store.accept_chat_message("serial-demo", message, "解释一下结果")
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "held")
        self.store.complete_chat_message("serial-demo", message, str(uuid.uuid4()), "解释完毕")
        self.store.confirm_advance("serial-demo", gate["gateId"])
        self.store.prepare_node_dispatch("serial-demo", "b")
        self.store.sync_node_job("serial-demo", "b", {"status": "completed", "finished_at": utc_now()})
        next_gate = self.store.get_workflow("serial-demo")["pendingAdvance"]
        self.store.accept_chat_message("serial-demo", message, "解释一下结果")
        self.assertEqual(self.store.observe_input("serial-demo", message)["gateId"], gate["gateId"])
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "countdown")
        self.assertNotEqual(next_gate["gateId"], gate["gateId"])

    def test_continue_observation_does_not_hold_and_remains_bound_on_retry(self) -> None:
        gate = self.waiting_gate()
        message = str(uuid.uuid4())
        self.assertEqual(self.store.observe_input("serial-demo", message, False)["gateId"], gate["gateId"])
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "countdown")
        self.store.confirm_advance("serial-demo", gate["gateId"])
        self.store.prepare_node_dispatch("serial-demo", "b")
        self.store.sync_node_job("serial-demo", "b", {"status": "completed", "finished_at": utc_now()})
        self.assertEqual(self.store.observe_input("serial-demo", message, False)["gateId"], gate["gateId"])
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "countdown")

    def test_running_input_cannot_become_later_control_for_either_mode(self) -> None:
        for mode in ("automatic", "semi_automatic"):
            with self.subTest(mode=mode):
                value = serial_workflow()
                value["workflowId"] = mode
                value["advanceMode"] = mode
                self.store.create_workflow(value)
                self.store.prepare_node_dispatch(mode, "a")
                message = str(uuid.uuid4())
                self.store.observe_input(mode, message)
                for control in (lambda: self.store.cancel_workflow(mode),):
                    with self.assertRaisesRegex(RuntimeError, "执行期间"):
                        control()
                self.store.sync_node_job(mode, "a", {"status": "completed", "finished_at": utc_now()})
                self.store.accept_chat_message(mode, message, "退回第一步")
                self.assertIsNone(self.store.discussion_target(mode, message))
                self.assertNotIn("retryPolicy", self.store.get_workflow(mode))
                self.store.finish_workflow(mode, supervisor_status="failed", response=None, error="本用例结束")

    def test_legacy_message_retry_cannot_capture_current_wait(self) -> None:
        gate = self.waiting_gate()
        message = str(uuid.uuid4())
        self.store.accept_chat_message("serial-demo", message, "原来的提问")
        self.store.complete_chat_message("serial-demo", message, str(uuid.uuid4()), "已回答")
        self.store.confirm_advance("serial-demo", gate["gateId"])
        self.store.prepare_node_dispatch("serial-demo", "b")
        self.store.sync_node_job("serial-demo", "b", {"status": "completed", "finished_at": utc_now()})
        with self.store._connect() as connection:
            connection.execute("DELETE FROM workflow_input_observations WHERE message_id = ?", (message,))
        self.assertEqual(self.store.observe_input("serial-demo", message), {"gateId": None, "controlAllowed": False})
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "countdown")


    def test_input_and_timeout_have_one_atomic_winner(self) -> None:
        gate = self.waiting_gate()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda action: action(), [
                lambda: self.store.observe_input("serial-demo", str(uuid.uuid4())),
                lambda: self.store.release_timed_out_advance("serial-demo", gate["gateId"]),
            ]))
        self.assertFalse(results[1])
        self.assertEqual(self.store.get_workflow("serial-demo")["pendingAdvance"]["state"], "held")

    def test_old_wait_migration_preserves_deadline(self) -> None:
        gate = self.waiting_gate()
        with self.store._connect() as connection:
            connection.execute("ALTER TABLE workflow_advance_gates DROP COLUMN notified_at")
        reloaded = WorkflowStore(self.store.path)
        current = reloaded.get_workflow("serial-demo")["pendingAdvance"]
        self.assertIsNone(current["notifiedAt"])
        self.assertEqual(current["expiresAt"], gate["expiresAt"])

    def test_legacy_retry_limit_is_ignored_and_existing_columns_are_preserved(self) -> None:
        value = serial_workflow()
        value["maxRetryCount"] = 0
        snapshot = self.store.create_workflow(value)
        self.assertNotIn("retryPolicy", snapshot)
        self.assertNotIn("maxRetryCount", self.store.normalize_spec(value))
        # Existing database values are historical data, not an active quota.
        with self.store._connect() as connection:
            connection.execute("UPDATE workflows SET max_retry_count=7, used_retry_count=4 WHERE workflow_id='serial-demo'")
        reopened = WorkflowStore(self.store.path)
        self.assertNotIn("retryPolicy", reopened.get_workflow("serial-demo"))
        with reopened._connect() as connection:
            row = connection.execute("SELECT max_retry_count,used_retry_count FROM workflows WHERE workflow_id='serial-demo'").fetchone()
            self.assertEqual(tuple(row), (7, 4))

    def test_create_returns_monitorable_snapshot(self) -> None:
        snapshot = self.store.create_workflow(serial_workflow())

        self.assertEqual(snapshot["workflowId"], "serial-demo")
        self.assertEqual(snapshot["status"], "queued")
        self.assertEqual(snapshot["advanceMode"], "automatic")
        self.assertNotIn("handoffMode", snapshot)
        self.assertIsNone(snapshot["pendingAdvance"])
        self.assertEqual(snapshot["currentNodes"], [])
        self.assertEqual(snapshot["progress"], {"completed": 0, "total": 3})
        self.assertEqual([node["status"] for node in snapshot["nodes"]], ["pending"] * 3)
        self.assertNotIn("retryPolicy", snapshot)
        events = self.store.list_events("serial-demo")
        self.assertEqual(events[0]["type"], "workflow.created")

    def test_compressed_spec_preserves_full_prompt_without_legacy_duplicate(self) -> None:
        value = serial_workflow()
        value["nodes"][0]["prompt"] = "长提示" * 10_000
        self.store.create_workflow(value)

        with self.store._connect() as connection:
            workflow = connection.execute(
                "SELECT spec_json, spec_zlib FROM workflows WHERE workflow_id = ?",
                ("serial-demo",),
            ).fetchone()
            node = connection.execute(
                "SELECT prompt, original_prompt FROM workflow_nodes "
                "WHERE workflow_id = ? AND node_id = ?",
                ("serial-demo", "a"),
            ).fetchone()

        self.assertIsNotNone(workflow["spec_zlib"])
        self.assertNotIn("长提示", workflow["spec_json"])
        self.assertEqual(node["prompt"], "")
        self.assertEqual(node["original_prompt"], value["nodes"][0]["prompt"])
        self.assertEqual(
            self.store.get_spec("serial-demo")["nodes"][0]["prompt"],
            value["nodes"][0]["prompt"],
        )

    def test_old_uncompressed_spec_remains_readable(self) -> None:
        value = serial_workflow()
        self.store.create_workflow(value)
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE workflows SET spec_json = ?, spec_zlib = NULL "
                "WHERE workflow_id = ?",
                (json.dumps(value, ensure_ascii=False), "serial-demo"),
            )
        self.assertEqual(
            self.store.get_spec("serial-demo")["nodes"][0]["prompt"],
            "只写一个 a",
        )

    def test_legacy_database_is_upgraded_with_default_retry_policy(self) -> None:
        legacy_path = Path(self.directory.name, "legacy.db")
        spec = serial_workflow()
        with closing(sqlite3.connect(legacy_path)) as connection:
            connection.executescript(
                """
                CREATE TABLE workflows (
                    workflow_id TEXT PRIMARY KEY, name TEXT, status TEXT NOT NULL,
                    failure_policy TEXT NOT NULL, supervisor_agent_id TEXT NOT NULL,
                    supervisor_job_id TEXT, supervisor_thread_id TEXT,
                    supervisor_turn_id TEXT, supervisor_status TEXT NOT NULL,
                    supervisor_last_message TEXT, response TEXT, error TEXT,
                    created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    spec_json TEXT NOT NULL
                );
                CREATE TABLE workflow_nodes (
                    workflow_id TEXT NOT NULL, node_id TEXT NOT NULL,
                    position INTEGER NOT NULL, agent_id TEXT NOT NULL,
                    executor_type TEXT NOT NULL, prompt TEXT NOT NULL,
                    depends_on_json TEXT NOT NULL, cwd TEXT,
                    write_enabled INTEGER NOT NULL, model TEXT,
                    timeout_sec INTEGER NOT NULL, status TEXT NOT NULL,
                    job_id TEXT, thread_id TEXT, turn_id TEXT, response TEXT,
                    error TEXT, created_at TEXT NOT NULL, started_at TEXT,
                    finished_at TEXT, PRIMARY KEY (workflow_id, node_id),
                    FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
                );
                """
            )
            connection.execute(
                "INSERT INTO workflows (workflow_id, name, status, failure_policy, "
                "supervisor_agent_id, supervisor_status, created_at, spec_json) "
                "VALUES (?, ?, 'queued', 'stop', 'local', 'queued', ?, ?)",
                ("legacy", "旧任务", utc_now(), json.dumps(spec, ensure_ascii=False)),
            )
            connection.execute(
                "INSERT INTO workflow_nodes (workflow_id, node_id, position, agent_id, "
                "executor_type, prompt, depends_on_json, write_enabled, timeout_sec, "
                "status, created_at) VALUES "
                "('legacy', 'a', 0, 'local', 'local', '旧提示', '[]', 1, 10, "
                "'pending', ?)",
                (utc_now(),),
            )
            connection.commit()

        upgraded = WorkflowStore(legacy_path).get_workflow("legacy")

        self.assertNotIn("retryPolicy", upgraded)
        self.assertEqual(upgraded["assistant"]["status"], "idle")
        with WorkflowStore(legacy_path)._connect() as connection:
            control_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(workflow_control_actions)"
                ).fetchall()
            }
            revision_table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name = 'workflow_node_revision_instructions'"
            ).fetchone()
            lease_table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name = 'supervisor_leases'"
            ).fetchone()
        self.assertIn("revision_instruction", control_columns)
        self.assertIsNotNone(revision_table)
        self.assertIsNotNone(lease_table)
        self.assertEqual(upgraded["workflowId"], "legacy")
        dispatch = WorkflowStore(legacy_path).prepare_node_dispatch("legacy", "a")
        self.assertEqual(dispatch["permissionProfile"], "workspace_write")
        self.assertTrue(dispatch["write"])

    def test_permission_profile_defaults_and_legacy_write_are_compatible(self) -> None:
        default = WorkflowStore.normalize_spec(serial_workflow())
        self.assertEqual(default["nodes"][0]["permissionProfile"], "read_only")
        self.assertFalse(default["nodes"][0]["write"])

        legacy = serial_workflow()
        legacy["nodes"][0]["write"] = True
        normalized = WorkflowStore.normalize_spec(legacy)
        self.assertEqual(
            normalized["nodes"][0]["permissionProfile"], "workspace_write"
        )
        self.assertTrue(normalized["nodes"][0]["write"])

        full_access = serial_workflow()
        full_access["nodes"][0].update(
            permissionProfile="full_access", write=True
        )
        normalized_full_access = WorkflowStore.normalize_spec(full_access)
        self.assertEqual(
            normalized_full_access["nodes"][0]["permissionProfile"], "full_access"
        )
        self.assertTrue(normalized_full_access["nodes"][0]["write"])

    def test_supervisor_leases_enforce_fifo_and_allow_other_supervisors(self) -> None:
        first = serial_workflow()
        first["workflowId"] = "fifo-a"
        first["supervisorAgentId"] = "supervisor-a"
        second = serial_workflow()
        second["workflowId"] = "fifo-b"
        second["supervisorAgentId"] = "supervisor-a"
        parallel = serial_workflow()
        parallel["workflowId"] = "parallel"
        parallel["supervisorAgentId"] = "supervisor-b"
        for node in parallel["nodes"]:
            node["agentId"] = "executor-b"
        self.store.create_workflow(first)
        self.store.create_workflow(second)
        self.store.create_workflow(parallel)
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE workflows SET created_at = ? WHERE workflow_id IN (?, ?)",
                ("2026-01-01T00:00:00+00:00", "fifo-a", "fifo-b"),
            )

        claimed_first = self.store.claim_next_workflow("supervisor-a")
        claimed_parallel = self.store.claim_next_workflow("supervisor-b")

        self.assertEqual(claimed_first["workflowId"], "fifo-a")
        self.assertEqual(claimed_parallel["workflowId"], "parallel")
        self.assertEqual(
            self.store.leased_supervisor_ids(), {"supervisor-a", "supervisor-b"}
        )
        self.assertIsNone(self.store.claim_next_workflow("supervisor-a"))
        self.assertEqual(self.store.get_workflow("fifo-a")["status"], "running")
        self.assertEqual(self.store.get_workflow("fifo-b")["status"], "queued")

        self.store.finish_workflow(
            "fifo-a", supervisor_status="failed", response=None, error="测试失败"
        )
        claimed_second = self.store.claim_next_workflow("supervisor-a")
        self.assertEqual(claimed_second["workflowId"], "fifo-b")

    def test_busy_claim_does_not_begin_write_transaction(self):
        self.store.create_workflow(serial_workflow())
        self.store.claim_next_workflow("local")
        statements = []
        connect = self.store._connect

        @contextmanager
        def traced_connect():
            with connect() as connection:
                connection.set_trace_callback(statements.append)
                yield connection

        with patch.object(self.store, "_connect", traced_connect):
            self.assertIsNone(self.store.claim_next_workflow("local"))
        self.assertFalse(any(sql.startswith("BEGIN") for sql in statements))

    def test_terminal_residual_lease_is_cleaned_before_claim(self):
        self.store.create_workflow(serial_workflow())
        self.store.claim_next_workflow("local")
        second = serial_workflow()
        second["workflowId"] = "next"
        self.store.create_workflow(second)
        with self.store._connect() as connection:
            connection.execute("UPDATE workflows SET status='completed' WHERE workflow_id='serial-demo'")
        self.assertEqual(self.store.claim_next_workflow("local")["workflowId"], "next")

    def test_concurrent_claims_recheck_after_read_precheck(self):
        self.store.create_workflow(serial_workflow())
        barrier = threading.Barrier(2)
        connect = self.store._connect
        synchronized = []

        @contextmanager
        def synchronized_connect():
            with connect() as connection:
                # Both independent connections finish their read before either takes the write lock.
                def trace(sql):
                    if sql == "BEGIN IMMEDIATE":
                        synchronized.append(barrier.wait(timeout=5))
                connection.set_trace_callback(trace)
                yield connection

        with patch.object(self.store, "_connect", synchronized_connect):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(self.store.claim_next_workflow, "local") for _ in range(2)]
                results = [future.result(timeout=10) for future in futures]
        self.assertEqual(sorted(synchronized), [0, 1])
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertTrue(self.store.has_supervisor_lease("serial-demo"))

    def test_cancelled_queued_workflow_never_acquires_lease(self) -> None:
        value = serial_workflow()
        value["supervisorAgentId"] = "supervisor-a"
        self.store.create_workflow(value)

        cancelled = self.store.cancel_workflow("serial-demo")

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(self.store.claim_next_workflow("supervisor-a"))
        self.assertFalse(self.store.has_supervisor_lease("serial-demo"))

    def test_semi_automatic_hold_keeps_lease_until_cancelled(self) -> None:
        value = serial_workflow()
        value["supervisorAgentId"] = "supervisor-a"
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.claim_next_workflow("supervisor-a")
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo", "a", {"status": "completed", "finished_at": utc_now()}
        )
        gate_id = self.store.get_workflow("serial-demo")["pendingAdvance"]["gateId"]

        self.store.hold_advance("serial-demo", gate_id)

        self.assertTrue(self.store.has_supervisor_lease("serial-demo"))
        self.assertIsNone(self.store.claim_next_workflow("supervisor-a"))
        self.store.cancel_workflow("serial-demo")
        self.assertFalse(self.store.has_supervisor_lease("serial-demo"))


    def test_restart_recovery_fails_active_workflows_and_preserves_queue(self) -> None:
        active = serial_workflow()
        active["workflowId"] = "active"
        active["supervisorAgentId"] = "supervisor-a"
        queued = serial_workflow()
        queued["workflowId"] = "queued"
        queued["supervisorAgentId"] = "supervisor-a"
        self.store.create_workflow(active)
        self.store.create_workflow(queued)
        self.store.claim_next_workflow("supervisor-a")

        recovered = self.store.recover_active_workflows_after_restart()

        self.assertEqual(recovered, ["active"])
        self.assertEqual(self.store.get_workflow("active")["status"], "failed")
        self.assertEqual(self.store.get_workflow("queued")["status"], "queued")
        self.assertFalse(self.store.has_supervisor_lease("active"))
        claimed = self.store.claim_next_workflow("supervisor-a")
        self.assertEqual(claimed["workflowId"], "queued")

    def test_permission_profile_rejects_unknown_and_conflicting_legacy_field(self) -> None:
        unknown = serial_workflow()
        unknown["nodes"][0]["permissionProfile"] = "danger_full_access"
        with self.assertRaisesRegex(ValueError, "permissionProfile"):
            WorkflowStore.normalize_spec(unknown)

        conflicting = serial_workflow()
        conflicting["nodes"][0].update(
            permissionProfile="auto_review", write=False
        )
        with self.assertRaisesRegex(ValueError, "矛盾"):
            WorkflowStore.normalize_spec(conflicting)

    def test_cycle_is_rejected(self) -> None:
        value = serial_workflow()
        value["nodes"][0]["dependsOn"] = ["c"]
        with self.assertRaisesRegex(ValueError, "存在环"):
            WorkflowStore.normalize_spec(value)

    def test_dependency_gate_and_idempotent_dispatch(self) -> None:
        self.store.create_workflow(serial_workflow())
        with self.assertRaisesRegex(ValueError, "依赖尚未完成"):
            self.store.prepare_node_dispatch("serial-demo", "b")

        dispatch = self.store.prepare_node_dispatch("serial-demo", "a")
        self.assertFalse(dispatch["alreadyDispatched"])
        self.assertEqual(dispatch["status"], "queued")
        repeated = self.store.prepare_node_dispatch("serial-demo", "a")
        self.assertTrue(repeated["alreadyDispatched"])

        job = {
            "job_id": "job-a",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "status": "running",
            "response": None,
            "error": None,
        }
        self.store.attach_node_job("serial-demo", "a", job)
        job.update(
            status="completed",
            response="a",
            finished_at="2026-08-20T00:00:00+00:00",
        )
        self.store.sync_node_job("serial-demo", "a", job)

        second = self.store.prepare_node_dispatch("serial-demo", "b")
        self.assertFalse(second["alreadyDispatched"])
        snapshot = self.store.get_workflow("serial-demo")
        self.assertEqual(snapshot["currentNodes"], ["b"])
        self.assertEqual(snapshot["progress"], {"completed": 1, "total": 3})
        event_types = [event["type"] for event in self.store.list_events("serial-demo")]
        self.assertIn("node.completed", event_types)

    def test_semi_automatic_wait_can_be_confirmed_idempotently(self) -> None:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo",
            "a",
            {"status": "completed", "response": "A", "finished_at": utc_now()},
        )

        pending = self.store.get_workflow("serial-demo")["pendingAdvance"]
        self.assertEqual(pending["completedNodeId"], "a")
        self.assertEqual(pending["nextNodeId"], "b")
        self.assertEqual(pending["state"], "countdown")
        self.assertIsNone(pending["heldAt"])
        with self.assertRaisesRegex(RuntimeError, "等待用户确认"):
            self.store.prepare_node_dispatch("serial-demo", "b")

        first = self.store.confirm_advance("serial-demo", pending["gateId"])
        repeated = self.store.confirm_advance("serial-demo", pending["gateId"])
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(repeated, first)
        self.assertIsNone(self.store.get_workflow("serial-demo")["pendingAdvance"])

    def test_semi_automatic_wait_can_be_held_until_manually_resumed(self) -> None:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo", "a", {"status": "completed", "finished_at": utc_now()}
        )
        gate_id = self.store.get_workflow("serial-demo")["pendingAdvance"]["gateId"]

        held = self.store.hold_advance("serial-demo", gate_id)
        repeated = self.store.hold_advance("serial-demo", gate_id)
        self.assertEqual(held, repeated)
        reloaded = WorkflowStore(self.store.path)
        pending = reloaded.get_workflow("serial-demo")["pendingAdvance"]
        self.assertEqual(pending["state"], "held")
        self.assertEqual(pending["heldAt"], held["heldAt"])
        with reloaded._connect() as connection:
            connection.execute(
                "UPDATE workflow_advance_gates SET expires_at = ? WHERE gate_id = ?",
                ("2000-01-01T00:00:00+00:00", gate_id),
            )
        self.assertFalse(reloaded.release_timed_out_advance("serial-demo", gate_id))
        with self.assertRaisesRegex(RuntimeError, "已暂停"):
            reloaded.prepare_node_dispatch("serial-demo", "b")

        reloaded.confirm_advance("serial-demo", gate_id)
        self.assertIsNone(reloaded.get_workflow("serial-demo")["pendingAdvance"])
        self.assertFalse(
            reloaded.prepare_node_dispatch("serial-demo", "b")["alreadyDispatched"]
        )
        event_types = [event["type"] for event in reloaded.list_events("serial-demo")]
        self.assertIn("step.advance.held", event_types)
        self.assertIn("step.advance.resumed", event_types)

    def test_semi_automatic_wait_times_out_and_last_step_has_no_gate(self) -> None:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo", "a", {"status": "completed", "finished_at": utc_now()}
        )
        gate_id = self.store.get_workflow("serial-demo")["pendingAdvance"]["gateId"]
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE workflow_advance_gates SET expires_at = ? WHERE gate_id = ?",
                ("2000-01-01T00:00:00+00:00", gate_id),
            )
        self.assertTrue(self.store.release_timed_out_advance("serial-demo", gate_id))
        self.assertFalse(
            self.store.prepare_node_dispatch("serial-demo", "b")["alreadyDispatched"]
        )

        self.store.sync_node_job(
            "serial-demo", "b", {"status": "completed", "finished_at": utc_now()}
        )
        second = self.store.get_workflow("serial-demo")["pendingAdvance"]
        self.store.confirm_advance("serial-demo", second["gateId"])
        self.store.prepare_node_dispatch("serial-demo", "c")
        self.store.sync_node_job(
            "serial-demo", "c", {"status": "completed", "finished_at": utc_now()}
        )
        self.assertIsNone(self.store.get_workflow("serial-demo")["pendingAdvance"])

    def test_semi_automatic_rejects_non_serial_dependency_shape(self) -> None:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        value["nodes"][2]["dependsOn"] = ["a", "b"]
        with self.assertRaisesRegex(ValueError, "严格串行"):
            WorkflowStore.normalize_spec(value)


    def test_cancelling_held_workflow_supersedes_the_wait(self) -> None:
        value = serial_workflow()
        value["advanceMode"] = "semi_automatic"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo", "a", {"status": "completed", "finished_at": utc_now()}
        )
        gate_id = self.store.get_workflow("serial-demo")["pendingAdvance"]["gateId"]
        self.store.hold_advance("serial-demo", gate_id)

        self.store.finish_workflow(
            "serial-demo",
            supervisor_status="cancelled",
            response=None,
            error="用户已取消任务。",
        )

        snapshot = self.store.get_workflow("serial-demo")
        self.assertEqual(snapshot["status"], "cancelled")
        self.assertIsNone(snapshot["pendingAdvance"])
        with self.assertRaisesRegex(RuntimeError, "失效"):
            self.store.confirm_advance("serial-demo", gate_id)

    def test_semi_automatic_skip_and_failure_do_not_create_waits(self) -> None:
        skipped = serial_workflow()
        skipped["advanceMode"] = "semi_automatic"
        self.store.create_workflow(skipped)
        self.store.sync_node_job("serial-demo", "a", {"status": "skipped"})
        self.assertIsNone(self.store.get_workflow("serial-demo")["pendingAdvance"])
        self.assertFalse(
            self.store.prepare_node_dispatch("serial-demo", "b")["alreadyDispatched"]
        )

        self.store.sync_node_job("serial-demo", "b", {"status": "failed", "execution_stopped": True})
        self.store.finish_workflow("serial-demo", supervisor_status="failed", response=None, error="本用例结束")
        failed = serial_workflow()
        failed["workflowId"] = "failed-demo"
        failed["advanceMode"] = "semi_automatic"
        self.store.create_workflow(failed)
        self.store.prepare_node_dispatch("failed-demo", "a")
        self.store.sync_node_job(
            "failed-demo",
            "a",
            {"status": "failed", "error": "测试失败", "finished_at": utc_now()},
        )
        self.assertIsNone(self.store.get_workflow("failed-demo")["pendingAdvance"])

    def test_event_cursor_only_returns_newer_events(self) -> None:
        self.store.create_workflow(serial_workflow())
        first = self.store.list_events("serial-demo")[-1]["sequence"]
        self.store.add_event(
            "serial-demo",
            node_id=None,
            source="test",
            event_type="custom.progress",
            payload={"message": "正在执行 a"},
        )
        events = self.store.list_events("serial-demo", after=first)
        self.assertEqual([event["type"] for event in events], ["custom.progress"])

    def test_generated_image_is_persisted_and_exposed_as_node_artifact(self) -> None:
        self.store.create_workflow(serial_workflow())
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        first = self.store.save_image_artifact(
            "serial-demo", "a", "image-item-1", base64.b64encode(png).decode("ascii")
        )
        repeated = self.store.save_image_artifact(
            "serial-demo", "a", "image-item-1", base64.b64encode(png).decode("ascii")
        )

        self.assertEqual(first["id"], repeated["id"])
        self.assertEqual(first["mediaType"], "image/png")
        node = self.store.get_workflow("serial-demo")["nodes"][0]
        self.assertEqual(node["artifacts"], [first])
        artifact = self.store.get_artifact("serial-demo", first["id"])
        self.assertEqual(artifact["content"], png)
        self.assertEqual(artifact["nodeId"], "a")
        with self.assertRaisesRegex(ValueError, "找不到工作流图片"):
            self.store.get_artifact("another-workflow", first["id"])

    def test_historical_generated_image_link_is_imported_only_from_trusted_root(self) -> None:
        self.store.create_workflow(serial_workflow())
        trusted_root = Path(self.directory.name, "generated_images")
        image_path = trusted_root / "thread-a" / "image.png"
        image_path.parent.mkdir(parents=True)
        image_path.write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
        )
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo",
            "a",
            {
                "status": "completed",
                "response": f"完成。\n\n[查看生成图片]({image_path.as_posix()})",
                "finished_at": utc_now(),
            },
        )

        self.assertEqual(self.store.import_legacy_generated_images(trusted_root), 1)
        self.assertEqual(self.store.import_legacy_generated_images(trusted_root), 0)
        artifacts = self.store.get_workflow("serial-demo")["nodes"][0]["artifacts"]
        self.assertEqual(len(artifacts), 1)

    def test_metadata_and_dependency_result_are_added_to_actual_prompt(self) -> None:
        value = serial_workflow()
        value["nodes"][1].update(displayName="复核结果", roleName="质量审查员")
        self.store.create_workflow(value)
        first = self.store.prepare_node_dispatch("serial-demo", "a")
        self.assertTrue(first["prompt"].startswith("只写一个 a"))
        self.assertEqual(first["prompt"], "只写一个 a")
        self.store.sync_node_job(
            "serial-demo",
            "a",
            {"status": "completed", "response": "前序成果", "finished_at": utc_now()},
        )
        second = self.store.prepare_node_dispatch("serial-demo", "b")
        self.assertIn("【第1步结果】\n前序成果", second["prompt"])
        self.assertNotIn("【系统单次产物约束】", second["prompt"])
        node = self.store.get_workflow("serial-demo")["nodes"][1]
        self.assertEqual(node["displayName"], "复核结果")
        self.assertEqual(node["roleName"], "质量审查员")

    def test_dependency_result_and_final_prompt_are_truncated(self) -> None:
        self.store.create_workflow(serial_workflow())
        # 历史长结果仍可交接；新协议在边界拒绝超长总结。
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET result_protocol_version=0")
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo",
            "a",
            {"status": "completed", "response": "甲" * 25_000, "finished_at": utc_now()},
        )
        prompt = self.store.prepare_node_dispatch("serial-demo", "b")["prompt"]
        self.assertLessEqual(len(prompt), 100_000)
        self.assertIn("内容过长，已在此处省略", prompt)
        self.assertNotIn("【系统单次产物约束】", prompt)

    def test_chat_message_is_persisted_and_idempotent(self) -> None:
        self.store.create_workflow(serial_workflow())
        message_id = str(uuid.uuid4())
        first = self.store.accept_chat_message("serial-demo", message_id, "  现在到哪了？  ")
        repeated = self.store.accept_chat_message("serial-demo", message_id, "现在到哪了？")
        self.assertEqual(first["messageId"], message_id)
        self.assertEqual(repeated["status"], "accepted")
        self.assertEqual(self.store.pending_chat_count("serial-demo"), 1)
        accepted = [event for event in self.store.list_events("serial-demo")
                    if event["type"] == "chat.user.accepted"]
        self.assertEqual(len(accepted), 1)
        with self.assertRaisesRegex(RuntimeError, "不同内容"):
            self.store.accept_chat_message("serial-demo", message_id, "另一个问题")

    def test_failed_chat_retry_reuses_message_id(self) -> None:
        self.store.create_workflow(serial_workflow())
        message_id = str(uuid.uuid4())
        self.store.accept_chat_message("serial-demo", message_id, "状态？")
        self.store.claim_next_chat_message("serial-demo")
        self.store.fail_chat_message("serial-demo", message_id, "断线")
        retried = self.store.accept_chat_message("serial-demo", message_id, "状态？")
        self.assertEqual(retried["status"], "accepted")
        self.assertEqual(self.store.pending_chat_count("serial-demo"), 1)

    def test_completed_workflow_still_accepts_chat(self) -> None:
        self.store.create_workflow(serial_workflow())
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE workflows SET status = 'completed' WHERE workflow_id = ?",
                ("serial-demo",),
            )
        accepted = self.store.accept_chat_message(
            "serial-demo", str(uuid.uuid4()), "请总结一下"
        )
        self.assertEqual(accepted["workflowStatusAtAcceptance"], "completed")


    def test_skipped_dependency_allows_next_step(self) -> None:
        self.store.create_workflow(serial_workflow())
        self.store.sync_node_job("serial-demo", "a", {"status": "skipped"})
        next_step = self.store.prepare_node_dispatch("serial-demo", "b")
        self.assertIn("已跳过", next_step["prompt"])
        snapshot = self.store.get_workflow("serial-demo")
        self.assertEqual(snapshot["nodes"][0]["status"], "skipped")
        self.assertNotIn("retryPolicy", snapshot)
        with self.assertRaisesRegex(RuntimeError, "执行期间"):
            self.store.cancel_workflow("serial-demo")
        self.store.sync_node_job("serial-demo", "b", {"status": "completed", "finished_at": utc_now()})
        stopped = self.store.cancel_workflow("serial-demo")
        self.assertNotIn("retryPolicy", stopped)


    def test_removed_handoff_field_does_not_disable_text_and_keeps_revision_local(self) -> None:
        value = serial_workflow()
        value["handoffMode"] = "cumulative_files"
        self.store.create_workflow(value)
        self.store.prepare_node_dispatch("serial-demo", "a")
        self.store.sync_node_job(
            "serial-demo",
            "a",
            {"status": "completed", "response": "机密的第一步文字", "finished_at": utc_now()},
        )
        # 历史返工要求仍可读取；升级后不再创建新的返工操作。
        with self.store._connect() as db:
            db.execute("INSERT INTO workflow_node_revision_instructions(workflow_id,node_id,retry_ordinal,instruction,created_at) VALUES(?,?,?,?,?)",
                ("serial-demo", "b", 1, "只属于第二步的返工要求", utc_now()))

        second = self.store.prepare_node_dispatch("serial-demo", "b")
        self.assertNotIn("handoffMode", second)
        self.assertNotIn("handoffMode", self.store.get_workflow("serial-demo"))
        self.assertIn("机密的第一步文字", second["prompt"])
        self.assertIn("只属于第二步的返工要求", second["prompt"])
        self.store.sync_node_job(
            "serial-demo",
            "b",
            {"status": "completed", "response": "第二步文字", "finished_at": utc_now()},
        )
        third = self.store.prepare_node_dispatch("serial-demo", "c")
        self.assertIn("第二步文字", third["prompt"])
        self.assertNotIn("只属于第二步的返工要求", third["prompt"])

    def test_generic_artifacts_deduplicate_and_survive_reopen(self) -> None:
        value = serial_workflow()
        self.store.create_workflow(value)
        first = self.store.save_artifact_bytes(
            "serial-demo", "a", "first", "plane.svg", b"<svg>plane</svg>", "image/svg+xml"
        )
        second = self.store.save_artifact_bytes(
            "serial-demo", "b", "second", "airport.txt", b"airport", "text/plain"
        )
        duplicate = self.store.save_artifact_bytes(
            "serial-demo", "b", "other-source", "copy.txt", b"airport", "text/plain"
        )
        self.assertEqual(second["id"], duplicate["id"])
        self.assertEqual(self.store.get_artifact("serial-demo", first["id"])["content"], b"<svg>plane</svg>")
        reopened = WorkflowStore(self.store.path)
        self.assertEqual(reopened.get_artifact("serial-demo", second["id"])["content"], b"airport")

    def test_generic_artifact_rejects_oversized_content(self) -> None:
        self.store.create_workflow(serial_workflow())
        with self.assertRaisesRegex(ValueError, "20 MB"):
            self.store.save_artifact_bytes(
                "serial-demo", "a", "large", "large.bin", b"x" * 20_000_001
            )


class AsyncEventBatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_commit_does_not_duplicate_local_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = WorkflowStore(Path(directory, "workflows.db"))
            store.create_workflow(serial_workflow())
            batcher = AsyncEventBatcher(store, flush_interval=60)
            write = store.add_events

            def commit_then_fail(events):
                write(events)
                raise RuntimeError("result unavailable after commit")

            await batcher.add(
                "serial-demo",
                node_id=None,
                source="test",
                event_type="test.retry",
                payload={"index": 1},
            )
            with patch.object(store, "add_events", side_effect=commit_then_fail):
                with self.assertRaisesRegex(RuntimeError, "after commit"):
                    await batcher.flush()
            await batcher.close()
            events = [
                event for event in store.list_events("serial-demo")
                if event["type"] == "test.retry"
            ]
            self.assertEqual(len(events), 1)

    async def test_events_are_flushed_in_one_transaction_batch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = WorkflowStore(Path(directory, "workflows.db"))
            store.create_workflow(serial_workflow())
            batcher = AsyncEventBatcher(store, batch_size=3, flush_interval=10)
            for index in range(3):
                await batcher.add(
                    "serial-demo",
                    node_id=None,
                    source="test",
                    event_type="test.delta",
                    payload={"index": index},
                )
            await batcher.close()

            events = [
                event for event in store.list_events("serial-demo")
                if event["type"] == "test.delta"
            ]
            self.assertEqual(
                [event["payload"]["index"] for event in events], [0, 1, 2]
            )

    async def test_timer_flushes_without_duplicate_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = WorkflowStore(Path(directory, "workflows.db"))
            store.create_workflow(serial_workflow())
            batcher = AsyncEventBatcher(store, batch_size=64, flush_interval=0.01)
            await batcher.add(
                "serial-demo",
                node_id=None,
                source="test",
                event_type="test.timer",
                payload={"index": 1},
            )
            await asyncio.sleep(0.03)
            await batcher.add(
                "serial-demo",
                node_id=None,
                source="test",
                event_type="test.timer",
                payload={"index": 2},
            )
            await batcher.flush()
            await batcher.close()

            events = [
                event for event in store.list_events("serial-demo")
                if event["type"] == "test.timer"
            ]
            self.assertEqual(
                [event["payload"]["index"] for event in events], [1, 2]
            )


if __name__ == "__main__":
    unittest.main()
