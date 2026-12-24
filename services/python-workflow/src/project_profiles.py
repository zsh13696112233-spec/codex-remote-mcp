"""项目资料及不可变版本。公开投影不包含凭据。"""
from pathlib import PureWindowsPath
import json
import uuid

from jira_accounts import text_field

PROJECT_JIRA_SERVER = "http://log.youkia.com:8084"


def initialize(db):
    db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_jira_bound_workflow ON jira_pool_items(workflow_id) WHERE state='bound';
        CREATE TABLE IF NOT EXISTS project_profile_versions(
            revision TEXT PRIMARY KEY, profile_id TEXT NOT NULL, version INTEGER NOT NULL,
            group_id TEXT NOT NULL REFERENCES agent_groups(id), name TEXT NOT NULL,
            server TEXT NOT NULL, username TEXT NOT NULL, token TEXT NOT NULL, cwd TEXT NOT NULL,
            UNIQUE(profile_id,version));
        CREATE TABLE IF NOT EXISTS project_runtime(
            workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id),
            executor_id TEXT NOT NULL, launcher TEXT NOT NULL, capability_hash TEXT NOT NULL,
            review TEXT, ready INTEGER NOT NULL DEFAULT 0, cleaned INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS project_intake_batches(
            workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id), batch_id TEXT NOT NULL,
            digest TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(workflow_id,batch_id));
        CREATE TABLE IF NOT EXISTS project_target_sops(
            id TEXT PRIMARY KEY, group_id TEXT NOT NULL, name TEXT NOT NULL, profile_id TEXT NOT NULL);
    """)

    db.execute('BEGIN IMMEDIATE')
    columns = {r[1] for r in db.execute('PRAGMA table_info(project_profile_versions)')}
    if 'fields_json' not in columns:
        db.execute("ALTER TABLE project_profile_versions ADD COLUMN fields_json TEXT NOT NULL DEFAULT '{}'")
        # 历史运行仍引用旧版本。不同地址的旧凭据不能自动转发到统一地址。
        for row in db.execute("""SELECT * FROM project_profile_versions p WHERE server<>?
                AND version=(SELECT MAX(version) FROM project_profile_versions WHERE profile_id=p.profile_id)""",
                              (PROJECT_JIRA_SERVER,)).fetchall():
            db.execute("""INSERT INTO project_profile_versions
                (revision,profile_id,version,group_id,name,server,username,token,cwd)
                VALUES(?,?,?,?,?,?,?,'',?)""", (str(uuid.uuid4()), row['profile_id'], row['version'] + 1,
                row['group_id'], row['name'], PROJECT_JIRA_SERVER, row['username'], row['cwd']))
    if 'credentials_json' not in columns:
        # Jira 沿用专用列和历史版本，其他系统的凭据与步骤可见资料隔离。
        db.execute("ALTER TABLE project_profile_versions ADD COLUMN credentials_json TEXT NOT NULL DEFAULT '{}'")
    db.commit()


def visible_fields(encoded):
    fields = json.loads(encoded)
    # 旧版本允许任意字段，不能将曾经公开的同名字段当作有效凭据。
    fields.pop('credentials', None)
    return fields


def public(row):
    result = {key: row[column] for key, column in (
        ('id', 'profile_id'), ('revision', 'revision'), ('version', 'version'), ('groupId', 'group_id'),
        ('name', 'name'), ('server', 'server'), ('username', 'username'), ('workingDirectory', 'cwd'))}
    keys = list(json.loads(row['credentials_json']))
    if row['username'] or row['token']:
        keys.insert(0, 'jira')
    return dict(result, fields=visible_fields(row['fields_json']), hasToken=bool(row['token']), credentialKeys=keys)


def latest(db, identifier):
    row = db.execute('SELECT * FROM project_profile_versions WHERE profile_id=? ORDER BY version DESC LIMIT 1',
                     (identifier,)).fetchone()
    if not row:
        raise ValueError('项目资料不存在。')
    return row


def edit_token(store, identifier, body):
    """供查看或编辑当前资料使用，历史版本和其他系统凭据不对外提供。"""
    if not isinstance(body, dict) or set(body) != {'groupId', 'version'} or type(body['version']) is not int:
        raise ValueError('请提供项目资料的分组和版本。')
    with store._connect() as db:
        row = latest(db, identifier)
        if row['group_id'] != body['groupId'] or row['version'] != body['version']:
            raise RuntimeError('资料已修改或分组不符，请刷新。')
        return {'token': row['token']}


def frozen(db, revision, group):
    row = db.execute('''SELECT profile_id, cwd, server, username, token, revision AS id,
                        username AS identity, username AS executor_alias FROM project_profile_versions
                        WHERE revision=? AND group_id=?''',
                     (revision, group)).fetchone()
    if not row:
        raise ValueError('项目资料版本或所属分组无效。')
    return row


def require_jira(profile):
    missing = [label for key, label in [('username', 'Jira 登录账号'), ('token', 'Jira Token')] if not profile[key]]
    if missing:
        raise ValueError('项目资料缺少' + '、'.join(missing) + '，请补全后重新触发。')


def encode_fields(fields):
    if not isinstance(fields, dict):
        raise ValueError('自定义资料必须是 JSON 对象。')
    encoded = json.dumps(fields, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(encoded) > 20000:
        raise ValueError('自定义资料最多允许 20000 个字符。')
    return encoded


def check_public_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.strip().lower() == 'credentials':
                raise ValueError('凭据请放在自定义资料顶层的小写 credentials 中。')
            check_public_keys(child)
    elif isinstance(value, list):
        for child in value:
            check_public_keys(child)


def profile_credentials(body, old):
    previous = json.loads(old['credentials_json']) if old else {}
    if 'credentials' in body:
        if {'username', 'token', 'clearToken'} & body.keys():
            raise ValueError('请只在 credentials.jira 中填写 Jira 账号和 Token。')
        credentials = body['credentials']
        if not isinstance(credentials, dict):
            raise ValueError('credentials 必须是 JSON 对象。')
        others = {}
        for key, value in credentials.items():
            if key == 'jira':
                continue
            if not key.strip() or key != key.strip() or key.lower() == 'jira' or any(ord(c) < 32 for c in key):
                raise ValueError('凭据名称无效，Jira 请使用小写 jira。')
            if value is None:
                value = previous.get(key)
            if not isinstance(value, dict) or not value:
                raise ValueError('请为新增凭据填写非空 JSON 对象，null 仅用于保留原凭据。')
            others[key] = value
        jira = credentials.get('jira', {})
        if not isinstance(jira, dict) or jira.keys() - {'username', 'token'}:
            raise ValueError('credentials.jira 仅支持 username 和 token。')
        token = jira.get('token', '')
        retain = token is None
        if retain and (not old or not old['token']):
            raise ValueError('没有可保留的 Jira Token，请填写新 Token。')
    else:
        # 旧版表单仍可更新 Jira，不触碰其他凭据。
        others = previous
        if old and not {'username', 'token', 'clearToken'} & body.keys():
            return old['username'], old['token'], old['credentials_json']
        jira = body
        token = body.get('token', '')
        clear = body.get('clearToken', False)
        if type(clear) is not bool or (clear and token):
            raise ValueError('清除 Token 与填写新 Token 不能同时使用。')
        retain = old and token == '' and not clear
    username = text_field(jira, 'username', 128) if jira.get('username') not in ('', None) else ''
    if retain:
        token = old['token']
    if not isinstance(token, str) or len(token) > 8192 or any(not 33 <= ord(c) <= 126 for c in token):
        raise ValueError('请填写有效的 Jira Token。')
    if old and token and token == old['token'] and old['username'] and old['username'] != username:
        raise ValueError('更换 Jira 账号时请填写新 Token 或清除原 Token。')
    return username, token, encode_fields(others)


def manage(store, method, identifier, group, body):
    with store._connect() as db:
        if method == 'GET':
            if identifier:
                return public(latest(db, identifier))
            return {'profiles': [public(row) for row in db.execute(
                """SELECT * FROM project_profile_versions p WHERE group_id=? AND version=(
                 SELECT MAX(version) FROM project_profile_versions WHERE profile_id=p.profile_id) ORDER BY name""", (group,))]}
        if not isinstance(body, dict) or set(body) - {'groupId', 'name', 'server', 'username', 'workingDirectory', 'token', 'version', 'fields', 'clearToken', 'credentials'}:
            raise ValueError('项目资料格式无效。')
        group = text_field(body, 'groupId', 36)
        name = text_field(body, 'name', 100)
        if body.get('server', PROJECT_JIRA_SERVER) != PROJECT_JIRA_SERVER:
            raise ValueError('项目资料使用平台统一的 Jira 地址。')
        cwd = text_field(body, 'workingDirectory', 1000) if body.get('workingDirectory') not in ('', None) else ''
        if cwd and (not PureWindowsPath(cwd).is_absolute() or '..' in PureWindowsPath(cwd).parts):
            raise ValueError('工程目录必须为执行机上的绝对路径。')
        fields = body.get('fields')
        if isinstance(fields, dict) and 'credentials' in fields:
            if 'credentials' in body:
                raise ValueError('请勿重复提交 credentials。')
            fields = fields.copy()
            body = dict(body, credentials=fields.pop('credentials'))
        if 'fields' in body:
            check_public_keys(fields)
            fields = encode_fields(fields)
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM agent_groups WHERE id=? AND deleted_at IS NULL', (group,)).fetchone():
            raise ValueError('项目资料分组无效。')
        old = latest(db, identifier) if identifier else None
        if old and (old['version'] != body.get('version') or old['group_id'] != group):
            raise RuntimeError('资料已修改或分组不符，请刷新。')
        if 'fields' not in body:
            fields = old['fields_json'] if old else '{}'
        username, token, credentials = profile_credentials(body, old)
        identifier = identifier or str(uuid.uuid4())
        db.execute("""INSERT INTO project_profile_versions
                   (revision,profile_id,version,group_id,name,server,username,token,cwd,fields_json,credentials_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   (str(uuid.uuid4()), identifier, old['version'] + 1 if old else 1, group,
                    name, PROJECT_JIRA_SERVER, username, token, cwd, fields, credentials))
        return public(latest(db, identifier))
