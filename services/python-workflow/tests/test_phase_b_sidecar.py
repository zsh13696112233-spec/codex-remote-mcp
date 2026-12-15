import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

from codex_orchestrator_mcp import AgentConfig, Orchestrator
from starlette.testclient import TestClient
from workflow_gateway import WorkflowGateway, create_app
from workflow_runtime_client import InternalApiClient, resolve_token
from workflow_event_batcher import AsyncEventBatcher
from workflow_store import WorkflowStore, utc_now


from tests.registry_fixtures import (fixture_orchestrator, fixture_gateway, fixture_app, FixtureWorkflowStore)

def remote_workflow(workflow_id: str, supervisor_id: str = "supervisor-a") -> dict:
    return {
        "workflowId": workflow_id,
        "name": workflow_id,
        "supervisorAgentId": supervisor_id,
        "nodes": [
            {
                "id": "a",
                "agentId": supervisor_id,
                "prompt": "只输出 a",
                "timeoutSec": 10,
            }
        ],
    }


class SidecarAgentConfigTests(unittest.TestCase):
    def test_remote_sidecar_requires_supervisor_and_one_private_token_source(self) -> None:
        base = {
            "url": "ws://127.0.0.1:4500",
            "cwd": "/srv/work",
            "capabilities": ["supervisor", "executor"],
            "capacity": 1,
            "orchestration_mode": "remote_sidecar",
        }
        with self.assertRaisesRegex(ValueError, "令牌来源"):
            AgentConfig.from_dict("supervisor-a", base)
        with self.assertRaisesRegex(ValueError, "只能配置一个"):
            AgentConfig.from_dict(
                "supervisor-a",
                {
                    **base,
                    "sidecar_token_env": "TOKEN_A",
                    "sidecar_token_file": str(Path.cwd().joinpath("a.token").resolve()),
                },
            )
        with self.assertRaisesRegex(ValueError, "supervisor 能力"):
            AgentConfig.from_dict(
                "executor-a",
                {
                    **base,
                    "capabilities": ["executor"],
                    "capacity": 0,
                    "sidecar_token_env": "TOKEN_A",
                },
            )

        config = AgentConfig.from_dict(
            "supervisor-a", {**base, "sidecar_token_env": "TOKEN_A"}
        )
        public = config.public_dict()
        self.assertEqual(public["orchestration_mode"], "remote_sidecar")
        self.assertTrue(public["sidecar_authenticated"])
        self.assertNotIn("sidecar_token_env", public)

    def test_sidecar_token_file_is_bounded_and_not_returned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory, "sidecar.token").resolve()
            token_path.write_text("machine-secret\n", encoding="utf-8")
            config = AgentConfig.from_dict(
                "supervisor-a",
                {
                    "url": "ws://127.0.0.1:4500",
                    "cwd": "/srv/work",
                    "capabilities": ["supervisor"],
                    "capacity": 1,
                    "orchestration_mode": "remote_sidecar",
                    "sidecar_token_file": str(token_path),
                },
            )
            self.assertEqual(
                Orchestrator.resolve_sidecar_token(config), "machine-secret"
            )
            self.assertNotIn("machine-secret", json.dumps(config.public_dict()))


class SidecarStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = FixtureWorkflowStore(Path(self.directory.name, "workflows.db"))
        self.started_a = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
        self.started_b = datetime.now(UTC).isoformat()

    def _online_and_claim(self, workflow_id: str, effort=None) -> str:
        self.store.record_sidecar_heartbeat(
            "supervisor-a", "instance-a", self.started_a, lease_timeout_sec=20
        )
        spec = remote_workflow(workflow_id)
        if effort is not None:
            spec["nodes"][0]["reasoningEffort"] = effort
        self.store.create_workflow(spec)
        claimed = self.store.claim_next_workflow(
            "supervisor-a", sidecar_instance_id="instance-a", lease_timeout_sec=20
        )
        self.assertIsNotNone(claimed)
        heartbeat = self.store.record_sidecar_heartbeat(
            "supervisor-a", "instance-a", self.started_a, lease_timeout_sec=20
        )
        return str(heartbeat["lease"]["leaseToken"])

    def test_heartbeat_renews_for_full_period_after_waiting_for_writer(self):
        self._online_and_claim("heartbeat-demo")
        connect = self.store._connect
        attempting_write = Event()

        @contextmanager
        def traced_connection():
            with connect() as db:
                db.set_trace_callback(
                    lambda sql: attempting_write.set() if sql == "BEGIN IMMEDIATE" else None
                )
                yield db

        with ThreadPoolExecutor(max_workers=1) as pool:
            with connect() as writer, patch.object(self.store, "_connect", traced_connection):
                writer.execute("BEGIN IMMEDIATE")
                pending = pool.submit(self.store.record_sidecar_heartbeat, "supervisor-a",
                                      "instance-a", self.started_a, lease_timeout_sec=20)
                self.assertTrue(attempting_write.wait(5))
                before_release = datetime.now(UTC)
            heartbeat = pending.result(timeout=5)

        renewed = datetime.fromisoformat(heartbeat["heartbeatAt"])
        expires = datetime.fromisoformat(heartbeat["lease"]["expiresAt"])
        self.assertGreaterEqual(renewed, before_release)
        self.assertEqual(expires - renewed, timedelta(seconds=20))

    def test_remote_dispatch_preserves_frozen_effort(self):
        lease = self._online_and_claim("effort-demo", "high")
        prepared = self.store.prepare_node_dispatch("effort-demo", "a",
            sidecar_supervisor_id="supervisor-a", lease_token=lease, sidecar_dispatch_id="effort-a")
        self.assertEqual(prepared["reasoningEffort"], "high")

    def test_instance_replacement_fails_workflow_and_fences_old_instance(self) -> None:
        lease_token = self._online_and_claim("replace-demo")
        prepared = self.store.prepare_node_dispatch(
            "replace-demo",
            "a",
            sidecar_supervisor_id="supervisor-a",
            lease_token=lease_token,
            sidecar_dispatch_id="dispatch-a",
        )
        self.assertFalse(prepared["alreadyDispatched"])
        retried = self.store.prepare_node_dispatch(
            "replace-demo",
            "a",
            sidecar_supervisor_id="supervisor-a",
            lease_token=lease_token,
            sidecar_dispatch_id="dispatch-a",
        )
        competing = self.store.prepare_node_dispatch(
            "replace-demo",
            "a",
            sidecar_supervisor_id="supervisor-a",
            lease_token=lease_token,
            sidecar_dispatch_id="dispatch-b",
        )
        self.assertFalse(retried["alreadyDispatched"])
        self.assertTrue(competing["alreadyDispatched"])

        replaced = self.store.record_sidecar_heartbeat(
            "supervisor-a", "instance-b", self.started_b, lease_timeout_sec=20
        )
        self.assertEqual(replaced["failedWorkflowId"], "replace-demo")
        self.assertEqual(self.store.get_workflow("replace-demo")["status"], "failed")
        with self.assertRaisesRegex(RuntimeError, "旧 Sidecar"):
            self.store.record_sidecar_heartbeat(
                "supervisor-a", "instance-a", self.started_a, lease_timeout_sec=20
            )
        with self.assertRaisesRegex(RuntimeError, "租约"):
            self.store.sync_node_job(
                "replace-demo",
                "a",
                {"status": "completed", "response": "late"},
                sidecar_supervisor_id="supervisor-a",
                lease_token=lease_token,
            )

        self.store.create_workflow(remote_workflow("replacement-next"))
        next_claim = self.store.claim_next_workflow(
            "supervisor-a",
            sidecar_instance_id="instance-b",
            lease_timeout_sec=20,
        )
        self.assertIsNone(next_claim)
        self.assertEqual(self.store.get_workflow("replacement-next")["status"], "queued")
        self.assertEqual(self.store.machine_claims()["supervisor-a"]["state"], "review")

    def test_expiry_fails_active_workflow_and_releases_slot(self) -> None:
        self._online_and_claim("expiry-demo")
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE supervisor_leases SET expires_at = ? WHERE workflow_id = ?",
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), "expiry-demo"),
            )

        expired = self.store.expire_sidecar_leases()

        self.assertEqual(expired[0]["workflowId"], "expiry-demo")
        self.assertEqual(self.store.get_workflow("expiry-demo")["status"], "failed")
        self.assertFalse(self.store.has_supervisor_lease("expiry-demo"))

    def test_event_retry_is_idempotent_per_workflow(self) -> None:
        self.store.create_workflow(remote_workflow("events-a"))
        self.store.create_workflow(remote_workflow("events-b"))
        event_a = {
            "workflow_id": "events-a",
            "node_id": "a",
            "source": "worker",
            "event_type": "appserver.item/completed",
            "payload": {"ok": True},
            "external_event_id": "same-retry-key",
        }
        first = self.store.add_events([event_a])[0]
        retried = self.store.add_events([event_a])[0]
        second_workflow = self.store.add_events(
            [{**event_a, "workflow_id": "events-b"}]
        )[0]

        self.assertEqual(first, retried)
        self.assertNotEqual(first, second_workflow)
        self.assertEqual(len(self.store.list_events("events-a")), 2)
        self.assertEqual(len(self.store.list_events("events-b")), 2)

    def test_schema_upgrade_contains_sidecar_and_fencing_state(self) -> None:
        with self.store._connect() as connection:
            lease_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(supervisor_leases)"
                ).fetchall()
            }
            tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            node_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(workflow_nodes)"
                ).fetchall()
            }
        self.assertTrue(
            {"lease_token", "sidecar_instance_id", "renewed_at", "expires_at"}
            <= lease_columns
        )
        self.assertIn("supervisor_sidecars", tables)
        self.assertIn("supervisor_sidecar_instances", tables)
        self.assertIn("dispatch_token", node_columns)


