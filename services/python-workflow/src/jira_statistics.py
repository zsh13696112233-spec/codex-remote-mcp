"""分发中心按工单最后结束结果统计，不修改历史数据。"""
import json
import uuid
from collections import Counter
from datetime import date, datetime, time, timedelta

from workflow_allocation import decode
from workflow_jira import execution_result, flow_status
from workflow_outcomes import EXTERNAL_LIMIT
from workflow_monitor import public_text
from workflow_store import utc_now


def finished_bounds(start_date, end_date):
    if start_date is None and end_date is None:
        return None, None
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        if start.isoformat() != start_date or end.isoformat() != end_date or start > end:
            raise ValueError
        # 北京时间自然日转为 UTC 左闭右开区间，保留结束日最后一秒的所有小数位。
        lower = datetime.combine(start, time.min) - timedelta(hours=8)
        upper = datetime.combine(end, time.min) + timedelta(hours=16)
        return lower.isoformat(), upper.isoformat()
    except (TypeError, ValueError, OverflowError):
        raise ValueError('请填写有效的开始和结束日期，开始日期不能晚于结束日期。') from None


def issue_rows(db, group, project, sop_id, start, end):
    return db.execute('''WITH issues AS (
          SELECT p.server_key,p.issue_key,MIN(p.id) AS id,MIN(p.removed) AS removed
          FROM jira_pool_items p JOIN jira_collections c USING(request_id)
          WHERE (:group='' OR c.group_id=:group) AND (:project='' OR substr(p.issue_key,1,instr(p.issue_key,'-')-1)=:project)
            AND (:sop='' OR c.sop_id=:sop OR EXISTS (SELECT 1 FROM workflow_jira_runs j
                JOIN workflow_sop_context s USING(workflow_id) WHERE j.server_key=p.server_key AND j.issue_key=p.issue_key AND s.sop_id=:sop))
          GROUP BY p.server_key,p.issue_key
        ), ended AS (
          SELECT j.server_key,j.issue_key,w.workflow_id,w.finished_at,
            ROW_NUMBER() OVER (PARTITION BY j.server_key,j.issue_key ORDER BY w.finished_at DESC,j.rowid DESC) AS position
          FROM workflow_jira_runs j JOIN workflows w USING(workflow_id)
          WHERE (:sop='' OR EXISTS (SELECT 1 FROM workflow_sop_context s WHERE s.workflow_id=w.workflow_id AND s.sop_id=:sop))
            AND w.status IN ('completed','failed','cancelled')
            AND (:start IS NULL OR (w.finished_at>=:start AND w.finished_at<:end))
            AND (EXISTS(SELECT 1 FROM jira_execution_history h WHERE h.workflow_id=w.workflow_id)
              OR EXISTS(SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id AND n.job_id IS NOT NULL))
        ) SELECT i.*,e.workflow_id,e.finished_at FROM issues i LEFT JOIN ended e
          ON e.server_key=i.server_key AND e.issue_key=i.issue_key AND e.position=1
          WHERE (:start IS NULL AND i.removed=0) OR e.workflow_id IS NOT NULL ORDER BY i.id DESC''',
          {'group': group, 'project': project, 'sop': sop_id, 'start': start, 'end': end}).fetchall()


