"""在首个业务步骤前为已领取的机器准备运行入口。"""
import base64
import hashlib
import json
import secrets
import socket
from importlib.resources import files
from pathlib import PureWindowsPath
from urllib.parse import urlsplit, quote

from jira_runtime import JiraCommandError, DIRECTORY_SCRIPT, INIT_RUN_DIRECTORY, client_for, powershell
from project_profiles import frozen
from workflow_allocation import intranet_ip, profile_blocker
from workflow_jira import run_directory
from workflow_service_config import setting


def intake_url(base: str, workflow: str) -> str:
    try:
        parsed = urlsplit(base)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.port == 0
                or parsed.username is not None or any(c in base for c in '?#\\')
                or any(c.isspace() or ord(c) < 32 for c in base)):
            raise ValueError
        if parsed.scheme == 'http' and not intranet_ip(parsed.hostname):
            raise ValueError
    except ValueError:
        raise ValueError('请将 intake_gateway_url 配置为执行机可访问的内网 IP 的 HTTP 地址或 HTTPS 地址。') from None
    return base.rstrip('/') + '/internal/v1/intake/' + quote(workflow, safe='')


def local_intake_base(listener, agent_url):
    """向系统查询到执行机的内网路由，不发送数据，也不使用代理的地址。"""
    agent = urlsplit(agent_url)
    if not listener or not intranet_ip(agent.hostname):
        return ''
    family = socket.AF_INET6 if ':' in agent.hostname else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as route:
            route.connect((agent.hostname, agent.port or 80))
            local_ip = route.getsockname()[0]
    except OSError:
        raise ValueError('无法确定内网回写地址，请配置 intake_gateway_url。') from None
    host, port = listener
    wildcard = '::' if ':' in local_ip else '0.0.0.0'
    if not intranet_ip(local_ip) or host not in (local_ip, wildcard):
        return ''
    address = f'[{local_ip}]' if ':' in local_ip else local_ip
    return f'http://{address}:{port}'


def profile_context(store, spec):
    with store._connect() as db:
        row = db.execute('SELECT executor_id,cwd FROM workflow_allocations WHERE workflow_id=?',
                         (spec['workflowId'],)).fetchone()
        profile = frozen(db, spec['projectProfile']['revision'], spec['groupId'])
        binding = spec.get('jiraReservation')
        details = None
        if binding:
            from jira_pool import intake_candidate
            details = db.execute('SELECT id,details_json FROM jira_pool_items WHERE reservation_id=?',
                                 (binding['reservationId'],)).fetchone()
            if not details:
                raise ValueError('缺少本轮工单分类记录。')
            if not spec.get('jiraRetryOf') and not intake_candidate(db, details['id'], 'consumed'):
                raise InvalidCandidate('工单分类已变化，本轮停止派发。')
            details = json.loads(details['details_json'])
        return row['executor_id'], row['cwd'], dict(profile), details


def record_delivery(store, workflow, executor, launcher, capability):
    from workflow_resources import prepare_execution
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute("""SELECT 1 FROM workflows w JOIN workflow_machine_claims m USING(workflow_id)
                WHERE w.workflow_id=? AND w.status='running' AND m.agent_id=?""", (workflow, executor)).fetchone():
            raise RuntimeError('本轮已停止或执行机占用已变化。')
        prepare_execution(db, workflow, 'project_delivery', executor)
        db.execute("""INSERT INTO project_runtime(workflow_id,executor_id,launcher,capability_hash)
            VALUES(?,?,?,?) ON CONFLICT(workflow_id) DO UPDATE SET capability_hash=excluded.capability_hash""",
            (workflow, executor, launcher, hashlib.sha256(capability.encode()).hexdigest()))


def retry_candidate(store, spec, invalid):
    """只有仍属于原分类且未被后来采集替换的候选可恢复或撤下。"""
    if spec.get('jiraReservation') is None:
        return
    with store._connect() as db:
        update_candidate(db, spec, invalid)


def update_candidate(db, spec, invalid):
    from jira_pool import intake_candidate
    binding = spec['jiraReservation']
    item = db.execute("""SELECT p.id FROM jira_pool_items p JOIN jira_issue_claims c USING(server_key,issue_key)
        WHERE p.reservation_id=? AND c.workflow_id=?""", (binding['reservationId'], spec['workflowId'])).fetchone()
    candidate = intake_candidate(db, item['id'], 'consumed') if item else None
    if candidate:
        db.execute('UPDATE jira_pool_items SET state=? WHERE id=?',
                   ('invalid' if invalid else 'pending', candidate['id']))



class InvalidCandidate(ValueError):
    pass


CHECK_WORKSPACE = r"""
$ErrorActionPreference = 'Stop'
$work = (Get-Location).ProviderPath
$probe = Join-Path $work ([guid]::NewGuid().ToString())
$stream = [IO.FileStream]::new($probe,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None,4096,[IO.FileOptions]::DeleteOnClose)
$stream.Dispose()
"""


async def check_standard_directory(gateway, spec):
    cwd = spec['projectProfile']['workingDirectory']
    if not cwd:
        return
    with gateway.store._connect() as db:
        executor = db.execute('SELECT executor_id FROM workflow_allocations WHERE workflow_id=?',
                              (spec['workflowId'],)).fetchone()[0]
    orchestrator = gateway.orchestrator
    agent = orchestrator.get_agent(executor)
    if not agent.allow_write or (not agent.allow_cwd_override and agent.cwd != cwd):
        raise PermissionError('执行机未授权在资料指定的工程目录写入。')
    client = orchestrator._client_factory(agent.url, token=orchestrator._resolve_agent_token(agent),
                                          request_timeout_sec=40)
    policy = {'type': 'workspaceWrite', 'writableRoots': [cwd], 'networkAccess': False,
              'excludeTmpdirEnvVar': True, 'excludeSlashTmp': True}
    async with client:
        try:
            actual = await powershell(client, CHECK_WORKSPACE + 'Write-Output $work', cwd, sandbox_policy=policy)
        except JiraCommandError:
            raise ValueError('执行机工程目录不存在或无法写入。') from None
        if PureWindowsPath(actual) != PureWindowsPath(cwd):
            raise ValueError('执行机实际工作目录与项目资料不符。')