class SidecarInternalApiTests(unittest.TestCase):
    def test_remote_wait_policy_is_frozen_and_blocked_keeps_lease(self):
        from tests.test_workflow_outcomes import result
        spec = remote_workflow("wait-remote")
        spec["advanceMode"] = "semi_automatic"
        spec["waitPolicy"] = {"version": 2}
        lease = self._claim("wait-remote", "supervisor-a", "token-a", spec)
        headers = self._auth("token-a", lease)
        path = "/internal/v1/workflows/wait-remote/nodes/a"
        prepared = self.client.post(path + "/prepare", headers=headers, json={"dispatchId": "one"})
        self.assertEqual(prepared.json()["waitPolicy"], spec["waitPolicy"])
        body = {"operation": "sync", "snapshot": {"status": "completed", "businessResult": result()}}
        self.assertEqual(self.client.post(path + "/state", headers=self._auth("token-a", "old"), json=body).status_code, 409)
        self.assertEqual(self.client.post(path + "/state", headers=headers, json=body).status_code, 200)
        view = self.client.get("/internal/v1/workflows/wait-remote", headers=headers).json()
        self.assertEqual(view["nodes"][0]["status"], "waiting")
        self.assertEqual(view["pendingAdvance"]["kind"], "blocked")
        self.assertEqual(view["pendingAdvance"]["state"], "held")
        self.assertEqual(self.store.due_policy_waits(), [])
        self.assertIsNone(view["termination"])
        self.assertTrue(self.store.has_supervisor_lease("wait-remote"))

    def test_business_termination_crosses_api_and_rejects_stale_lease(self):
        from tests.test_workflow_outcomes import result
        spec = remote_workflow("blocked-a")
        spec["nodes"].append({"id": "b", "agentId": "supervisor-a", "prompt": "后续", "dependsOn": ["a"]})
        lease = self._claim("blocked-a", "supervisor-a", "token-a", spec)
        headers = self._auth("token-a", lease)
        path = "/internal/v1/workflows/blocked-a/nodes/a"
        prepared = self.client.post(path + "/prepare", headers=headers, json={"dispatchId": "one"})
        self.assertEqual(prepared.json()["resultProtocolVersion"], 2)
        body = {"operation": "sync", "snapshot": {"status": "completed", "businessResult": result()}}
        self.assertEqual(self.client.post(path + "/state", headers=self._auth("token-a", "old-lease"), json=body).status_code, 409)
        self.assertIsNone(self.store.get_workflow("blocked-a")["termination"])
        self.assertEqual(self.client.post(path + "/state", headers=headers, json=body).status_code, 200)
        self.assertEqual(self.store.get_workflow("blocked-a")["termination"]["outcome"], "blocked")
        view = self.client.get("/internal/v1/workflows/blocked-a", headers=headers).json()
        self.assertEqual(view["termination"]["outcome"], "blocked")
        self.assertEqual(self.client.get("/workflows/blocked-a").json()["notificationRecipient"]["displayName"], "李四")
        self.assertEqual(self.client.post("/internal/v1/workflows/blocked-a/nodes/b/prepare", headers=headers, json={"dispatchId": "two"}).status_code, 400)
        self.assertTrue(self.store.has_supervisor_lease("blocked-a"))
        self.store.finish_business_termination("blocked-a")
        self.assertFalse(self.store.has_supervisor_lease("blocked-a"))

    def test_success_with_empty_developer_crosses_api(self):
        from tests.test_workflow_outcomes import result
        lease = self._claim("empty-developer", "supervisor-a", "token-a")
        headers = self._auth("token-a", lease)
        path = "/internal/v1/workflows/empty-developer/nodes/a"
        prepared = self.client.post(path + "/prepare", headers=headers, json={"dispatchId": "one"})
        self.assertEqual(prepared.status_code, 200)
        value = result("success", "not_applicable")
        value["notificationRecipient"] = None
        body = {"operation": "sync", "snapshot": {"status": "completed", "businessResult": value}}
        response = self.client.post(path + "/state", headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        view = self.client.get("/internal/v1/workflows/empty-developer", headers=headers).json()
        self.assertIsNone(view["termination"])
        self.assertEqual(view["nodes"][0]["status"], "completed")
        self.assertEqual(view["nodes"][0]["response"], value["summary"])
        public_view = self.client.get("/workflows/empty-developer").json()
        self.assertEqual(public_view["jiraContext"], {"issueKey": "TEST-1", "developerStatus": "not_applicable", "developerName": ""})

    def test_automatic_document_list_uses_authenticated_central_storage(self):
        from tests.test_automatic_documents import outcome, captured
        spec = remote_workflow("automatic-docs")
        spec['resultProtocolVersion'] = 3
        lease = self._claim("automatic-docs", "supervisor-a", "token-a", spec)
        path = "/internal/v1/workflows/automatic-docs/nodes/a"
        headers = self._auth("token-a", lease)
        prepared = self.client.post(path + "/prepare", headers=headers, json={"dispatchId": "documents"})
        self.assertEqual(prepared.json()['resultProtocolVersion'], 3)
        body = {'operation': 'sync', 'snapshot': {'status': 'completed', 'job_id': 'docs-job',
                'businessResult': outcome(), 'documents': [captured(key=str(i)) for i in range(7)]}}
        self.assertEqual(self.client.post(path + '/state', json=body).status_code, 401)
        self.assertEqual(self.client.post(path + '/state', headers=self._auth('token-a'), json=body).status_code, 409)
        self.assertEqual(self.client.post(path + '/state', headers=self._auth('token-b', lease), json=body).status_code, 403)
        response = self.client.post(path + '/state', headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('初版', response.text)
        self.assertEqual(len(self.store.get_workflow('automatic-docs')['documents']), 7)
        public_view = self.client.get('/workflows/automatic-docs').json()
        self.assertEqual(public_view['jiraContext'],
                         {'issueKey': 'TEST-1', 'developerStatus': 'not_applicable', 'developerName': ''})
        self.assertEqual(self.client.post(path + '/state', headers=headers, json=body).status_code, 200)
        self.assertEqual(self.store.documents('automatic-docs', 'a')[0]['revision'], 1)

    def test_document_sync_requires_lease_and_never_returns_body_in_state(self):
        spec = remote_workflow("docs-a")
        spec["advanceMode"] = "semi_automatic"
        spec["nodes"].append({"id": "b", "agentId": "supervisor-a", "prompt": "实施", "dependsOn": ["a"]})
        lease = self._claim("docs-a", "supervisor-a", "token-a", spec)
        path = "/internal/v1/workflows/docs-a/nodes/a"
        headers = self._auth("token-a", lease)
        prepared = self.client.post(path + "/prepare", headers=headers, json={"dispatchId":"docs"})
        self.assertTrue(prepared.json()["captureDocument"])
        from tests.test_workflow_outcomes import result
        body = {"operation":"sync", "snapshot":{"businessResult": result("success"), "status":"completed", "response":"总结", "job_id":"doc-job",
            "document":{"name":"方案", "content":"私有正文", "format":"markdown"}}}
        self.assertEqual(self.client.post(path + "/state", json=body).status_code,401)
        self.assertEqual(self.client.post(path + "/state", headers=self._auth("token-a"), json=body).status_code,409)
        self.assertEqual(self.client.post(path + "/state", headers=self._auth("token-b",lease), json=body).status_code,403)
        response=self.client.post(path + "/state", headers=headers,json=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertNotIn("私有正文",response.text)
        self.assertEqual(len(self.store.documents("docs-a","a")),1)
        self.assertEqual(self.client.post(path + "/state",headers=headers,json=body).status_code,200)
        self.assertEqual(self.store.documents("docs-a","a")[0]["revision"],1)

    def test_consultation_runtime_and_attempt_survive_sanitization(self):
        lease = self._claim("consult-remote", "supervisor-a", "token-a")
        headers = self._auth("token-a", lease)
        self.client.post("/internal/v1/workflows/consult-remote/nodes/a/prepare", headers=headers,
                         json={"dispatchId": "consult-prepare"})
        synced = self.client.post("/internal/v1/workflows/consult-remote/nodes/a/state", headers=headers,
            json={"operation": "sync", "snapshot": {"status": "running", "thread_id": "private-thread",
                  "turn_id": "private-turn", "cwd": "/srv/work", "model": "test-model"}})
        self.assertEqual(synced.status_code, 200)
        response = self.client.post("/internal/v1/workflows/consult-remote/events:batch", headers=headers,
            json={"events": [{"eventId": "consult-event", "nodeId": "a", "type": "appserver.item/completed",
                "payload": {"attemptNumber": 999, "message": {"params": {"threadId": "private-thread",
                            "turnId": "private-turn", "item": {"type": "agentMessage", "text": "步骤进度"}}}}}]})
        self.assertEqual(response.status_code, 200)
        payload = self.store.list_events("consult-remote")[-1]["payload"]
        self.assertEqual(payload["attemptNumber"], 0)
        self.assertNotIn("private-turn", json.dumps(payload))
        self.assertNotIn("private-thread", json.dumps(payload))
        from workflow_consultation import ConsultationStore
        runtime = ConsultationStore(self.store).attempt("consult-remote", "a")
        self.assertEqual(runtime["cwd"], "/srv/work")
        self.assertEqual(runtime["model"], "test-model")

    def test_input_images_require_matching_supervisor_and_current_lease(self):
        lease = self._claim("images-a", "supervisor-a", "token-a")
        other_lease = self._claim("images-b", "supervisor-b", "token-b")
        path = "/internal/v1/workflows/images-a/nodes/a/input-images"
        self.assertEqual(self.client.post(path).status_code, 401)
        self.assertEqual(self.client.post(path, headers=self._auth("token-b", other_lease)).status_code, 403)
        self.assertEqual(self.client.post(path, headers=self._auth("token-a")).status_code, 409)
        response = self.client.post(path, headers=self._auth("token-a", lease))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"images": []})

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config = Path(self.directory.name, "agents.json")
        agents = {}
        for index, suffix in enumerate(("a", "b")):
            agents[f"supervisor-{suffix}"] = {
                "url": f"ws://127.0.0.1:{4500 + index}",
                "cwd": "/srv/work",
                "enabled": True,
                "capabilities": ["supervisor", "executor"],
                "capacity": 1,
                "orchestration_mode": "remote_sidecar",
                "sidecar_token_env": f"SIDECAR_TOKEN_{suffix.upper()}",
            }
        config.write_text(json.dumps({"agents": agents}), encoding="utf-8")
        self.tokens = {"SIDECAR_TOKEN_A": "token-a", "SIDECAR_TOKEN_B": "token-b"}
        self.environment = patch.dict(os.environ, self.tokens)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.app = fixture_app(
            db_path=Path(self.directory.name, "workflows.db"), config_path=config
        )
        self.client = TestClient(self.app)
        self.store = self.app.state.gateway.store
        self.started = datetime.now(UTC).isoformat()

    @staticmethod
    def _auth(token: str, lease: str | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token}"}
        if lease:
            headers["X-Workflow-Lease"] = lease
        return headers

    def _claim(self, workflow_id: str, supervisor_id: str, token: str, spec=None) -> str:
        heartbeat = self.client.post(
            "/internal/v1/sidecars/heartbeat",
            headers=self._auth(token),
            json={"instanceId": f"instance-{supervisor_id}", "startedAt": self.started},
        )
        self.assertEqual(heartbeat.status_code, 200)
        self.store.create_workflow(spec or remote_workflow(workflow_id, supervisor_id))
        self.store.claim_next_workflow(
            supervisor_id,
            sidecar_instance_id=f"instance-{supervisor_id}",
            lease_timeout_sec=20,
        )
        renewed = self.client.post(
            "/internal/v1/sidecars/heartbeat",
            headers=self._auth(token),
            json={"instanceId": f"instance-{supervisor_id}", "startedAt": self.started},
        )
        self.assertEqual(renewed.status_code, 200)
        return str(renewed.json()["lease"]["leaseToken"])

    def test_auth_observes_registration_and_token_changes_on_next_request(self):
        def status(token):
            return self.client.get("/internal/v1/workflows/missing", headers=self._auth(token)).status_code

        # 已通过认证的请求访问不存在的工作流返回 404，认证失败返回 401。
        self.assertEqual(status("token-a"), 404)
        os.environ["SIDECAR_TOKEN_B"] = "token-a"
        self.assertEqual(status("token-a"), 401)
        os.environ["SIDECAR_TOKEN_B"] = "new-b"
        self.assertEqual(status("token-b"), 401)
        self.assertEqual(status("new-b"), 404)

        path = Path(self.directory.name, "fixture.token")
        path.write_text("first", encoding="utf-8")
        with self.store._connect() as db:
            db.execute("""UPDATE registered_agents SET config=json_set(
                json_remove(config,'$.sidecar_token_env'),'$.sidecar_token_file',?)
                WHERE id='supervisor-a'""", (str(path),))
        self.assertEqual(status("token-a"), 401)
        self.assertEqual(status("first"), 404)
        path.write_text("other", encoding="utf-8")
        self.assertEqual(status("first"), 401)
        self.assertEqual(status("other"), 404)
        with self.store._connect() as db:
            db.execute("""UPDATE registered_agents SET config=json_set(config,'$.enabled',json('false'))
                WHERE id='supervisor-a'""")
            db.execute("UPDATE registered_agents SET deleted_at=? WHERE id='supervisor-b'", (utc_now(),))
        self.assertEqual(status("other"), 401)
        self.assertEqual(status("new-b"), 401)

    def test_auth_isolation_status_codes_and_sanitized_context(self) -> None:
        lease_a = self._claim("api-a", "supervisor-a", "token-a")
        self._claim("api-b", "supervisor-b", "token-b")

        self.assertEqual(
            self.client.get("/internal/v1/workflows/api-a").status_code, 401
        )
        self.assertEqual(
            self.client.get(
                "/internal/v1/workflows/api-b", headers=self._auth("token-a")
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                "/internal/v1/workflows/missing", headers=self._auth("token-a")
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/internal/v1/workflows/api-a/nodes/a/prepare",
                headers=self._auth("token-a"),
                json={"dispatchId": "prepare-a"},
            ).status_code,
            409,
        )

        prepared = self.client.post(
            "/internal/v1/workflows/api-a/nodes/a/prepare",
            headers=self._auth("token-a", lease_a),
            json={"dispatchId": "prepare-a"},
        )
        self.assertEqual(prepared.status_code, 200)
        attached = self.client.post(
            "/internal/v1/workflows/api-a/nodes/a/state",
            headers=self._auth("token-a", lease_a),
            json={
                "operation": "attach",
                "snapshot": {
                    "job_id": "job-secret",
                    "thread_id": "thread-secret",
                    "turn_id": "turn-secret",
                    "status": "running",
                },
            },
        )
        self.assertEqual(attached.status_code, 200)
        self.assertNotIn("threadId", attached.json())
        self.assertNotIn("turnId", attached.json())
        workflow = self.client.get(
            "/internal/v1/workflows/api-a", headers=self._auth("token-a")
        ).json()
        self.assertNotIn("supervisor", workflow)
        self.assertNotIn("assistant", workflow)
        self.assertNotIn("threadId", workflow["nodes"][0])

    def test_batch_resolves_each_node_and_turn_once_without_leaking_turn_ids(self):
        spec = remote_workflow("batch")
        spec["nodes"].append({"id": "b", "agentId": "supervisor-a", "prompt": "b", "dependsOn": ["a"]})
        lease = self._claim("batch", "supervisor-a", "token-a", spec)
        headers = self._auth("token-a", lease)
        path = "/internal/v1/workflows/batch/events:batch"
        with self.store._connect() as db:
            db.execute("""UPDATE workflow_nodes SET attempt_count=2, turn_id='current-turn'
                WHERE workflow_id='batch' AND node_id='a'""")
            db.execute("""INSERT INTO workflow_node_attempts
                (workflow_id,node_id,attempt_number,status,turn_id,archived_at)
                VALUES ('batch','a',1,'failed','old-turn',?)""", (utc_now(),))

        pairs = [('a', 'current-turn'), ('a', 'old-turn'), ('a', 'unknown-turn'), ('b', 'current-turn')]
        events = [{"eventId": str(i), "nodeId": node, "type": "appserver.item/completed",
                   "payload": {"attemptNumber": 999, "message": {"params": {"turnId": turn}}}}
                  for i, (node, turn) in enumerate(pairs * 16)]
        with patch.object(WorkflowStore, "_event_attempt", wraps=WorkflowStore._event_attempt) as lookup:
            response = self.client.post(path, headers=headers, json={"events": events})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(lookup.call_count, len(pairs))
        stored = self.store.list_events("batch")[-64:]
        self.assertEqual([e["sequence"] for e in stored], response.json()["sequences"])
        self.assertEqual([e["payload"].get("attemptNumber") for e in stored], [2, 1, None, None] * 16)
        self.assertNotIn("-turn", json.dumps(stored))

        # 上批未匹配的步骤后来绑定了轮次，下一批必须重新查；非法步骤不能造成部分写入。
        with self.store._connect() as db:
            db.execute("UPDATE workflow_nodes SET turn_id='current-turn' WHERE workflow_id='batch' AND node_id='b'")
        later = {**events[3], "eventId": "later"}
        invalid = {**later, "eventId": "bad", "nodeId": "missing"}
        rejected = self.client.post(path, headers=headers, json={"events": [later, invalid]})
        self.assertEqual(rejected.status_code, 404)
        self.assertEqual(self.store.list_events("batch")[-1], stored[-1])
        self.assertEqual(self.client.post(path, headers=headers, json={"events": [later]}).status_code, 200)
        self.assertEqual(self.store.list_events("batch")[-1]["payload"]["attemptNumber"], 0)

    def test_event_retry_and_stale_lease_conflict(self) -> None:
        lease = self._claim("api-events", "supervisor-a", "token-a")
        payload = {
            "events": [
                {
                    "eventId": "retry-1",
                    "nodeId": "a",
                    "source": "worker",
                    "type": "appserver.item/completed",
                    "payload": {
                        "ok": True,
                        "authorization": "Bearer secret",
                        "turn": {"id": "turn-secret", "status": "completed"},
                    },
                    "createdAt": utc_now(),
                }
            ]
        }
        path = "/internal/v1/workflows/api-events/events:batch"
        first = self.client.post(path, headers=self._auth("token-a", lease), json=payload)
        retried = self.client.post(path, headers=self._auth("token-a", lease), json=payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), retried.json())
        stored_payload = self.store.list_events("api-events")[-1]["payload"]
        self.assertNotIn("authorization", stored_payload)
        self.assertNotIn("id", stored_payload["turn"])

        with self.store._connect() as connection:
            connection.execute(
                "UPDATE supervisor_leases SET expires_at = ? WHERE workflow_id = ?",
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), "api-events"),
            )
        stale = self.client.post(path, headers=self._auth("token-a", lease), json=payload)
        self.assertEqual(stale.status_code, 409)