def sop_rows(db, group, project, sop_id, items, start, end):
    # 同一 SOP 的进行中重试只标记处理中，排名优先取最后结束的实际业务执行。
    return db.execute('''WITH runs AS (
        SELECT j.rowid AS run_id,j.server_key,j.issue_key,w.workflow_id,w.status,w.finished_at,
            w.termination_json,s.sop_id,s.sop_name,a.group_id,
            w.status IN ('completed','failed','cancelled') AS ended
        FROM workflow_jira_runs j JOIN workflows w USING(workflow_id)
        LEFT JOIN workflow_sop_context s USING(workflow_id)
        LEFT JOIN workflow_allocations a USING(workflow_id)
        WHERE j.server_key IS NOT NULL AND j.issue_key IS NOT NULL
            AND (:group='' OR a.group_id=:group)
            AND (:project='' OR substr(j.issue_key,1,instr(j.issue_key,'-')-1)=:project)
            AND ((:all_sops AND :sop='') OR COALESCE(s.sop_id,'')=:sop)
            AND (:start IS NULL OR (w.finished_at>=:start AND w.finished_at<:end))
            AND (w.status NOT IN ('completed','failed','cancelled')
                OR EXISTS (SELECT 1 FROM jira_execution_history h WHERE h.workflow_id=w.workflow_id)
                OR EXISTS (SELECT 1 FROM workflow_nodes n WHERE n.workflow_id=w.workflow_id AND n.job_id IS NOT NULL))
    ), ranked AS (
        SELECT *,MIN(run_id) OVER issue AS id,MAX(1-ended) OVER issue AS active,
            ROW_NUMBER() OVER (issue ORDER BY ended DESC,finished_at DESC,run_id DESC) AS position
        FROM runs WINDOW issue AS (PARTITION BY server_key,issue_key,sop_id)
    )
    SELECT * FROM ranked WHERE position=1 AND ended=1 ORDER BY id DESC''',
        {'group': group, 'project': project, 'sop': sop_id, 'all_sops': not items, 'start': start, 'end': end})


def summarize_sops(db, rows):
    groups = {}
    for row in rows:
        entry = groups.setdefault(row['sop_id'], {'sopId': row['sop_id'], 'sopName': row['sop_name'],
                                                   'total': 0, 'passed': 0, 'blocked': 0, EXTERNAL_LIMIT: 0})
        entry['total'] += 1
        flow = flow_status(db, row['workflow_id'], row['status'], row['termination_json'])
        if flow in ('passed', 'blocked', EXTERNAL_LIMIT):
            entry[flow] += 1
    return {'sopResults': list(groups.values()), 'sops': [], 'generatedAt': utc_now()}


