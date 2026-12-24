import contextlib
import asyncio
import io
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from workflow_gateway import create_app, main


class GatewayStartupTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin', '仅 macOS 的本机重启保护')
    def test_restart_and_workflow_submission_exclude_each_other(self):
        import fcntl
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory, \
                patch("workflow_service_config.SERVICE_CONFIG_PATH", Path(directory, "config.json")):
            app = create_app(db_path=Path(directory, "workflow.db"))
            gateway = app.state.gateway
            with Path(str(gateway.store.path) + '.restart.lock').open('a') as lock:
                async def submit(payload):
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return {"workflowId": "demo"}

                with patch.object(gateway, 'submit', side_effect=submit) as mocked, TestClient(app) as client:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertEqual(client.post('/workflows', json={}).status_code, 503)
                    mocked.assert_not_called()
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    self.assertEqual(client.post('/workflows', json={}).status_code, 202)
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_idle_gateway_keeps_wal_open_without_holding_a_transaction(self):
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory, \
                patch("workflow_service_config.SERVICE_CONFIG_PATH", Path(directory, "config.json")):
            app = create_app(db_path=Path(directory, "workflow.db"))
            gateway = app.state.gateway
            wal = Path(directory, "workflow.db-wal")
            with gateway.store._connect() as db:
                db.execute("""INSERT INTO document_chat_messages
                    (workflow_id,document_id,message_id,text,state)
                    VALUES ('demo','doc','msg','test','running')""")
            # 暂停后台轮询，确保业务连接全部关掉后仍能复用 WAL。
            with patch.object(gateway, "start"), TestClient(app):
                with gateway.store._connect() as db:
                    state = db.execute("SELECT state FROM document_chat_messages").fetchone()[0]
                    self.assertEqual(state, "uncertain")
                    db.execute("UPDATE document_chat_messages SET reply='done'")
                self.assertTrue(wal.exists())
                with gateway.store._connect() as db:
                    self.assertEqual(tuple(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()), (0, 0, 0))
            self.assertFalse(wal.exists())
            with gateway.store._connect() as db:
                self.assertEqual(db.execute("SELECT reply FROM document_chat_messages").fetchone()[0], "done")

    def test_gateway_releases_wal_on_startup_failure(self):
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory, \
                patch("workflow_service_config.SERVICE_CONFIG_PATH", Path(directory, "config.json")):
            app = create_app(db_path=Path(directory, "workflow.db"))
            with patch.object(app.state.gateway, "start", side_effect=RuntimeError("startup failed")):
                with self.assertRaisesRegex(RuntimeError, "startup failed"), TestClient(app):
                    self.fail("启动失败时不应提供服务")
            self.assertFalse(Path(directory, "workflow.db-wal").exists())

    def test_startup_timings_and_first_ready_probe(self):
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory, \
                patch("workflow_service_config.SERVICE_CONFIG_PATH", Path(directory, "config.json")), \
                self.assertLogs("uvicorn.error", level="INFO") as logs:
            app = create_app(db_path=Path(directory, "workflow.db"))
            with TestClient(app) as client:
                for _ in range(2):
                    response = client.get("/readyz")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"ready": True})
        messages = [record.getMessage() for record in logs.records]
        for phase in ("网关运行库初始化耗时", "网关启动完成，运行恢复耗时", "网关首次响应 /readyz"):
            self.assertEqual(sum(message.startswith(phase) for message in messages), 1)

    def test_open_event_stream_does_not_block_application_shutdown(self):
        import uvicorn
        from starlette.applications import Starlette
        from starlette.responses import StreamingResponse
        from starlette.routing import Route

        events = []
        server = None
        client_task = None
        server_class = uvicorn.Server

        async def stream(request):
            async def generate():
                try:
                    yield ': keep-alive\n\n'
                    await asyncio.Event().wait()
                finally:
                    events.append('stream_closed')
            return StreamingResponse(generate(), media_type='text/event-stream')

        async def connect():
            while not server.started:
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            try:
                writer.write(b'GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n')
                await writer.drain()
                await reader.readuntil(b': keep-alive')
                server.should_exit = True
                await asyncio.wait_for(reader.read(), timeout=5)
            finally:
                writer.close()
                await writer.wait_closed()

        @contextlib.asynccontextmanager
        async def lifespan(app):
            nonlocal client_task
            client_task = asyncio.create_task(connect())
            yield
            await client_task
            events.append('stopped')

        def build_server(config):
            nonlocal server
            self.assertEqual(config.timeout_graceful_shutdown, 10)
            config.timeout_graceful_shutdown = 0.1
            server = server_class(config)
            return server

        with patch('sys.argv', ['gateway', '--host', '127.0.0.1', '--port', '0']), \
                patch('workflow_gateway.create_app', return_value=Starlette(
                    routes=[Route('/events', stream)], lifespan=lifespan)), \
                patch('workflow_gateway.uvicorn.Server', side_effect=build_server):
            main()
        self.assertEqual(events, ['stream_closed', 'stopped'])
        self.assertTrue(client_task.done())
        client_task.result()

    def test_duplicate_cli_exits_before_creating_database(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            database = Path(directory, 'unused', 'workflow.db')
            script = Path(__file__).resolve().parents[1] / 'src' / 'workflow_gateway.py'
            result = subprocess.run(
                [sys.executable, str(script), '--host', '127.0.0.1', '--port', str(port), '--db', str(database)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(f'端口 {port} 已被占用', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            self.assertFalse(database.parent.exists())
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                pass

    def test_port_is_reserved_before_factory_and_closed_after_server(self):
        listeners = []
        application = object()

        def server(config):
            def run(*, sockets):
                listener = sockets[0]
                listeners.append(listener)
                with socket.create_connection(listener.getsockname(), timeout=1):
                    pass
                factory.assert_not_called()
                self.assertIs(config.app(), application)
                factory.assert_called_once_with(db_path='chosen.db', listen_address=listener.getsockname())
            return SimpleNamespace(run=run, started=True)

        with patch('sys.argv', ['gateway', '--host', '127.0.0.1', '--port', '0', '--db', 'chosen.db']), \
                patch('workflow_gateway.create_app', return_value=application) as factory, \
                patch('workflow_gateway.uvicorn.Server', side_effect=server):
            main()
        self.assertEqual(len(listeners), 1)
        self.assertEqual(listeners[0].fileno(), -1)

    def test_failed_application_start_is_nonzero_and_releases_port(self):
        listeners = []

        def server(config):
            def run(*, sockets):
                listeners.extend(sockets)
            return SimpleNamespace(run=run, started=False)

        with patch('sys.argv', ['gateway', '--host', '127.0.0.1', '--port', '0']), \
                patch('workflow_gateway.uvicorn.Server', side_effect=server):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 3)
        self.assertEqual(listeners[0].fileno(), -1)

    def test_real_server_uses_prebound_socket_and_closes_lifespan(self):
        import uvicorn
        from starlette.applications import Starlette

        events = []
        server = None
        server_class = uvicorn.Server

        @contextlib.asynccontextmanager
        async def lifespan(app):
            events.append('started')
            server.should_exit = True
            yield
            events.append('stopped')

        def build_server(config):
            nonlocal server
            server = server_class(config)
            return server

        with patch('sys.argv', ['gateway', '--host', '127.0.0.1', '--port', '0']), \
                patch('workflow_gateway.create_app', return_value=Starlette(lifespan=lifespan)) as factory, \
                patch('workflow_gateway.uvicorn.Server', side_effect=build_server):
            main()
        factory.assert_called_once()
        self.assertEqual(events, ['started', 'stopped'])
        self.assertTrue(server.started)

    def test_unavailable_address_does_not_initialize_application(self):
        with patch('sys.argv', ['gateway', '--host', '127.0.0.1']), \
                patch('workflow_gateway.socket.socket') as sock, \
                patch('workflow_gateway.create_app') as factory, \
                contextlib.redirect_stderr(io.StringIO()) as output:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError('unavailable')
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn('无法绑定监听地址', output.getvalue())
        factory.assert_not_called()
