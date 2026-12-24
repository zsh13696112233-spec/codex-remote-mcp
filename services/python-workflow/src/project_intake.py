"""运行专用采集回写。分类由步骤返回，数据库只处理归属、幂等和领取。"""
import hashlib
import hmac
import json
import uuid
from collections import Counter

from jira_accounts import text_field
from workflow_allocation import decode
from workflow_jira import ISSUE_KEY
from project_profiles import frozen


def issue_sops(store):
    with store._connect() as db:
        return {'bindings': [dict(row) for row in db.execute("""
            SELECT group_id AS groupId,sop_id AS sopId FROM project_issue_sops ORDER BY group_id,sop_id""")]}


def target_ids(item):
    if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ('groupId', 'sopId')):
        raise ValueError('采集目标无效。')
    try:
        return str(uuid.UUID(item['groupId'])), str(uuid.UUID(item['sopId']))
    except ValueError:
        raise ValueError('采集目标编号无效。') from None


def target_busy_reason(db, group_id, sop_id):
    pending = db.execute("""SELECT 1 FROM jira_collections c JOIN jira_pool_items p USING(request_id)
        WHERE c.group_id=? AND c.sop_id=? AND p.removed=0 AND
        ((c.source='intake' AND p.state IN ('pending','unmatched')) OR p.state='reserved')
        LIMIT 1""", (group_id, sop_id)).fetchone()
    if pending:
        return '该流程仍有待处理或已预约的工单，请先处理或移出工单池。'
    active = db.execute("""SELECT 1 FROM workflow_sop_context s JOIN workflows w USING(workflow_id)
        JOIN workflow_allocations a USING(workflow_id)
        WHERE s.sop_id=? AND a.group_id=? AND (w.status NOT IN ('completed','failed','cancelled')
        OR EXISTS (SELECT 1 FROM workflow_machine_claims m WHERE m.workflow_id=w.workflow_id))
        LIMIT 1""", (sop_id, group_id)).fetchone()
    if active:
        return '该流程仍有运行或机器占用，请等待结束后再删除。'
    return None


def withdraw_target(store, body):
    """与采集回写串行撤下目标，不改变自动接单关系。"""
    group, sop = target_ids(body)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if body.get('operation') == 'change':
            if db.execute('SELECT 1 FROM project_issue_sops WHERE group_id=? AND sop_id=?', (group, sop)).fetchone():
                raise RuntimeError('自动接单流程不能改组或更改接单方式。')
        elif body.get('operation') == 'delete':
            reason = target_busy_reason(db, group, sop)
            if reason:
                raise RuntimeError(reason)
        else:
            raise ValueError('采集目标操作无效。')
        db.execute('DELETE FROM project_target_sops WHERE group_id=? AND id=?', (group, sop))
    return {'withdrawn': True}


def sync_targets(store, body):
    """同步已提交的目标目录，只有明确删除的流程才清理接单关系。"""
    if (not isinstance(body, dict) or set(body) - {'targets', 'deleted'}
            or not isinstance(body.get('targets'), list) or not isinstance(body.get('deleted', []), list)):
        raise ValueError('接单目标列表无效。')
    rows = {}
    for target in body['targets']:
        group, sop = target_ids(target)
        name = target.get('name')
        if not isinstance(name, str) or not name.strip() or len(name) > 1000:
            raise ValueError('接单流程名称无效。')
        try:
            profile = str(uuid.UUID(target['profileId'])) if target.get('profileId') is not None else ''
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ValueError('接单目标编号无效。') from None
        if sop in rows:
            raise ValueError('接单流程重复。')
        rows[sop] = (sop, group, name, profile)
    deleted = {target_ids(item) for item in body.get('deleted', [])}
    if len(deleted) != len(body.get('deleted', [])):
        raise ValueError('已删除的流程重复。')
    if any(sop in rows for _, sop in deleted):
        raise ValueError('已删除的流程不能同时作为采集目标。')
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        # 升级前已删除的流程可能仍有遗留工单，保留其关系，不阻塞其他流程的目录同步。
        deferred = 0
        if deleted:
            bindings = db.execute('SELECT group_id,sop_id FROM project_issue_sops')
            for group, sop in deleted.intersection(map(tuple, bindings)):
                if target_busy_reason(db, group, sop):
                    deferred += 1
                    continue
                db.execute('DELETE FROM project_issue_sops WHERE group_id=? AND sop_id=?', (group, sop))
        db.execute('DELETE FROM project_target_sops')
        db.executemany('INSERT INTO project_target_sops(id,group_id,name,profile_id) VALUES(?,?,?,?)', rows.values())
    result = {'synchronized': len(rows)}
    if deferred:
        result['deferredDeletions'] = deferred
    return result


