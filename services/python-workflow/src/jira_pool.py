"""运行创建前的 Jira 采集、待办及预约。凭据仅由中央账号管理读取。"""
import asyncio
import json
import logging
import sqlite3
from collections import defaultdict
import uuid

from workflow_database import database_call
from workflow_jira import ISSUE_KEY, server_key, normalize_config


def initialize(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS jira_execution_history (
      workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id),server_key TEXT NOT NULL,
      issue_key TEXT NOT NULL,started_at TEXT NOT NULL,previous_workflow_id TEXT,reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS jira_collections (
      request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, group_id TEXT NOT NULL,
      name TEXT NOT NULL, source TEXT NOT NULL, config_json TEXT NOT NULL,
      state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
      finished_at TEXT, agent_id TEXT, server_key TEXT, account_id TEXT,
      account_alias TEXT, count INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS jira_pool_items (
      id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL REFERENCES jira_collections(request_id),
      server_key TEXT NOT NULL, issue_key TEXT NOT NULL, title TEXT NOT NULL,
      state TEXT NOT NULL DEFAULT 'pending', reservation_id TEXT UNIQUE, workflow_id TEXT,
      UNIQUE(request_id,issue_key)
    );
    CREATE INDEX IF NOT EXISTS idx_jira_collection_poll ON jira_collections(source,task_id,created_at);
    CREATE INDEX IF NOT EXISTS idx_jira_pool_issue ON jira_pool_items(server_key,issue_key,state);
    ''')

    db.execute('BEGIN IMMEDIATE')
    if 'poll_batch_id' not in {r[1] for r in db.execute('PRAGMA table_info(jira_collections)')}:
        db.execute('ALTER TABLE jira_collections ADD COLUMN poll_batch_id TEXT')
    db.execute("""CREATE INDEX IF NOT EXISTS idx_jira_account_poll_batch ON jira_collections(poll_batch_id,request_id,group_id)
                  WHERE poll_batch_id IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_jira_poll_waiting ON jira_collections(created_at)
                  WHERE source='poll' AND state='waiting'""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_jira_poll_collecting ON jira_collections(request_id)
                  WHERE source='poll' AND state='collecting'""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_jira_pending_request ON jira_pool_items(request_id)
                  WHERE state='pending'""")
    if 'people_json' not in {r[1] for r in db.execute('PRAGMA table_info(jira_pool_items)')}:
        db.execute('ALTER TABLE jira_pool_items ADD COLUMN people_json TEXT')
    if 'candidate_queued_at' not in {r[1] for r in db.execute('PRAGMA table_info(jira_pool_items)')}:
        db.execute('ALTER TABLE jira_pool_items ADD COLUMN candidate_queued_at TEXT')
    columns = {r[1] for r in db.execute('PRAGMA table_info(jira_pool_items)')}
    for column in ('details_json', 'details_checked_at'):
        if column not in columns:
            db.execute(f'ALTER TABLE jira_pool_items ADD COLUMN {column} TEXT')
    db.commit()
    from jira_sop import initialize as initialize_sop
    initialize_sop(db)
    db.commit()

def validate_people(value):
    from datetime import datetime
    if not isinstance(value, dict) or set(value) != {'developers', 'developerStatus', 'assignee', 'assigneeStatus', 'collectedAt'}:
        raise ValueError('人员展示信息格式无效。')
    names = value['developers']
    if (not isinstance(names, list) or len(names) > 100
            or any(not isinstance(n, str) or not n.strip() or len(n) > 160 for n in names)
            or not isinstance(value['assignee'], str) or len(value['assignee']) > 160
            or value['developerStatus'] not in ('resolved', 'empty', 'unavailable')
            or value['assigneeStatus'] not in ('resolved', 'unavailable')
            or (value['developerStatus'] == 'resolved') != bool(names)
            or (value['assigneeStatus'] == 'resolved') != bool(value['assignee'])):
        raise ValueError('人员展示信息格式无效。')
    try:
        timestamp = datetime.fromisoformat(value['collectedAt'].replace('Z', '+00:00'))
        if timestamp.tzinfo is None:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError('人员采集时间无效。') from None


def sync_polling(store, body):
    """配置中心每 30 秒同步启用任务；只创建采集，不授予运行资格。"""
    from datetime import datetime, timezone
    from workflow_store import utc_now
    if not isinstance(body, dict) or set(body) != {'tasks'} or not isinstance(body['tasks'], list):
        raise ValueError('采集任务列表无效。')
    from jira_sop import identity
    tasks = {}
    for item in body['tasks']:
        task = str(uuid.UUID(item['taskDefinitionId']))
        group = str(uuid.UUID(item['groupId']))
        config = normalize_config(item['jira'])
        if not config or not config.get('connectionId') or task in tasks:
            raise ValueError('采集任务配置无效或重复。')
        name = item['name']
        if not isinstance(name, str) or len(name) > 1000:
            raise ValueError('任务名称无效。')
        tasks[task] = (group, json.dumps(config, sort_keys=True), name, *identity(item))
    now = utc_now()
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM jira_polling_scopes')
        db.executemany('INSERT INTO jira_polling_scopes(task_id,group_id,config_json,sop_id,sop_name) VALUES(?,?,?,?,?)',
                       [(task, v[0], v[1], v[3], v[4]) for task, v in tasks.items()])
        # 持有写锁时只核对未完成的采集和仍有待领取工单的批次。
        # 先按待领取请求去重，再按主键查批次，避免从历史采集逐条反查工单。
        active = db.execute("""
            SELECT * FROM jira_collections INDEXED BY idx_jira_poll_waiting
            WHERE source='poll' AND state='waiting'
            UNION ALL
            SELECT * FROM jira_collections INDEXED BY idx_jira_poll_collecting
            WHERE source='poll' AND state='collecting'
            UNION ALL
            SELECT c.* FROM (
                SELECT DISTINCT request_id FROM jira_pool_items INDEXED BY idx_jira_pending_request
                WHERE state='pending'
            ) p CROSS JOIN jira_collections c USING(request_id)
            WHERE c.source='poll' AND c.state='ready'
        """).fetchall()
        for row in active:
            target = tasks.get(row['task_id'])
            if not target or (target[0], target[1], target[3]) != (row['group_id'], row['config_json'], row['sop_id']):
                db.execute("UPDATE jira_collections SET state='cancelled',reason='任务已停用或查询配置已变化。' WHERE request_id=?", (row['request_id'],))
                db.execute("UPDATE jira_pool_items SET state='cancelled' WHERE request_id=? AND state='pending'", (row['request_id'],))
        by_account = defaultdict(list)
        for task, (group, config, name, sop_id, sop_name) in tasks.items():
            by_account[group, json.loads(config)['connectionId']].append(task)
        for task_ids in by_account.values():
            latest = [db.execute("""SELECT state,created_at FROM jira_collections
                WHERE task_id=? AND source='poll' AND state<>'cancelled'
                ORDER BY created_at DESC LIMIT 1""", (task,)).fetchone() for task in task_ids]
            if any(row and row['state'] in ('waiting', 'collecting') for row in latest):
                continue
            if all(row and (datetime.now(timezone.utc) - datetime.fromisoformat(row['created_at'])).total_seconds() < 60
                   for row in latest):
                continue
            batch = str(uuid.uuid4())
            for index, task in enumerate(task_ids):
                group, config, name, sop_id, sop_name = tasks[task]
                db.execute("""INSERT INTO jira_collections(request_id,task_id,group_id,name,source,
                    config_json,state,created_at,sop_id,sop_name,poll_batch_id)
                    VALUES(?,?,?,?,'poll',?,'waiting',?,?,?,?)""",
                    (batch if index == 0 else str(uuid.uuid4()), task, group, name, config, now, sop_id, sop_name, batch))
    return {'synchronized': len(tasks)}


def materialize_dispatch(db, row):
    """启动请求仅复制触发后完成的采集快照，绝不自行查询 Jira。"""
    from jira_accounts import usable
    account = usable(db, json.loads(row['config_json']).get('connectionId'), row['group_id'])
    latest = db.execute("SELECT * FROM jira_collections WHERE source='poll' AND task_id=? AND group_id=? AND config_json=? AND sop_id IS ? AND state='ready' AND finished_at>=? AND account_id=? AND account_alias=? ORDER BY finished_at DESC LIMIT 1",
                        (row['task_id'], row['group_id'], row['config_json'], row['sop_id'], row['created_at'], account['identity'], account['executor_alias'])).fetchone()
    if not latest:
        return
    db.execute("UPDATE jira_collections SET state='ready',server_key=?,account_id=?,account_alias=?,count=?,finished_at=? WHERE request_id=?",
               (latest['server_key'], latest['account_id'], latest['account_alias'], latest['count'], latest['finished_at'], row['request_id']))
    for item in db.execute("SELECT * FROM jira_pool_items WHERE request_id=? AND state IN ('pending','consumed')", (latest['request_id'],)).fetchall():
        state = 'pending' if issue_available(db, item['server_key'], item['issue_key']) else 'consumed'
        db.execute('INSERT INTO jira_pool_items(request_id,server_key,issue_key,title,state,people_json,details_json) VALUES(?,?,?,?,?,?,?)',
                   (row['request_id'], item['server_key'], item['issue_key'], item['title'], state, item['people_json'], item['details_json']))


def publish_poll(db, row, server, found):
    from workflow_store import utc_now
    now = utc_now()
    # 完整成功后才撤销候选；预约、运行及历史不变。
    for item in db.execute("SELECT p.id,p.issue_key FROM jira_pool_items p JOIN jira_collections c USING(request_id) WHERE c.task_id=? AND c.config_json=? AND p.state='pending' AND c.request_id<>?",
                           (row['task_id'], row['config_json'], row['request_id'])).fetchall():
        if item['issue_key'] not in found:
            db.execute("UPDATE jira_pool_items SET state='invalid' WHERE id=?", (item['id'],))
    # 自动采集只保留每个任务/工单的当前候选，复用 ID 保持分页和等待时间稳定。
    # 每次采集的结果/数量仍保留；派发和运行使用独立的不可变快照。
    for issue, (title, people_json, details_json) in found.items():
        old = db.execute("SELECT p.*,c.finished_at FROM jira_pool_items p JOIN jira_collections c USING(request_id) WHERE c.source='poll' AND c.task_id=? AND p.server_key=? AND p.issue_key=? AND c.sop_id IS ? ORDER BY p.id DESC LIMIT 1",
                         (row['task_id'], server, issue, row['sop_id'])).fetchone()
        state = 'pending' if issue_available(db, server, issue) else 'consumed'
        queued_at = (old['candidate_queued_at'] or old['finished_at']) if old and old['state'] == 'pending' else now
        if old:
            db.execute('UPDATE jira_pool_items SET request_id=?,title=?,state=?,people_json=?,candidate_queued_at=? WHERE id=?',
                       (row['request_id'], title, state, people_json, queued_at, old['id']))
        else:
            db.execute('INSERT INTO jira_pool_items(request_id,server_key,issue_key,title,state,people_json,candidate_queued_at) VALUES(?,?,?,?,?,?,?)',
                       (row['request_id'], server, issue, title, state, people_json, queued_at))
        db.execute('UPDATE jira_pool_items SET details_json=?,details_checked_at=? WHERE server_key=? AND issue_key=?',
                   (details_json, now, server, issue))


def request_collection(store, body):
    from workflow_store import utc_now
    request_id = str(uuid.UUID(body['requestId']))
    config = normalize_config(body.get('jira'))
    if not config or body.get('source') not in {'web', 'schedule', 'dingtalk'}:
        raise ValueError('采集来源或 Jira 配置无效。')
    for key in ('taskDefinitionId', 'groupId'):
        uuid.UUID(body[key])
    name = body.get('name', '')
    if not isinstance(name, str) or len(name) > 1000:
        raise ValueError('任务名称无效。')
    from jira_sop import identity
    sop_id, sop_name = identity(body)
    encoded = json.dumps(config, sort_keys=True)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM jira_collections WHERE request_id=?', (request_id,)).fetchone()
        if old:
            if (old['task_id'], old['group_id'], old['config_json'], old['source'], old['sop_id']) != (body['taskDefinitionId'], body['groupId'], encoded, body['source'], sop_id):
                raise ValueError('采集请求编号已用于其他配置。')
        else:
            from jira_accounts import usable
            usable(db, config.get("connectionId"), body["groupId"])
            db.execute('''INSERT INTO jira_collections(request_id,task_id,group_id,name,source,config_json,state,created_at,sop_id,sop_name)
                VALUES(?,?,?,?,?,?,'waiting',?,?,?)''', (request_id, body['taskDefinitionId'], body['groupId'], name, body['source'], encoded, utc_now(), sop_id, sop_name))
        current = db.execute('SELECT * FROM jira_collections WHERE request_id=?', (request_id,)).fetchone()
        if current['state'] == 'waiting':
            materialize_dispatch(db, current)
    return collection(store, request_id)


def collection(store, request_id):
    with store._connect() as db:
        row = db.execute('SELECT * FROM jira_collections WHERE request_id=?', (request_id,)).fetchone()
        if not row:
            raise ValueError('找不到采集请求。')
        pending = db.execute("SELECT COUNT(*) FROM jira_pool_items WHERE request_id=? AND state='pending'", (request_id,)).fetchone()[0]
        return {'requestId': row['request_id'], 'state': row['state'], 'reason': row['reason'],
                'count': row['count'], 'pending': pending, 'createdAt': row['created_at'], 'finishedAt': row['finished_at']}


def issue_available(db, server, key):
    old = db.execute('''SELECT w.status,c.workflow_id FROM jira_issue_claims c JOIN workflows w USING(workflow_id)
        WHERE c.server_key=? AND c.issue_key=?''', (server, key)).fetchone()
    if old and (old['status'] not in {'completed', 'failed', 'cancelled'} or db.execute(
            'SELECT 1 FROM workflow_machine_claims WHERE workflow_id=?', (old['workflow_id'],)).fetchone()):
        return False
    return not db.execute("SELECT 1 FROM jira_pool_items WHERE server_key=? AND issue_key=? AND state='reserved'", (server, key)).fetchone()


def reserve(store, request_id, reservation_id):
    uuid.UUID(reservation_id)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM jira_pool_items WHERE reservation_id=?', (reservation_id,)).fetchone()
        batch = db.execute('SELECT * FROM jira_collections WHERE request_id=?', (request_id,)).fetchone()
        if not batch or batch['state'] != 'ready' or batch['source'] == 'poll':
            raise ValueError('采集尚未完成或来源已失效。')
        from jira_accounts import usable
        if not old or old['state'] != 'bound':
            account = usable(db, json.loads(batch['config_json']).get('connectionId'), batch['group_id'])
            if batch['account_alias'] != account['executor_alias']:
                raise ValueError('执行机 Jira 账号映射已变化，请重新触发采集。')
        if old and old['state'] not in {'reserved','bound'}:
            raise ValueError('预约已失效。')
        if old and old['request_id'] != request_id:
            raise ValueError('预约编号已用于其他来源。')
        if not old:
            if batch['source'] != 'schedule' and db.execute('SELECT 1 FROM jira_pool_items WHERE request_id=? AND reservation_id IS NOT NULL', (request_id,)).fetchone():
                return None
            for item in db.execute("""SELECT * FROM jira_pool_items WHERE request_id=? AND state='pending'
                    ORDER BY CASE UPPER(TRIM(json_extract(details_json,'$.priority')))
                        WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2
                        WHEN 'P3' THEN 3 WHEN 'P4' THEN 4 ELSE 5 END, id""", (request_id,)).fetchall():
                if not issue_available(db, item['server_key'], item['issue_key']):
                    continue
                db.execute("UPDATE jira_pool_items SET state='reserved',reservation_id=? WHERE id=?", (reservation_id, item['id']))
                old = dict(item)
                break
        if not old:
            return None
        return {'reservationId': reservation_id, 'issueKey': old['issue_key'], 'title': old['title'],
                'server': old['server_key'], 'accountId': batch['account_id'],
                'connectionId': json.loads(batch['config_json']).get('connectionId'), 'accountAlias': batch['account_alias'],
                **({'people': json.loads(old['people_json'])} if old['people_json'] else {})}


def bind(db, spec):
    """与工作流创建使用同一事务；预约同时成为既有领取锁。"""
    binding = spec.get('jiraReservation')
    if not spec['jira'].get('connectionId'):
        return  # 历史存储契约；网关拒绝新增旧格式运行。
    from jira_accounts import usable
    account = usable(db, spec['jira'].get('connectionId'), spec.get('groupId'))
    if spec.get('jiraRetryOf'):
        from workflow_allocation import decode
        source = db.execute('SELECT w.spec_json,w.spec_zlib FROM workflows w JOIN workflow_task_bindings b USING(workflow_id) WHERE w.workflow_id=? AND b.task_definition_id=?', (spec['jiraRetryOf'], spec.get('taskDefinitionId'))).fetchone()
        original = decode(source) if source else {}
        if not binding or original.get('jiraReservation') != binding or original.get('jira') != spec['jira'] or original.get('sopId') != spec.get('sopId'):
            raise ValueError('重试必须沿用原运行的账号和固定工单快照。')
        return
    if not binding:
        raise ValueError('新 Jira 运行必须先预约工单。')
    item = db.execute('''SELECT p.*,c.task_id,c.group_id,c.config_json,c.account_id,c.account_alias,c.sop_id FROM jira_pool_items p
        JOIN jira_collections c USING(request_id) WHERE reservation_id=?''', (binding['reservationId'],)).fetchone()
    if (not item or item['state'] != 'reserved' or item['task_id'] != spec.get('taskDefinitionId')
            or item['sop_id'] != spec.get('sopId')
            or item['group_id'] != spec.get('groupId') or json.loads(item['config_json']) != spec['jira'] or item['issue_key'] != binding['issueKey']
            or item['server_key'] != binding['server'] or item['account_id'] != binding['accountId']
            or binding.get('connectionId') != account['id'] or binding.get('accountAlias') != item['account_alias']
            or item['account_alias'] != account['executor_alias']
            or ('title' in binding and item['title'] != binding['title'])
            or ('people' in binding and json.loads(item['people_json'] or 'null') != binding['people'])):
        raise ValueError('工单预约与提交快照不一致。')
    old = db.execute('SELECT workflow_id FROM jira_issue_claims WHERE server_key=? AND issue_key=?', (item['server_key'], item['issue_key'])).fetchone()
    if old:
        if old['workflow_id'] != spec['workflowId']:
            previous = db.execute('SELECT status FROM workflows WHERE workflow_id=?', (old['workflow_id'],)).fetchone()
            if previous['status'] not in {'completed', 'failed', 'cancelled'} or db.execute('SELECT 1 FROM workflow_machine_claims WHERE workflow_id=?', (old['workflow_id'],)).fetchone():
                raise ValueError('原工单仍被占用。')
        db.execute('DELETE FROM jira_issue_claims WHERE server_key=? AND issue_key=?', (item['server_key'], item['issue_key']))
    db.execute('INSERT INTO jira_issue_claims VALUES(?,?,?)', (item['server_key'], item['issue_key'], spec['workflowId']))
    db.execute("UPDATE jira_pool_items SET state='consumed' WHERE server_key=? AND issue_key=? AND state='pending'", (item['server_key'], item['issue_key']))
    db.execute("UPDATE jira_pool_items SET state='bound',workflow_id=? WHERE id=?", (spec['workflowId'], item['id']))
    db.execute("UPDATE jira_pool_items SET state='consumed' WHERE request_id=? AND state='pending' AND EXISTS (SELECT 1 FROM jira_collections c WHERE c.request_id=? AND c.source<>'schedule')", (item['request_id'], item['request_id']))


def cancel(store, request_id):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE jira_collections SET state='cancelled',reason='来源配置已变更或停止派发。' WHERE request_id=?", (request_id,))
        # 配置中心仅在确认尚未创建运行后撤销；已绑定运行不受影响。
        db.execute("UPDATE jira_pool_items SET state='cancelled' WHERE request_id=? AND state IN ('pending','reserved')", (request_id,))


async def collect(gateway, request_id):
    await asyncio.to_thread(collect_sync, gateway.store, request_id)


def collect_sync(store, request_id):
    from workflow_store import utc_now
    from jira_accounts import usable
    from jira_http import JiraClient, JiraHttpError
    from jira_account_poll import account_results, conflicting_sops
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT * FROM jira_collections WHERE request_id=? AND state='waiting'", (request_id,)).fetchone()
        if not row:
            return
        if row['source'] != 'poll':
            materialize_dispatch(db, row)
            return
        # 老库待采集记录无批次编号，仍可按原范围完成。
        rows = db.execute("""SELECT * FROM jira_collections WHERE poll_batch_id=? AND state='waiting'""",
                          (row['poll_batch_id'],)).fetchall() if row['poll_batch_id'] else [row]
        ids = [(r['request_id'],) for r in rows]
        db.executemany("UPDATE jira_collections SET state='collecting' WHERE request_id=?", ids)
    try:
        config = json.loads(row['config_json'])
        with store._connect() as db:
            account = dict(usable(db, config['connectionId'], row['group_id']))
        client = JiraClient(account['server'], account['token'])
        if client.identity() != account['identity']:
            raise ValueError('Jira 实际账号与检测身份不一致。')
        queries = {r['request_id']: json.loads(r['config_json'])['jql'] for r in rows}
        results = account_results(client, queries.values())
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = usable(db, account['id'], row['group_id'])
            if current['version'] != account['version']:
                raise ValueError('采集期间账号发生变化，请重新触发。')
            active = [r for r in rows if db.execute(
                "SELECT 1 FROM jira_collections WHERE request_id=? AND state='collecting'",
                (r['request_id'],)).fetchone()]
            conflicts = conflicting_sops(active, queries, results)
            finished = utc_now()
            for scope in active:
                identifier = scope['request_id']
                items = results[queries[identifier]]
                found = {key: (title, json.dumps(people), json.dumps(details))
                         for key, (title, people, details) in items.items() if key not in conflicts}
                overlap = items.keys() & conflicts
                reason = ''
                if overlap:
                    examples = [f"{key}（{'、'.join(conflicts[key])}）" for key in sorted(overlap)[:10]]
                    reason = f"有 {len(overlap)} 张工单同时匹配多个 SOP，已暂缓派发：" + '；'.join(examples)
                db.execute("""UPDATE jira_collections SET state='ready',server_key=?,account_id=?,account_alias=?,
                    count=?,reason=?,finished_at=? WHERE request_id=?""",
                    (account['server'], account['identity'], account['executor_alias'], len(found), reason, finished, identifier))
                publish_poll(db, scope, account['server'], found)
    except (ValueError, JiraHttpError, sqlite3.OperationalError) as error:
        reason = str(error)
        if isinstance(error, sqlite3.OperationalError):
            logging.getLogger(__name__).exception('Jira 账号采集无法访问状态库')
            reason = '采集未完成，访问状态库失败。'
        with store._connect() as db:
            db.executemany("""UPDATE jira_collections SET state='failed',reason=?,finished_at=?
                WHERE request_id=? AND state='collecting'""", [(reason, utc_now(), r['request_id']) for r in rows])


def poll_result(rows):
    # 多个任务共用同一查询时，工单数量只计一次。
    counts = {r['config_json']: r['count'] for r in rows if r['state'] == 'ready'}
    states = {r['state'] for r in rows}
    state = next(s for s in ('collecting', 'waiting', 'failed', 'ready', 'cancelled') if s in states)
    reasons = dict.fromkeys(r['reason'] for r in rows if r['reason'])
    return dict(state=state, count=sum(counts.values()), reason=' '.join(reasons),
                finishedAt=max((r['finished_at'] for r in rows if r['finished_at']), default=None))


def summarize_account_poll(db, record, sop_id, details):
    rows = db.execute("""SELECT c.sop_id,c.sop_name,c.name,c.state,c.reason,c.finished_at,c.config_json,c.count,
        a.name AS account_name FROM jira_collections c LEFT JOIN jira_accounts a
        ON a.id=json_extract(c.config_json,'$.connectionId') AND a.group_id=c.group_id
        WHERE c.poll_batch_id=? AND (?='' OR c.sop_id=?) ORDER BY c.name,c.request_id""",
        (record['pollBatchId'], sop_id, sop_id)).fetchall()
    record.update(name='、'.join(dict.fromkeys(r['sop_name'] or r['name'] for r in rows)),
                  sopId=sop_id or None, sopName=rows[0]['sop_name'] if sop_id else None, accountPoll=True,
                  accountName=rows[0]['account_name'], **poll_result(rows))
    if details:
        by_sop = defaultdict(list)
        for row in rows:
            by_sop[row['sop_id'], row['sop_name'] or row['name']].append(row)
        record['sopResults'] = [dict(sopId=key, sopName=name, **poll_result(members))
                                for (key, name), members in by_sop.items()]


def collection_page_rows(db, group_id, sop_id, page, limit, kind):
    from jira_pagination import page_window
    predicates = []
    params = dict(group=group_id, sop=sop_id, size=limit, start=0)
    if group_id:
        predicates.append('c.group_id=:group')
    if sop_id:
        predicates.append('c.sop_id=:sop')
    if kind == 'poll':
        predicates.append("c.source='poll'")
    elif kind == 'dispatch':
        predicates.append("c.source IN ('schedule','web','dingtalk')")
    where = ' WHERE ' + ' AND '.join(predicates) if predicates else ''
    grouped = kind == 'poll' or (kind == 'all' and not sop_id)
    representative = 'c.poll_batch_id'
    if grouped and sop_id:
        representative = """(SELECT m.request_id FROM jira_collections m
            WHERE m.poll_batch_id=c.poll_batch_id AND m.sop_id=:sop ORDER BY m.request_id LIMIT 1)"""
    pagination = {}
    if page is not None:
        total = db.execute('SELECT COUNT(*) FROM jira_collections c' + where, params).fetchone()[0]
        if grouped:
            # 从新批次的索引扣除重复行，旧记录无需分组。
            hidden = [p for p in predicates if p != "c.source='poll'"]
            hidden += ['c.poll_batch_id IS NOT NULL', 'c.request_id<>' + representative]
            total -= db.execute('SELECT COUNT(*) FROM jira_collections c WHERE ' + ' AND '.join(hidden), params).fetchone()[0]
        pagination, params['start'] = page_window(total, page, limit)
        if total == 0:
            return [], pagination
    if grouped:
        predicates.append('(c.poll_batch_id IS NULL OR c.request_id=' + representative + ')')
        where = ' WHERE ' + ' AND '.join(predicates)
    # 大历史库按时间索引倒序取得当页，避免按来源取出全部记录再排序。
    records = [dict(r) for r in db.execute("""SELECT request_id AS requestId,name,group_id AS groupId,
        sop_id AS sopId,sop_name AS sopName,source,state,reason,count,created_at AS createdAt,
        finished_at AS finishedAt,poll_batch_id AS pollBatchId
        FROM jira_collections c INDEXED BY idx_jira_collection_page""" + where +
        " ORDER BY created_at DESC,request_id DESC LIMIT :size OFFSET :start", params)]
    if grouped:
        for record in records:
            if record['pollBatchId']:
                summarize_account_poll(db, record, sop_id, kind == 'poll')
    return records, pagination


def collection_records(store, group_id, sop_id, kind, page, limit):
    from jira_pagination import validate_page
    if group_id:
        uuid.UUID(group_id)
    if sop_id:
        uuid.UUID(sop_id)
    if kind not in ('poll', 'dispatch'):
        raise ValueError('记录类型无效。')
    validate_page(page, limit)
    with store._connect() as db:
        db.execute('BEGIN')
        records, pagination = collection_page_rows(db, group_id, sop_id, page, limit, kind)
    return {**pagination, 'items': records}


def group_overview(db, params, projects, source_filters):
    """从本次查询的完整工单快照统计候选来源和实际运行归属。"""
    group_names = {g['groupId']: g['groupName'] for project in projects
                   for g in project['executorGroups']}
    # 无工单条件时也保留从未接到工单的组；指定 SOP 时可由采集范围确定所属组。
    for row in db.execute("""SELECT g.id,g.name FROM agent_groups g WHERE g.deleted_at IS NULL
            AND (:group_id='' OR g.id=:group_id) AND (g.id=:group_id OR
                (:project='' AND :task='' AND (:sop_id='' OR EXISTS (
                    SELECT 1 FROM jira_polling_scopes s WHERE s.group_id=g.id AND s.sop_id=:sop_id))))""", params):
        group_names[row['id']] = row['name']

    pending = defaultdict(list)
    # 同一候选经多轮采集或多个任务命中同一 SOP 时只计一次。跨 SOP 的候选只计一次总数。
    counts = db.execute(f"""WITH candidates AS (
        SELECT c.group_id,c.sop_id,c.sop_name,b.server_key,b.issue_key,
            MAX(COALESCE(c.finished_at,c.created_at)) AS collected_at
        FROM filtered_jira_issues b JOIN jira_pool_items p USING(server_key,issue_key)
        JOIN jira_collections c ON c.request_id=p.request_id
        WHERE b.state='pending' AND p.state='pending' AND c.state='ready' AND {source_filters}
            AND (:sop_id='' OR c.sop_id IS NULL OR c.sop_id=:sop_id)
        GROUP BY c.group_id,c.sop_id,b.server_key,b.issue_key
    ), ranked AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY server_key,issue_key ORDER BY group_id,sop_id) AS position
        FROM candidates
    ) SELECT group_id,sop_id,sop_name,COUNT(*) AS count,SUM(position=1) AS unique_count,
        MAX(collected_at) FROM ranked GROUP BY group_id,sop_id ORDER BY sop_name,sop_id""", params)
    pending_total = 0
    for row in counts:
        pending[row['group_id']].append({'sopId': row['sop_id'], 'sopName': row['sop_name'], 'count': row['count']})
        pending_total += row['unique_count']

    running = defaultdict(list)
    for row in db.execute("""SELECT a.group_id,g.name AS group_name,b.issue_key,b.workflow_id,
            s.sop_name,a.executor_id,e.remark FROM filtered_jira_issues b
        LEFT JOIN workflow_allocations a USING(workflow_id)
        LEFT JOIN agent_groups g ON g.id=a.group_id
        LEFT JOIN registered_agents e ON e.id=a.executor_id
        LEFT JOIN workflow_sop_context s USING(workflow_id)
        WHERE b.run_status='running' AND (:group_id='' OR a.group_id=:group_id)
        ORDER BY b.server_key,b.issue_key""", params):
        group = row['group_id']
        group_names[group] = row['group_name']
        running[group].append({'issueKey': row['issue_key'], 'workflowId': row['workflow_id'],
                               'sopName': row['sop_name'], 'executorId': row['executor_id'],
                               'executorRemark': row['remark']})
    groups = [{'groupId': group, 'groupName': name, 'pendingSops': pending[group], 'runs': running[group]}
              for group, name in sorted(group_names.items(), key=lambda item: (not item[1], item[1] or '', item[0] or ''))]
    return {'pending': pending_total, 'groups': groups}


def board(store, group_id='', before=None, limit=50, project='', task='', state='', sop_id='', *, page=None, collection_page=None, collection_limit=20, include_collections=True, start_date=None, end_date=None):
    if sop_id:
        uuid.UUID(sop_id)
    from workflow_monitor import public_text
    if group_id:
        uuid.UUID(group_id)
    if any(not isinstance(v, str) or len(v) > 160 for v in (project, task, state)):
        raise ValueError('筛选参数无效。')
    from jira_pagination import validate_page, page_window
    validate_page(page, limit, before)
    validate_page(collection_page, collection_limit)
    # 采集记录仍各自承担派发资格；这里只投影每张工单的当前状态。
    # 游标使用首次入池 ID，重复采集、返工不会把已翻过的工单移到另一页。
    source_filters = '''(:group_id='' OR c.group_id=:group_id)
                AND (:task='' OR instr(lower(b.title),lower(:task))>0 OR instr(lower(c.name),lower(:task))>0)
                AND (:sop_id='' OR c.sop_id=:sop_id OR EXISTS (
                    SELECT 1 FROM workflow_jira_runs j JOIN workflow_sop_context s USING(workflow_id)
                    JOIN workflow_task_bindings t USING(workflow_id) JOIN workflow_allocations a USING(workflow_id)
                    WHERE t.task_definition_id=c.task_id AND a.group_id=c.group_id AND j.server_key=b.server_key AND j.issue_key=b.issue_key AND s.sop_id=:sop_id))'''
    # 标题和人员只在所选 SOP 的来源中取最新值，旧采集可通过已绑定的运行确认归属。
    sop_scope = '''(:sop_id='' OR c.sop_id=:sop_id OR (c.sop_id IS NULL AND EXISTS (
            SELECT 1 FROM workflow_jira_runs j JOIN workflow_sop_context s USING(workflow_id)
            JOIN workflow_task_bindings t USING(workflow_id) JOIN workflow_allocations a USING(workflow_id)
            WHERE j.server_key=p.server_key AND j.issue_key=p.issue_key AND s.sop_id=:sop_id
                AND t.task_definition_id=c.task_id AND a.group_id=c.group_id)))'''
    # 排序只携带编号、状态和时间。最新标题与当前状态可能来自不同的采集批次。
    query = f'''WITH ranked AS (
        SELECT p.id,p.server_key,p.issue_key,p.state,p.workflow_id,
            FIRST_VALUE(c.finished_at) OVER issue AS collected_at,
            FIRST_VALUE(p.id) OVER issue AS title_id,
            MIN(CASE WHEN p.state IN ('pending','reserved') AND c.state='ready'
                THEN COALESCE(p.candidate_queued_at,c.finished_at,c.created_at) END) OVER issue AS queued_at,
            ROW_NUMBER() OVER (PARTITION BY p.server_key,p.issue_key ORDER BY
                CASE
                    WHEN w.status NOT IN ('completed','failed','cancelled') OR EXISTS (
                        SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=p.workflow_id) THEN 0
                    WHEN p.state='reserved' AND c.state='ready' THEN 1
                    WHEN p.state='pending' AND c.state='ready' THEN 2
                    WHEN p.state<>'consumed' THEN 3 ELSE 4
                END,c.finished_at DESC,p.id DESC) AS position
        FROM jira_pool_items p JOIN jira_collections c USING(request_id)
        LEFT JOIN workflows w ON w.workflow_id=p.workflow_id
        WHERE {sop_scope} AND (:project='' OR p.issue_key=:project COLLATE NOCASE
            OR substr(p.issue_key,1,instr(p.issue_key,'-')-1)=:project COLLATE NOCASE
            OR substr(p.issue_key,instr(p.issue_key,'-')+1)=:project)
        WINDOW issue AS (PARTITION BY p.server_key,p.issue_key ORDER BY c.finished_at DESC,p.id DESC
            ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
    ), current_items AS (
        SELECT r.*,CASE
                WHEN :sop_id<>'' THEN (
                    SELECT j.workflow_id FROM workflow_jira_runs j JOIN workflows sw USING(workflow_id)
                    JOIN workflow_sop_context ss USING(workflow_id)
                    WHERE j.server_key=r.server_key AND j.issue_key=r.issue_key AND ss.sop_id=:sop_id
                        AND (r.state NOT IN ('pending','reserved','invalid','cancelled')
                            OR sw.status NOT IN ('completed','failed','cancelled') OR EXISTS (
                                SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=sw.workflow_id))
                    ORDER BY (sw.status NOT IN ('completed','failed','cancelled') OR EXISTS (
                        SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=sw.workflow_id)) DESC,
                        sw.created_at DESC,j.rowid DESC LIMIT 1)
                WHEN w.status NOT IN ('completed','failed','cancelled') OR EXISTS (
                    SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=claim.workflow_id)
                    THEN claim.workflow_id
                WHEN r.state IN ('pending','reserved','invalid','cancelled') THEN NULL
                ELSE COALESCE(claim.workflow_id,r.workflow_id)
            END AS current_workflow_id
        FROM ranked r
        LEFT JOIN jira_issue_claims claim ON claim.server_key=r.server_key AND claim.issue_key=r.issue_key
        LEFT JOIN workflows w ON w.workflow_id=claim.workflow_id
        WHERE r.position=1
    ), board_items AS (
        SELECT (SELECT MIN(p.id) FROM jira_pool_items p WHERE p.server_key=r.server_key AND p.issue_key=r.issue_key) AS id,
            r.id AS item_id,r.server_key,r.issue_key,t.title,
            CASE WHEN w.workflow_id IS NOT NULL THEN 'bound' WHEN :sop_id<>'' AND r.state='bound' THEN 'consumed' ELSE r.state END AS state,
            w.workflow_id,r.collected_at,r.queued_at,w.status AS run_status
        FROM current_items r JOIN jira_pool_items t ON t.id=r.title_id
        LEFT JOIN workflows w ON w.workflow_id=r.current_workflow_id
    )
    SELECT b.* FROM board_items b
    WHERE (:state='' OR COALESCE(b.run_status,b.state)=:state)
        AND (:start IS NULL OR (b.collected_at>=:start AND b.collected_at<:end))
        AND EXISTS (SELECT 1 FROM jira_pool_items p JOIN jira_collections c USING(request_id)
            WHERE p.server_key=b.server_key AND p.issue_key=b.issue_key AND {source_filters})
    '''
    from jira_statistics import finished_bounds
    start, end = finished_bounds(start_date, end_date)
    params = {'start': start, 'end': end, 'group_id': group_id, 'project': project.strip(), 'task': task.strip(),
              'sop_id': sop_id, 'state': state, 'before': before, 'limit': limit + 1}
    with store._connect() as db:
        # 仅本次看板连接使用内存排序，避免自动刷新反复写入 SQLite 临时文件。
        db.execute('PRAGMA temp_store=MEMORY')
        # 页面、汇总与来源读取同一快照，避免采集或绑定途中出现不一致。
        db.execute('BEGIN')
        # 每张匹配工单只投影一次，连接关闭时 SQLite 自动释放这张临时表。
        db.execute('CREATE TEMP TABLE filtered_jira_issues AS ' + query, params)
        pagination = {}
        offset = 0
        if page is not None:
            total = db.execute('SELECT COUNT(*) FROM filtered_jira_issues').fetchone()[0]
            pagination, offset = page_window(total, page, limit)
        params['offset'] = offset
        # 只为当前页补齐展示数据。指定 SOP 时 Jira 属性仍取跨 SOP 最近一次采集；
        # 全部 SOP 时优先保留有类型或优先级的详情。
        rows = db.execute(f'''WITH page AS (
            SELECT * FROM filtered_jira_issues WHERE (:before IS NULL OR id<:before)
            ORDER BY id DESC LIMIT :limit OFFSET :offset
        )
        SELECT b.id,i.request_id,b.server_key,b.issue_key,b.title,
            (SELECT p.people_json FROM jira_pool_items p JOIN jira_collections c USING(request_id)
                WHERE p.server_key=b.server_key AND p.issue_key=b.issue_key AND {sop_scope}
                ORDER BY COALESCE(json_extract(p.people_json,'$.collectedAt'),c.finished_at) DESC,p.id DESC LIMIT 1) AS people_json,
            (SELECT p.details_json FROM jira_pool_items p
                WHERE p.server_key=b.server_key AND p.issue_key=b.issue_key AND p.details_json IS NOT NULL
                ORDER BY CASE WHEN :sop_id='' THEN json_extract(p.details_json,'$.issueType') IS NOT NULL
                    OR json_extract(p.details_json,'$.priority') IS NOT NULL END DESC,
                    p.details_checked_at DESC,p.id DESC LIMIT 1) AS details_json,
            b.state,i.reservation_id,b.workflow_id,c.name,c.group_id,c.task_id,c.created_at,c.finished_at,
            b.collected_at,b.queued_at,c.source,b.run_status,w.finished_at AS run_finished_at,
            w.termination_json,h.started_at,
            EXISTS (SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=w.workflow_id)
                AND w.status IN ('completed','failed','cancelled') AS stop_pending,
            json_extract(gate.business_result_json,'$.reasonCategory') AS waitingCategory,
            CASE WHEN json_extract(gate.business_result_json,'$.reasonCategory')='external_condition_limited'
                 THEN json_extract(gate.business_result_json,'$.reason') END AS waitingReason, gate.kind AS waitingFor
        FROM page b JOIN jira_pool_items i ON i.id=b.item_id
        JOIN jira_collections c ON c.request_id=i.request_id
        LEFT JOIN workflows w ON w.workflow_id=b.workflow_id
        LEFT JOIN jira_execution_history h ON h.workflow_id=w.workflow_id
        LEFT JOIN workflow_advance_gates gate ON gate.rowid=(
            SELECT g.rowid FROM workflow_advance_gates g WHERE g.workflow_id=w.workflow_id
            AND g.status IN ('pending','held') ORDER BY g.created_at DESC LIMIT 1)
        ORDER BY b.id DESC''', params).fetchall()
        collections, collection_pagination = [], {}
        if include_collections:
            collections, collection_pagination = collection_page_rows(
                db, group_id, sop_id, collection_page, collection_limit if collection_page is not None else 50, 'all')
        project_rows = db.execute('''SELECT substr(issue_key,1,instr(issue_key,'-')-1) AS project,
            MAX(collected_at) AS lastCollectedAt,
            SUM(CASE WHEN state='pending' THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN run_status='running' THEN 1 ELSE 0 END) AS running
            FROM filtered_jira_issues GROUP BY substr(issue_key,1,instr(issue_key,'-')-1) ORDER BY project''').fetchall()
        projects = {row['project']: {**row, 'executorGroups': []} for row in project_rows}
        # 从筛选结果按工单索引找来源，避免小范围查询仍遍历所有派发记录。
        group_counts = db.execute(f'''WITH project_groups AS (
            SELECT DISTINCT substr(b.issue_key,1,instr(b.issue_key,'-')-1) AS project,c.group_id
            FROM filtered_jira_issues b CROSS JOIN jira_pool_items p USING(server_key,issue_key)
            JOIN jira_collections c ON c.request_id=p.request_id
            WHERE {source_filters}
        ), counts AS (
            SELECT group_id,SUM(debug_mode=0) AS normal,SUM(debug_mode=1) AS debug
            FROM registered_agents
            WHERE deleted_at IS NULL AND 'executor' IN (SELECT value FROM json_each(config,'$.capabilities'))
            GROUP BY group_id
        )
        SELECT pg.project,pg.group_id AS groupId,g.name AS groupName,
            COALESCE(counts.normal,0) AS normal,COALESCE(counts.debug,0) AS debug
        FROM project_groups pg LEFT JOIN agent_groups g ON g.id=pg.group_id
        LEFT JOIN counts ON counts.group_id=pg.group_id
        ORDER BY pg.project,g.name,pg.group_id''', params)
        for row in group_counts:
            group = dict(row)
            projects[group.pop('project')]['executorGroups'].append(group)
        from jira_sop import current_sources_for_page, context
        page_rows = rows[:limit]
        sources = current_sources_for_page(db, page_rows, group_id)
        items = []
        for row in page_rows:
            item = dict(row)
            item.update(json.loads(item.pop('details_json') or '{}'))
            item.setdefault('issueType', None)
            item.setdefault('priority', None)
            people_value = item.pop('people_json')
            if people_value:
                item['people'] = json.loads(people_value)
            termination = json.loads(item.pop('termination_json') or '{}')
            item['outcome'] = termination.get('outcome')
            item['reasonCategory'] = termination.get('reasonCategory', item.pop('waitingCategory'))
            item['reason'] = public_text(termination.get('reason', item.pop('waitingReason')))
            item['stop_pending'] = bool(item['stop_pending'])
            item['sources'] = [dict(source) for source in db.execute('''SELECT taskId,groupId,name,sopId,sopName FROM (
                SELECT c.task_id AS taskId,c.group_id AS groupId,c.name,c.sop_id AS sopId,c.sop_name AS sopName,
                    ROW_NUMBER() OVER (PARTITION BY c.task_id,c.group_id,c.sop_id ORDER BY c.finished_at DESC,p.id DESC) AS position
                FROM jira_pool_items p JOIN jira_collections c USING(request_id)
                WHERE p.server_key=? AND p.issue_key=? AND (?='' OR c.group_id=?)
            ) WHERE position=1 ORDER BY name,taskId,groupId''',
                (row['server_key'], row['issue_key'], group_id, group_id))]
            item['currentSources'] = sources.get((row['server_key'], row['issue_key']), [])
            if sop_id:
                item['sources'] = [s for s in item['sources'] if s['sopId'] == sop_id]
                item['currentSources'] = [s for s in item['currentSources'] if s['sopId'] == sop_id]
            item['currentSop'] = context(db, item['workflow_id'])
            item['occupiedByOtherSop'] = None
            if sop_id:
                occupied = db.execute("""SELECT w.workflow_id FROM jira_issue_claims c
                    JOIN workflows w USING(workflow_id) LEFT JOIN workflow_sop_context s USING(workflow_id)
                    WHERE c.server_key=? AND c.issue_key=? AND (s.sop_id IS NULL OR s.sop_id<>?)
                    AND (w.status NOT IN ('completed','failed','cancelled') OR EXISTS (
                        SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=w.workflow_id))""",
                    (row['server_key'], row['issue_key'], sop_id)).fetchone()
                if occupied:
                    item['occupiedByOtherSop'] = context(db, occupied[0])
            item['reworks'] = rework_history(db, row['server_key'], row['issue_key'])
            item['reworkCount'] = len(item['reworks'])
            item['executions'] = execution_history(db, row['server_key'], row['issue_key'])
            if sop_id:
                item['executions'] = [e for e in item['executions'] if e['sopId'] == sop_id]
                item['reworks'] = [e for e in item['reworks'] if context(db, e['workflowId'])['sopId'] == sop_id]
                item['reworkCount'] = len(item['reworks'])
            item['executionCount'] = len(item['executions'])
            item['retryCount'] = max(0, len(item['executions']) - 1)
            from workflow_jira import execution_result
            item['executionResult'] = execution_result(db, item['workflow_id'])
            items.append(item)
        return {**pagination, 'collectionPagination': collection_pagination, 'sops': [],
                'groupOverview': group_overview(db, params, projects.values(), source_filters),
                'projects': list(projects.values()), 'items': items, 'collections': collections,
                'nextCursor': rows[limit - 1]['id'] if len(rows) > limit else None}


def _waiting_poll_requests(store, *, interrupted: bool) -> list[str]:
    with store._connect() as db:
        # 单一中央采集循环已确认上一轮退出，才结清其遗留记录；慢查询仍由原轮次完成。
        if interrupted:
            from workflow_store import utc_now
            db.execute("""UPDATE jira_collections INDEXED BY idx_jira_poll_collecting
                SET state='failed',reason='上一轮采集异常退出。',finished_at=?
                WHERE source='poll' AND state='collecting'""", (utc_now(),))
        # 按来源查找会遍历历史轮询记录，空队列也只扫描待采集索引。
        rows = db.execute("""SELECT MIN(request_id) AS request_id
            FROM jira_collections INDEXED BY idx_jira_poll_waiting
            WHERE source='poll' AND state='waiting'
            GROUP BY COALESCE(poll_batch_id,request_id)
            ORDER BY MIN(created_at) LIMIT 10""")
        return [row['request_id'] for row in rows]


async def tick(gateway, *, interrupted=False):
    request_ids = await database_call(_waiting_poll_requests, gateway.store, interrupted=interrupted)
    for request_id in request_ids:
        await collect(gateway, request_id)
    from jira_issue_details import backfill
    await asyncio.to_thread(backfill, gateway.store)


def recover(store):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE jira_collections SET state='cancelled',reason='旧来源未绑定中央账号，请使用最新配置重新触发。' WHERE state IN ('waiting','collecting','ready') AND json_extract(config_json,'$.connectionId') IS NULL")
        db.execute("UPDATE jira_pool_items SET state='cancelled' WHERE state IN ('pending','reserved') AND request_id IN (SELECT request_id FROM jira_collections WHERE state='cancelled')")
        db.execute("UPDATE jira_collections SET state='failed',reason='采集过程因服务重启中断，请重新触发。' WHERE state='collecting'")


def record_rework(db, workflow_id, timestamp):
    """每个新运行首次真正绑定业务执行时记账；重复事件不重复计数。"""
    current = db.execute('SELECT * FROM workflow_jira_runs WHERE workflow_id=?', (workflow_id,)).fetchone()
    if not current or not current['issue_key'] or db.execute('SELECT 1 FROM jira_execution_history WHERE workflow_id=?', (workflow_id,)).fetchone():
        return
    previous = db.execute('''SELECT j.workflow_id,w.termination_json FROM workflow_jira_runs j JOIN workflows w USING(workflow_id)
        WHERE j.server_key=? AND j.issue_key=? AND j.workflow_id<>? AND w.status IN ('completed','failed','cancelled')
        AND EXISTS (SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=j.workflow_id AND n.job_id IS NOT NULL)
        ORDER BY w.finished_at DESC,j.rowid DESC LIMIT 1''', (current['server_key'], current['issue_key'], workflow_id)).fetchone()
    reason, source = '', None
    if previous:
        termination = json.loads(previous['termination_json']) if previous['termination_json'] else {}
        deliveries = db.execute('''SELECT d.* FROM workflow_jira_deliveries d WHERE workflow_id=?
            AND attempt=(SELECT MAX(x.attempt) FROM workflow_jira_deliveries x WHERE x.workflow_id=d.workflow_id AND x.node_id=d.node_id)
            ORDER BY recorded_at DESC''', (previous['workflow_id'],)).fetchall()
        if termination.get('outcome') == 'blocked':
            reason = termination.get('reason') or '上一轮业务阻断，未提供具体原因。'
        elif any(d['status'] == 'blocked' for d in deliveries):
            reason = next(d['summary'] or '上一轮业务阻断，未提供具体原因。' for d in deliveries if d['status'] == 'blocked')
        elif any(d['status'] == 'not_submitted' for d in deliveries) and not any(d['status'] in {'submitted', 'unknown'} for d in deliveries):
            reason = next(d['summary'] or '上一轮未提交代码，未提供具体原因。' for d in deliveries if d['status'] == 'not_submitted')
        if reason:
            source = previous['workflow_id']
    db.execute('INSERT INTO jira_execution_history VALUES(?,?,?,?,?,?)', (workflow_id,current['server_key'],current['issue_key'],timestamp,source,reason))


def execution_history(db, server, issue):
    """逐轮读取已开始的业务执行；历史未记账的运行不补算返工编号。"""
    from workflow_monitor import public_text
    rows = db.execute('''SELECT w.workflow_id AS workflowId,w.status,w.created_at AS createdAt,
        w.finished_at AS finishedAt,w.termination_json,h.workflow_id AS tracked,
        h.started_at AS startedAt,h.previous_workflow_id AS previousWorkflowId,h.reason AS reworkReason,
        (SELECT MIN(n.started_at) FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id) AS nodeStartedAt,
        json_extract(gate.business_result_json,'$.reasonCategory') AS waitingCategory,
            CASE WHEN json_extract(gate.business_result_json,'$.reasonCategory')='external_condition_limited'
                 THEN json_extract(gate.business_result_json,'$.reason') END AS waitingReason, gate.kind AS waitingFor,
        EXISTS (SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=w.workflow_id)
            AND w.status IN ('completed','failed','cancelled') AS stopPending
        FROM workflow_jira_runs j JOIN workflows w USING(workflow_id)
        LEFT JOIN jira_execution_history h USING(workflow_id)
        LEFT JOIN workflow_advance_gates gate ON gate.rowid=(
            SELECT g.rowid FROM workflow_advance_gates g WHERE g.workflow_id=w.workflow_id
            AND g.status IN ('pending','held') ORDER BY g.created_at DESC LIMIT 1)
        WHERE j.server_key=? AND j.issue_key=? AND (h.workflow_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id AND n.job_id IS NOT NULL))
        ORDER BY COALESCE(h.started_at,(SELECT MIN(n.started_at) FROM workflow_nodes n
            WHERE n.workflow_id=w.workflow_id),w.created_at),w.created_at,w.workflow_id''', (server, issue)).fetchall()
    executions, rework_number = [], 0
    sop_counts = {}
    for row in rows:
        entry = dict(row)
        tracked = entry.pop('tracked') is not None
        termination = json.loads(entry.pop('termination_json') or '{}')
        entry['startedAt'] = entry['startedAt'] or entry.pop('nodeStartedAt')
        entry.pop('nodeStartedAt', None)
        entry['outcome'] = termination.get('outcome')
        entry['reasonCategory'] = termination.get('reasonCategory', entry.pop('waitingCategory'))
        entry['reason'] = public_text(termination.get('reason', entry.pop('waitingReason')))
        entry['reworkReason'] = public_text(entry['reworkReason'])
        entry['stopPending'] = bool(entry['stopPending'])
        from workflow_allocation import snapshot
        allocation = snapshot(db, entry['workflowId'])
        entry['machines'] = {key: value for key, value in (allocation or {}).items()
                             if key in {'supervisorAgentId', 'executorAgentId', 'supervisorRemark',
                                        'executorRemark', 'supervisorDeleted', 'executorDeleted'}}
        if entry['previousWorkflowId']:
            rework_number += 1
            entry['reworkNumber'] = rework_number
            entry['kind'] = 'rework'
        else:
            entry['reworkNumber'] = None
            entry['kind'] = 'first' if tracked and not executions else 'execution' if tracked else 'legacy'
        from jira_sop import context
        entry.update(context(db, entry['workflowId']))
        entry['executionNumber'] = len(executions) + 1
        sop = entry['sopId']
        entry['sopRetryNumber'] = sop_counts.get(sop, 0) if sop else None
        if sop:
            sop_counts[sop] = entry['sopRetryNumber'] + 1
        entry['retryNumber'] = len(executions)
        from workflow_jira import execution_result
        entry['executionResult'] = execution_result(db, entry['workflowId'])
        executions.append(entry)
    return executions


def rework_history(db, server, issue):
    from workflow_monitor import public_text
    return [{**dict(row), 'reason': public_text(row['reason'])} for row in db.execute('''SELECT workflow_id AS workflowId,started_at AS startedAt,
        previous_workflow_id AS previousWorkflowId,reason FROM jira_execution_history
        WHERE server_key=? AND issue_key=? AND previous_workflow_id IS NOT NULL ORDER BY started_at''', (server, issue))]


def verify_issue(store, config, group, binding, *, existing=False):
    from jira_accounts import usable
    from jira_http import JiraClient
    from jira_runtime import including_query
    with store._connect() as db:
        account = dict(usable(db, config.get('connectionId'), group, existing=existing))
    if account['id'] != binding.get('connectionId') or account['server'] != binding['server'] or account['identity'] != binding['accountId']:
        raise ValueError('Jira 账号与冻结身份不一致。')
    client = JiraClient(account['server'], account['token'])
    if client.identity() != binding['accountId']:
        raise ValueError('Jira 实际账号与冻结身份不一致。')
    if binding['issueKey'] not in client.search(including_query(config['jql'], binding['issueKey'])):
        raise ValueError('固定工单已不符合查询条件，本轮停止，不更换工单。')


async def verify_reservation(gateway, binding):
    with gateway.store._connect() as db:
        row = db.execute('SELECT p.state,c.config_json,c.group_id,p.request_id FROM jira_pool_items p JOIN jira_collections c USING(request_id) WHERE reservation_id=?', (binding['reservationId'],)).fetchone()
    if row['state'] == 'bound':
        return True
    try:
        await asyncio.to_thread(verify_issue, gateway.store, json.loads(row['config_json']), row['group_id'], binding)
    except ValueError:
        cancel(gateway.store, row['request_id'])
        raise
    return True


def prepare_run(store, spec):
    import hashlib
    if not spec.get('jira'):
        return
    context = store.jira_context(spec['workflowId'])
    if context['state'] != 'waiting_claim':
        return
    binding = context['reservation']
    if not binding:
        raise ValueError('历史 Jira 快照缺少中央预约，请使用最新配置运行。')
    verify_issue(store, spec['jira'], spec['groupId'], binding, existing=True)
    result = store.jira_update(spec['workflowId'], 'claim', {'server': binding['server'], 'account': binding['accountAlias'],
        'fingerprint': hashlib.sha256(json.dumps([binding['connectionId'],binding['accountId'],binding['server'],binding['accountAlias']]).encode()).hexdigest(),
        'candidates': [binding['issueKey']]}, central_verified=True)
    if result['state'] != 'claimed':
        raise ValueError('固定工单已被其他运行占用，本轮停止。')


def execution_detail(store, workflow_id):
    from workflow_monitor import public_text
    from workflow_allocation import snapshot as allocation_snapshot
    from workflow_resources import snapshot as resource_snapshot
    with store._connect() as db:
        db.execute('BEGIN')
        row = db.execute("SELECT w.status,w.started_at,w.finished_at,w.response,w.termination_json FROM workflows w JOIN workflow_jira_runs j USING(workflow_id) WHERE w.workflow_id=?", (workflow_id,)).fetchone()
        if row is None:
            return None
        termination = json.loads(row['termination_json'] or '{}')
        steps = [{'nodeId': n['node_id'], 'name': public_text(n['role_name']) or '步骤 ' + str(i + 1),
                  'status': n['status'], 'summary': public_text(n['response'])}
                 for i, n in enumerate(db.execute('SELECT node_id,role_name,status,response FROM workflow_nodes WHERE workflow_id=? ORDER BY position', (workflow_id,)))]
        deliveries = [dict(d) for d in db.execute('SELECT node_id AS nodeId,attempt,status,reference,summary,recorded_at AS recordedAt FROM workflow_jira_deliveries WHERE workflow_id=? ORDER BY recorded_at,node_id,attempt', (workflow_id,))]
        for delivery in deliveries:
            for key in ('reference', 'summary'):
                delivery[key] = public_text(delivery[key])
        from workflow_jira import execution_result
        from jira_sop import context
        return {**context(db, workflow_id), 'executionResult': execution_result(db, workflow_id), 'workflowId': workflow_id, 'status': row['status'], 'summary': public_text(row['response']),
                'reason': public_text(termination.get('reason')), 'steps': steps, 'deliveries': deliveries,
                'allocation': allocation_snapshot(db, workflow_id), 'resources': resource_snapshot(db, workflow_id)}