async def prepare(gateway, spec):
    import asyncio
    if spec['projectProfile']['mode'] == 'standard':
        await check_standard_directory(gateway, spec)
        return
    workflow = spec['workflowId']
    with gateway.store._connect() as db:
        if db.execute('SELECT 1 FROM project_runtime WHERE workflow_id=? AND ready=1 AND cleaned=0', (workflow,)).fetchone():
            return
    executor, cwd, profile, details = await asyncio.to_thread(profile_context, gateway.store, spec)
    agent = gateway.orchestrator.get_agent(executor)
    collector = spec['projectProfile']['mode'] == 'collector'
    key = spec.get('jiraReservation', {}).get('issueKey')
    blocker = profile_blocker(agent, spec['projectProfile'])
    if blocker:
        raise ValueError(blocker)
    if not gateway.orchestrator._resolve_agent_token(agent):
        raise ValueError('Jira 任务需要已认证的执行机连接。')
    capability = secrets.token_urlsafe(32)
    base = setting('intake_gateway_url', '') or local_intake_base(gateway.listen_address, agent.url)
    secret = {'server': profile['server'], 'username': profile['username'], 'token': profile['token'],
              'collector': collector, 'issueKey': key, 'capability': capability, 'intake': intake_url(base, workflow)}
    script = files('project_scripts').joinpath('jira.ps1').read_bytes()
    init = r"""
$work = (Get-Location).ProviderPath
Check-Path $work
if ($target.StartsWith(($work.TrimEnd('\')+'\'),[StringComparison]::OrdinalIgnoreCase) -or
    $work.StartsWith(($root.TrimEnd('\')+'\'),[StringComparison]::OrdinalIgnoreCase) -or $work -eq $root) { throw 'workspace overlaps credentials' }
""" + CHECK_WORKSPACE + INIT_RUN_DIRECTORY + 'Write-Output $target'
    prefix = "$runId='" + run_directory(workflow) + "'\n" + DIRECTORY_SCRIPT
    async with client_for(gateway.orchestrator, agent, cwd) as client:
        directory = PureWindowsPath(await powershell(client, prefix + init, cwd))
        if (not directory.is_absolute() or '..' in directory.parts or
                directory.name != run_directory(workflow) or directory.parent.name != 'CodexFlowJira'):
            raise ValueError('运行入口目录无效。')
        launcher = str(directory/'jira.ps1')
        await asyncio.to_thread(record_delivery, gateway.store, workflow, executor, launcher, capability)
        try:
            for name, data in [('jira.ps1', script), ('account.json', json.dumps(secret).encode())]:
                await client.request('fs/writeFile', {'path': str(directory/name), 'dataBase64': base64.b64encode(data).decode()})
        except Exception:
            raise RuntimeError('项目入口传输未确认，执行机须核实并清理。') from None
        stopped = {'status': 'completed', 'execution_stopped': True}
        try:
            result = await powershell(client, prefix + """
$a=Get-Content -LiteralPath (Join-Path $target 'account.json') -Raw | ConvertFrom-Json
$h=@{Authorization='Bearer '+$a.token}
$me=Invoke-RestMethod -Uri ($a.server+'/rest/api/2/myself') -Headers $h -MaximumRedirection 0 -TimeoutSec 10
if ($me.name -cne $a.username) { Write-Output 'IDENTITY'; exit 0 }
if ($a.issueKey) {
  $issue=Invoke-RestMethod -Uri ($a.server+'/rest/api/2/issue/'+$a.issueKey+'?fields=status,issuetype') -Headers $h -MaximumRedirection 0 -TimeoutSec 10
  if (!$issue.fields.status.name -or !$issue.fields.issuetype.name) { throw 'fields' }
  Write-Output (ConvertTo-Json -Compress @($issue.fields.status.name,$issue.fields.issuetype.name))
} else { Write-Output 'OK' }
""", cwd)
        except JiraCommandError:
            await asyncio.to_thread(gateway.store.observe_resource_execution, workflow, 'project_delivery', stopped)
            raise ValueError('执行机无法读取 Jira 账号或固定工单，请检查权限和连接。') from None
        await asyncio.to_thread(gateway.store.observe_resource_execution, workflow, 'project_delivery', stopped)
        if result == 'IDENTITY':
            raise ValueError('项目资料中的账号与 Jira 登录身份不一致。')
        if details and json.loads(result) != [details['jiraStatus']['name'], details['issueType']]:
            raise InvalidCandidate('工单状态或类型已变化，本轮不再派发，等待重新分类。')
        if collector and result != 'OK':
            raise ValueError('采集账号核验失败。')
        if not collector:
            await asyncio.to_thread(gateway.store.jira_update, workflow, 'stage', {'launcherPath': launcher, 'accountSource': 'transferred'})
            await asyncio.to_thread(gateway.store.jira_update, workflow, 'ready', {'launcherPath': launcher})
        with gateway.store._connect() as db:
            db.execute('UPDATE project_runtime SET ready=1 WHERE workflow_id=?', (workflow,))
