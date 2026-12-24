import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from jira_statistics import statistics


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        self._connect = self.connect
        with self.connect() as db:
            db.executescript('''
              CREATE TABLE jira_pool_items(id INTEGER PRIMARY KEY,server_key TEXT,issue_key TEXT,request_id TEXT,title TEXT,people_json TEXT,removed INTEGER NOT NULL DEFAULT 0);
              CREATE TABLE jira_collections(request_id TEXT,group_id TEXT,finished_at TEXT);
              CREATE TABLE workflow_jira_runs(workflow_id TEXT,server_key TEXT,issue_key TEXT);
              CREATE TABLE workflows(workflow_id TEXT,status TEXT,finished_at TEXT,termination_json TEXT,spec_json TEXT,spec_zlib BLOB,jira_context_json TEXT);
              CREATE TABLE jira_execution_history(workflow_id TEXT);
              CREATE TABLE workflow_nodes(workflow_id TEXT,job_id TEXT);
              INSERT INTO jira_collections VALUES('collection','group','2026-01-01');
              ALTER TABLE jira_collections ADD COLUMN sop_id TEXT;
              ALTER TABLE jira_collections ADD COLUMN sop_name TEXT;
              CREATE TABLE workflow_sop_context(workflow_id TEXT PRIMARY KEY,sop_id TEXT,sop_name TEXT);
              CREATE TABLE workflow_allocations(workflow_id TEXT,group_id TEXT);
            ''')
        self.results = {}
        mock = patch('jira_statistics.execution_result', side_effect=lambda db, wid: self.results[wid])
        mock.start()
        self.addCleanup(mock.stop)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def issue(self, number, server='server'):
        with self.connect() as db:
            db.execute('INSERT INTO jira_pool_items(server_key,issue_key,request_id,title) VALUES(?,?,?,?)', (server, 'TEST-'+str(number), 'collection', '标题'))

    def execution(self, wid, state, finished, result, developer='甲'):
        self.results[wid] = {'status':result, 'flowStatus': 'passed' if state=='completed' else 'blocked' if state=='failed' else 'cancelled' if state=='cancelled' else None,
                             'submissionStatus': {'fully_submitted':'full','limited_submitted':'limited','completed_no_submission':'none','rework_required':'none'}.get(result,'unknown')}
        spec = {'jiraReservation':{'people':{'developers':[developer]}}}
        with self.connect() as db:
            db.execute('INSERT INTO workflows VALUES(?,?,?,?,?,?,?)', (wid,state,finished,'{}',json.dumps(spec),None,'{}'))
            db.execute("INSERT INTO workflow_jira_runs VALUES(?,'server','TEST-1')", (wid,))
            db.execute('INSERT INTO jira_execution_history VALUES(?)', (wid,))

    def test_beijing_date_filter_precedes_latest_execution_in_both_views(self):
        sop = str(uuid.uuid4())
        self.issue(1)
        self.issue(2)  # 从未执行，只有全部时间才计入。
        self.execution('blocked', 'failed', '2026-12-17T16:00:00+00:00', 'blocked')
        self.execution('passed', 'completed', '2026-12-19T15:59:59.999999+00:00', 'fully_submitted')
        self.execution('later', 'failed', '2026-12-19T16:00:00+00:00', 'blocked')
        self.execution('active', 'running', None, None)
        with self.connect() as db:
            db.execute("INSERT INTO workflow_sop_context SELECT workflow_id,?,'修复' FROM workflows", (sop,))
        for end, wid, outcome in [('2026-12-18', 'blocked', 'blocked'), ('2026-12-19', 'passed', 'passed')]:
            for by_sop in (False, True):
                filters = dict(project='TEST', by_sop=by_sop, sop_id=sop,
                               start_date='2026-12-18', end_date=end)
                result = statistics(self, **filters)
                counts = result['sopResults'][0] if by_sop else result['summary']
                self.assertEqual((counts['total'], counts[outcome]), (1, 1))
                detail = statistics(self, **filters, items=True, category=outcome, page=1)
                self.assertEqual((detail['total'], detail['items'][0]['workflowId']), (1, wid))
                self.assertFalse(detail['items'][0]['reprocessing'])
        empty = dict(start_date='2026-12-17', end_date='2026-12-17')
        self.assertEqual(statistics(self, **empty)['summary']['total'], 0)
        self.assertEqual(statistics(self, **empty, by_sop=True)['sopResults'], [])
        self.assertEqual(statistics(self)['summary']['total'], 2)
        self.assertEqual(statistics(self, items=True, category='blocked')['items'][0]['workflowId'], 'later')

    def test_removed_issues_only_count_with_a_finished_run_in_the_selected_period(self):
        self.issue(1)
        self.issue(2)
        self.execution('passed', 'completed', '2026-12-17T16:00:00+00:00', 'fully_submitted')
        with self.connect() as db:
            db.execute('UPDATE jira_pool_items SET removed=1')
        for day, expected in [(None, 1), ('2026-12-17', 0), ('2026-12-18', 1), ('2026-12-19', 0)]:
            with self.subTest(day=day):
                dates = dict(start_date=day, end_date=day)
                self.assertEqual(statistics(self, **dates)['summary']['total'], expected)
                self.assertEqual(statistics(self, items=True, page=1, **dates)['total'], expected)

    def test_date_range_requires_two_ordered_calendar_dates(self):
        day = '2026-01-01'
        for start, end in [(None, day), (day, None), (day, '2026-02-30'), ('2026-01-02', day),
                           ('20260101', day), ('', '')]:
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, '日期'):
                statistics(self, start_date=start, end_date=end)

    def test_detail_pages_preserve_summary_and_filter_totals(self):
        for i in range(55):
            self.issue(i)
        first = statistics(self, items=True, page=1, limit=20, category='pending')
        third = statistics(self, items=True, page=3, limit=20, category='pending')
        self.assertEqual((first['total'], third['total'], len(third['items'])), (55, 55, 15))
        self.assertFalse({r['id'] for r in first['items']} & {r['id'] for r in third['items']})
        empty = statistics(self, items=True, page=9, category='passed')
        self.assertEqual((empty['total'], empty['page'], empty['items']), (0, 1, []))
        self.assertEqual(statistics(self)['summary']['total'], 55)
        with self.assertRaises(ValueError):
            statistics(self, items=True, page=1, before=5)

    def test_sop_filter_uses_that_sops_latest_run_and_rate_excludes_pending(self):
        repair, acceptance = str(uuid.uuid4()), str(uuid.uuid4())
        self.issue(1)
        self.issue(2)
        self.execution('repair', 'completed', '2026-01-01', 'fully_submitted')
        self.execution('acceptance', 'failed', '2026-01-02', 'abnormal')
        with self.connect() as db:
            db.executemany('INSERT INTO workflow_sop_context VALUES(?,?,?)',
                           [('repair', repair, '修复'), ('acceptance', acceptance, '验收')])
        overall = statistics(self)['summary']
        self.assertEqual((overall['total'], overall['blocked'], overall['rateDenominator']), (2, 1, 1))
        selected = statistics(self, sop_id=repair)
        self.assertEqual((selected['summary']['total'], selected['summary']['passed']), (1, 1))
        self.assertEqual(statistics(self, sop_id=repair, items=True)['items'][0]['workflowId'], 'repair')
        self.assertEqual(statistics(self, sop_id=acceptance)['summary']['blocked'], 1)

    def test_sop_stats_count_same_issue_in_each_sop_and_replace_only_retried_sop(self):
        repair, acceptance, team_a, team_b = [str(uuid.uuid4()) for _ in range(4)]
        self.issue(1)
        self.execution('fix', 'completed', '2026-01-01', 'fully_submitted')
        self.execution('check', 'failed', '2026-01-02', 'abnormal')
        self.execution('retry', 'running', None, None)
        with self.connect() as db:
            db.executemany('INSERT INTO workflow_sop_context VALUES(?,?,?)',
                           [('fix', repair, '修复'), ('check', acceptance, '验收'), ('retry', acceptance, '验收')])
            db.executemany('INSERT INTO workflow_allocations VALUES(?,?)',
                           [('fix', team_a), ('check', team_b), ('retry', team_b)])

        def totals(**filters):
            return {r['sopId']: (r['total'], r['passed'], r['blocked'])
                    for r in statistics(self, by_sop=True, **filters)['sopResults']}

        self.assertEqual(totals(), {repair: (1, 1, 0), acceptance: (1, 0, 1)})
        self.assertEqual(totals(group=team_b), {acceptance: (1, 0, 1)})
        self.assertEqual(totals(project='OTHER'), {})
        self.assertEqual(totals(sop_id=repair), {repair: (1, 1, 0)})
        blocked = statistics(self, by_sop=True, items=True, sop_id=acceptance, category='blocked')['items']
        self.assertEqual([(r['workflowId'], r['reprocessing'], r['groupIds']) for r in blocked],
                         [('check', True, [team_b])])
        with self.connect() as db:
            db.execute("UPDATE workflows SET status='completed',finished_at='2026-01-03' WHERE workflow_id='retry'")
        self.results['retry'].update(flowStatus='passed', submissionStatus='none')
        self.assertEqual(totals(), {repair: (1, 1, 0), acceptance: (1, 1, 0)})
        self.assertEqual(statistics(self)['summary']['total'], 1)
        self.assertEqual(statistics(self, by_sop=True, items=True, sop_id=acceptance, category='blocked')['items'], [])
        passed = statistics(self, by_sop=True, items=True, sop_id=acceptance, category='passed')['items']
        self.assertEqual([(r['workflowId'], r['reprocessing']) for r in passed], [('retry', False)])

    def test_sop_stats_unknown_history_server_identity_and_unstarted_runs(self):
        sop = str(uuid.uuid4())
        for run in ('known', 'first', 'second', 'never-started'):
            self.execution(run, 'completed', '2026-01-01', 'fully_submitted')
        with self.connect() as db:
            db.execute('INSERT INTO workflow_sop_context VALUES(?,?,?)', ('known', sop, '新流程'))
            db.execute("UPDATE workflow_jira_runs SET server_key='another' WHERE workflow_id='second'")
            db.execute("UPDATE workflow_jira_runs SET issue_key='TEST-2' WHERE workflow_id='never-started'")
            db.execute("DELETE FROM jira_execution_history WHERE workflow_id='never-started'")
        rows = statistics(self, by_sop=True)['sopResults']
        self.assertEqual({r['sopId']: r['passed'] for r in rows}, {None: 2, sop: 1})
        first = statistics(self, by_sop=True, items=True, category='passed', page=1, limit=1)
        second = statistics(self, by_sop=True, items=True, category='passed', page=2, limit=1)
        self.assertEqual((first['total'], second['total']), (2, 2))
        self.assertEqual({first['items'][0]['workflowId'], second['items'][0]['workflowId']}, {'first', 'second'})

    def test_external_conditions_are_independent_in_every_rollup(self):
        from workflow_outcomes import EXTERNAL_LIMIT
        sop = str(uuid.uuid4())
        self.issue(1)
        self.execution('limited', 'failed', '2026-01-02', EXTERNAL_LIMIT)
        self.results['limited']['flowStatus'] = EXTERNAL_LIMIT
        with self.connect() as db:
            db.execute('UPDATE workflows SET termination_json=?', (json.dumps({
                'outcome': 'blocked', 'reasonCategory': EXTERNAL_LIMIT, 'reason': '需要达标账号'}),))
            db.execute('INSERT INTO workflow_sop_context VALUES(?,?,?)', ('limited', sop, '验收'))
        summary = statistics(self)
        for counts in (summary['summary'], summary['groups'][0], summary['developers'][0]):
            self.assertEqual([counts[k] for k in ('total', EXTERNAL_LIMIT, 'blocked', 'passed', 'other', 'rateDenominator')],
                             [1, 1, 0, 0, 0, 0])
        self.assertEqual(statistics(self, by_sop=True)['sopResults'][0][EXTERNAL_LIMIT], 1)
        for category in ('other', 'blocked', 'passed'):
            self.assertEqual(statistics(self, items=True, category=category)['items'], [])
        items = statistics(self, by_sop=True, sop_id=sop, items=True, category=EXTERNAL_LIMIT)['items']
        self.assertEqual([(x['issueKey'], x['reason']) for x in items], [('TEST-1', '需要达标账号')])
        self.execution('retry', 'completed', '2026-01-03', 'completed_no_submission')
        with self.connect() as db:
            db.execute('INSERT INTO workflow_sop_context VALUES(?,?,?)', ('retry', sop, '验收'))
        self.assertEqual(statistics(self)['summary'][EXTERNAL_LIMIT], 0)
        self.assertEqual(statistics(self, by_sop=True)['sopResults'][0]['passed'], 1)

    def test_latest_ended_and_reprocessing(self):
        self.issue(1)
        self.issue(1)
        self.execution('a','completed','2026-01-01','limited_submitted')
        self.execution('b','running',None,None,'乙')
        self.assertEqual(statistics(self)['summary']['passed'],1)
        detail = statistics(self, items=True)['items'][0]
        self.assertEqual(detail['developer'],'甲')
        self.assertTrue(detail['reprocessing'])
        with self.connect() as db:
            db.execute("UPDATE workflows SET status='failed',finished_at='2026-01-02' WHERE workflow_id='b'")
        self.results['b'].update(status='blocked',flowStatus='blocked')
        summary = statistics(self)['summary']
        self.assertEqual((summary['total'],summary['passed'],summary['blocked']),(1,0,1))

    def test_full_data_pagination_and_server_identity(self):
        for n in range(1,71):
            self.issue(n)
        self.issue(1,'another')
        self.assertEqual(statistics(self)['summary']['total'],71)
        first = statistics(self,items=True)
        second = statistics(self,items=True,before=first['nextCursor'])
        self.assertEqual((len(first['items']),len(second['items'])),(50,21))
        self.assertFalse({r['id'] for r in first['items']} & {r['id'] for r in second['items']})
        self.assertEqual(statistics(self,project='OTHER')['summary']['total'],0)

    def test_cancelled_does_not_restore_previous_pass(self):
        self.issue(1)
        self.execution('a','completed','2026-01-01','fully_submitted')
        self.execution('b','cancelled','2026-01-02',None)
        self.assertEqual(statistics(self)['summary']['passed'],0)
        self.assertEqual(statistics(self,items=True,category='cancelled')['items'][0]['workflowId'],'b')

    def test_real_delivery_classifier(self):
        from workflow_jira import execution_result
        self.issue(1)
        self.execution('a', 'completed', '2026-01-01', None)
        with self.connect() as db:
            db.executescript("""
              ALTER TABLE workflow_jira_runs ADD COLUMN delivery_version INTEGER DEFAULT 2;
              CREATE TABLE workflow_jira_history_reviews(workflow_id TEXT,status TEXT);
              CREATE TABLE workflow_jira_deliveries(workflow_id TEXT,node_id TEXT,attempt INTEGER,status TEXT,submission_type TEXT,commits_json TEXT,recorded_at TEXT,summary TEXT);
            """)
            db.execute('INSERT INTO workflow_jira_deliveries VALUES(?,?,?,?,?,?,?,?)',
                       ('a','one',1,'submitted','limited',json.dumps([{'repository':'repo','revision':'42'}]),'2026-01-01','已核对'))
        with patch('jira_statistics.execution_result', execution_result):
            self.assertEqual(statistics(self)['summary']['limited'], 1)
            with self.connect() as db:
                db.execute("UPDATE workflow_jira_deliveries SET submission_type='full'")
            self.assertEqual(statistics(self)['summary']['full'], 1)

    def test_developer_totals_include_all_results_and_pending(self):
        for number in (1, 2, 2, 3, 4):
            self.issue(number)
        self.execution('passed','completed','2026-01-01','fully_submitted')
        self.execution('blocked','failed','2026-01-02','blocked','乙')
        with self.connect() as db:
            db.execute("UPDATE workflow_jira_runs SET issue_key='TEST-3' WHERE workflow_id='blocked'")
            db.execute("UPDATE jira_pool_items SET people_json=? WHERE issue_key IN ('TEST-1','TEST-2')",
                       (json.dumps({'developers':['乙'], 'collectedAt':'2026-01-03'}),))
        result = statistics(self)
        people = {r['developer']: r for r in result['developers']}
        self.assertEqual((people['甲']['total'],people['甲']['passed']),(1,1))
        self.assertEqual((people['乙']['total'],people['乙']['passed']),(2,0))
        self.assertEqual(people['开发人未获取']['total'],1)
        self.assertEqual(sum(r['total'] for r in people.values()),result['summary']['total'])
        items = statistics(self,items=True,developer='乙')['items']
        self.assertEqual({r['issueKey'] for r in items},{'TEST-2','TEST-3'})

    def test_manual_no_submission_counts_as_passed_across_all_scopes(self):
        self.issue(1)
        self.execution('manual', 'completed', '2026-01-01', 'completed_no_submission')
        result = statistics(self)
        for counts in [result['summary'], *result['groups'], *result['developers']]:
            self.assertEqual((counts['passed'], counts['other'], counts['noSubmission']), (1, 0, 1))
            self.assertEqual((counts['full'], counts['limited']), (0, 0))
        self.assertEqual(len(statistics(self, items=True, category='passed')['items']), 1)
        self.assertEqual(statistics(self, items=True, category='other')['items'], [])
        self.assertEqual(len(statistics(self, items=True, category='passed', developer='甲')['items']), 1)
        self.assertEqual(len(statistics(self, items=True, category='completed_no_submission')['items']), 1)

    def test_manual_pass_is_replaced_by_latest_ended_result(self):
        self.issue(1)
        self.execution('manual', 'completed', '2026-01-01', 'completed_no_submission')
        self.execution('retry', 'running', None, None)
        self.assertEqual(statistics(self)['summary']['passed'], 1)
        with self.connect() as db:
            db.execute("UPDATE workflows SET status='failed',finished_at='2026-01-02' WHERE workflow_id='retry'")
        self.results['retry'].update(status='abnormal',flowStatus='blocked')
        summary = statistics(self)['summary']
        self.assertEqual((summary['passed'], summary['noSubmission'], summary['blocked']), (0, 0, 1))
        self.assertEqual(statistics(self, items=True, category='passed')['items'], [])

    def test_review_rework_is_flow_pass_without_submission(self):
        self.issue(1)
        self.execution('rework', 'completed', '2026-01-01', 'rework_required')
        result = statistics(self)
        for counts in [result['summary'], *result['groups'], *result['developers']]:
            self.assertEqual((counts['passed'], counts['other'], counts['blocked']), (1, 0, 0))
        self.assertEqual(len(statistics(self, items=True, category='passed')['items']), 1)
        self.assertEqual(len(statistics(self, items=True, category='completed_no_submission')['items']), 1)
