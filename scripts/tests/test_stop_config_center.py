import os
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import stop_config_center as center


class ConfigCenterStopTests(unittest.TestCase):
    def test_recognizes_only_local_production_java_entries(self):
        _, module, main = center.ENTRIES[8091]
        jar = 'target/role-task-config-center-0.1.0.jar'
        cases = [
            (module, f'-jar {module / jar} {center.PROFILE}', True),
            (module, f'-jar {jar} {center.PROFILE}', True),
            (module, f'-agentlib:jdwp=transport=dt_socket @/tmp/java.args {main} {center.PROFILE}', True),
            (module, f'-cp target/classes {main} {center.PROFILE}', True),
            (module.parent, f'{main} {center.PROFILE}', False),
            (module, f'-jar /other/{jar} {center.PROFILE}', False),
            (module, f'-jar target/other.jar {center.PROFILE}', False),
            (module, f'other.App {main} {center.PROFILE}', False),
            (module, f'{main} --spring.profiles.active=dev', False),
            (module, f'-jar {jar}', False),
        ]
        for cwd, args, expected in cases:
            with self.subTest(args=args, cwd=cwd), patch.object(center.subprocess, 'run') as run:
                run.side_effect = [Mock(stdout=f'cjava\nu{os.getuid()}\nn{cwd}\n'),
                                   Mock(stdout=f'/jdk/bin/java {args}')]
                self.assertEqual(center.matches_service(42, 8091), expected)

    def test_console_rejects_config_center_and_uses_its_own_port(self):
        _, module, main = center.ENTRIES[8090]
        for entry, expected in [(main, True), ('-jar target/workflow-console-0.1.0.jar', True),
                                (center.ENTRIES[8091][2], False), ('-jar target/role-task-config-center-0.1.0.jar', False)]:
            with self.subTest(entry=entry), patch.object(center.subprocess, 'run') as run:
                run.side_effect = [Mock(stdout=f'cjava\nu{os.getuid()}\nn{module}\n'),
                                   Mock(stdout=f'java {entry} {center.PROFILE}')]
                self.assertEqual(center.matches_service(42, 8090), expected)
        self.listeners.side_effect = [{42}, {42}, set()]
        self.alive.return_value = False
        with patch.dict(os.environ, SERVER_PORT='8090'), patch.object(center, 'matches_service', return_value=True):
            center.stop_previous(8090)
        self.kill.assert_called_once_with(42, signal.SIGTERM)
        self.assertTrue(all(call.args == (8090,) for call in self.listeners.call_args_list))

    def setUp(self):
        env = patch.dict(os.environ, SERVER_PORT='8091')
        env.start()
        self.addCleanup(env.stop)
        for obj, name in [(center, 'listeners'), (center, 'alive'), (center.os, 'kill')]:
            stub = patch.object(obj, name)
            setattr(self, name, stub.start())
            self.addCleanup(stub.stop)

    def test_free_or_overridden_port_does_not_stop_anything(self):
        self.listeners.return_value = set()
        center.stop_previous(8091)
        with patch.dict(os.environ, SERVER_PORT='18091'):
            center.stop_previous(8091)
        self.listeners.assert_called_once_with(8091)
        self.kill.assert_not_called()

    def test_unknown_multiple_or_changed_listener_is_never_stopped(self):
        for scans, match in [([{42}], False), ([{42, 43}], True), ([{42}, {43}], True)]:
            with self.subTest(scans=scans), patch.object(center, 'matches_service', return_value=match):
                self.listeners.side_effect = scans
                with self.assertRaises(RuntimeError):
                    center.stop_previous(8091)
                self.kill.assert_not_called()

    @patch.object(center, 'matches_service', return_value=True)
    def test_waits_for_exit_and_rechecks_port(self, match):
        self.listeners.side_effect = [{42}, {42}, set()]
        self.alive.side_effect = [True, False]
        with patch.object(center.time, 'sleep') as sleep:
            center.stop_previous(8091)
        match.assert_called_once_with(42, 8091)
        self.kill.assert_called_once_with(42, signal.SIGTERM)
        sleep.assert_called_once()
        self.assertEqual(self.listeners.call_count, 3)
        self.assertTrue(all(call.args == (8091,) for call in self.listeners.call_args_list))

    def test_timeout_or_new_occupant_blocks_start_without_force(self):
        for timed_out in (True, False):
            with self.subTest(timed_out=timed_out), patch.object(center, 'matches_service', return_value=True), \
                    patch.object(center.time, 'monotonic', side_effect=[0, 31]):
                self.kill.reset_mock()
                self.listeners.side_effect = [{42}, {42}, {43}]
                self.alive.return_value = timed_out
                with self.assertRaisesRegex(RuntimeError, '30 秒' if timed_out else '又被占用'):
                    center.stop_previous(8091)
                self.kill.assert_called_once_with(42, signal.SIGTERM)
