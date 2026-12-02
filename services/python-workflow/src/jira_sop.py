"""采集范围与冻结 SOP 身份；不修改业务快照或授予派发资格。"""
import uuid


def identity(value):
    if not isinstance(value, dict):
        raise ValueError('SOP 归属必须是对象。')
    identifier, name = value.get('sopId'), value.get('sopName')
    if identifier is None and name is None:
        return None, None
    if not isinstance(identifier, str) or not isinstance(name, str) or not name.strip() or len(name) > 1000:
        raise ValueError('SOP 编号或名称无效。')
    return str(uuid.UUID(identifier)), name


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS workflow_sop_context (
            workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id),
            sop_id TEXT NOT NULL, sop_name TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_workflow_sop ON workflow_sop_context(sop_id,workflow_id);
        CREATE TABLE IF NOT EXISTS jira_polling_scopes (
            task_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, sop_id TEXT, sop_name TEXT,
            config_json TEXT NOT NULL);
    ''')
    db.execute('BEGIN IMMEDIATE')
    columns = {r[1] for r in db.execute('PRAGMA table_info(jira_collections)')}
    for column in ('sop_id', 'sop_name'):
        if column not in columns:
            db.execute(f'ALTER TABLE jira_collections ADD COLUMN {column} TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS idx_jira_collection_sop ON jira_collections(sop_id,group_id)')
    # 分发中心按稳定时间顺序翻页，索引同时覆盖分组和 SOP 筛选。
    db.execute('''CREATE INDEX IF NOT EXISTS idx_jira_collection_page
        ON jira_collections(created_at,request_id,group_id,sop_id)''')
    db.execute("""CREATE INDEX IF NOT EXISTS idx_jira_poll_ready_finished
        ON jira_collections(task_id,group_id,sop_id,finished_at) WHERE source='poll' AND state='ready'""")


def register(db, workflow_id, value):
    identifier, name = identity(value)
    if identifier is None:
        return
    old = db.execute('SELECT sop_id,sop_name FROM workflow_sop_context WHERE workflow_id=?', (workflow_id,)).fetchone()
    # 名称是首次登记时的展示快照；同一 SOP 改名不构成身份变更。
    if old and old['sop_id'] != identifier:
        raise ValueError('运行冻结的 SOP 身份不能修改。')
    db.execute('INSERT OR IGNORE INTO workflow_sop_context SELECT workflow_id,?,? FROM workflows WHERE workflow_id=?',
               (identifier, name, workflow_id))


def context(db, workflow_id):
    row = db.execute('SELECT sop_id AS sopId,sop_name AS sopName FROM workflow_sop_context WHERE workflow_id=?', (workflow_id,)).fetchone()
    return dict(row) if row else {'sopId': None, 'sopName': None}


def current_sources_for_page(db, rows, group):
    """在当前页涉及的采集范围内，分别读取最近成功批次和最新一次采集状态。"""
    if not rows:
        return {}
    placeholders = ','.join('(?,?)' for _ in rows)
    keys = [value for row in rows for value in (row['server_key'], row['issue_key'])]
    matches = db.execute(f"""
        WITH page(server_key,issue_key) AS (VALUES {placeholders}),
        page_scopes AS (
            SELECT DISTINCT s.task_id,s.group_id,s.sop_id,s.config_json FROM page
            CROSS JOIN jira_pool_items p USING(server_key,issue_key)
            JOIN jira_collections c USING(request_id)
            JOIN jira_polling_scopes s ON s.task_id=c.task_id AND s.group_id=c.group_id
                AND s.sop_id IS c.sop_id AND s.config_json=c.config_json
            WHERE c.source='poll' AND c.state='ready' AND (?='' OR s.group_id=?)),
        batches AS (
            SELECT DISTINCT
                (SELECT x.request_id FROM jira_collections x WHERE x.task_id=s.task_id
                    AND x.group_id=s.group_id AND x.sop_id IS s.sop_id AND x.config_json=s.config_json
                    AND x.source='poll' AND x.state='ready'
                    ORDER BY x.finished_at DESC,x.rowid DESC LIMIT 1) AS request_id,
                (SELECT x.state FROM jira_collections x WHERE x.task_id=s.task_id
                    AND x.group_id=s.group_id AND x.sop_id IS s.sop_id AND x.config_json=s.config_json
                    AND x.source='poll' ORDER BY x.created_at DESC,x.rowid DESC LIMIT 1) AS collectionState
            FROM page_scopes s)
        SELECT p.server_key,p.issue_key,c.task_id AS taskId,c.name,c.group_id AS groupId,
            c.sop_id AS sopId,c.sop_name AS sopName,c.finished_at AS checkedAt,b.collectionState
        FROM batches b CROSS JOIN jira_collections c USING(request_id)
        JOIN jira_pool_items p USING(request_id)
        WHERE (p.server_key,p.issue_key) IN (SELECT server_key,issue_key FROM page)
        ORDER BY c.name,c.task_id""", (*keys, group, group))
    sources = {}
    for match in matches:
        source = dict(match)
        key = (source.pop('server_key'), source.pop('issue_key'))
        sources.setdefault(key, []).append(source)
    return sources
