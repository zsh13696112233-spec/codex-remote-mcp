import json
import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from agent_registry import AgentRegistry
from workflow_store import WorkflowStore, utc_now
from jira_pool import collection, reserve, bind, cancel, record_rework, rework_history, board


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkflowStore(Path(self.tmp.name) / 'test.db')
        with patch('agent_registry.setting', return_value={}):
            AgentRegistry(self.store)
        self.task = str(uuid.uuid4())
        self.group = str(uuid.uuid4())
        from tests.test_jira_accounts import seed_account
        self.config = {'jql': 'project = TEST', 'connectionId': seed_account(self.store, self.group)}

    def batch(self, keys, source='schedule'):
        request = str(uuid.uuid4())
        # 模拟升级前就绪的派发快照。新请求已不再通过账号查询生成候选。
        with self.store._connect() as db:
            db.execute("""INSERT INTO jira_collections(request_id,task_id,group_id,name,source,config_json,
                state,created_at,server_key,account_id,account_alias,count)
                VALUES (?,?,?,'测试任务',?,?,'ready',?,'http://jira.test','bot','bot',?)""",
                (request, self.task, self.group, source, json.dumps(self.config, sort_keys=True), utc_now(), len(keys)))
            for key in keys:
                db.execute("INSERT INTO jira_pool_items(request_id,server_key,issue_key,title) VALUES(?,'http://jira.test',?,'标题')", (request, key))
        return request

    def test_recent_collection_dates_filter_before_paging(self):
        first = self.batch(['TEST-1', 'TEST-2'])
        second = self.batch(['TEST-2', 'TEST-3'])
        with self.store._connect() as db:
            db.executemany('UPDATE jira_collections SET finished_at=? WHERE request_id=?',
                           [('2026-12-17T16:00:00+00:00', first), ('2026-12-18T16:00:00+00:00', second)])
        day = board(self.store, start_date='2026-12-18', end_date='2026-12-18', page=1, limit=1)
        self.assertEqual(day['total'], 1)
        self.assertEqual(day['items'][0]['issue_key'], 'TEST-1')
        self.assertEqual(board(self.store, page=1)['total'], 3)

    def test_numbered_pages_keep_full_totals_and_collections_beyond_fifty(self):
        self.batch([f'TEST-{i}' for i in range(45)])
        for i in range(52):
            self.batch([])
        first = board(self.store, page=1, limit=20, collection_page=1, collection_limit=20)
        second = board(self.store, page=2, limit=20, collection_page=3, collection_limit=20)
        self.assertEqual((first['total'], len(first['items']), first['page']), (45, 20, 1))
        self.assertEqual(second['collectionPagination'], {'total': 53, 'page': 3, 'pageSize': 20})
        self.assertEqual(len(second['collections']), 13)
        self.assertFalse({r['id'] for r in first['items']} & {r['id'] for r in second['items']})
        self.assertEqual(first['projects'], second['projects'])
        last = board(self.store, page=999, limit=20)
        self.assertEqual((last['page'], len(last['items'])), (3, 5))
        empty = board(self.store, page=3, project='NONE')
        self.assertEqual((empty['total'], empty['page'], empty['items']), (0, 1, []))
        for kwargs in ({'page': 0}, {'page': 1, 'before': 2}, {'collection_page': -1}, {'collection_limit': 101}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                board(self.store, **kwargs)

    def test_board_can_skip_collection_history_without_changing_pool_results(self):
        self.batch(['TEST-1', 'TEST-2'])
        expected = board(self.store, page=2, limit=1, collection_page=1)
        self.assertTrue(expected['collections'])
        with patch('jira_pool.collection_page_rows', side_effect=AssertionError('unexpected history query')):
            actual = board(self.store, page=2, limit=1, include_collections=False)
        self.assertEqual(actual, {**expected, 'collections': [], 'collectionPagination': {}})

    def test_board_page_keeps_independent_status_title_people_and_details(self):
        sop, other = str(uuid.uuid4()), str(uuid.uuid4())
        first = self.batch(['TEST-1', 'TEST-2'])
        second = self.batch(['TEST-1'])
        third = self.batch(['TEST-1'])
        removed = self.batch(['TEST-1'])
        with self.store._connect() as db:
            for request, scope, title, finished, collected, details in [
                (first, sop, '旧标题', '2026-01-01', '2026-01-03', {'priority': 'P1', 'classificationReason': '当前分类'}),
                (second, sop, '新标题', '2026-01-02', '2026-01-02', {}),
                (third, other, '另一流程', '2026-01-02', '2026-01-04',
                 {'jiraStatus': {'name': '验收'}, 'classificationReason': '另一分类', 'projectProfileName': '其他资料'}),
                (removed, sop, '已移除', '2026-01-05', '2026-01-05', {'priority': 'P0'}),
            ]:
                db.execute('UPDATE jira_collections SET sop_id=?,finished_at=? WHERE request_id=?',
                           (scope, finished, request))
                db.execute("""UPDATE jira_pool_items SET title=?,people_json=?,details_json=?,details_checked_at=?
                    WHERE request_id=? AND issue_key='TEST-1'""",
                    (title, json.dumps({'collectedAt': collected}), json.dumps(details), finished, request))
            db.execute("UPDATE jira_pool_items SET state='consumed' WHERE request_id<>?", (first,))
            db.execute("UPDATE jira_pool_items SET removed=1 WHERE request_id=?", (removed,))

        page = board(self.store, page=2, limit=1, include_collections=False)
        item = page['items'][0]
        self.assertEqual((page['total'], item['issue_key'], item['request_id']), (2, 'TEST-1', first))
        self.assertEqual((item['title'], item['people']['collectedAt'], item['priority']),
                         ('另一流程', '2026-01-04', 'P1'))
        scoped = board(self.store, sop_id=sop, task='新标题', page=1, limit=1)
        item = scoped['items'][0]
        self.assertEqual((scoped['total'], item['request_id'], item['title']), (1, first, '新标题'))
        self.assertEqual((item['people']['collectedAt'], item['jiraStatus']['name']), ('2026-01-03', '验收'))
        self.assertEqual(item['classificationReason'], '当前分类')
        self.assertNotIn('projectProfileName', item)
        self.assertEqual((item['queued_at'], item['collected_at']), ('2026-01-01', '2026-01-02'))

    def test_project_executor_counts_follow_matching_source_groups_across_pages(self):
        other_group, other_sop = str(uuid.uuid4()), str(uuid.uuid4())
        self.batch(['TEST-1', 'TEST-2'])
        self.batch(['TEST-1'])
        other = self.batch(['TEST-1', 'DEMO-1'])
        with self.store._connect() as db:
            db.executemany('INSERT INTO agent_groups(id,name) VALUES(?,?)',
                           [(self.group, 'A组'), (other_group, 'B组')])
            db.execute("UPDATE jira_collections SET group_id=?,sop_id=?,name='另一任务' WHERE request_id=?",
                       (other_group, other_sop, other))
            for port, (role, debug, deleted) in enumerate([
                ('executor', 0, None), ('executor', 1, None), ('executor', 0, '2026-01-01'),
                ('supervisor', 0, None),
            ], start=8000):
                db.execute("""INSERT INTO registered_agents(id,group_id,ip,port,config,debug_mode,deleted_at)
                    VALUES(?,?,'127.0.0.1',?,?,?,?)""", (str(uuid.uuid4()), self.group, port,
                    json.dumps({'capabilities': [role], 'enabled': False}), debug, deleted))

        a = {'groupId': self.group, 'groupName': 'A组', 'normal': 1, 'debug': 1}
        b = {'groupId': other_group, 'groupName': 'B组', 'normal': 0, 'debug': 0}
        projects = board(self.store, page=1, limit=1)['projects']
        self.assertEqual([(p['project'], p['pending'], p['executorGroups']) for p in projects],
                         [('DEMO', 1, [b]), ('TEST', 2, [a, b])])
        for filters, expected in [({'group_id': self.group}, a), ({'sop_id': other_sop}, b),
                                  ({'task': '另一任务'}, b), ({'project': 'TEST-2'}, a)]:
            with self.subTest(filters=filters):
                result = board(self.store, **filters)
                self.assertTrue(result['projects'])
                for project in result['projects']:
                    self.assertEqual(project['executorGroups'], [expected])

    def test_group_overview_counts_candidates_across_pages_and_uses_actual_allocation(self):
        other, idle, repair, verify = (str(uuid.uuid4()) for _ in range(4))
        request = self.batch(['TEST-7'])
        self.bind_run(request, 'current')
        first = self.batch(['TEST-1', 'TEST-2'])
        duplicate = self.batch(['TEST-1'])
        second = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.executemany('INSERT INTO agent_groups(id,name) VALUES(?,?)',
                           [(self.group, 'A组'), (other, 'B组'), (idle, 'C组')])
            db.execute("INSERT INTO workflow_allocations(workflow_id,group_id,executor_id) VALUES('current',?,'worker')", (other,))
            db.execute("INSERT INTO registered_agents(id,group_id,ip,port,config,remark) VALUES('worker',?,'192.0.2.1',9090,'{}','测试机')", (other,))
            db.execute("INSERT INTO workflow_sop_context VALUES('current',?,'本轮验收')", (verify,))
            db.executemany('UPDATE jira_collections SET sop_id=?,sop_name=?,group_id=? WHERE request_id=?',
                           [(repair, '修复', self.group, first), (repair, '修复', self.group, duplicate),
                            (verify, '验收', other, second)])
        overview = board(self.store, page=2, limit=1)['groupOverview']
        self.assertEqual(overview['pending'], 2)
        a, b, c = overview['groups']
        self.assertEqual([a['groupName'], b['groupName'], c['groupName']], ['A组', 'B组', 'C组'])
        self.assertEqual(a['pendingSops'], [{'sopId': repair, 'sopName': '修复', 'count': 2}])
        self.assertEqual(b['pendingSops'], [{'sopId': verify, 'sopName': '验收', 'count': 1}])
        self.assertEqual(b['runs'], [{'issueKey': 'TEST-7', 'workflowId': 'current', 'sopName': '本轮验收',
                                      'executorId': 'worker', 'executorRemark': '测试机'}])
        self.assertEqual(a['runs'], [])
        self.assertEqual((c['pendingSops'], c['runs']), ([], []))
        self.assertEqual(board(self.store, group_id=idle)['groupOverview'], {'groups': [c], 'pending': 0})
        filtered = board(self.store, sop_id=repair, state='pending')['groupOverview']
        self.assertEqual(filtered, {'groups': [a], 'pending': 2})

    def test_collection_indexes_upgrade_preserves_scoped_pages_with_tied_times(self):
        other_group, sop, other_sop = (str(uuid.uuid4()) for _ in range(3))
        requests = [self.batch([]) for _ in range(4)]
        with self.store._connect() as db:
            db.execute('DROP INDEX idx_jira_collection_page')
            db.execute('DROP INDEX idx_jira_poll_ready_finished')
            db.executemany('UPDATE jira_collections SET created_at=?,group_id=?,sop_id=? WHERE request_id=?',
                           [('2026-01-01', group, scope, request) for group, scope, request in
                            zip((self.group, self.group, other_group, self.group),
                                (sop, sop, sop, other_sop), requests)])
        reopened = WorkflowStore(self.store.path)
        with reopened._connect() as db:
            indexes = {row['name'] for row in db.execute('PRAGMA index_list(jira_collections)')}
            self.assertTrue({'idx_jira_collection_page', 'idx_jira_poll_ready_finished'} <= indexes)
        for group, scope, expected in [
            ('', '', requests), (self.group, '', [requests[0], requests[1], requests[3]]),
            ('', sop, requests[:3]), (self.group, sop, requests[:2]),
        ]:
            with self.subTest(group=group, scope=scope):
                result = board(reopened, group_id=group, sop_id=scope, collection_page=2, collection_limit=1)
                self.assertEqual(result['collectionPagination']['total'], len(expected))
                self.assertEqual([r['requestId'] for r in result['collections']], [sorted(expected, reverse=True)[1]])

    def test_reservation_orders_priorities_then_insertion_order(self):
        priorities = [None, 'High', 'P4', 'P2', 'P0', 'P3', 'P1', 'P0', ' p1 ', '']
        keys = [f'TEST-{i + 1}' for i in range(len(priorities))]
        request = self.batch(keys)
        with self.store._connect() as db:
            for key, priority in zip(keys, priorities):
                if priority is not None:
                    db.execute('UPDATE jira_pool_items SET details_json=? WHERE request_id=? AND issue_key=?',
                               (json.dumps({'priority': priority}), request, key))
        selected = [reserve(self.store, request, str(uuid.uuid4()))['issueKey'] for _ in keys]
        self.assertEqual(selected, ['TEST-5', 'TEST-8', 'TEST-7', 'TEST-9', 'TEST-4',
                                    'TEST-6', 'TEST-3', 'TEST-1', 'TEST-2', 'TEST-10'])
        self.assertIsNone(reserve(self.store, request, str(uuid.uuid4())))

    def test_priority_reservation_skips_occupied_issue_and_keeps_existing_reservation(self):
        occupied = self.batch(['TEST-1'])
        reserve(self.store, occupied, str(uuid.uuid4()))
        request = self.batch(['TEST-3', 'TEST-2', 'TEST-1'])
        with self.store._connect() as db:
            for key, priority in [('TEST-1', 'P0'), ('TEST-2', 'P1'), ('TEST-3', 'P2')]:
                db.execute('UPDATE jira_pool_items SET details_json=? WHERE request_id=? AND issue_key=?',
                           (json.dumps({'priority': priority}), request, key))
        identifier = str(uuid.uuid4())
        selected = reserve(self.store, request, identifier)
        self.assertEqual(selected['issueKey'], 'TEST-2')
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET details_json=? WHERE request_id=? AND issue_key=?',
                       (json.dumps({'priority': 'P0'}), request, 'TEST-3'))
        self.assertEqual(reserve(self.store, request, identifier), selected)
        self.assertEqual(reserve(self.store, request, str(uuid.uuid4()))['issueKey'], 'TEST-3')

    def test_manual_priority_selection_stays_within_request_and_selects_only_once(self):
        other = self.batch(['TEST-1'])
        request = self.batch(['TEST-2', 'TEST-3'], source='web')
        with self.store._connect() as db:
            for batch, key, priority in [(other, 'TEST-1', 'P0'), (request, 'TEST-2', 'P4'),
                                          (request, 'TEST-3', 'P1')]:
                db.execute('UPDATE jira_pool_items SET details_json=? WHERE request_id=? AND issue_key=?',
                           (json.dumps({'priority': priority}), batch, key))
        self.assertEqual(reserve(self.store, request, str(uuid.uuid4()))['issueKey'], 'TEST-3')
        self.assertIsNone(reserve(self.store, request, str(uuid.uuid4())))
        self.assertEqual(reserve(self.store, other, str(uuid.uuid4()))['issueKey'], 'TEST-1')

    def test_reservation_cannot_be_bound_to_a_different_sop(self):
        request = self.batch(['TEST-1'])
        sop = str(uuid.uuid4())
        with self.store._connect() as db:
            db.execute('UPDATE jira_collections SET sop_id=?,sop_name=? WHERE request_id=?', (sop, '修复', request))
        reservation = reserve(self.store, request, str(uuid.uuid4()))
        self.workflow('mismatched')
        spec = {'workflowId':'mismatched', 'jiraReservation':reservation,
                'taskDefinitionId':self.task, 'groupId':self.group, 'jira':self.config,
                'sopId':str(uuid.uuid4()), 'sopName':'验收'}
        with self.store._connect() as db:
            with self.assertRaisesRegex(ValueError, '快照不一致'):
                bind(db, spec)
            spec.update(sopId=sop, sopName='修复')
            bind(db, spec)

    def test_sop_registration_confirms_only_persisted_runs_after_submission(self):
        context = {'sopId': str(uuid.uuid4()), 'sopName': '验收'}
        contexts = {'legacy-retry': context, 'missing': context}
        ids = list(contexts)
        self.assertEqual(self.store.register_task_bindings(self.task, ids, contexts), [])
        self.workflow('legacy-retry')
        frozen = self.store.get_spec('legacy-retry')
        for _ in range(2):
            self.assertEqual(self.store.register_task_bindings(self.task, ids, contexts), ['legacy-retry'])
        self.assertEqual(self.store.get_spec('legacy-retry'), frozen)
        renamed = {'legacy-retry': dict(context, sopName='改名')}
        self.assertEqual(self.store.register_task_bindings(self.task, ['legacy-retry'], renamed), ['legacy-retry'])
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT sop_name FROM workflow_sop_context WHERE workflow_id='legacy-retry'").fetchone()[0], '验收')
        self.assertEqual(self.store.get_spec('legacy-retry'), frozen)
        self.workflow('another')
        conflicting = {'another': context, 'legacy-retry': dict(context, sopId=str(uuid.uuid4()))}
        with self.assertRaisesRegex(ValueError, '不能修改'):
            self.store.register_task_bindings(self.task, list(conflicting), conflicting)
        with self.store._connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM workflow_sop_context WHERE workflow_id='another'").fetchone())

    def test_board_sop_scope_keeps_own_result_while_other_sop_runs(self):
        repair, acceptance = str(uuid.uuid4()), str(uuid.uuid4())
        requests = []
        for name, sop, status in [('repair', repair, 'completed'), ('acceptance', acceptance, 'running')]:
            request = self.batch(['TEST-1'])
            self.bind_run(request, name, status)
            requests.append(request)
            self.store.register_task_bindings(self.task, [name], {name: {'sopId': sop, 'sopName': name}})
            with self.store._connect() as db:
                db.execute('UPDATE jira_collections SET sop_id=?,sop_name=? WHERE request_id=?', (sop, name, request))
                db.execute("UPDATE workflows SET created_at=?,finished_at=? WHERE workflow_id=?",
                           ('2026-01-01' if name == 'repair' else '2026-01-02', '2026-01-02' if name == 'repair' else None, name))
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET details_json=?,details_checked_at=? WHERE request_id=?',
                       (json.dumps({'jiraStatus': {'name': '验收'}}), '2026-01-03', requests[1]))
        all_items = board(self.store)['items']
        result = board(self.store, sop_id=repair)
        item = result['items'][0]
        self.assertEqual(item['workflow_id'], 'repair')
        self.assertEqual(item['run_status'], 'completed')
        self.assertEqual(item['executionResult']['flowStatus'], 'passed')
        self.assertEqual(item['occupiedByOtherSop']['sopId'], acceptance)
        self.assertEqual(item['executionCount'], 1)
        self.assertEqual(item['retryCount'], 0)
        self.assertEqual([e['workflowId'] for e in item['executions']], ['repair'])
        self.assertEqual(item['jiraStatus']['name'], '验收')
        self.assertEqual(item['id'], all_items[0]['id'])
        self.assertTrue(all(c['sopId'] == repair for c in result['collections']))
        self.assertTrue(all(c['sopId'] == repair for c in item['sources']))
        self.assertEqual(board(self.store, sop_id=repair, state='running')['items'], [])
        self.assertEqual(board(self.store, sop_id=repair, state='completed')['items'][0]['workflow_id'], 'repair')
        self.assertEqual(result['projects'][0]['running'], 0)
        self.assertEqual(all_items[0]['workflow_id'], 'acceptance')
        self.assertEqual(all_items[0]['executionCount'], 2)
        accepted = board(self.store, sop_id=acceptance)['items'][0]
        self.assertEqual(accepted['workflow_id'], 'acceptance')
        self.assertIsNone(accepted['occupiedByOtherSop'])
        self.assertEqual(len(accepted['executions']), 1)
        self.assertEqual(board(self.store, sop_id=str(uuid.uuid4()))['items'], [])
        # 第三个 SOP 只有采集记录，不能借用修复或验收的运行结果。
        collected_only = str(uuid.uuid4())
        request = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute('UPDATE jira_collections SET sop_id=?,sop_name=? WHERE request_id=?',
                       (collected_only, '待执行流程', request))
        candidate = board(self.store, sop_id=collected_only)['items'][0]
        self.assertIsNone(candidate['workflow_id'])
        self.assertIsNone(candidate['executionResult'])
        self.assertEqual(candidate['executionCount'], 0)
        self.assertEqual(candidate['executions'], [])
        self.assertEqual(candidate['state'], 'pending')
        self.assertEqual(candidate['occupiedByOtherSop']['sopId'], acceptance)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='completed' WHERE workflow_id='acceptance'")
        self.assertIsNone(board(self.store, sop_id=repair)['items'][0]['occupiedByOtherSop'])
        self.assertEqual(board(self.store, sop_id=repair, before=item['id'])['items'], [])

    def test_board_sop_recollected_issue_keeps_candidate_state_and_history(self):
        sop = str(uuid.uuid4())
        first = self.batch(['TEST-1'])
        self.bind_run(first, 'blocked', 'failed')
        self.store.register_task_bindings(self.task, ['blocked'],
                                          {'blocked': {'sopId': sop, 'sopName': '验收'}})
        retry = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute('UPDATE jira_collections SET sop_id=?,sop_name=?', (sop, '验收'))
            db.execute("UPDATE workflows SET termination_json=? WHERE workflow_id='blocked'",
                       (json.dumps({'outcome': 'blocked', 'reason': '旧的阻断原因'}),))
        for state in ('pending', 'reserved', 'invalid', 'cancelled'):
            with self.subTest(state=state):
                with self.store._connect() as db:
                    db.execute('UPDATE jira_pool_items SET state=? WHERE request_id=?', (state, retry))
                    db.execute("UPDATE jira_collections SET finished_at='2099-01-01' WHERE request_id=?", (retry,))
                result = board(self.store, sop_id=sop, state=state)
                self.assertEqual(len(result['items']), 1)
                item = result['items'][0]
                self.assertEqual(item['state'], state)
                for key in ('workflow_id', 'run_status', 'started_at', 'executionResult'):
                    self.assertIsNone(item[key])
                self.assertEqual(item['reason'], '')
                self.assertEqual(item['executions'][0]['workflowId'], 'blocked')
                self.assertEqual(item['executions'][0]['reason'], '旧的阻断原因')
                self.assertEqual(result['projects'][0]['pending'], int(state == 'pending'))
                self.assertEqual(board(self.store, sop_id=sop, state='failed')['items'], [])

        # 未确认停止的旧运行仍优先展示，不能被新候选掩盖。
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='pending' WHERE request_id=?", (retry,))
            db.execute("INSERT INTO workflow_machine_claims VALUES('s','blocked',?,'occupied')", (utc_now(),))
        item = board(self.store, sop_id=sop)['items'][0]
        self.assertEqual(item['workflow_id'], 'blocked')
        self.assertTrue(item['stop_pending'])

    def test_frozen_sop_backfill_is_idempotent_and_retry_is_per_sop(self):
        repair, acceptance = str(uuid.uuid4()), str(uuid.uuid4())
        for index, sop in enumerate((repair, acceptance, repair)):
            name = 'round-' + str(index)
            self.bind_run(self.batch(['TEST-1']), name, 'completed')
            context = {name: {'sopId': sop, 'sopName': '修复' if sop == repair else '验收'}}
            original = self.store.get_spec(name)
            self.store.register_task_bindings(self.task, [name], context)
            self.store.register_task_bindings(self.task, [name], context)
            self.assertEqual(self.store.get_spec(name), original)
        item = board(self.store)['items'][0]
        self.assertEqual(item['executionCount'], 3)
        self.assertEqual([e['sopRetryNumber'] for e in item['executions']], [0, 0, 1])
        with self.assertRaisesRegex(ValueError, '不能修改'):
            self.store.register_task_bindings(self.task, ['round-0'], {'round-0': {'sopId': acceptance, 'sopName': '验收'}})

    def test_execution_detail_is_public_and_missing_is_explicit(self):
        from jira_pool import execution_detail
        self.assertIsNone(execution_detail(self.store, 'missing'))
        request = self.batch(['TEST-1'])
        self.bind_run(request, 'detail', 'completed')
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET response=? WHERE workflow_id='detail'", ('验证受限，需人工补验 Bearer secret',))
            db.execute("INSERT INTO workflow_jira_deliveries (workflow_id,node_id,attempt,status,reference,summary,recorded_at) VALUES('detail','step',1,'submitted','r25864','需人工补验',?)", (utc_now(),))
        result = execution_detail(self.store, 'detail')
        self.assertIn('需人工补验', result['summary'])
        self.assertNotIn('secret', result['summary'])
        self.assertEqual(result['deliveries'][0]['reference'], 'r25864')
        self.assertNotIn('spec', result)

    def test_zero_tasks_never_reserves(self):
        request = self.batch([])
        self.assertIsNone(reserve(self.store, request, str(uuid.uuid4())))
        self.assertEqual(collection(self.store, request)['pending'], 0)

    def test_two_issues_three_concurrent_reservations(self):
        request = self.batch(['TEST-1', 'TEST-2'])
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(lambda _: reserve(self.store, request, str(uuid.uuid4())), range(3)))
        self.assertEqual({r['issueKey'] for r in results if r}, {'TEST-1', 'TEST-2'})
        self.assertEqual(results.count(None), 1)

    def test_idempotency_and_cross_source_mutex(self):
        a, b = self.batch(['TEST-1']), self.batch(['TEST-1'])
        identifier = str(uuid.uuid4())
        first = reserve(self.store, a, identifier)
        self.assertEqual(first, reserve(WorkflowStore(self.store.path), a, identifier))
        self.assertIsNone(reserve(self.store, b, str(uuid.uuid4())))

    def test_mapping_change_blocks_pending_dispatch_but_keeps_bound_snapshot(self):
        request = self.batch(['TEST-1', 'TEST-2'])
        frozen = reserve(self.store, request, str(uuid.uuid4()))
        self.workflow('frozen')
        with self.store._connect() as db:
            bind(db, {'workflowId': 'frozen', 'jiraReservation': frozen,
                      'taskDefinitionId': self.task, 'groupId': self.group, 'jira': self.config})
        pending = reserve(self.store, request, str(uuid.uuid4()))
        with self.store._connect() as db:
            db.execute("UPDATE jira_accounts SET username='new-login',executor_alias='new-login' WHERE id=?",
                       (self.config['connectionId'],))
        self.assertEqual(reserve(self.store, request, frozen['reservationId']), frozen)
        with self.assertRaisesRegex(ValueError, '映射已变化'):
            reserve(self.store, request, pending['reservationId'])
        with self.store._connect() as db:
            with self.assertRaisesRegex(ValueError, '快照不一致'):
                bind(db, {'workflowId': 'pending', 'jiraReservation': pending,
                          'taskDefinitionId': self.task, 'groupId': self.group, 'jira': self.config})

    def test_existing_pool_schema_adds_nullable_people_column(self):
        request = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute('ALTER TABLE jira_pool_items DROP COLUMN people_json')
        reopened = WorkflowStore(self.store.path)
        self.assertNotIn('people', reserve(reopened, request, str(uuid.uuid4())))
        self.assertEqual(board(reopened)['items'][0]['issue_key'], 'TEST-1')

    def test_people_snapshot_is_frozen_and_board_uses_latest_attempt(self):
        import json
        first = self.batch(['TEST-1'])
        people = {'developers': ['甲'], 'developerStatus': 'resolved', 'assignee': '乙',
                  'assigneeStatus': 'resolved', 'collectedAt': '2026-01-01T00:00:00+00:00'}
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET people_json=? WHERE request_id=?', (json.dumps(people), first))
        reservation = reserve(self.store, first, str(uuid.uuid4()))
        self.assertEqual(reservation['people'], people)
        second = self.batch(['TEST-1'])
        unavailable = {**people, 'developers': [], 'developerStatus': 'unavailable', 'collectedAt': '2026-01-02T00:00:00+00:00'}
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET people_json=? WHERE request_id=?', (json.dumps(unavailable), second))
        self.assertEqual(board(self.store)['items'][0]['people'], unavailable)
        self.assertEqual(reserve(WorkflowStore(self.store.path), first, reservation['reservationId'])['people'], people)
        with self.store._connect() as db:
            with self.assertRaisesRegex(ValueError, '快照不一致'):
                bind(db, {'workflowId': 'test', 'taskDefinitionId': self.task, 'groupId': self.group,
                          'jira': self.config, 'jiraReservation': {**reservation, 'people': unavailable}})

    def test_reservation_keeps_collected_title_after_reopen(self):
        request = self.batch(['TEST-1'])
        reservation = reserve(self.store, request, str(uuid.uuid4()))
        self.assertEqual(reservation['title'], '标题')
        self.assertEqual(reserve(WorkflowStore(self.store.path), request, reservation['reservationId']), reservation)

    def test_title_contract_accepts_legacy_and_rejects_invalid_titles(self):
        request = self.batch(['TEST-1'])
        reservation = reserve(self.store, request, str(uuid.uuid4()))
        spec = {'workflowId': 'run', 'dispatchMode': 'group', 'groupId': self.group,
                'jira': self.config, 'jiraReservation': reservation,
                'nodes': [{'id': 'one', 'prompt': '处理工单'}]}
        self.assertEqual(WorkflowStore.normalize_spec(spec)['jiraReservation']['title'], '标题')
        for title in (None, 123, '字' * 1001):
            with self.subTest(title_type=type(title).__name__), self.assertRaisesRegex(ValueError, '标题'):
                WorkflowStore.normalize_spec({**spec, 'jiraReservation': {**reservation, 'title': title}})
        reservation.pop('title')
        self.assertNotIn('title', WorkflowStore.normalize_spec(spec)['jiraReservation'])

    def test_binding_rejects_title_from_another_issue_and_accepts_legacy(self):
        request = self.batch(['TEST-1'])
        reservation = reserve(self.store, request, str(uuid.uuid4()))
        self.workflow('run')
        spec = {'workflowId': 'run', 'jiraReservation': {**reservation, 'title': '另一张工单'},
                'taskDefinitionId': self.task, 'groupId': self.group, 'jira': self.config}
        with self.store._connect() as db:
            with self.assertRaisesRegex(ValueError, '预约与提交快照不一致'):
                bind(db, spec)
            spec['jiraReservation'].pop('title')
            bind(db, spec)
        self.assertEqual(reserve(self.store, request, reservation['reservationId']), reservation)

    def test_manual_authorizes_only_one(self):
        request = self.batch(['TEST-1', 'TEST-2'], 'web')
        self.assertIsNotNone(reserve(self.store, request, str(uuid.uuid4())))
        self.assertIsNone(reserve(self.store, request, str(uuid.uuid4())))

    def test_remove_only_selected_group_and_sop(self):
        from jira_pool import remove_issue
        a, b, other = [self.batch(['TEST-1']) for _ in range(3)]
        sop, second, group = [str(uuid.uuid4()) for _ in range(3)]
        with self.store._connect() as db:
            db.execute('UPDATE jira_collections SET sop_id=? WHERE request_id=?', (sop, a))
            db.execute('UPDATE jira_collections SET sop_id=? WHERE request_id=?', (second, b))
            db.execute('UPDATE jira_collections SET group_id=? WHERE request_id=?', (group, other))
        row = board(self.store, group_id=self.group, sop_id=sop)['items'][0]
        self.assertEqual(row['removeScope'], {'groupId': self.group, 'sopId': sop})
        remove_issue(self.store, row['id'], self.group, sop)
        self.assertFalse(board(self.store, group_id=self.group, sop_id=sop)['items'])
        self.assertEqual(collection(self.store, b)['pending'], 1)
        remove_issue(self.store, row['id'], self.group)
        self.assertFalse(board(self.store, group_id=self.group)['items'])
        self.assertEqual(board(self.store)['items'][0]['id'], row['id'])
        self.assertEqual(collection(self.store, other)['pending'], 1)

    def test_remove_protects_claim_and_preserves_finished_statistics(self):
        from jira_pool import remove_issue
        from jira_statistics import statistics
        self.bind_run(self.batch(['TEST-1']), 'first')
        item = board(self.store)['items'][0]
        self.assertIsNone(item['removeScope'])
        with self.assertRaises(RuntimeError):
            remove_issue(self.store, item['id'], self.group)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='completed',finished_at=? WHERE workflow_id='first'", (utc_now(),))
            db.execute("INSERT INTO workflow_machine_claims VALUES('s','first',?,'review')", (utc_now(),))
        with self.assertRaises(RuntimeError):
            remove_issue(self.store, item['id'], self.group)
        with self.store._connect() as db:
            db.execute("DELETE FROM workflow_machine_claims WHERE workflow_id='first'")
        before = statistics(self.store)['summary']
        self.assertEqual(before['total'], 1)
        remove_issue(self.store, item['id'], self.group)
        self.assertFalse(board(self.store)['items'])
        self.assertEqual(statistics(self.store)['summary'], before)
        self.batch(['TEST-1'])
        self.assertEqual(board(self.store)['items'][0]['executionCount'], 1)

    def test_remove_legacy_item_by_frozen_sop(self):
        from jira_pool import remove_issue
        sop = str(uuid.uuid4())
        self.bind_run(self.batch(['TEST-1']), 'first', 'completed')
        self.store.register_task_bindings(self.task, ['first'], {'first': {'sopId': sop, 'sopName': '修复'}})
        with self.store._connect() as db:
            db.execute("INSERT INTO workflow_allocations(workflow_id,group_id) VALUES('first',?)", (self.group,))
        row = board(self.store, sop_id=sop)['items'][0]
        self.assertTrue(remove_issue(self.store, row['id'], self.group, sop)['removed'])
        self.assertFalse(board(self.store, sop_id=sop)['items'])

    def test_cancel_preserves_records(self):
        request = self.batch(['TEST-1'])
        cancel(self.store, request)
        self.assertEqual(collection(self.store, request)['state'], 'cancelled')
        with self.assertRaises(ValueError):
            reserve(self.store, request, str(uuid.uuid4()))

    def workflow(self, name):
        with self.store._connect() as db:
            db.execute("INSERT INTO workflows(workflow_id,name,status,failure_policy,supervisor_agent_id,supervisor_status,created_at,spec_json) VALUES(?,?,'queued','stop','s','queued',?,'{}')",(name,name,utc_now()))
            db.execute("INSERT INTO workflow_nodes(workflow_id,node_id,position,agent_id,executor_type,prompt,depends_on_json,write_enabled,timeout_sec,status,created_at) VALUES(?,'a',0,'e','remote','处理','[]',0,60,'pending',?)",(name,utc_now()))
            db.execute("INSERT INTO workflow_jira_runs(workflow_id,server_key,issue_key) VALUES(?,'http://jira.test','TEST-1')", (name,))

    def test_binding_consumes_other_sources(self):
        a, b = self.batch(['TEST-1']), self.batch(['TEST-1'])
        reservation = reserve(self.store, a, str(uuid.uuid4()))
        self.workflow('run')
        with self.store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            bind(db, {'workflowId':'run','jiraReservation':reservation,'taskDefinitionId':self.task,'groupId':self.group,'jira':self.config})
        self.assertEqual(collection(self.store, b)['pending'],0)
        self.assertEqual(reserve(self.store, a, reservation['reservationId']),reservation)

    def test_rework_once_and_reason_from_previous(self):
        self.workflow('old')
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='failed',finished_at=?,termination_json=? WHERE workflow_id='old'",(utc_now(),json.dumps({'outcome':'blocked','reason':'缺少开发权限'})))
            db.execute("UPDATE workflow_nodes SET job_id='job' WHERE workflow_id='old'")
        self.workflow('new')
        with self.store._connect() as db:
            record_rework(db,'new',utc_now())
            record_rework(db,'new',utc_now())
            history=rework_history(db,'http://jira.test','TEST-1')
        self.assertEqual(len(history),1)
        self.assertEqual(history[0]['reason'],'缺少开发权限')

    def test_legacy_claim_consumes_pending_pool_qualification(self):
        request=self.batch(['TEST-1'])
        self.workflow('legacy')
        with self.store._connect() as db:
            db.execute("UPDATE workflow_jira_runs SET issue_key=NULL,server_key=NULL WHERE workflow_id='legacy'")
            db.execute("INSERT INTO workflow_machine_claims VALUES('s','legacy',?,'occupied')",(utc_now(),))
        result=self.store.jira_update('legacy','claim',{'server':'http://jira.test','account':'bot','fingerprint':'a'*64,'candidates':['TEST-1']})
        self.assertEqual(result['issueKey'],'TEST-1')
        self.assertEqual(collection(self.store,request)['pending'],0)

    def test_reserved_issue_cannot_be_taken_by_legacy_claim(self):
        request=self.batch(['TEST-1'])
        reserve(self.store,request,str(uuid.uuid4()))
        self.workflow('legacy')
        with self.store._connect() as db:
            db.execute("UPDATE workflow_jira_runs SET issue_key=NULL,server_key=NULL WHERE workflow_id='legacy'")
            db.execute("INSERT INTO workflow_machine_claims VALUES('s','legacy',?,'occupied')",(utc_now(),))
        result=self.store.jira_update('legacy','claim',{'server':'http://jira.test','account':'bot','fingerprint':'a'*64,'candidates':['TEST-1']})
        self.assertEqual(result['state'],'contended')

    def test_board_project_and_task_filters_do_not_change_cursor(self):
        request=self.batch(['TEST-1','OTHER-2'])
        result=board(self.store,project='TEST')
        self.assertEqual([r['issue_key'] for r in result['items']],['TEST-1'])
        self.assertEqual([p['project'] for p in result['projects']],['TEST'])
        self.assertIsNone(result['nextCursor'])
        self.assertEqual(board(self.store,task='不存在')['items'],[])
        self.assertEqual(board(self.store,task='不存在')['projects'],[])

    def test_board_searches_issue_number_and_title_before_pagination(self):
        self.batch(['GAME-42', 'GAME-420', 'WEB-42'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET title='Login_页面 100% 加载失败' WHERE issue_key='GAME-42'")
        for number, expected in [(' game ', {'GAME-42', 'GAME-420'}), ('gAmE-42', {'GAME-42'}),
                                 ('42', {'GAME-42', 'WEB-42'}), ('4', set())]:
            with self.subTest(number=number):
                result = board(self.store, project=number, page=1)
                self.assertEqual({r['issue_key'] for r in result['items']}, expected)
                self.assertEqual(result['total'], len(expected))
        for keyword in ('login_', '加载', '100%', '%', '_'):
            with self.subTest(keyword=keyword):
                result = board(self.store, project='42', task=keyword, page=2, limit=1)
                self.assertEqual([r['issue_key'] for r in result['items']], ['GAME-42'])
                self.assertEqual((result['total'], result['page']), (1, 1))
                self.assertEqual([p['project'] for p in result['projects']], ['GAME'])
        self.assertEqual(board(self.store, group_id=str(uuid.uuid4()), task='加载')['items'], [])

    def bind_run(self, request, name, status='running'):
        reservation = reserve(self.store, request, str(uuid.uuid4()))
        self.workflow(name)
        with self.store._connect() as db:
            bind(db, {'workflowId': name, 'jiraReservation': reservation,
                      'taskDefinitionId': self.task, 'groupId': self.group, 'jira': self.config})
            db.execute('UPDATE workflows SET status=? WHERE workflow_id=?', (status, name))
            db.execute('UPDATE workflow_jira_runs SET issue_key=? WHERE workflow_id=?', (reservation['issueKey'], name))
            db.execute('INSERT INTO jira_execution_history VALUES(?,?,?,?,NULL,?)',
                       (name, 'http://jira.test', reservation['issueKey'], utc_now(), ''))

    def test_board_shows_blocked_reason_without_rework_and_clears_it_on_recollection(self):
        request = self.batch(['TEST-1'])
        self.bind_run(request, 'blocked', 'failed')
        with self.store._connect() as db:
            db.execute('UPDATE workflows SET termination_json=? WHERE workflow_id=?',
                       (json.dumps({'outcome': 'blocked', 'reason': '缺少验证材料，执行地址 http://192.0.2.1:8080 token=example-secret'}), 'blocked'))
        item = board(self.store)['items'][0]
        self.assertEqual(item['outcome'], 'blocked')
        self.assertEqual(item['reworkCount'], 0)
        self.assertEqual(item['reworks'], [])
        self.assertIn('缺少验证材料', item['reason'])
        self.assertNotIn('192.0.2.1', item['reason'])
        self.assertNotIn('example-secret', item['reason'])
        self.assertNotIn('termination_json', item)
        self.batch(['TEST-1'])
        waiting = board(self.store)['items'][0]
        self.assertEqual(waiting['state'], 'pending')
        self.assertIsNone(waiting['outcome'])
        self.assertEqual(waiting['reason'], '')

    def test_board_merges_repeated_collections_without_changing_history(self):
        first = self.batch(['TEST-1','TEST-2'])
        self.bind_run(first, 'running')
        self.bind_run(first, 'failed', 'failed')
        second = self.batch(['TEST-1','TEST-2'])
        third = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='consumed' WHERE request_id IN (?,?)", (second, third))
            for request, stamp in ((first,'2026-11-02T08:17:18+00:00'),
                                   (second,'2026-11-02T08:22:18+00:00'),
                                   (third,'2026-11-02T08:27:18+00:00')):
                db.execute('UPDATE jira_collections SET finished_at=? WHERE request_id=?', (stamp, request))
        result = board(self.store)
        items = {r['issue_key']: r for r in result['items']}
        self.assertEqual(len(result['items']), 2)
        self.assertEqual(items['TEST-1']['run_status'], 'running')
        self.assertEqual(items['TEST-1']['workflow_id'], 'running')
        self.assertEqual(items['TEST-1']['collected_at'], '2026-11-02T08:27:18+00:00')
        self.assertEqual(items['TEST-2']['run_status'], 'failed')
        self.assertIsNotNone(items['TEST-2']['started_at'])
        self.assertEqual(len(items['TEST-1']['sources']), 1)
        self.assertEqual(result['projects'][0]['pending'], 0)
        self.assertEqual(result['projects'][0]['running'], 1)
        self.assertEqual(len(result['collections']), 3)
        with self.store._connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jira_pool_items').fetchone()[0], 5)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workflows').fetchone()[0], 2)

    def test_board_execution_history_keeps_each_rework_result_and_reason(self):
        for index, status in enumerate(['failed', 'failed', 'completed']):
            request = self.batch(['TEST-1'])
            name = 'run-' + str(index)
            self.bind_run(request, name, status)
            with self.store._connect() as db:
                db.execute('UPDATE jira_execution_history SET started_at=?,previous_workflow_id=?,reason=? WHERE workflow_id=?',
                           (f'2026-11-02T0{index}:00:00+00:00', f'run-{index-1}' if index else None,
                            f'上一轮原因{index}' if index else '', name))
                db.execute('UPDATE workflows SET termination_json=?,finished_at=? WHERE workflow_id=?',
                           (json.dumps({'outcome': 'blocked', 'reason': f'本轮阻断{index} token=secret'}) if index < 2 else None,
                            f'2026-11-02T0{index}:30:00+00:00', name))
        self.workflow('not-started')
        result = board(self.store)['items'][0]
        self.assertEqual(result['reworkCount'], 2)
        executions = result['executions']
        self.assertEqual([e['workflowId'] for e in executions], ['run-0', 'run-1', 'run-2'])
        self.assertEqual([e['kind'] for e in executions], ['first', 'rework', 'rework'])
        self.assertEqual([e['reworkNumber'] for e in executions], [None, 1, 2])
        self.assertIn('本轮阻断1', executions[1]['reason'])
        self.assertNotIn('secret', executions[1]['reason'])
        self.assertEqual(executions[1]['reworkReason'], '上一轮原因1')
        self.assertEqual(executions[2]['status'], 'completed')
        self.assertIsNone(executions[2]['outcome'])
        self.assertEqual(executions[2]['reason'], '')

    def test_board_legacy_execution_remains_visible_without_inventing_rework_number(self):
        self.batch(['TEST-1'])
        self.workflow('legacy')
        with self.store._connect() as db:
            db.execute("UPDATE workflow_nodes SET job_id='job',started_at=? WHERE workflow_id='legacy'", (utc_now(),))
            db.execute("UPDATE workflows SET status='failed',termination_json=? WHERE workflow_id='legacy'",
                       (json.dumps({'outcome': 'blocked', 'reason': '历史阻断'}),))
        result = board(self.store)['items'][0]
        self.assertEqual(result['reworkCount'], 0)
        self.assertEqual(result['executions'][0]['kind'], 'legacy')
        self.assertIsNone(result['executions'][0]['reworkNumber'])
        self.assertEqual(result['executions'][0]['reason'], '历史阻断')

    def test_retry_count_uses_actual_runs_including_legacy_without_rework_results(self):
        self.batch(['TEST-1'])
        self.assertEqual(board(self.store)['items'][0]['retryCount'], 0)
        for index in range(7):
            name = f'run-{index}'
            self.workflow(name)
            with self.store._connect() as db:
                db.execute("UPDATE workflows SET status=? WHERE workflow_id=?",
                           ('running' if index == 6 else 'failed' if index >= 2 else 'completed', name))
                if index in (0, 1, 5, 6):
                    db.execute("UPDATE workflow_nodes SET job_id=?,started_at=?,attempt_count=? WHERE workflow_id=?",
                               (f'job-{index}', f'2026-11-03T0{index}:00:00+00:00', 3 if index == 5 else 0, name))
                if index in (1, 5, 6):
                    record_rework(db, name, f'2026-11-03T0{index}:00:00+00:00')
                    record_rework(db, name, f'2026-11-03T0{index}:01:00+00:00')
                if index == 1:
                    db.execute("INSERT INTO workflow_jira_deliveries (workflow_id,node_id,attempt,status,reference,summary,recorded_at) VALUES(?, 'a', 0, 'not_applicable', '', '审核结论：返工', ?)",
                               (name, utc_now()))
        # Other Jira servers and issue keys must not contribute to this issue's total.
        for name, server, issue in [('other-server', 'http://other.test', 'TEST-1'),
                                    ('other-issue', 'http://jira.test', 'TEST-2')]:
            self.workflow(name)
            with self.store._connect() as db:
                db.execute("UPDATE workflow_jira_runs SET server_key=?,issue_key=? WHERE workflow_id=?", (server, issue, name))
                db.execute("UPDATE workflow_nodes SET job_id='job' WHERE workflow_id=?", (name,))
        result = board(self.store)['items'][0]
        self.assertEqual(result['retryCount'], 3)
        self.assertEqual(result['reworkCount'], 0)
        self.assertEqual([e['workflowId'] for e in result['executions']], ['run-0', 'run-1', 'run-5', 'run-6'])
        self.assertEqual([e['retryNumber'] for e in result['executions']], [0, 1, 2, 3])
        self.assertEqual(board(self.store)['items'][0]['retryCount'], 3)

    def test_ledger_retry_count_matches_pool_across_groups(self):
        self.batch(['TEST-1'])
        groups = [self.group, str(uuid.uuid4())]
        for name, group in zip(['first', 'retry'], groups):
            self.workflow(name)
            with self.store._connect() as db:
                db.execute("INSERT INTO workflow_allocations(workflow_id,group_id) VALUES(?,?)", (name, group))
        self.assertTrue(all(row['retryCount'] == 0 for row in self.store.jira_runs('')['items']))
        for name, time in [('first', '2026-11-03T00:00:00+00:00'), ('retry', '2026-11-03T01:00:00+00:00')]:
            with self.store._connect() as db:
                db.execute("UPDATE workflow_nodes SET job_id=?,started_at=? WHERE workflow_id=?", (name, time, name))
        pool_count = board(self.store)['items'][0]['retryCount']
        self.assertEqual(pool_count, 1)
        for group in ('', *groups):
            rows = self.store.jira_runs(group)['items']
            self.assertEqual(len(rows), 1 if group else 2)
            for row in rows:
                self.assertEqual(row['retryCount'], pool_count)
                self.assertEqual(row['reworkCount'], 0)
                self.assertEqual([e['retryNumber'] for e in row['executions']], [0, 1])

    def test_board_pending_keeps_wait_start_and_stable_cursor_across_recollection(self):
        first = self.batch(['TEST-1','TEST-2','TEST-3'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_collections SET finished_at='2026-11-02T08:00:00+00:00' WHERE request_id=?", (first,))
        page = board(self.store, limit=1)
        again = self.batch(['TEST-2','TEST-3'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_collections SET finished_at='2026-11-02T08:05:00+00:00' WHERE request_id=?", (again,))
        refreshed = board(self.store, limit=1)
        self.assertEqual(page['nextCursor'], refreshed['nextCursor'])
        self.assertEqual(refreshed['items'][0]['queued_at'], '2026-11-02T08:00:00+00:00')
        self.assertEqual(refreshed['items'][0]['collected_at'], '2026-11-02T08:05:00+00:00')
        second = board(self.store, before=page['nextCursor'], limit=1)
        last = board(self.store, before=second['nextCursor'], limit=1)
        self.assertEqual([p['items'][0]['issue_key'] for p in (page,second,last)], ['TEST-3','TEST-2','TEST-1'])
        self.assertIsNone(last['nextCursor'])
        self.assertEqual(second['projects'][0]['pending'], 3)

    def test_board_rework_updates_existing_issue_and_filters_current_state(self):
        first = self.batch(['TEST-1'])
        self.bind_run(first, 'old', 'failed')
        original_id = board(self.store)['items'][0]['id']
        retry = self.batch(['TEST-1'])
        waiting = board(self.store)['items'][0]
        self.assertEqual(waiting['id'], original_id)
        self.assertEqual(waiting['state'], 'pending')
        self.assertIsNone(waiting['workflow_id'])
        self.assertIsNone(waiting['started_at'])
        self.assertEqual(board(self.store,state='failed')['items'], [])
        self.bind_run(retry, 'new')
        current = board(self.store, state='running')['items'][0]
        self.assertEqual(current['id'], original_id)
        self.assertEqual(current['workflow_id'], 'new')
        self.assertEqual(board(self.store,state='failed')['items'], [])

    def test_board_merges_sources_and_keeps_global_run_when_filtering_other_group(self):
        owner = self.batch(['TEST-1'])
        other = self.batch(['TEST-1'])
        other_group, other_task = str(uuid.uuid4()), str(uuid.uuid4())
        with self.store._connect() as db:
            db.execute("UPDATE jira_collections SET name='另一任务',group_id=?,task_id=? WHERE request_id=?",
                       (other_group, other_task, other))
        self.bind_run(owner, 'owner')
        item = board(self.store)['items'][0]
        self.assertEqual(len(item['sources']), 2)
        scoped = board(self.store, group_id=other_group, task='另一任务', state='running')
        self.assertEqual(len(scoped['items']), 1)
        self.assertEqual(scoped['items'][0]['workflow_id'], 'owner')
        self.assertEqual(scoped['items'][0]['sources'], [{'taskId': other_task, 'groupId': other_group, 'name': '另一任务', 'sopId': None, 'sopName': None}])
        self.assertEqual(scoped['projects'][0]['running'], 1)
        self.assertEqual(board(self.store, group_id=self.group, task='另一任务')['items'], [])

    def test_board_cancelled_source_does_not_hide_other_pending_source(self):
        first = self.batch(['TEST-1'])
        second = self.batch(['TEST-1'])
        cancel(self.store, second)
        item = board(self.store)['items'][0]
        self.assertEqual(item['state'], 'pending')
        self.assertEqual(item['request_id'], first)
        cancel(self.store, first)
        self.assertEqual(board(self.store)['items'][0]['state'], 'cancelled')
        self.assertEqual(board(self.store)['projects'][0]['pending'], 0)

    def test_board_reservation_remains_visible_when_collected_again(self):
        first = self.batch(['TEST-1'])
        reservation = reserve(self.store, first, str(uuid.uuid4()))
        repeated = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='consumed' WHERE request_id=?", (repeated,))
        item = board(self.store, state='reserved')['items'][0]
        self.assertEqual(item['reservation_id'], reservation['reservationId'])
        self.assertIsNone(item['workflow_id'])
        self.assertEqual(board(self.store,state='consumed')['items'], [])
        self.assertEqual(board(self.store)['projects'][0]['pending'], 0)

    def test_board_separates_servers_and_does_not_invent_runs_for_unselected_manual_issues(self):
        manual = self.batch(['TEST-1','TEST-2'], 'web')
        self.bind_run(manual, 'manual')
        another_server = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET server_key='http://other.test' WHERE request_id=?", (another_server,))
        result = board(self.store)
        self.assertEqual(len(result['items']), 3)
        item = next(r for r in result['items'] if r['issue_key']=='TEST-2')
        self.assertEqual(item['state'], 'consumed')
        self.assertIsNone(item['workflow_id'])
        self.assertEqual(result['projects'][0]['pending'], 1)
        self.assertEqual(result['projects'][0]['running'], 1)

    def test_board_follows_legacy_retry_and_retains_unconfirmed_stop(self):
        first = self.batch(['TEST-1'])
        self.bind_run(first, 'old', 'failed')
        self.workflow('retry')
        with self.store._connect() as db:
            db.execute("UPDATE jira_issue_claims SET workflow_id='retry'")
            db.execute("UPDATE workflows SET status='failed' WHERE workflow_id='retry'")
            db.execute("INSERT INTO workflow_machine_claims VALUES('s','retry',?,'occupied')", (utc_now(),))
        self.batch(['TEST-1'])
        item = board(self.store)['items'][0]
        self.assertEqual(item['workflow_id'], 'retry')
        self.assertTrue(item['stop_pending'])
        self.assertEqual(item['run_status'], 'failed')
        self.assertEqual(board(self.store)['projects'][0]['pending'], 0)
        with self.store._connect() as db:
            db.execute("DELETE FROM workflow_machine_claims WHERE workflow_id='retry'")
        self.assertEqual(board(self.store)['items'][0]['state'], 'pending')

    def test_board_new_invalid_check_is_not_hidden_by_old_finished_run(self):
        first = self.batch(['TEST-1'])
        self.bind_run(first, 'old', 'completed')
        check = self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='invalid' WHERE request_id=?", (check,))
        item = board(self.store)['items'][0]
        self.assertEqual(item['state'], 'invalid')
        self.assertIsNone(item['workflow_id'])
        self.assertEqual(board(self.store,state='completed')['items'], [])

    def test_explicit_non_submission_is_rework_but_completed_is_not(self):
        self.workflow('old')
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='completed',finished_at=? WHERE workflow_id='old'",(utc_now(),))
            db.execute("UPDATE workflow_nodes SET job_id='job' WHERE workflow_id='old'")
            db.execute("INSERT INTO workflow_jira_deliveries (workflow_id,node_id,attempt,status,reference,summary,recorded_at) VALUES('old','a',1,'not_submitted','','提交前检查失败',?)",(utc_now(),))
        self.workflow('new')
        with self.store._connect() as db:
            record_rework(db,'new',utc_now())
            self.assertEqual(rework_history(db,'http://jira.test','TEST-1')[0]['reason'],'提交前检查失败')

    def test_unknown_submission_not_rework(self):
        self.workflow('old')
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='failed',finished_at=? WHERE workflow_id='old'",(utc_now(),))
            db.execute("UPDATE workflow_nodes SET job_id='job' WHERE workflow_id='old'")
            db.execute("INSERT INTO workflow_jira_deliveries (workflow_id,node_id,attempt,status,reference,summary,recorded_at) VALUES('old','a',1,'unknown','','结果未知',?)",(utc_now(),))
        self.workflow('new')
        with self.store._connect() as db:
            record_rework(db,'new',utc_now())
            self.assertEqual(rework_history(db,'http://jira.test','TEST-1'),[])


    def test_cross_group_accounts_share_one_issue_mutex(self):
        first=self.batch(['TEST-1'])
        other_group=str(uuid.uuid4())
        from tests.test_jira_accounts import seed_account
        self.group=other_group
        self.config={**self.config,'connectionId':seed_account(self.store,other_group)}
        second=self.batch(['TEST-1'])
        self.assertIsNotNone(reserve(self.store,first,str(uuid.uuid4())))
        self.assertIsNone(reserve(self.store,second,str(uuid.uuid4())))

    def test_disabled_account_prevents_reservation_and_binding(self):
        request=self.batch(['TEST-1'])
        binding=reserve(self.store,request,str(uuid.uuid4()))
        with self.store._connect() as db:
            db.execute('UPDATE jira_accounts SET enabled=0 WHERE id=?',(self.config['connectionId'],))
        with self.assertRaisesRegex(ValueError,'未启用'):
            reserve(self.store,request,binding['reservationId'])
        with self.store._connect() as db, self.assertRaisesRegex(ValueError,'未启用'):
            bind(db, {'jira':self.config,'groupId':self.group,'jiraReservation':binding})

    def test_account_delete_checks_compressed_active_snapshot(self):
        from jira_accounts import delete, AccountConflict
        import zlib
        self.workflow('active')
        with self.store._connect() as db:
            db.execute('UPDATE workflows SET spec_json=?,spec_zlib=? WHERE workflow_id=?',('{}',zlib.compress(json.dumps({'jira':self.config}).encode()),'active'))
        with self.assertRaisesRegex(AccountConflict,'未完成运行'):
            delete(self.store,self.config['connectionId'],1)

    def test_restart_cancels_legacy_sources_without_deleting_history(self):
        from jira_pool import recover
        request=self.batch(['TEST-1'])
        with self.store._connect() as db:
            db.execute('UPDATE jira_collections SET config_json=? WHERE request_id=?',(json.dumps({'jql':'project=TEST','account':'bot'}),request))
        recover(self.store)
        self.assertEqual(collection(self.store,request)['state'],'cancelled')
        with self.store._connect() as db:
            self.assertEqual(db.execute('SELECT state FROM jira_pool_items WHERE request_id=?',(request,)).fetchone()[0],'cancelled')

    def test_central_start_claim_is_authorized_idempotent_and_uses_frozen_alias(self):
        from unittest.mock import patch
        from jira_pool import prepare_run
        from jira_http import JiraClient
        request = self.batch(['TEST-1'])
        people = {'developers': ['张三'], 'developerStatus': 'resolved', 'assignee': '王五',
                  'assigneeStatus': 'resolved', 'collectedAt': utc_now()}
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET people_json=? WHERE request_id=?', (json.dumps(people), request))
        binding = reserve(self.store, request, str(uuid.uuid4()))
        self.workflow('central')
        spec = {'workflowId':'central','taskDefinitionId':self.task,'groupId':self.group,
                'jira':self.config,'jiraReservation':binding}
        with self.store._connect() as db:
            db.execute("UPDATE workflow_jira_runs SET issue_key=NULL WHERE workflow_id='central'")
            db.execute("INSERT INTO workflow_allocations(workflow_id,group_id,supervisor_id,executor_id,cwd) VALUES('central',?,'s','e','C:/work')",(self.group,))
            db.execute("INSERT INTO workflow_machine_claims VALUES('e','central',?,'occupied')",(utc_now(),))
            bind(db,spec)
            db.execute("UPDATE jira_accounts SET enabled=0,executor_alias='renamed' WHERE id=?",(self.config['connectionId'],))
        with patch.object(self.store,'get_spec',return_value=spec):
            with self.assertRaisesRegex(ValueError,'中央网关'):
                self.store.jira_update('central','claim',{})
            with patch.object(JiraClient,'identity',return_value='bot'), patch.object(JiraClient,'search',return_value={'TEST-1':('',{})}) as search:
                prepare_run(self.store,spec)
                prepare_run(self.store,spec)
                search.assert_called_once()
            context=self.store.jira_context('central')
        self.assertEqual(context['state'],'claimed')
        self.assertEqual(context['account'],'bot')
        self.assertEqual(context['issueKey'],'TEST-1')
        snapshot = self.store.get_workflow('central')
        self.assertEqual(snapshot['jiraContext']['issueUrl'], 'http://jira.test/browse/TEST-1')
        self.assertNotIn('issueUrl', self.store.get_workflow('central', monitor=True)['jiraContext'])
        with self.store._connect() as db:
            context, recipient = db.execute(
                "SELECT jira_context_json, notification_recipient_json FROM workflows WHERE workflow_id='central'"
            ).fetchone()
        self.assertEqual(json.loads(context)['developerName'], '张三')
        self.assertIsNone(recipient)


if __name__ == '__main__':
    unittest.main()


class CollectionTests(unittest.TestCase):
    def test_bound_query_preserves_full_conditions_and_order(self):
        from jira_runtime import including_query
        query='project = TEST AND assignee = currentUser() AND "处理角色" = "Planner" ORDER BY created ASC'
        self.assertEqual(including_query(query,'TEST-1'),'(project = TEST AND assignee = currentUser() AND "处理角色" = "Planner") AND key IN (TEST-1) ORDER BY created ASC')