class InternalApiClientTests(unittest.TestCase):
    def test_lease_conflict_requires_authoritative_heartbeat(self):
        from workflow_runtime_client import InternalApiConflict, WorkflowLeaseUnavailable
        for next_lease, expected in [
            (None, WorkflowLeaseUnavailable),
            ({"workflowId": "next", "leaseToken": "next-token"}, WorkflowLeaseUnavailable),
            ({"workflowId": "old", "leaseToken": "current-token"}, InternalApiConflict),
        ]:
            with self.subTest(next_lease=next_lease):
                client = InternalApiClient("http://127.0.0.1:8080", "supervisor-a",
                    started_at=utc_now(), token_env="TEST_UNUSED_TOKEN")
                client.current_lease = {"workflowId": "old", "leaseToken": "old-token"}
                with patch.object(client, "_request", side_effect=[
                    InternalApiConflict("conflict"), {"lease": next_lease}
                ]) as request:
                    with self.assertRaises(expected):
                        client._lease_request("POST", "old", "/test", {})
                    self.assertEqual(request.call_count, 2)

    def test_missing_lease_and_heartbeat_failure_are_distinct(self):
        from workflow_runtime_client import WorkflowLeaseUnavailable
        client = InternalApiClient("http://127.0.0.1:8080", "supervisor-a",
            started_at=utc_now(), token_env="TEST_UNUSED_TOKEN")
        with patch.object(client, "_request", return_value={"lease": None}):
            with self.assertRaises(WorkflowLeaseUnavailable):
                client._lease_request("POST", "old", "/test", {})
        with patch.object(client, "_request", side_effect=RuntimeError("network unavailable")):
            with self.assertRaisesRegex(RuntimeError, "network unavailable") as raised:
                client._lease_request("POST", "old", "/test", {})
            self.assertNotIsInstance(raised.exception, WorkflowLeaseUnavailable)

    def test_expired_wait_release_uses_dispatch_node_without_public_pending_gate(self) -> None:
        client = InternalApiClient("http://127.0.0.1:8080", "supervisor-a",
            started_at=utc_now(), token_env="TEST_UNUSED_TOKEN")
        with patch.object(client, "get_workflow", return_value={"pendingAdvance": None}) as snapshot, patch.object(client, "_lease_request", return_value={"released": True}) as request:
            self.assertTrue(client.release_timed_out_advance("workflow", "gate", node_id="b"))
        snapshot.assert_not_called()
        request.assert_called_once_with("POST", "workflow", "/internal/v1/workflows/workflow/nodes/b/advance/release", {"gateId": "gate"})

    def test_token_resolution_and_constructor_validation(self) -> None:
        with patch.dict(os.environ, {"CENTRAL_TOKEN": "secret-value"}):
            self.assertEqual(
                resolve_token(token_env="CENTRAL_TOKEN", token_file=None),
                "secret-value",
            )
        with self.assertRaisesRegex(ValueError, "必须且只能"):
            InternalApiClient(
                "http://127.0.0.1:8080",
                "supervisor-a",
                started_at=datetime.now(UTC).isoformat(),
            )


class RemoteSidecarSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_remote_supervisor_fails_before_dispatch(self) -> None:
        class OfflineRemoteOrchestrator:
            def __init__(self) -> None:
                self.dispatched = False

            def list_agents(self):
                return [
                    {
                        "agent_id": "supervisor-a",
                        "cwd": "/srv/work",
                        "enabled": True,
                        "capabilities": ["supervisor", "executor"],
                        "supervisor_capacity": 1,
                        "orchestration_mode": "remote_sidecar",
                        "permission_profiles": ["read_only"],
                    }
                ]

            async def dispatch(self, **kwargs):
                self.dispatched = True
                raise AssertionError("离线远程主监督不应启动 app-server 会话。")

        with tempfile.TemporaryDirectory() as directory:
            store = FixtureWorkflowStore(Path(directory, "workflows.db"))
            orchestrator = OfflineRemoteOrchestrator()
            gateway = fixture_gateway(store, orchestrator)

            snapshot = await gateway.submit(remote_workflow("offline-submit"))

            self.assertEqual(snapshot["status"], "failed")
            self.assertIn("Sidecar", snapshot["error"])
            self.assertFalse(orchestrator.dispatched)
            self.assertFalse(store.has_supervisor_lease("offline-submit"))
            await gateway.event_batcher.close()


class RemoteEventBatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_batch_retries_with_the_same_event_id(self) -> None:
        store = InternalApiClient(
            "http://gateway.test:8080",
            "supervisor-a",
            token_env="TEST_SIDECAR_TOKEN",
            started_at=utc_now(),
        )
        batcher = AsyncEventBatcher(store, flush_interval=60)
        with patch.object(
            store,
            "_lease_request",
            side_effect=[RuntimeError("temporary failure"), {"sequences": [1]}],
        ) as request:
            await batcher.add(
                "retry-events",
                node_id="a",
                source="worker",
                event_type="appserver.turn/completed",
                payload={"ok": True},
            )
            with self.assertRaisesRegex(RuntimeError, "temporary"):
                await batcher.flush()
            await batcher.flush()
            await batcher.close()

        self.assertEqual(request.call_count, 2)
        first, retry = request.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(first.args[1], "retry-events")
        self.assertTrue(first.args[3]["events"][0]["eventId"])
        self.assertTrue(first.args[3]["events"][0]["createdAt"])


if __name__ == "__main__":
    unittest.main()