def statistics(store, group='', project='', *, items=False, category='', developer='', before=None, sop_id='',
               page=None, limit=50, by_sop=False, start_date=None, end_date=None):
    from jira_pagination import validate_page, page_window
    validate_page(page, limit, before)
    start, end = finished_bounds(start_date, end_date)
    if sop_id:
        uuid.UUID(sop_id)
    if group:
        uuid.UUID(group)
    if any(not isinstance(v, str) or len(v) > 160 for v in (project, category, developer)):
        raise ValueError('统计筛选参数无效。')
    if category not in ('', 'passed', 'other', 'completed_no_submission', 'rework_required', 'fully_submitted', 'limited_submitted', 'blocked', 'abnormal', EXTERNAL_LIMIT, 'cancelled', 'unknown', 'pending', 'submission_unknown', 'no_task'):
        raise ValueError('统计结果分类无效。')
    with store._connect() as db:
        db.execute('BEGIN')
        if by_sop:
            rows = sop_rows(db, group, project, sop_id, items, start, end)
            if not items:
                return summarize_sops(db, rows)
        else:
            rows = issue_rows(db, group, project, sop_id, start, end)
        data = []
        for row in rows:
            if by_sop:
                group_ids = [row['group_id']] if row['group_id'] else []
                active = row['active']
            else:
                sources = db.execute('''SELECT DISTINCT c.group_id FROM jira_pool_items p JOIN jira_collections c USING(request_id)
                  WHERE p.server_key=? AND p.issue_key=? AND (?='' OR c.group_id=?)
                  AND (p.removed=0 OR ? IS NOT NULL)''',
                  (row['server_key'], row['issue_key'], group, group, row['workflow_id'])).fetchall()
                group_ids = [s[0] for s in sources]
                active = start is None and db.execute('''SELECT 1 FROM workflow_jira_runs j JOIN workflows w USING(workflow_id)
                  WHERE j.server_key=? AND j.issue_key=? AND w.status NOT IN ('completed','failed','cancelled')
                  AND (?='' OR EXISTS (SELECT 1 FROM workflow_sop_context s WHERE s.workflow_id=w.workflow_id AND s.sop_id=?)) LIMIT 1''', (row['server_key'],row['issue_key'],sop_id,sop_id)).fetchone()
            title = db.execute('SELECT title FROM jira_pool_items WHERE server_key=? AND issue_key=? ORDER BY id DESC LIMIT 1',
                               (row['server_key'], row['issue_key'])).fetchone()
            result = execution_result(db, row['workflow_id']) if row['workflow_id'] else None
            status, name = 'pending', '开发人未获取'
            flow, submission = None, 'unknown'
            reason = None
            if result:
                run = db.execute('SELECT status,spec_json,spec_zlib,jira_context_json,termination_json FROM workflows WHERE workflow_id=?', (row['workflow_id'],)).fetchone()
                flow, submission = result['flowStatus'], result['submissionStatus']
                status = ({'full':'fully_submitted','limited':'limited_submitted','none':'completed_no_submission','unknown':'submission_unknown'}[submission]
                          if flow == 'passed' else flow or 'unknown')
                if items and flow == EXTERNAL_LIMIT:
                    reason = public_text(json.loads(run['termination_json'])['reason'])
                people = result.get('developers') or decode(run).get('jiraReservation', {}).get('people', {}).get('developers', [])
                if not people:
                    context = json.loads(run['jira_context_json'] or '{}')
                    if context.get('developerStatus') == 'resolved':
                        people = [context.get('developerName')]
                if len(people) == 1 and people[0]:
                    name = people[0]
            elif row['workflow_id'] is None:
                # 尚无结束结果时，按最近采集的开发人归属；已有结果仍使用该轮快照。
                candidate = db.execute('''SELECT p.people_json FROM jira_pool_items p
                  JOIN jira_collections c USING(request_id)
                  WHERE p.server_key=? AND p.issue_key=? AND p.removed=0
                  ORDER BY COALESCE(json_extract(p.people_json,'$.collectedAt'),c.finished_at) DESC,p.id DESC LIMIT 1''',
                  (row['server_key'], row['issue_key'])).fetchone()
                people = json.loads(candidate['people_json'] or '{}').get('developers', [])
                if len(people) == 1 and people[0]:
                    name = people[0]
            from jira_sop import context as sop_context
            data.append({**sop_context(db, row['workflow_id']), 'flowStatus':flow, 'submissionStatus':submission, 'reason':reason, 'id':row['id'],'issueKey':row['issue_key'],'title':title[0] if title else '', 'groupIds':group_ids,
                         'developer':name,'status':status,'workflowId':row['workflow_id'],'finishedAt':row['finished_at'],'reprocessing':bool(active)})
        generated = utc_now()
        metadata = {'sops': [], 'sopMetadataPending': db.execute('SELECT COUNT(*) FROM workflow_jira_runs j LEFT JOIN workflow_sop_context s USING(workflow_id) WHERE s.workflow_id IS NULL').fetchone()[0]}
        if items:
            selected = [r for r in data if (not developer or r['developer']==developer) and
                        (not category or (r['flowStatus']=='passed' if category=='passed' else
                         r['flowStatus'] not in ('passed','blocked',EXTERNAL_LIMIT) if category=='other' else r['status']==category)) and
                        (before is None or r['id']<before)]
            pagination, offset = page_window(len(selected), page, limit) if page is not None else ({}, 0)
            selected = selected[offset:]
            return {**metadata, **pagination, 'items':selected[:limit],'nextCursor':selected[limit-1]['id'] if len(selected)>limit else None,'generatedAt':generated}
        groups = sorted({g for r in data for g in r['groupIds']})
        developers = sorted({r['developer'] for r in data})
        return {**metadata, 'summary':counts(data),'groups':[{'groupId':g,**counts([r for r in data if g in r['groupIds']])} for g in groups],
                'developers':[{'developer':d,**counts([r for r in data if r['developer']==d])} for d in developers], 'generatedAt':generated}


def counts(rows):
    values = Counter(r['status'] for r in rows)
    passed = sum(r['flowStatus'] == 'passed' for r in rows)
    blocked = sum(r['flowStatus'] == 'blocked' for r in rows)
    return {'total':len(rows), 'full':values['fully_submitted'], 'limited':values['limited_submitted'],
            'noSubmission':values['completed_no_submission'], 'submissionUnknown':values['submission_unknown'],
            'passed':passed, 'blocked':blocked, 'rateDenominator':passed + blocked,
            EXTERNAL_LIMIT:values[EXTERNAL_LIMIT], 'other':len(rows)-passed-blocked-values[EXTERNAL_LIMIT], 'categories':dict(values)}