def targets(db, group, server):
    sops = [dict(row) for row in db.execute("""
        SELECT id,name,NULLIF(profile_id,'') AS defaultProfileId FROM project_target_sops
        WHERE group_id=? ORDER BY name,id""", (group,))]
    profiles = [dict(row) for row in db.execute("""
        SELECT profile_id AS id,name,username<>'' AND token<>'' AS ready
        FROM project_profile_versions v WHERE group_id=? AND server=?
        AND version=(SELECT MAX(version) FROM project_profile_versions WHERE profile_id=v.profile_id)
        ORDER BY name,id""", (group, server))]
    return sops, profiles


def callback(store, workflow, bearer, body):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        run = db.execute("""SELECT w.spec_json,w.spec_zlib,r.capability_hash,r.review FROM project_runtime r
            JOIN workflows w USING(workflow_id) JOIN workflow_machine_claims m ON
            m.workflow_id=r.workflow_id AND m.agent_id=r.executor_id
            WHERE r.workflow_id=? AND w.status='running' AND r.cleaned=0 AND r.ready=1""", (workflow,)).fetchone()
        if not run or not hmac.compare_digest(hashlib.sha256(bearer.encode()).hexdigest(), run['capability_hash']):
            raise PermissionError('本轮采集身份已失效。')
        spec = decode(run)
        if spec['projectProfile']['mode'] != 'collector':
            return review_issue(db, workflow, spec, run['review'], body)
        return collect_issues(db, workflow, spec, bearer, body)


def review_issue(db, workflow, spec, previous_decision, body):
    if body is None:
        return {'decision': previous_decision}
    if not isinstance(body, dict) or set(body) != {'decision'} or body['decision'] not in ('confirmed', 'invalid', 'defer'):
        raise ValueError('请提交本轮固定工单的复核结果。')
    decision = body['decision']
    if previous_decision and previous_decision != decision:
        raise RuntimeError('本轮工单复核结果已经固定。')
    if not previous_decision:
        db.execute('UPDATE project_runtime SET review=? WHERE workflow_id=?', (decision, workflow))
        if decision != 'confirmed':
            from project_runtime import update_candidate
            update_candidate(db, spec, decision == 'invalid')
    return {'decision': decision}


def intake_people(value, token, bearer, now):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {'developers', 'assignedBy'}:
        raise ValueError('采集人员仅支持开发人和分配人。')

    def person(name):
        if (not isinstance(name, str) or not name.strip() or len(name) > 160
                or any(ord(c) < 32 for c in name) or token in name or bearer in name):
            raise ValueError('采集人员姓名无效。')
        return name.strip()

    developers = value.get('developers')
    if developers is not None and (not isinstance(developers, list) or len(developers) > 100):
        raise ValueError('开发人须为最多 100 人的列表。')
    names = list(dict.fromkeys(person(name) for name in developers or []))
    assigned_by = value.get('assignedBy')
    if assigned_by not in (None, ''):
        assigned_by = person(assigned_by)
    developer_status = 'unavailable' if developers is None else 'empty'
    data = {
        'developers': names,
        'developerStatus': 'resolved' if names else developer_status,
        'assignedBy': assigned_by or None,
        'assignee': '',
        'assigneeStatus': 'unavailable',
        'collectedAt': now,
    }
    return json.dumps(data, ensure_ascii=False)


def classify_item(item, seen, token, bearer, sops, profiles):
    allowed = {'issueKey', 'title', 'issueType', 'status', 'targetSopId', 'projectProfileId', 'reason', 'priority', 'people'}
    if not isinstance(item, dict) or set(item) - allowed:
        raise ValueError('采集工单字段无效。')
    if any(isinstance(value, str) and (token in value or bearer in value) for value in item.values()):
        raise ValueError('工单展示字段不能包含运行凭据。')
    key = text_field(item, 'issueKey', 128)
    if not ISSUE_KEY.fullmatch(key) or key in seen:
        raise ValueError('工单编号无效或批内重复。')
    seen.add(key)
    target = item.get('targetSopId')
    if target is not None and not isinstance(target, str):
        raise ValueError('目标 SOP 编号无效。')
    reason = text_field(item, 'reason', 500)
    if target and target not in sops:
        target = None
        reason = '目标流程不存在或名称不唯一。' + reason
    sop = sops.get(target, {})
    requested = item.get('projectProfileId')
    if requested is not None and (not isinstance(requested, str) or not requested.strip()):
        raise ValueError('挂载资料编号无效。')
    profile_id = requested or sop.get('defaultProfileId')
    profile = profiles.get(profile_id)
    if requested and profile and profile['ambiguous']:
        profile = None
    if not profile and (target or requested):
        reason = ('挂载资料不存在或名称不唯一。' if profile_id else '未分配资料，流程也未挂载资料。') + reason
    elif profile and not profile['ready']:
        reason = '挂载资料缺少 Jira 账号或 Token。' + reason
    details = {
        'projectProfileId': profile['id'] if profile else None,
        'projectProfileName': profile['name'] if profile else None,
        'profileFromSop': bool(profile and not requested),
        'issueType': text_field(item, 'issueType', 160),
        'jiraStatus': {'name': text_field(item, 'status', 160)},
        'targetSopName': sop.get('name'),
        'classificationReason': reason,
    }
    if item.get('priority'):
        details['priority'] = text_field(item, 'priority', 100)
    return key, text_field(item, 'title', 1000), target or None, details


