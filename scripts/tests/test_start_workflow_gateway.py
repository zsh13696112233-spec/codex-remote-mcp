import fcntl
import signal
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import start_workflow_gateway as gateway


class GatewayEnvironmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        checkout = Path(directory.name).resolve() / 'project'
        self.prod = gateway.select_environment('prod', checkout)
        self.dev = gateway.select_environment('dev', checkout)
        self.assertEqual(self.dev.root, checkout.with_name('project-dev'))
        self.assertEqual(gateway.select_environment('prod', self.dev.root), self.prod)
        self.prod.python.parent.mkdir(parents=True)
        self.prod.python.symlink_to(sys.executable)
        for env in (self.prod, self.dev):
            env.entry.parent.mkdir(parents=True)
            env.entry.touch()
            env.log.parent.mkdir()

    def test_interpreter_and_commands_follow_the_selected_folder(self):
        for env, port in [(self.prod, 8080), (self.dev, 18080)]:
            with self.subTest(port=port):
                process = Mock(pid=42)
                process.poll.return_value = None
                with patch.object(gateway.subprocess, 'Popen', return_value=process) as start, patch.object(
                    gateway, 'listeners', side_effect=[set(), {42}]
                ) as listeners, patch.object(gateway, 'ready', return_value=True) as ready:
                    gateway.manage('start', env)
                self.assertEqual(start.call_args.args[0], [
                    str(self.prod.python), str(env.entry), '--host', '0.0.0.0', '--port', str(port)])
                self.assertEqual(start.call_args.kwargs['cwd'], env.root)
                self.assertTrue(all(call.args == (port,) for call in listeners.call_args_list))
                ready.assert_called_once_with(port)
        self.assertEqual((self.dev.root / '.runtime/run/gateway.pid').read_text(), '42\n')
        python = self.dev.root / '.venv/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        self.assertEqual(gateway.select_environment('dev', self.prod.root).python, python)

    def test_restart_only_recognizes_the_selected_entry_and_port(self):
        executable = '/opt/python/Python'
        for env, other in [(self.prod, self.dev), (self.dev, self.prod)]:
            cases = [
                (f'-u {env.entry} --host 0.0.0.0 --port {env.port}', True),
                (f'{env.entry} --port {env.port}', True),
                (f'{other.entry} --port {env.port}', False),
                (f'{env.entry} --port {other.port}', False),
                (f'-u {env.entry} --db another.db', False),
                (f'-u {env.entry} --host 127.0.0.1', False),
            ]
            for arguments, expected in cases:
                with self.subTest(arguments=arguments), patch.object(gateway.subprocess, 'run') as ps:
                    ps.side_effect = [Mock(stdout=executable), Mock(stdout=f'{executable} {arguments}')]
                    self.assertEqual(gateway.is_gateway(123, env), expected)

    def test_database_must_be_unambiguous(self):
        files = 'n/tmp/a.db\nn/tmp/a.db-wal\nn/tmp/a.db-shm\n'
        with patch.object(gateway.subprocess, 'run') as lsof:
            lsof.return_value.stdout = files
            self.assertEqual(gateway.running_database(42), Path('/tmp/a.db'))
            for output in ('', 'n/tmp/a.db\n', files + files.replace('a.db', 'b.db')):
                lsof.return_value.stdout = output
                with self.assertRaisesRegex(RuntimeError, '运行库'):
                    gateway.running_database(42)

    def test_restart_checks_live_database_and_only_stops_idle_gateway(self):
        path = self.prod.root / 'state.db'
        db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(db.close)
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE workflows(workflow_id TEXT, status TEXT);
            CREATE TABLE workflow_machine_claims(workflow_id TEXT);
            INSERT INTO workflows VALUES ('one','queued'),('two','running'),('three','cancelling'),
                                         ('four','completed'),('five','failed'),('six','cancelled');
            INSERT INTO workflow_machine_claims VALUES ('five');
        """)
        with patch.object(gateway, 'listeners', return_value={42}) as ports, \
                patch.object(gateway, 'is_gateway', return_value=True), \
                patch.object(gateway, 'ready', return_value=True), \
                patch.object(gateway, 'running_database', return_value=path), \
                patch.object(gateway.os, 'kill') as kill, patch.object(gateway, 'alive', return_value=False):
            gateway.manage('start', self.prod)
            with self.assertRaisesRegex(RuntimeError, '4 个工作流'):
                gateway.manage('restart', self.prod)
            db.execute("UPDATE workflows SET status='completed'")
            with self.assertRaisesRegex(RuntimeError, '1 个工作流'):
                gateway.manage('restart', self.prod)
            db.execute("DELETE FROM workflow_machine_claims")
            with Path(str(path) + '.restart.lock').open('a') as submit:
                fcntl.flock(submit, fcntl.LOCK_SH)
                with self.assertRaisesRegex(RuntimeError, '接收新工作流'):
                    gateway.manage('restart', self.prod)
            ports.side_effect = [{42}, {43}]
            with self.assertRaisesRegex(RuntimeError, '发生变化'):
                gateway.manage('restart', self.prod)
            kill.assert_not_called()
            ports.side_effect = [{42}, {42}, set(), {43}]
            process = Mock(pid=43)
            process.poll.return_value = None
            with patch.object(gateway.subprocess, 'Popen', return_value=process) as launch:
                gateway.manage('restart', self.prod)
            kill.assert_called_once_with(42, signal.SIGTERM)
            launch.assert_called_once()

    def test_missing_database_or_wrong_process_never_signalled(self):
        missing = self.prod.root / 'missing.db'
        with patch.object(gateway, 'listeners', return_value={42}), \
                patch.object(gateway, 'is_gateway', side_effect=[False, True, True]), \
                patch.object(gateway, 'ready', return_value=True), \
                patch.object(gateway, 'running_database', return_value=missing), \
                patch.object(gateway.os, 'kill') as kill:
            with self.assertRaisesRegex(RuntimeError, '占用'):
                gateway.manage('restart', self.prod)
            with self.assertRaisesRegex(RuntimeError, '无法确认网关任务状态'):
                gateway.manage('restart', self.prod)
            self.assertFalse(missing.exists())
            kill.assert_not_called()
