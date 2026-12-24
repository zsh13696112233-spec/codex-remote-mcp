"""macOS 上启动正式 Java 服务前，仅正常停止本工程对应的旧实例。"""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import time

from start_test_environment import alive, listeners


SERVICES = Path(__file__).resolve().parents[1] / 'services'
ENTRIES = {
    8090: ('监控中心', SERVICES / 'workflow-console', 'com.codexflow.console.WorkflowConsoleApplication'),
    8091: ('配置中心', SERVICES / 'role-task-config-center', 'com.codexflow.configcenter.ConfigCenterApplication'),
}
PROFILE = '--spring.profiles.active=prod'


def matches_service(pid, port):
    _, module, main = ENTRIES[port]
    info = subprocess.run(
        ['lsof', '-nP', '-a', '-p', str(pid), '-d', 'cwd', '-Fpcun'],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    if not {'cjava', f'u{os.getuid()}', f'n{module}'}.issubset(info):
        return False
    # 命令行只用于核对入口和环境，不输出 JVM 参数。
    command = subprocess.run(
        ['ps', '-ww', '-p', str(pid), '-o', 'command='],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    args = command.split()[1:]
    # VS Code 可能用 @参数文件或显式类路径启动 Java。
    while args and args[0] != '-jar' and args[0].startswith(('-', '@')):
        if args[0].startswith(('-Dspring.profiles.active=', '-Dserver.port=')):
            return False
        args = args[2:] if args[0] in ('-cp', '-classpath', '--class-path') else args[1:]
    if args == [main, PROFILE]:
        return True
    if len(args) != 3 or args[0] != '-jar' or args[2] != PROFILE:
        return False
    jar = (module / args[1]).resolve()
    return jar.parent == module / 'target' and jar.match(f'{module.name}-*.jar')


def stop_previous(port):
    name = ENTRIES[port][0]
    if os.environ.get('SERVER_PORT', str(port)) != str(port):
        print(f'已自定义 SERVER_PORT，保留 {port} 上的服务。')
        return
    pids = listeners(port)
    if not pids:
        return
    if len(pids) != 1:
        raise RuntimeError(f'多个进程监听 {port}，请检查端口占用。')
    pid = next(iter(pids))
    if pid <= 1 or not matches_service(pid, port):
        raise RuntimeError(f'{port} 被 PID {pid} 占用，无法确认为本工程的正式{name}，已保留该进程。')
    if listeners(port) != {pid}:
        raise RuntimeError(f'检查期间 {port} 的监听进程发生变化，请重新启动。')
    print(f'正在停止旧{name} {port}（PID {pid}）…', flush=True)
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 30
    while alive(pid):
        if time.monotonic() >= deadline:
            raise RuntimeError(f'旧{name}在 30 秒内未退出，请检查日志，未强制结束。')
        time.sleep(0.2)
    if listeners(port):
        raise RuntimeError(f'旧{name}已退出，但 {port} 又被占用，请检查监听进程。')
    print(f'旧{name}已退出，{port} 已释放。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port', type=int, nargs='?', choices=ENTRIES, default=8091)
    args = parser.parse_args()
    try:
        stop_previous(args.port)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{ENTRIES[args.port][0]}启动前检查失败：{error}\n')