def intake_collection(db, spec, server, target, name, now):
    identifier = str(uuid.uuid4())
    db.execute("""INSERT INTO jira_collections(request_id,task_id,group_id,name,source,config_json,state,
        created_at,finished_at,server_key,sop_id,sop_name) VALUES(?,?,?,?,'intake','{}','ready',?,?,?,?,?)""",
        (identifier, spec['taskDefinitionId'], spec['groupId'], spec['name'], now, now, server, target, name))
    return identifier


def invalidate_pending(db, group, server, key):
    db.execute("""UPDATE jira_pool_items SET state='invalid' WHERE server_key=? AND issue_key=? AND state='pending'
        AND request_id IN (SELECT request_id FROM jira_collections WHERE group_id=? AND
        json_extract(config_json,'$.source')='sop')""", (server, key, group))


def can_requeue_blocked(db, workflow, group, candidate):
    from jira_pool import issue_available
    # 只看当前领取记录，避免历史阻断覆盖后续成功。采集开始前必须已阻断，不能按回写时间判断。
    server, key = candidate['server_key'], candidate['issue_key']
    blocked = db.execute("""SELECT 1 FROM jira_issue_claims c
        JOIN workflows w USING(workflow_id)
        JOIN workflow_allocations a USING(workflow_id)
        JOIN workflow_sop_context s USING(workflow_id)
        JOIN workflows collector ON collector.workflow_id=?
        WHERE c.server_key=? AND c.issue_key=? AND a.group_id=? AND s.sop_id=?
        AND w.status='failed' AND json_extract(w.termination_json,'$.outcome')='blocked'
        AND w.finished_at < collector.started_at""",
        (workflow, server, key, group, candidate['sop_id'])).fetchone()
    return blocked is not None and issue_available(db, server, key)


