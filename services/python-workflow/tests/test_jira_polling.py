import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from jira_http import JiraClient
from jira_pool import request_collection, collection, recover, board
from agent_registry import AgentRegistry
from workflow_store import WorkflowStore
from tests.test_jira_accounts import seed_account


class PollingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = WorkflowStore(Path(tmp.name) / 'poll.db')
        with patch('agent_registry.setting', return_value={}):
            AgentRegistry(self.store)
        group = str(uuid.uuid4())
        self.task = {'taskDefinitionId': str(uuid.uuid4()), 'groupId': group, 'name': '任务',
                     'jira': {'jql': 'project = TEST', 'connectionId': seed_account(self.store, group)}}

    def historical(self, identifier, source='poll', state='ready', key=None, item_state='pending'):
        with self.store._connect() as db:
            db.execute("""INSERT INTO jira_collections(request_id,task_id,group_id,name,source,config_json,
                state,created_at,finished_at,count) VALUES (?,?,?,'任务',?,?,?,'2026-01-01',?,?)""",
                (identifier, self.task['taskDefinitionId'], self.task['groupId'], source,
                 json.dumps(self.task['jira'], sort_keys=True), state, '2026-01-02' if state == 'ready' else None,
                 int(key is not None)))
            if key:
                db.execute("""INSERT INTO jira_pool_items(request_id,server_key,issue_key,title,state)
                    VALUES (?,'http://jira.test',?,'标题',?)""", (identifier, key, item_state))

    def test_recovery_ends_polling_and_preserves_dispatch_snapshots_and_reservations(self):
        self.historical('waiting', state='waiting')
        self.historical('collecting', state='collecting')
        self.historical('finished', key='TEST-1')
        self.historical('dispatch', 'web', 'waiting')
        self.historical('ready', 'schedule', key='TEST-2')
        self.historical('reserved', 'web', key='TEST-3', item_state='reserved')
        self.historical('bound', 'web', key='TEST-4', item_state='bound')
        with patch.object(JiraClient, 'search') as search:
            recover(self.store)
            first = board(self.store)
            recover(self.store)
            self.assertEqual(board(self.store), first)
            search.assert_not_called()
        for identifier in ('waiting', 'collecting', 'dispatch'):
            row = collection(self.store, identifier)
            self.assertEqual(row['state'], 'cancelled')
            self.assertIn('采集 SOP', row['reason'])
            self.assertTrue(row['finishedAt'])
        self.assertEqual(collection(self.store, 'finished')['count'], 1)
        self.assertEqual(collection(self.store, 'finished')['state'], 'ready')
        with self.store._connect() as db:
            self.assertEqual(dict(db.execute('SELECT request_id,state FROM jira_pool_items')),
                             {'finished':'cancelled', 'ready':'pending', 'reserved':'reserved', 'bound':'bound'})

    def test_old_requests_do_not_wait_for_new_poll_or_dispatch_from_history(self):
        self.historical('old', key='TEST-1')
        with patch.object(JiraClient, 'search') as search:
            for source in ('web', 'dingtalk', 'schedule'):
                body = dict(self.task, requestId=str(uuid.uuid4()), source=source)
                result = request_collection(self.store, body)
                self.assertEqual((result['state'], result['pending']), ('cancelled', 0))
                self.assertEqual(request_collection(self.store, body), result)
            search.assert_not_called()

    def test_removal_blocks_old_poll_dispatch_until_sop_collects_again(self):
        from jira_pool import remove_issue
        self.historical('old', key='TEST-1')
        item = board(self.store)['items'][0]
        remove_issue(self.store, item['id'], self.task['groupId'])
        recover(self.store)
        self.assertFalse(board(self.store)['items'])
        self.historical('new', 'intake', key='TEST-1')
        with self.store._connect() as db:
            db.execute("UPDATE jira_collections SET finished_at='2026-01-03' WHERE request_id='new'")
        restored = board(self.store)['items'][0]
        self.assertEqual((restored['id'], restored['state']), (item['id'], 'pending'))
        self.assertGreater(restored['queued_at'], item['queued_at'])

    def test_records_page_separates_dispatch_and_groups_matching_sop_tasks(self):
        from jira_pool import collection_records
        self.task.update(sopId=str(uuid.uuid4()))
        self.historical('dispatch', 'schedule')
        self.historical('old')
        self.historical('a')
        self.historical('b', key='TEST-1')
        self.historical('c', key='TEST-1')
        with self.store._connect() as db:
            db.execute("UPDATE jira_collections SET sop_id=?,sop_name='计划'", (self.task['sopId'],))
            db.execute("UPDATE jira_collections SET poll_batch_id='a',created_at='2026-01-03' WHERE request_id IN ('a','b','c')")
            db.execute("UPDATE jira_collections SET sop_id=?,sop_name='另一流程' WHERE request_id='a'", (str(uuid.uuid4()),))

        def records(kind='poll', sop='', page=1, group=''):
            return collection_records(self.store, group, sop, kind, page, 1)
        for sop in ('', self.task['sopId']):
            latest = records(sop=sop)
            self.assertEqual(latest['total'], 2)
            entry = latest['items'][0]
            self.assertTrue(entry['accountPoll'])
            self.assertEqual(entry['count'], 1)
            details = {r['sopName']: r['count'] for r in entry['sopResults']}
            self.assertEqual(details, {'计划': 1} if sop else {'计划': 1, '另一流程': 0})
            old = records(sop=sop, page=99)
            self.assertEqual(old['page'], 2)
            self.assertIsNone(old['items'][0]['pollBatchId'])
        dispatch = records(kind='dispatch')
        self.assertEqual(dispatch['total'], 1)
        self.assertEqual(dispatch['items'][0]['source'], 'schedule')
        self.assertEqual(records(group=str(uuid.uuid4()))['total'], 0)
        with self.assertRaises(ValueError):
            records(kind='unknown')

    def test_old_schema_adds_details_columns_without_rewriting_history(self):
        self.historical('old', key='TEST-1')
        with self.store._connect() as db:
            db.execute('ALTER TABLE jira_pool_items DROP COLUMN details_json')
            db.execute('ALTER TABLE jira_pool_items DROP COLUMN details_checked_at')
            db.execute('ALTER TABLE jira_pool_items DROP COLUMN removed')
            db.execute('ALTER TABLE jira_pool_items DROP COLUMN candidate_queued_at')
            db.execute('DROP INDEX idx_jira_account_poll_batch')
            db.execute('ALTER TABLE jira_collections DROP COLUMN poll_batch_id')
        self.store = WorkflowStore(self.store.path)
        item = board(self.store)['items'][0]
        self.assertEqual(item['issue_key'], 'TEST-1')
        self.assertIsNone(item['issueType'])
        self.assertEqual(item['queued_at'], '2026-01-02')

    def test_invalid_or_absent_display_fields_are_nullable(self):
        from jira_http import issue_details
        for value in (None, {}, {'name':''}, {'name':1}, {'name':'x'*161}):
            self.assertEqual(issue_details({'issuetype':value,'priority':value}), {'jiraStatus':None,'issueType':None,'priority':None})

    def test_missing_details_from_another_source_do_not_hide_known_values(self):
        self.historical('first', key='TEST-1')
        self.historical('second', 'intake', key='TEST-1')
        with self.store._connect() as db:
            db.execute('UPDATE jira_pool_items SET details_json=?,details_checked_at=? WHERE request_id=?',
                       ('{"issueType":"sub-bug","priority":"P4"}', '2026-01-01T00:00:00+00:00', 'first'))
            db.execute('UPDATE jira_pool_items SET details_json=?,details_checked_at=? WHERE request_id<>?',
                       ('{"issueType":null,"priority":null}', '2026-02-01T00:00:00+00:00', 'first'))
        self.assertEqual(board(self.store)['items'][0]['priority'], 'P4')
