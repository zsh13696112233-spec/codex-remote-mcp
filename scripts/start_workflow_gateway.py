"""在 macOS 上后台启动或正常重启正式或开发环境的工作流网关。"""
import argparse
from contextlib import closing
from dataclasses import dataclass
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import time

from start_test_environment import alive, listeners


ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = Path('services/python-workflow/src/workflow_gateway.py')


@dataclass(frozen=True)
class GatewayEnvironment:
    root: Path
    python: Path
    port: int

    @property
    def entry(self):
        return self.root / ENTRY_PATH

    @property
    def log(self):
        name = 'gateway.log' if self.port == 18080 else 'workflow-gateway-8080.log'
        return self.root / 'logs' / name


def select_environment(profile, checkout):
    prod = checkout.with_name(checkout.name.removesuffix('-dev'))
    if profile == 'prod':
        return GatewayEnvironment(prod, prod / '.venv/bin/python', 8080)
    dev = prod.with_name(prod.name + '-dev')
    python = dev / '.venv/bin/python'
    if not python.is_file():
        python = prod / '.venv/bin/python'
    return GatewayEnvironment(dev, python, 18080)


def is_gateway(pid, env):
    # 只接受 Python 直接启动本仓库入口的形式。ps 输出仅用于匹配，不展示进程参数。
    def ps(field):
        return subprocess.run(['ps', '-ww', '-p', str(pid), '-o', field + '='],
                              capture_output=True, text=True, check=True).stdout.strip()

    executable = ps('comm')
    if not re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', Path(executable).name, re.I):
        return False
    command = ps('command')
    for prefix in (str(env.python), executable, command.partition(' ')[0]):
        if (re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', Path(prefix).name, re.I)
                and command.startswith(prefix + ' ')):
            arguments = command[len(prefix):].strip()
            break
    else:
        return False

    # Python 的 -u 只关闭输出缓冲，不改变网关入口、监听地址或数据库。
    arguments = arguments.removeprefix('-u ').lstrip()
    # 保留自定义 --db 或监听地址的手动实例，避免重启时切换数据库或扩大监听范围。
    match = re.fullmatch(r'(.+?\.py)((?: --(?:host 0\.0\.0\.0|port ' + str(env.port) + r'))*)', arguments)
    if not match:
        return False
    entry = Path(match[1])
    if not entry.is_absolute():
        cwd = subprocess.check_output(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn'], text=True)
        directory = next((line[1:] for line in cwd.splitlines() if line.startswith('n')), None)
        if not directory:
            return False
        entry = Path(directory) / entry
    return entry.is_file() and entry.resolve() == env.entry


def ready(port):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        conn.request('GET', '/readyz')
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read()) == {'ready': True}
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        conn.close()


def running_database(pid):
    # 网关生命周期内保持 WAL 连接。以在用库为准，避免配置修改后检查到另一个库。
    result = subprocess.run(['lsof', '-nP', '-p', str(pid), '-Fn'],
                            capture_output=True, text=True, check=True)
    files = {line[1:] for line in result.stdout.splitlines() if line.startswith('n/')}
    databases = {name[:-4] for name in files if name.endswith('-wal')
                 and name[:-4] in files and name[:-4] + '-shm' in files}
    if len(databases) != 1:
        raise RuntimeError('无法唯一确认网关正在使用的运行库，已保留原进程。')
    return Path(databases.pop())


def require_idle(database):
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            count = db.execute("""SELECT count(*) FROM workflows w
                WHERE w.status NOT IN ('completed','failed','cancelled')
                OR EXISTS (SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=w.workflow_id)
                """).fetchone()[0]
    except sqlite3.Error as error:
        raise RuntimeError('无法确认网关任务状态，已保留原进程。') from error
    if count:
        raise RuntimeError(f'还有 {count} 个工作流未结束或资源未释放，已取消重启，请稍后重试。')


def stop_idle_gateway(pid, env):
    if not ready(env.port):
        raise RuntimeError('已有网关尚未就绪，无法确认任务状态，已保留原进程。')
    database = running_database(pid)
    # 与网关的工作流提交共用锁，检查空闲后至退出期间不再接受新工作流。
    with Path(str(database) + '.restart.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('网关正在接收新工作流，已取消重启。') from None
        if listeners(env.port) != {pid} or not is_gateway(pid, env):
            raise RuntimeError('检查期间网关监听进程发生变化，已取消重启。')
        require_idle(database)
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 30
        while alive(pid):
            if time.monotonic() >= deadline:
                raise RuntimeError('已请求正常停止，但原进程在 30 秒内没有退出，请检查日志。')
            time.sleep(0.2)
    if listeners(env.port):
        raise RuntimeError(f'原网关已退出，但端口 {env.port} 又被占用，请检查监听进程。')


def manage(action, env):
    if not os.access(env.python, os.X_OK):
        raise RuntimeError(f'缺少可执行的网关解释器：{env.python}')
    pids = listeners(env.port)
    if pids:
        if len(pids) != 1:
            raise RuntimeError(f'多个进程正在监听端口 {env.port}，无法确定网关。')
        pid = next(iter(pids))
        if pid <= 1 or not is_gateway(pid, env):
            raise RuntimeError(f'端口 {env.port} 已被占用，无法确认为所选环境的网关，已保留原进程。')
        if action == 'start':
            if not ready(env.port):
                raise RuntimeError('已有网关尚未就绪，请检查原启动终端或日志。')
            print(f'{env.port} 网关已在运行，PID {pid}。')
            return
        stop_idle_gateway(pid, env)

    if env.port == 18080:
        # 沿用旧测试环境脚本的进程记录，保留其 stop/status 入口。
        pid_file = env.root / '.runtime/run/gateway.pid'
        pid_file.parent.mkdir(parents=True, exist_ok=True)
    with env.log.open('ab') as output:
        process = subprocess.Popen([str(env.python), str(env.entry), '--host', '0.0.0.0', '--port', str(env.port)],
                                   cwd=env.root, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + 60
    while process.poll() is None:
        if ready(env.port) and listeners(env.port) == {process.pid}:
            if env.port == 18080:
                pid_file.write_text(f'{process.pid}\n')
            print(f'网关已就绪，PID {process.pid}，http://127.0.0.1:{env.port}/readyz\n日志：{env.log}')
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f'网关进程 {process.pid} 仍在运行，60 秒内未就绪，请查看 {env.log}')
        time.sleep(0.2)
    raise RuntimeError(f'网关启动失败，退出码 {process.returncode}，请查看 {env.log}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='start', choices=('start', 'restart'))
    parser.add_argument('--env', choices=('prod', 'dev'), default='prod', help='正式 8080（默认）或开发 18080')
    args = parser.parse_args()
    env = select_environment(args.env, ROOT)
    try:
        if not env.entry.is_file():
            raise RuntimeError(f'找不到所选环境的网关入口：{env.entry}')
        env.log.parent.mkdir(parents=True, exist_ok=True)
        with (env.log.parent / f'workflow-gateway-{env.port}.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('另一条启动或重启命令正在执行。') from None
            manage(args.action, env)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'操作失败：{error}\n')


if __name__ == '__main__':
    main()