def collect_issues(db, workflow, spec, bearer, body):
    from workflow_store import utc_now
    group = spec['groupId']
    profile = frozen(db, spec['projectProfile']['revision'], group)
    options, cards = targets(db, group, profile['server'])
    if body is None:
        return {'sops': options, 'profiles': [{'id': p['id'], 'name': p['name']} for p in cards]}
    if not isinstance(body, dict) or set(body) != {'batchId', 'issues'} or not isinstance(body['issues'], list) or len(body['issues']) > 1000:
        raise ValueError('请提交批次编号和最多 1000 张工单。')
    batch = str(uuid.UUID(text_field(body, 'batchId', 36)))
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    receipt = db.execute('SELECT digest,receipt FROM project_intake_batches WHERE workflow_id=? AND batch_id=?',
                         (workflow, batch)).fetchone()
    if receipt:
        if receipt['digest'] != digest:
            raise ValueError('同一批次不能提交不同内容。')
        return json.loads(receipt['receipt'])
    name_counts = Counter(s['name'] for s in options)
    sops = {s['id']: s for s in options if name_counts[s['name']] == 1}
    profile_counts = Counter(p['name'] for p in cards)
    profiles = {p['id']: dict(p, ambiguous=profile_counts[p['name']] > 1) for p in cards}
    now = utc_now()
    seen = set()
    counts = {'received': 0, 'matched': 0, 'unmatched': 0}
    collections = {}
    for item in body['issues']:
        key, title, target, details = classify_item(
            item, seen, profile['token'], bearer, sops, profiles)
        people_json = intake_people(item.get('people'), profile['token'], bearer, now)
        old = db.execute("""SELECT p.*,c.sop_id FROM jira_pool_items p JOIN jira_collections c USING(request_id)
            WHERE c.source='intake' AND c.group_id=? AND p.server_key=? AND p.issue_key=?""", (group, profile['server'], key)).fetchone()
        reserved = old and db.execute("""SELECT 1 FROM jira_pool_items p JOIN jira_collections c USING(request_id)
            WHERE p.server_key=? AND p.issue_key=? AND p.state='reserved' AND c.group_id=? AND c.sop_id=?
            AND json_extract(c.config_json,'$.source')='sop'""", (profile['server'], key, group, old['sop_id'])).fetchone()
        # 预约后仍刷新标题和人员，保留已领取的分类直至绑定或取消。
        if reserved:
            target, details = old['sop_id'], json.loads(old['details_json'])
        if target not in collections:
            collections[target] = intake_collection(db, spec, profile['server'], target, details['targetSopName'], now)
        identifier = collections[target]
        matched = bool(reserved or (target and profiles.get(details['projectProfileId'], {}).get('ready')))
        state = 'pending' if matched else 'unmatched'
        if old:
            previous = json.loads(old['details_json'])
            same_route = (old['sop_id'] == target and previous['jiraStatus'] == details['jiraStatus']
                          and previous['issueType'] == details['issueType'])
            same_card = (previous.get('projectProfileId') == details['projectProfileId']
                         and previous.get('profileFromSop') == details['profileFromSop'])
            if not same_route or not same_card or not matched:
                invalidate_pending(db, group, profile['server'], key)
            requeue = (same_route and matched and old['state'] == 'consumed'
                       and can_requeue_blocked(db, workflow, group, old))
            if same_route and old['state'] in ('consumed', 'invalid') and not requeue:
                state = old['state']
                # 仅更换卡片不能再次派发已领取工单，也不能改变本轮复核的归属。
                for field in ('projectProfileId', 'projectProfileName', 'profileFromSop'):
                    details[field] = previous.get(field)
            db.execute("""UPDATE jira_pool_items SET request_id=?,title=?,people_json=?,details_json=?,
                       details_checked_at=?,state=?,candidate_queued_at=?,removed=0 WHERE id=?""",
                       (identifier, title, people_json, json.dumps(details), now, state,
                        now if old['removed'] or requeue else old['candidate_queued_at'], old['id']))
        else:
            db.execute("""INSERT INTO jira_pool_items(request_id,server_key,issue_key,title,people_json,details_json,
                details_checked_at,candidate_queued_at,state) VALUES(?,?,?,?,?,?,?,?,?)""",
                (identifier, profile['server'], key, title, people_json, json.dumps(details), now, now, state))
        db.execute('UPDATE jira_collections SET count=count+1 WHERE request_id=?', (identifier,))
        if target and state in ('pending', 'unmatched'):
            db.execute('INSERT OR IGNORE INTO project_issue_sops(group_id,sop_id) VALUES(?,?)', (group, target))
        counts['received'] += 1
        counts['matched' if matched else 'unmatched'] += 1
    if not collections:
        intake_collection(db, spec, profile['server'], None, None, now)
    db.execute('INSERT INTO project_intake_batches VALUES(?,?,?,?)', (workflow, batch, digest, json.dumps(counts)))
    return counts


def completion_error(db, spec, node_id, outcome):
    if outcome == 'blocked' or spec['projectProfile']['mode'] == 'standard':
        return None
    workflow = spec['workflowId']
    if spec['projectProfile']['mode'] == 'business':
        row = db.execute('SELECT review FROM project_runtime WHERE workflow_id=?', (workflow,)).fetchone()
        expected = 'invalid' if outcome == 'no_task' else 'confirmed'
        if not row or row['review'] != expected:
            return '未收到与步骤结果一致的工单复核回执。'
    else:
        more = db.execute("""SELECT 1 FROM workflow_nodes WHERE workflow_id=? AND node_id<>?
            AND status NOT IN ('completed','skipped') LIMIT 1""", (workflow, node_id)).fetchone()
        if (not more or outcome == 'no_task') and not db.execute(
                'SELECT 1 FROM project_intake_batches WHERE workflow_id=? LIMIT 1', (workflow,)).fetchone():
            return '采集结束前须提交本轮清单并取得入库回执，零工单请提交空清单。'
    return None


async def intake_route(request):
    from starlette.responses import JSONResponse
    from workflow_gateway import _database_call, _internal_error_response
    try:
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer ') or len(auth) > 256:
            raise PermissionError('缺少本轮采集身份。')
        body = None
        if request.method == 'POST':
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > 8 * 1024 * 1024:
                    raise ValueError('采集批次超过 8 MiB，请分批提交。')
                data.extend(chunk)
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError('采集请求须为对象。')
        result = await _database_call(callback, request.app.state.gateway.store, request.path_params['workflow_id'],
            auth[7:], body)
        return JSONResponse(result)
    except (ValueError, PermissionError, RuntimeError) as error:
        return _internal_error_response(error)
