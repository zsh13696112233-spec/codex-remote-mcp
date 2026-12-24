import hashlib
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace
import asyncio
import base64
import json

from agent_registry import AgentRegistry
from jira_pool import board, request_collection, reserve
from project_intake import callback, issue_sops, sync_targets, withdraw_target
from project_profiles import manage
from workflow_store import WorkflowStore


def identifier():
    return str(uuid.uuid4())


class ProjectIntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = WorkflowStore(Path(tmp.name) / 'central.db')
        with patch('agent_registry.setting', return_value={}):
            registry = AgentRegistry(self.store)
            self.group = registry.save_group({'name': '项目组'})['id']
        self.body = dict(groupId=self.group, name='工程资料',
                         username='reader', token='test-secret', workingDirectory=r'D:\Game')
        self.profile = manage(self.store, 'POST', None, None, self.body)
        self.target = identifier()
        sync_targets(self.store, {'targets': [{'sopId': self.target, 'name': '修复',
                     'profileId': self.profile['id'], 'groupId': self.group}]})
        self.spec = {'workflowId': identifier(), 'name': '采集', 'taskDefinitionId': identifier(),
                     'dispatchMode': 'group', 'groupId': self.group, 'sopId': identifier(), 'sopName': '采集',
                     'projectProfile': {'id': self.profile['id'], 'revision': self.profile['revision'], 'mode': 'collector', 'workingDirectory': r'D:\Game'},
                     'nodes': [{'id': 'one', 'prompt': '分类'}]}
        self.workflow = self.spec['workflowId']
        self.store.create_workflow(self.spec)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='running' WHERE workflow_id=?", (self.workflow,))
            db.execute("INSERT INTO workflow_machine_claims VALUES('executor',?,'now','occupied')", (self.workflow,))
            db.execute("""INSERT INTO project_runtime(workflow_id,executor_id,launcher,capability_hash,ready)
                       VALUES(?,'executor','jira.ps1',?,1)""", (self.workflow, hashlib.sha256(b'capability').hexdigest()))
        self.item = {'issueKey': 'A-123', 'title': '工单', 'status': '待修复', 'issueType': 'sub-bug',
                     'targetSopId': self.target, 'reason': '待修复缺陷'}

    def submit(self, items, batch=None):
        return callback(self.store, self.workflow, 'capability', {'batchId': batch or identifier(), 'issues': items})

    def dispatch(self):
        request = identifier()
        payload = {'taskDefinitionId': identifier(), 'groupId': self.group, 'sopId': self.target, 'sopName': '修复',
                   'requestId': request, 'name': '修复任务', 'source': 'schedule',
                   'jira': {'source': 'sop', 'connectionId': self.profile['revision']}}
        return request_collection(self.store, payload)

    def business_request(self, default=None):
        return dict(requestId=identifier(), taskDefinitionId=identifier(), groupId=self.group,
                    sopId=self.target, sopName='修复', name='修复任务', source='schedule',
                    jira={'source': 'sop', 'defaultProfileId': default})

    def withdrawal(self, operation='delete'):
        return dict(groupId=self.group, sopId=self.target, operation=operation)

    def test_auto_binding_survives_removal_empty_pool_and_restart(self):
        from jira_pool import remove_issue
        expected = {'bindings': [{'groupId': self.group, 'sopId': self.target}]}
        self.submit([])
        self.submit([dict(self.item, targetSopId=identifier())])
        self.assertEqual(issue_sops(self.store), {'bindings': []})
        with self.assertRaises(ValueError):
            self.submit([self.item, self.item])
        self.assertEqual(issue_sops(self.store), {'bindings': []})
        batch = identifier()
        self.submit([self.item], batch)
        self.assertEqual(issue_sops(self.store), expected)
        with self.assertRaisesRegex(RuntimeError, '待处理'):
            withdraw_target(self.store, self.withdrawal())
        with self.store._connect() as db:
            item_id = db.execute("SELECT id FROM jira_pool_items WHERE issue_key='A-123'").fetchone()[0]
        remove_issue(self.store, item_id, self.group, self.target)
        self.submit([])
        self.assertEqual(issue_sops(self.store), expected)
        with self.assertRaisesRegex(RuntimeError, '自动接单'):
            withdraw_target(self.store, self.withdrawal('change'))
        self.submit([self.item], batch)
        self.assertEqual(issue_sops(WorkflowStore(self.store.path)), expected)
        self.submit([self.item])
        self.assertEqual(issue_sops(self.store), expected)

    def test_first_assignment_prevents_stale_direct_launch(self):
        direct = dict(self.spec, workflowId=identifier(), taskDefinitionId=identifier(),
                      sopId=self.target, sopName='修复', requireUnassignedSop=True)
        direct.pop('projectProfile')
        preview = self.store.normalize_spec(direct)
        self.submit([self.item])
        with self.assertRaisesRegex(ValueError, '自动接单'):
            self.store.create_workflow(preview)
        # 旧运行按原快照重试不改变来源。
        direct.pop('requireUnassignedSop')
        self.store.create_workflow(direct)
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='consumed'")
        with self.assertRaisesRegex(RuntimeError, '运行'):
            withdraw_target(self.store, self.withdrawal())

    def test_only_committed_deletion_clears_backfilled_binding(self):
        self.submit([self.item])
        with self.store._connect() as db:
            db.execute("UPDATE jira_pool_items SET state='consumed'")
            db.execute("DROP TABLE project_issue_sops")
        store = WorkflowStore(self.store.path)
        self.assertEqual(issue_sops(store)['bindings'], [{'groupId': self.group, 'sopId': self.target}])
        pair = {'groupId': self.group, 'sopId': self.target}
        deletion = {'targets': [], 'deleted': [pair]}
        withdraw_target(store, self.withdrawal())
        self.assertEqual(issue_sops(store)['bindings'], [pair])
        # 删除事务回滚，重新同步后仍可接单。
        sync_targets(store, {'targets': [dict(pair, name='修复')]})
        self.assertEqual(issue_sops(store)['bindings'], [pair])
        withdraw_target(store, self.withdrawal())
        # 在撤下前已读过目录的采集步骤迟到回写，不能再向该流程分配工单。
        self.assertEqual(self.submit([dict(self.item, issueKey='A-124')])['unmatched'], 1)
        sync_targets(store, deletion)
        sync_targets(store, deletion)
        self.submit([self.item])
        self.assertEqual(issue_sops(WorkflowStore(self.store.path))['bindings'], [])

    def test_target_refresh_only_updates_directory_without_polling_or_erasing_assignments(self):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        from jira_routes import jira_routes
        app = Starlette(routes=jira_routes())
        app.state.gateway = SimpleNamespace(store=self.store)
        target = dict(sopId=self.target, name='新名称', groupId=self.group, profileId=self.profile['id'])
        with TestClient(app) as client, patch('jira_http.JiraClient.search') as search:
            path = '/jira-intake-targets'
            self.assertEqual(client.post('/jira-polling', json={'tasks': []}).status_code, 404)
            self.assertEqual(client.post(path, json={'targets': [target]}).json(), {'synchronized': 1})
            for invalid in ({'tasks': [], 'targets': []}, {'targets': [target, target]},
                            {'targets': [dict(target, sopId='bad')]}, {'targets': None},
                            {'targets': [target], 'deleted': [target]}, {'targets': [], 'deleted': [None]},
                            {'targets': [], 'deleted': [target, target]}):
                self.assertEqual(client.post(path, json=invalid).status_code, 400)
            self.assertEqual(callback(self.store, self.workflow, 'capability', None)['sops'][0]['name'], '新名称')
            with self.store._connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jira_collections").fetchone()[0], 0)
            self.assertEqual(self.submit([self.item])['matched'], 1)
            self.assertEqual(client.post(path, json={'targets': []}).json(), {'synchronized': 0})
            self.assertEqual(callback(self.store, self.workflow, 'capability', None)['sops'], [])
            self.assertEqual(issue_sops(self.store)['bindings'], [{'groupId': self.group, 'sopId': self.target}])
            self.assertEqual(board(self.store)['items'][0]['state'], 'pending')
            other = dict(target, sopId=identifier())
            result = client.post(path, json={'targets': [other], 'deleted': [target]})
            self.assertEqual(result.json(), {'synchronized': 1, 'deferredDeletions': 1})
            self.assertEqual(callback(self.store, self.workflow, 'capability', None)['sops'][0]['id'], other['sopId'])
            self.assertEqual(client.post(path, json={'targets': [target], 'deleted': []}).status_code, 200)
            self.assertEqual(issue_sops(self.store)['bindings'], [{'groupId': self.group, 'sopId': self.target}])
            search.assert_not_called()

    def test_missing_profile_keeps_target_in_issue_mode_without_dispatch(self):
        sync_targets(self.store, {'targets': [{'sopId': self.target, 'name': '修复',
                     'profileId': None, 'groupId': self.group}]})
        self.assertEqual(self.submit([self.item])['unmatched'], 1)
        self.assertEqual(issue_sops(self.store)['bindings'], [{'groupId': self.group, 'sopId': self.target}])
        self.assertEqual(request_collection(self.store, self.business_request())['count'], 0)

    def test_two_profiles_per_schedule_freeze_at_reservation_and_survive_restart(self):
        from jira_pool import recover
        body = dict(self.body, name='服务端', username='server', token='fixture', workingDirectory=r'D:\Server')
        other = manage(self.store, 'POST', None, None, body)
        options = callback(self.store, self.workflow, 'capability', None)
        self.assertIn({'id': other['id'], 'name': '服务端'}, options['profiles'])
        self.assertNotIn('fixture', json.dumps(options))
        self.assertEqual(self.submit([dict(self.item, projectProfileId=other['id'], priority='P0'),
                                      dict(self.item, issueKey='A-124', projectProfileId=None)])['matched'], 2)
        request = self.business_request(self.profile['id'])
        preview = request_collection(self.store, request)
        self.assertEqual(preview['projectProfile']['workingDirectory'], r'D:\Server')
        updated = manage(self.store, 'PUT', other['id'], None, dict(body, version=1, workingDirectory=r'D:\New'))
        rid = identifier()
        first = reserve(self.store, request['requestId'], rid)
        self.assertEqual(first['accountId'], 'server')
        self.assertEqual(first['connectionId'], updated['revision'])
        self.assertEqual(first['projectProfile']['workingDirectory'], r'D:\New')
        manage(self.store, 'PUT', other['id'], None, dict(body, version=2))
        self.submit([dict(self.item, projectProfileId=self.profile['id'])])
        recover(self.store)
        self.assertEqual(first, reserve(self.store, request['requestId'], rid))
        second = reserve(self.store, request['requestId'], identifier())
        self.assertEqual(second['accountId'], 'reader')
        self.assertEqual(second['projectProfile']['id'], self.profile['id'])
        self.assertNotIn('fixture', json.dumps(first))
        for reservation in (first, second):
            card = reservation.pop('projectProfile')
            spec = dict(self.spec, workflowId=identifier(), taskDefinitionId=request['taskDefinitionId'],
                        sopId=self.target, projectProfile=card, jiraReservation=reservation,
                        jira={'source': 'sop', 'connectionId': card['revision']})
            if reservation is first:
                wrong = dict(self.spec['projectProfile'], mode='business')
                with self.assertRaisesRegex(ValueError, '预约资料'):
                    self.store.create_workflow(dict(spec, projectProfile=wrong, jira={'source': 'sop',
                        'connectionId': wrong['revision']}, jiraReservation=dict(reservation,
                        connectionId=wrong['revision'], accountId='reader', accountAlias='reader')))
            self.store.create_workflow(spec)
        self.submit([dict(self.item, projectProfileId=self.profile['id'])])
        self.assertEqual(request_collection(self.store, self.business_request())['pending'], 0)
        rows = {row['issue_key']: row for row in board(self.store)['items']}
        self.assertEqual(rows['A-123']['projectProfileName'], '服务端')
        self.assertTrue(rows['A-124']['profileFromSop'])

    def test_unattached_business_sop_and_reclassification(self):
        sync_targets(self.store, {'targets': [{'sopId': self.target, 'name': '修复',
                      'profileId': None, 'groupId': self.group}]})
        self.assertEqual(callback(self.store, self.workflow, 'capability', None)['sops'][0]['id'], self.target)
        self.assertEqual(self.submit([self.item])['unmatched'], 1)
        self.assertEqual(board(self.store, state='unmatched')['items'][0]['targetSopName'], '修复')
        self.assertEqual(request_collection(self.store, self.business_request())['pending'], 0)
        self.assertEqual(self.submit([dict(self.item, projectProfileId=self.profile['id'])])['matched'], 1)
        first = request_collection(self.store, self.business_request())
        card = manage(self.store, 'POST', None, None, dict(self.body, name='另一项目'))
        self.submit([dict(self.item, projectProfileId=card['id'])])
        self.assertIsNone(reserve(self.store, first['requestId'], identifier()))
        new = request_collection(self.store, self.business_request())
        self.assertEqual(reserve(self.store, new['requestId'], identifier())['projectProfile']['id'], card['id'])

    def test_changed_default_and_removed_credentials_before_reservation(self):
        other = manage(self.store, 'POST', None, None, dict(self.body, name='默认工程'))
        self.submit([self.item])
        request = self.business_request(other['id'])
        preview = request_collection(self.store, request)
        self.assertEqual(preview['projectProfile']['id'], other['id'])
        manage(self.store, 'PUT', other['id'], None, dict(groupId=self.group, name='默认工程',
                                                          version=1, credentials={}))
        self.assertIsNone(reserve(self.store, request['requestId'], identifier()))
        self.assertEqual(board(self.store, state='unmatched')['items'][0]['issue_key'], 'A-123')

    def test_unusable_or_ambiguous_explicit_cards_never_use_default(self):
        with patch('agent_registry.setting', return_value={}):
            group = AgentRegistry(self.store).save_group({'name': '其他组'})['id']
        other = manage(self.store, 'POST', None, None, dict(self.body, groupId=group, name='其他组资料'))
        empty = manage(self.store, 'POST', None, None, dict(groupId=self.group, name='空资料'))
        duplicate = manage(self.store, 'POST', None, None, self.body)
        self.assertNotIn(other['id'], json.dumps(callback(self.store, self.workflow, 'capability', None)))
        cards = [other['id'], empty['id'], duplicate['id'], identifier()]
        result = self.submit([dict(self.item, issueKey=f'A-{i}', projectProfileId=card)
                              for i, card in enumerate(cards, 1)])
        self.assertEqual(result['unmatched'], 4)
        self.assertEqual(request_collection(self.store, self.business_request(self.profile['id']))['pending'], 0)

    def test_later_schedule_uses_existing_candidate_once(self):
        batch = identifier()
        self.assertEqual(self.submit([self.item], batch), self.submit([self.item], batch))
        with self.assertRaises(ValueError):
            self.submit([], batch)
        self.submit([])
        self.assertEqual(callback(self.store, self.workflow, 'capability', None)['sops'][0]['name'], '修复')
        self.assertEqual(board(self.store, sop_id=self.target)['items'][0]['currentSources'][0]['sopId'], self.target)
        first, second = self.dispatch(), self.dispatch()
        self.assertEqual(first['pending'], 1)
        a = reserve(self.store, first['requestId'], identifier())
        self.assertEqual(a['issueKey'], 'A-123')
        self.assertIsNone(reserve(self.store, second['requestId'], identifier()))
        self.assertEqual(board(self.store)['items'][0]['targetSopName'], '修复')

    def claim_for_business(self):
        from jira_pool import prepare_run
        request = self.business_request(self.profile['id'])
        request_collection(self.store, request)
        binding = reserve(self.store, request['requestId'], identifier())
        card = binding.pop('projectProfile')
        workflow = identifier()
        spec = dict(self.spec, workflowId=workflow, taskDefinitionId=request['taskDefinitionId'],
                    sopId=self.target, sopName='修复', projectProfile=card, jiraReservation=binding,
                    jira={'source': 'sop', 'connectionId': card['revision']})
        self.store.create_workflow(spec)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='running' WHERE workflow_id=?", (workflow,))
            db.execute("INSERT INTO workflow_machine_claims VALUES('worker',?,'now','occupied')", (workflow,))
            db.execute("UPDATE workflow_allocations SET executor_id='worker' WHERE workflow_id=?", (workflow,))
            db.execute("UPDATE workflow_nodes SET job_id='job' WHERE workflow_id=?", (workflow,))
        prepare_run(self.store, spec)
        return workflow

    def test_fresh_collection_requeues_released_business_block_once(self):
        self.submit([self.item])
        workflow = self.claim_for_business()
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='failed',finished_at=?,termination_json=? WHERE workflow_id=?",
                       ('2026-11-01T10:00:00+00:00', json.dumps({'outcome': 'blocked', 'reason': '缺少资料'}), workflow))
            db.execute("UPDATE workflows SET started_at=? WHERE workflow_id=?",
                       ('2026-11-01T10:01:00+00:00', self.workflow))
        # 已结束但资源尚未释放，或采集早于阻断、回写晚于阻断，都不能恢复。
        self.submit([self.item])
        self.assertEqual(self.dispatch()['pending'], 0)
        with self.store._connect() as db:
            db.execute("DELETE FROM workflow_machine_claims WHERE workflow_id=?", (workflow,))
            db.execute("UPDATE workflows SET started_at=? WHERE workflow_id=?",
                       ('2026-11-01T09:59:00+00:00', self.workflow))
        self.submit([self.item])
        self.assertEqual(self.dispatch()['pending'], 0)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET started_at=? WHERE workflow_id=?",
                       ('2026-11-01T10:02:00+00:00', self.workflow))
        self.submit([dict(self.item, projectProfileId=identifier())])
        self.assertEqual(self.dispatch()['pending'], 0)
        batch = identifier()
        self.submit([self.item], batch)
        row = board(self.store, sop_id=self.target)['items'][0]
        self.assertEqual(row['state'], 'pending')
        self.assertEqual(row['queued_at'], row['collected_at'])
        self.assertIsNone(row['outcome'])
        self.assertEqual(row['executions'][0]['outcome'], 'blocked')
        self.submit([self.item])
        self.assertEqual(board(self.store)['items'][0]['queued_at'], row['queued_at'])
        second = self.claim_for_business()
        self.submit([self.item], batch)
        self.submit([self.item])
        self.assertEqual(self.dispatch()['pending'], 0)
        # 后一轮已成功，不能再用第一次阻断恢复派发。
        with self.store._connect() as db:
            db.execute("DELETE FROM workflow_machine_claims WHERE workflow_id=?", (second,))
            db.execute("UPDATE workflows SET status='completed',finished_at=? WHERE workflow_id=?",
                       ('2026-11-01T10:03:00+00:00', second))
            db.execute("UPDATE workflows SET started_at=? WHERE workflow_id=?",
                       ('2026-11-01T10:04:00+00:00', self.workflow))
        self.submit([self.item])
        self.assertEqual(self.dispatch()['pending'], 0)

    def test_recollection_keeps_non_blocked_runs_consumed(self):
        self.submit([self.item])
        workflow = self.claim_for_business()
        with self.store._connect() as db:
            db.execute("DELETE FROM workflow_machine_claims WHERE workflow_id=?", (workflow,))
            db.execute("UPDATE workflows SET started_at=? WHERE workflow_id=?",
                       ('2026-11-01T10:01:00+00:00', self.workflow))
        for status in ('completed', 'cancelled', 'failed'):
            with self.subTest(status=status):
                with self.store._connect() as db:
                    db.execute("UPDATE workflows SET status=?,finished_at=? WHERE workflow_id=?",
                               (status, '2026-11-01T10:00:00+00:00', workflow))
                self.submit([self.item])
                self.assertEqual(self.dispatch()['pending'], 0)

    def test_remove_pending_and_unmatched_then_collect_again(self):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        from jira_routes import jira_routes
        from jira_statistics import statistics
        app = Starlette(routes=jira_routes())
        app.state.gateway = SimpleNamespace(store=self.store)
        self.submit([self.item, dict(self.item, issueKey='A-124', targetSopId=None)])
        dispatch = self.dispatch()
        with TestClient(app) as client:
            bindings = client.get('/jira-issue-sops')
            self.assertEqual(bindings.json(), issue_sops(self.store))
            self.assertEqual(bindings.headers['cache-control'], 'no-store')
            self.assertEqual(client.delete(f'/jira-issue-sops/{self.group}/{self.target}').status_code, 404)
            path = '/jira-intake-targets/withdraw'
            self.assertEqual(client.post(path, json=self.withdrawal()).status_code, 409)
            self.assertEqual(client.post(path, json=self.withdrawal('release')).status_code, 400)
            result = client.get('/jira-pool?page=1').json()
            self.assertEqual(result['total'], 2)
            for item in result['items']:
                path = '/jira-pool/' + str(item['id'])
                self.assertEqual(client.delete(path).status_code, 400)
                scope = item['removeScope']
                self.assertEqual(scope['groupId'], self.group)
                self.assertTrue(client.delete(path, params=scope).json()['removed'])
                self.assertFalse(client.delete(path, params=scope).json()['removed'])
            empty = client.get('/jira-pool?page=2').json()
            self.assertEqual((empty['total'], empty['page'], empty['groupOverview']['pending']), (0, 1, 0))
            self.assertEqual(empty['collections'], result['collections'])
            self.assertEqual(statistics(self.store)['summary']['total'], 0)
            self.assertIsNone(reserve(self.store, dispatch['requestId'], identifier()))
            self.assertEqual(self.dispatch()['pending'], 0)
            self.submit([self.item])
            fresh = board(self.store, sop_id=self.target)['items'][0]
            self.assertEqual(fresh['state'], 'pending')
            self.assertIsNone(reserve(self.store, dispatch['requestId'], identifier()))
            self.assertIsNotNone(reserve(self.store, self.dispatch()['requestId'], identifier()))
            self.assertEqual(client.delete('/jira-pool/'+str(fresh['id']), params=fresh['removeScope']).status_code, 409)

    def test_collector_requests_priority_and_refreshes_pending_issue(self):
        from workflow_jira import node_instruction
        with self.store._connect() as db:
            instruction = node_instruction(db, self.workflow, self.spec)
        self.assertIn('fields.priority.name', instruction)
        self.assertIn(',priority,', instruction.split('-Action Submit', 1)[1])

        self.submit([dict(self.item, reason='优先级：P3')])
        self.assertIsNone(board(self.store)['items'][0]['priority'])
        self.submit([dict(self.item, priority='P3')])
        items = board(self.store)['items']
        self.assertEqual([(row['issue_key'], row['priority'], row['state']) for row in items],
                         [('A-123', 'P3', 'pending')])

    def test_collected_people_display_and_freeze_on_dispatch(self):
        from jira_pool import validate_people
        batch = identifier()
        issue = dict(self.item, people={'developers': [' 甲 ', '乙', '甲'], 'assignedBy': '组长'})
        self.submit([issue], batch)
        self.submit([issue], batch)
        people = board(self.store)['items'][0]['people']
        self.assertEqual((people['developers'], people['assignedBy'], people['assignee']), (['甲', '乙'], '组长', ''))
        reserved = reserve(self.store, self.dispatch()['requestId'], identifier())
        self.assertEqual(reserved['people'], people)
        validate_people(reserved['people'])
        self.submit([dict(issue, people={'developers': None, 'assignedBy': None})])
        refreshed = board(self.store)['items'][0]['people']
        self.assertEqual((refreshed['developers'], refreshed['developerStatus'], refreshed['assignedBy']),
                         ([], 'unavailable', None))
        self.assertEqual(reserved['people']['assignedBy'], '组长')

    @unittest.skipUnless(shutil.which('pwsh'), '需要 PowerShell 7 运行执行机采集脚本')
    def test_people_launcher_reads_latest_assignment_without_guessing(self):
        def assignment(number, author, target):
            return {'id': str(number), 'created': f'2026-01-{number:02d}T08:00:00+0800',
                    'author': {'displayName': author}, 'items': [{'field': 'assignee', 'to': target}]}

        issue = {'key': 'A-123', 'names': {'customfield_11': '开发人'},
                 'fields': {'assignee': {'name': 'reader', 'key': 'JIRA123'},
                            'customfield_11': [{'displayName': '甲'}, {'displayName': '乙'}],
                            'reporter': {'displayName': '报告人'}},
                 'changelog': {'startAt': 0, 'total': 3, 'histories': [
                     assignment(3, '最近操作人', 'JIRA123'), assignment(1, '旧操作人', 'reader'),
                     assignment(2, '中间操作人', 'another')]}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(Path(__file__).parents[1] / 'src/project_scripts/jira.ps1', root)
            (root / 'account.json').write_text(json.dumps({'server': 'https://jira.example', 'username': 'reader',
                                                           'token': 'fixture', 'collector': True}))
            runner = root / 'fixture.ps1'
            runner.write_text("""
function Invoke-RestMethod($Uri, $Headers, $TimeoutSec, $MaximumRedirection) {
    if ($Uri -cne 'https://jira.example/rest/api/2/issue/A-123?expand=names,changelog&updateHistory=false') {
        throw 'unexpected request'
    }
    Get-Content -Raw -LiteralPath ./issue.json | ConvertFrom-Json
}
& ./jira.ps1 -Action People -IssueKey A-123
""", encoding='utf-8')

            def lookup():
                (root / 'issue.json').write_text(json.dumps(issue), encoding='utf-8')
                output = subprocess.check_output([shutil.which('pwsh'), '-NoProfile', '-NonInteractive',
                                                  '-File', str(runner)], cwd=root, timeout=20)
                return json.loads(output)

            self.assertEqual(lookup(), {'developers': ['甲', '乙'], 'assignedBy': '最近操作人'})
            issue['changelog']['total'] = 4
            self.assertIsNone(lookup()['assignedBy'])
            issue['changelog']['total'] = 3
            issue['fields']['assignee']['name'] = 'another'
            self.assertIsNone(lookup()['assignedBy'])
            issue['fields']['assignee']['name'] = 'reader'
            issue['changelog'] = {'histories': [], 'startAt': 0, 'total': 0}
            self.assertIsNone(lookup()['assignedBy'])

    @unittest.skipUnless(shutil.which('pwsh'), '需要 PowerShell 7 运行执行机工单脚本')
    def test_business_read_queries_are_limited_to_the_claimed_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(Path(__file__).parents[1] / 'src/project_scripts/jira.ps1', root)
            account = {'server': 'https://jira.example', 'issueKey': 'A-123', 'collector': False, 'token': 'fixture'}
            runner = root / 'fixture.ps1'
            runner.write_text("""
function Invoke-RestMethod($Uri, $Headers, $TimeoutSec, $MaximumRedirection, $Method='GET') {
    if ($Method -ne 'GET' -or $MaximumRedirection -ne 0) { throw 'unexpected request' }
    return $Uri
}
$options = Get-Content -Raw -LiteralPath ./options.json | ConvertFrom-Json -AsHashtable
& ./jira.ps1 @options
exit $LASTEXITCODE
""", encoding='utf-8')

            def invoke(action, **options):
                (root / 'account.json').write_text(json.dumps(account), encoding='utf-8')
                (root / 'options.json').write_text(json.dumps(dict(Action=action, **options)), encoding='utf-8')
                return subprocess.run([shutil.which('pwsh'), '-NoProfile', '-NonInteractive', '-File',
                                       str(runner)], cwd=root, capture_output=True, timeout=20)

            base = 'https://jira.example/rest/api/2/issue/A-123'
            self.assertEqual(json.loads(invoke('Changelog').stdout), base + '?expand=changelog&updateHistory=false')
            self.assertEqual(json.loads(invoke('RenderedComment', CommentId='42').stdout),
                             base + '/comment/42?expand=renderedBody')
            for action, options in [('RenderedComment', {}), ('RenderedComment', {'CommentId': '42/other'}),
                                    ('Changelog', {'Method': 'POST'}), ('Changelog', {'Suffix': '/comment'}),
                                    ('Changelog', {'IssueKey': 'A-124'})]:
                with self.subTest(action=action, options=options):
                    self.assertNotEqual(invoke(action, **options).returncode, 0)
            account['collector'] = True
            self.assertNotEqual(invoke('Changelog').returncode, 0)

    def test_malformed_people_roll_back_the_entire_batch(self):
        for bad in ({'developers': '甲'}, {'assignedBy': True}, {'developers': ['test-secret']},
                    {'assignedBy': 'capability'}, {'assignee': '不等于分配人'}):
            with self.subTest(people=bad), self.assertRaises(ValueError):
                self.submit([self.item, dict(self.item, issueKey='A-124', people=bad)])
        self.assertEqual(board(self.store)['items'], [])

    def test_bad_batch_rolls_back_and_reclassification_blocks_old_dispatch(self):
        with self.assertRaises(ValueError):
            self.submit([self.item, dict(self.item, issueKey='invalid')])
        self.assertEqual(self.dispatch()['pending'], 0)
        self.submit([self.item])
        request = self.dispatch()
        self.submit([dict(self.item, targetSopId=None, reason='不再匹配')])
        self.assertIsNone(reserve(self.store, request['requestId'], identifier()))
        self.assertEqual(self.dispatch()['pending'], 0)

    def test_standard_profile_uses_frozen_fields_and_machine_directory(self):
        from tests.registry_fixtures import seed_agents
        from workflow_jira import node_instruction
        from project_runtime import prepare
        from project_intake import completion_error
        body = {'groupId': self.group, 'name': '发布资料', 'fields': {'分支': 'release', '模块': ['客户端']}}
        profile = manage(self.store, 'POST', None, None, body)
        self.assertEqual(profile['workingDirectory'], '')
        self.assertFalse(profile['hasToken'])
        spec = dict(self.spec, workflowId=identifier(), taskDefinitionId=identifier(), projectProfile={
            'id': profile['id'], 'revision': profile['revision'], 'mode': 'standard', 'workingDirectory': ''})
        self.store.create_workflow(spec)
        manage(self.store, 'PUT', profile['id'], None, dict(body, version=1, fields={'分支': 'dev'}))
        seed_agents(self.store, {'owner': {'capabilities': ['supervisor']},
                                 'worker': {'capabilities': ['executor'], 'cwd': r'D:\Default'}})
        with self.store._connect() as db:
            db.execute("UPDATE registered_agents SET group_id=? WHERE id='worker'", (self.group,))
        allocated = self.store.claim_next_workflow('owner')
        self.assertEqual(allocated['nodes'][0]['cwd'], r'D:\Default')
        asyncio.run(prepare(SimpleNamespace(store=self.store), allocated))
        with self.store._connect() as db:
            instruction = node_instruction(db, allocated['workflowId'], allocated)
            self.assertIn('"分支":"release"', instruction)
            self.assertNotIn('dev', instruction)
            self.assertIsNone(completion_error(db, allocated, 'one', 'success'))
            self.assertIsNone(db.execute('SELECT 1 FROM project_runtime WHERE workflow_id=?',
                                         (allocated['workflowId'],)).fetchone())

    def test_standard_directory_check_is_limited_to_selected_workspace(self):
        from project_runtime import prepare
        from workflow_allocation import supports_profile
        cwd = r'D:\Project'
        agent = SimpleNamespace(enabled=True, allow_write=True, allow_full_access=False,
                                allow_cwd_override=True, cwd=r'C:\Default', url='ws://worker.example')
        profile = dict(self.spec['projectProfile'], mode='standard', workingDirectory=cwd)
        self.assertTrue(supports_profile(agent, profile))
        with self.store._connect() as db:
            db.execute("UPDATE workflow_allocations SET executor_id='worker',cwd=? WHERE workflow_id=?",
                       (cwd, self.workflow))
        client = AsyncMock()
        client.request.return_value = {'exitCode': 0, 'stdout': cwd}
        orchestrator = SimpleNamespace(get_agent=lambda key: agent, _resolve_agent_token=lambda a: None,
                                      _client_factory=Mock(return_value=client))
        gateway = SimpleNamespace(store=self.store, orchestrator=orchestrator)
        spec = dict(self.spec, projectProfile=profile)
        asyncio.run(prepare(gateway, spec))
        method, params = client.request.await_args.args
        self.assertEqual((method, params['cwd']), ('command/exec', cwd))
        self.assertEqual(params['sandboxPolicy']['type'], 'workspaceWrite')
        self.assertEqual(params['sandboxPolicy']['writableRoots'], [cwd])
        client.request.return_value = {'exitCode': 1, 'stdout': ''}
        with self.assertRaisesRegex(ValueError, '无法写入'):
            asyncio.run(prepare(gateway, spec))
        agent.allow_cwd_override = False
        self.assertFalse(supports_profile(agent, profile))

    def test_optional_credentials_are_checked_when_jira_is_requested(self):
        profile = manage(self.store, 'POST', None, None, dict(groupId=self.group, name='新项目'))
        self.assertEqual(profile['server'], 'http://log.youkia.com:8084')
        linked = dict(self.spec['projectProfile'], id=profile['id'], revision=profile['revision'], workingDirectory='')
        with self.assertRaisesRegex(ValueError, '登录账号、Jira Token'):
            self.store.create_workflow(dict(self.spec, workflowId=identifier(), taskDefinitionId=identifier(), projectProfile=linked))
        with self.assertRaisesRegex(ValueError, '登录账号、Jira Token'):
            request_collection(self.store, dict(self.spec, requestId=identifier(), source='web',
                jira={'source': 'sop', 'connectionId': profile['revision']}))
        update = dict(groupId=self.group, name='新项目', username='reader', fields={'分类': ['缺陷']})
        saved = manage(self.store, 'PUT', profile['id'], None, dict(update, version=1, token='fake-secret'))
        self.assertTrue(saved['hasToken'])
        retained = manage(self.store, 'PUT', profile['id'], None, dict(update, version=2, token=''))
        self.assertTrue(retained['hasToken'])
        self.assertNotIn('fake-secret', json.dumps(retained))
        cleared = manage(self.store, 'PUT', profile['id'], None, dict(update, version=3, clearToken=True))
        self.assertFalse(cleared['hasToken'])
        with self.assertRaisesRegex(ValueError, 'JSON 对象'):
            manage(self.store, 'POST', None, None, dict(update, fields=[]))

    def test_profile_json_keeps_secrets_out_of_public_fields_and_prompts(self):
        from project_profiles import frozen
        from workflow_jira import node_instruction
        credentials = {'jira': {'username': 'reader', 'token': 'private-jira'},
                       'git': {'username': 'git-user', 'password': 'private-git'}}
        body = dict(groupId=self.group, name='新资料', fields={'分支': 'main', 'credentials': credentials})
        created = manage(self.store, 'POST', None, None, body)
        self.assertEqual(created['credentialKeys'], ['jira', 'git'])
        self.assertEqual(created['fields'], {'分支': 'main'})
        self.assertTrue(created['hasToken'])
        self.assertEqual(manage(self.store, 'GET', created['id'], None, None), created)
        listing = manage(self.store, 'GET', None, self.group, None)
        spec = dict(self.spec, workflowId=identifier(), taskDefinitionId=identifier(), projectProfile={
            'id': created['id'], 'revision': created['revision'], 'workingDirectory': '', 'mode': 'standard'})
        self.store.create_workflow(spec)
        with self.store._connect() as db:
            instruction = node_instruction(db, spec['workflowId'], spec)
            self.assertIn('main', instruction)
            self.assertNotIn('credentials', instruction)
            runtime = frozen(db, created['revision'], self.group)
            self.assertEqual(runtime['token'], 'private-jira')
            self.assertNotIn('credentials_json', runtime.keys())
        for output in (created, listing, instruction, self.store.get_spec(spec['workflowId'])):
            self.assertNotRegex(json.dumps(output), 'private-jira|private-git|git-user')

    def test_edit_token_is_current_version_only_and_never_cached_or_listed(self):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        from jira_routes import jira_routes

        app = Starlette(routes=jira_routes())
        app.state.gateway = SimpleNamespace(store=self.store)
        path = '/project-profiles/' + self.profile['id']
        body = {'groupId': self.group, 'version': 1}
        with TestClient(app, client=('192.168.1.3', 40000)) as remote:
            denied = remote.post(path + '/edit-token', json=body)
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn('test-secret', denied.text)
        with TestClient(app, client=('127.0.0.1', 40000)) as client:
            edit = client.post(path + '/edit-token', json=body)
            self.assertEqual(edit.headers['cache-control'], 'no-store')
            self.assertEqual(edit.json(), {'token': 'test-secret'})
            self.assertEqual(client.get(path + '/edit-token').status_code, 405)
            self.assertEqual(client.post(path + '/edit-token', json=dict(body, groupId=identifier())).status_code, 409)
            self.assertNotIn('test-secret', client.get(path).text)
            self.assertNotIn('test-secret', client.get('/project-profiles?groupId=' + self.group).text)
            update = dict(body, name='更新', credentials={'jira': {'username': 'reader', 'token': 'new-value'},
                                                         'git': {'password': 'other-secret'}})
            saved = client.put(path, json=update)
            self.assertEqual(saved.status_code, 200)
            self.assertNotRegex(saved.text, 'new-value|other-secret')
            self.assertEqual(client.post(path + '/edit-token', json=body).status_code, 409)
            self.assertEqual(client.post(path + '/edit-token', json=dict(body, version=2)).json(),
                             {'token': 'new-value'})
            update['credentials']['jira']['username'] = 'other'
            self.assertEqual(client.put(path, json=dict(update, version=2)).status_code, 400)

    def test_update_preserves_rotates_and_removes_credentials_per_version(self):
        from project_profiles import frozen, latest
        identifier = self.profile['id']
        body = dict(groupId=self.group, name='升级资料', version=1, fields={'项目': 'GAME'},
                    credentials={'jira': {'username': 'reader', 'token': None}, 'git': {'password': 'git-value'}})
        first = manage(self.store, 'PUT', identifier, None, body)
        self.assertTrue(first['hasToken'])
        with self.assertRaisesRegex(RuntimeError, '刷新'):
            manage(self.store, 'PUT', identifier, None, body)
        body.update(version=2, credentials={'jira': {'username': 'other', 'token': None}, 'git': None})
        with self.assertRaisesRegex(ValueError, '新 Token'):
            manage(self.store, 'PUT', identifier, None, body)
        body['credentials']['jira']['token'] = 'new-value'
        second = manage(self.store, 'PUT', identifier, None, body)
        with self.store._connect() as db:
            self.assertEqual(frozen(db, first['revision'], self.group)['token'], 'test-secret')
            self.assertEqual(frozen(db, second['revision'], self.group)['token'], 'new-value')
            self.assertEqual(json.loads(latest(db, identifier)['credentials_json']), {'git': {'password': 'git-value'}})
        no_token = manage(self.store, 'PUT', identifier, None, dict(body, version=3, credentials={
            'jira': {'username': 'other', 'token': ''}, 'git': None}))
        self.assertFalse(no_token['hasToken'])
        self.assertEqual(no_token['username'], 'other')
        cleared = manage(self.store, 'PUT', identifier, None, dict(body, version=4, credentials={}))
        self.assertEqual((cleared['username'], cleared['hasToken'], cleared['credentialKeys']), ('', False, []))
        self.assertEqual(cleared['fields'], {'项目': 'GAME'})

    def test_invalid_credentials_are_not_saved_as_public_fields(self):
        body = dict(groupId=self.group, name='新资料')
        for bad in (None, [], {'git': None}, {'git': 'private'}, {'jira': {'token': None}},
                    {'jira': {'password': 'private'}}, {'jira': {'token': 'wrong token'}},
                    {'jira': []}, {'Jira': {'token': 'private'}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manage(self.store, 'POST', None, None, dict(body, credentials=bad))
        for extra in ({'username': 'reader'}, {'fields': {'credentials': {}}}, {'fields': {'Credentials': {}}},
                      {'fields': {'data': [{'credentials': {'git': {'password': 'private'}}}]}}):
            with self.assertRaises(ValueError):
                manage(self.store, 'POST', None, None, dict(body, credentials={}, **extra))

    def test_upgrade_hides_legacy_public_credentials_without_activating_them(self):
        from project_profiles import initialize, frozen
        from workflow_jira import node_instruction
        with self.store._connect() as db:
            db.execute('ALTER TABLE project_profile_versions DROP COLUMN credentials_json')
            db.execute('UPDATE project_profile_versions SET fields_json=?', (json.dumps({
                'branch': 'release', 'credentials': {'jira': {'token': 'formerly-public'}}}),))
            initialize(db)
            initialize(db)
            instruction = node_instruction(db, self.workflow, self.spec)
            self.assertIn('release', instruction)
            self.assertNotIn('formerly-public', instruction)
            self.assertEqual(frozen(db, self.profile['revision'], self.group)['token'], 'test-secret')
        profile = manage(self.store, 'GET', self.profile['id'], None, None)
        self.assertEqual(profile['credentialKeys'], ['jira'])
        self.assertEqual(profile['fields'], {'branch': 'release'})

    def test_migrate_previous_profile_preserves_frozen_credentials(self):
        from project_profiles import initialize, frozen
        with self.store._connect() as db:
            db.execute('ALTER TABLE project_profile_versions DROP COLUMN fields_json')
            db.execute("UPDATE project_profile_versions SET server='https://previous.example'")
            initialize(db)
            initialize(db)
            old = frozen(db, self.profile['revision'], self.group)
            self.assertEqual((old['server'], old['token']), ('https://previous.example', 'test-secret'))
        latest = manage(self.store, 'GET', self.profile['id'], None, None)
        self.assertEqual((latest['version'], latest['fields'], latest['hasToken']), (2, {}, False))
        self.assertEqual(latest['server'], 'http://log.youkia.com:8084')

    def test_profile_secrets_and_authority(self):
        self.assertNotIn('token', self.profile)
        with self.assertRaises(ValueError):
            manage(self.store, 'PUT', self.profile['id'], None, dict(self.body, server='https://other.example', version=1, token=''))
        newer = manage(self.store, 'PUT', self.profile['id'], None, dict(self.body, version=1, workingDirectory=r'D:\New'))
        self.assertNotEqual(newer['revision'], self.profile['revision'])
        self.assertEqual(self.store.get_spec(self.workflow)['projectProfile']['workingDirectory'], r'D:\Game')
        with self.assertRaises(PermissionError):
            callback(self.store, self.workflow, 'wrong', None)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='cancelled' WHERE workflow_id=?", (self.workflow,))
        with self.assertRaises(PermissionError):
            self.submit([self.item])

    def test_intake_url_accepts_intranet_http_and_https(self):
        from project_runtime import intake_url, local_intake_base

        with patch('project_runtime.socket.socket') as sock:
            route = sock.return_value.__enter__.return_value
            route.getsockname.return_value = ('10.0.0.8', 50000)
            self.assertEqual(local_intake_base(('0.0.0.0', 18080), 'ws://10.1.0.2:4500'), 'http://10.0.0.8:18080')
            route.connect.assert_called_once_with(('10.1.0.2', 4500))
            self.assertFalse(local_intake_base(('127.0.0.1', 8080), 'ws://10.1.0.2:4500'))
            route.getsockname.return_value = ('fd00::1', 50000, 0, 0)
            self.assertEqual(local_intake_base(('::', 8080), 'ws://[fd00::2]:4500'), 'http://[fd00::1]:8080')
            route.getsockname.return_value = ('8.8.8.8', 50000)
            self.assertFalse(local_intake_base(('0.0.0.0', 8080), 'ws://10.1.0.2:4500'))

        for base in ('http://192.168.9.10:8080', 'http://10.1.2.3:18080',
                     'http://172.16.0.1', 'http://[fd00::1]:8080', 'https://gateway.example/prefix'):
            with self.subTest(base=base):
                self.assertEqual(intake_url(base + '/', 'a/b'), base + '/internal/v1/intake/a%2Fb')
        for base in ('', 'http://', 'http://8.8.8.8', 'http://172.32.0.1', 'ws://192.168.1.1',
                     'http://user@192.168.1.1', 'http://192.168.1.1:99999', 'http://192.168.1.1:0',
                     'https://gateway.example/?key=value', 'https://gateway.example/#part'):
            with self.subTest(base=base), self.assertRaisesRegex(ValueError, 'intake_gateway_url'):
                intake_url(base, self.workflow)

    def test_http_intake_keeps_unmatched_and_empty_collections(self):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        from jira_pool import collection_records
        from jira_routes import jira_routes
        from project_runtime import intake_url

        app = Starlette(routes=jira_routes())
        app.state.gateway = SimpleNamespace(store=self.store)
        url = intake_url('http://192.168.9.10:8080', self.workflow)
        headers = {'Authorization': 'Bearer capability'}
        with TestClient(app) as client:
            self.assertEqual(client.get(url).status_code, 401)
            self.assertEqual(client.get(url, headers=headers).json()['sops'][0]['id'], self.target)
            body = {'batchId': identifier(), 'issues': [dict(self.item, targetSopId=identifier())]}
            receipt = client.post(url, headers=headers, json=body)
            self.assertEqual(receipt.json(), {'received': 1, 'matched': 0, 'unmatched': 1})
            empty = client.post(url, headers=headers, json={'batchId': identifier(), 'issues': []})
            self.assertEqual(empty.json()['received'], 0)
        rows = board(self.store, state='unmatched')['items']
        self.assertEqual([row['issue_key'] for row in rows], [self.item['issueKey']])
        self.assertEqual(self.dispatch()['pending'], 0)
        records = collection_records(self.store, self.group, '', 'poll', 1, 10)
        self.assertEqual(sorted(row['count'] for row in records['items']), [0, 1])

    def test_jira_machine_connection_requirements(self):
        from workflow_allocation import supports_profile
        agent = SimpleNamespace(cwd=r'D:\Game', allow_write=True, allow_full_access=True,
                                token_env='TEST_MACHINE_TOKEN', token_file=None)
        for mode in ('collector', 'business'):
            profile = dict(self.spec['projectProfile'], mode=mode)
            for url, supported in [('ws://192.168.9.33:4500', True), ('ws://[fd00::2]:4500', True),
                                   ('ws://8.8.8.8:4500', False), ('ws://worker.example', False),
                                   ('wss://worker.example:4500', True)]:
                agent.url = url
                with self.subTest(mode=mode, url=url):
                    self.assertEqual(supports_profile(agent, profile), supported)
            agent.url = 'ws://10.0.0.2:4500'
            for missing in ('allow_write', 'allow_full_access', 'token_env'):
                other = SimpleNamespace(**{**vars(agent), missing: None})
                self.assertFalse(supports_profile(other, profile))

    def test_queued_debug_collector_claims_authenticated_ws_and_prepares_script(self):
        from tests.registry_fixtures import seed_agents
        from project_runtime import prepare
        from workflow_jira import run_directory
        worker = dict(capabilities=['executor'], cwd=r'D:\Game', url='ws://192.168.9.33:4500',
                      allow_write=True, allow_full_access=True)
        registry = seed_agents(self.store, {'owner': {'capabilities': ['supervisor']}, 'worker': worker})
        with self.store._connect() as db:
            db.execute("UPDATE registered_agents SET group_id=?,debug_mode=1 WHERE id='worker'", (self.group,))
        workflow = identifier()
        self.store.create_workflow(dict(self.spec, workflowId=workflow, taskDefinitionId=identifier(),
                                      debugExecutorId='worker'))
        self.assertIsNone(self.store.claim_next_workflow('owner'))
        self.assertIn('认证', self.store.get_workflow(workflow)['allocation']['waitingReason'])
        seed_agents(self.store, {'worker': dict(worker, token_env='TEST_MACHINE_TOKEN')})
        allocated = self.store.claim_next_workflow('owner')
        self.assertEqual(allocated['nodes'][0]['agentId'], 'worker')
        client = AsyncMock()
        client.__aenter__.return_value = client
        orchestrator = SimpleNamespace(get_agent=lambda key: registry.configs()[key],
                                       _resolve_agent_token=Mock(return_value=None))
        gateway = SimpleNamespace(store=self.store, orchestrator=orchestrator, listen_address=('0.0.0.0', 8080))
        with self.assertRaisesRegex(ValueError, '认证'):
            asyncio.run(prepare(gateway, allocated))
        orchestrator._resolve_agent_token.return_value = 'fixture'
        directory = r'C:\Local\CodexFlowJira' + chr(92) + run_directory(workflow)
        with patch('project_runtime.local_intake_base', return_value='http://192.168.9.10:8080'), patch(
                'project_runtime.client_for', return_value=client), patch(
                'project_runtime.setting', return_value=''), patch(
                'project_runtime.powershell', new=AsyncMock(side_effect=[directory, 'OK'])):
            asyncio.run(prepare(gateway, allocated))
        files = {c.args[1]['path'].split(chr(92))[-1]: base64.b64decode(c.args[1]['dataBase64'])
                 for c in client.request.call_args_list}
        self.assertNotIn(b'test-secret', files['jira.ps1'])
        account = json.loads(files['account.json'])
        self.assertTrue(account['collector'])
        self.assertEqual(account['intake'], 'http://192.168.9.10:8080/internal/v1/intake/' + workflow)
        self.assertEqual(account['token'], 'test-secret')
        self.assertEqual(callback(self.store, workflow, account['capability'], None)['sops'][0]['id'], self.target)

    def test_business_preparation_and_cleanup_hold(self):
        from tests.registry_fixtures import seed_agents
        from workflow_jira import run_directory, node_instruction
        from jira_pool import prepare_run
        from project_runtime import prepare
        self.profile = manage(self.store, 'PUT', self.profile['id'], None, dict(
            groupId=self.group, name='业务资料', workingDirectory=r'D:\Game', version=1,
            credentials={'jira': {'username': 'reader', 'token': 'test-secret'},
                         'git': {'password': 'unrelated-secret'}}))
        self.spec['projectProfile']['revision'] = self.profile['revision']
        self.submit([self.item])
        request = self.dispatch()
        binding = reserve(self.store, request['requestId'], identifier())
        with self.store._connect() as db:
            task = db.execute('SELECT task_id FROM jira_collections WHERE request_id=?', (request['requestId'],)).fetchone()[0]
        profile = dict(self.spec['projectProfile'], mode='business')
        spec = dict(self.spec, workflowId=identifier(), taskDefinitionId=task, sopId=self.target, sopName='修复',
                    projectProfile=profile, jira={'source': 'sop', 'connectionId': profile['revision']}, jiraReservation=binding)
        self.submit([dict(self.item, reason='更新后的分类说明')])
        registry = seed_agents(self.store, {
            'owner': {'capabilities': ['supervisor'], 'cwd': r'C:\service'},
            'worker': {'capabilities': ['executor'], 'cwd': r'C:\service', 'url': 'wss://worker.example:8082',
                      'allow_write': True, 'allow_full_access': True, 'token_env': 'TEST_MACHINE_TOKEN'}})
        with self.store._connect() as db:
            db.execute("UPDATE registered_agents SET group_id=? WHERE id='worker'", (self.group,))
        workflow = spec['workflowId']
        self.store.create_workflow(spec)
        allocated = self.store.claim_next_workflow('owner')
        self.assertEqual(allocated['nodes'][0]['cwd'], profile['workingDirectory'])
        prepare_run(self.store, allocated)
        directory = r'C:\Local\CodexFlowJira' + chr(92) + run_directory(workflow)
        client = AsyncMock()
        client.__aenter__.return_value=client
        orchestrator = SimpleNamespace(get_agent=lambda key: registry.configs()[key], _resolve_agent_token=Mock(return_value='fixture'))
        with patch('project_runtime.client_for', return_value=client), patch('project_runtime.setting', return_value='http://192.168.9.10:8080/'), patch(
                'project_runtime.powershell', new=AsyncMock(side_effect=[directory, json.dumps(['待修复', 'sub-bug'])])):
            asyncio.run(prepare(SimpleNamespace(store=self.store, orchestrator=orchestrator), allocated))
        files = {call.args[1]['path'].split(chr(92))[ - 1]: base64.b64decode(call.args[1]['dataBase64']) for call in client.request.call_args_list}
        self.assertNotIn(b'test-secret', files['jira.ps1'])
        private = json.loads(files['account.json'])
        self.assertEqual((private['username'], private['token']), ('reader', 'test-secret'))
        self.assertNotIn(b'unrelated-secret', files['account.json'])
        self.assertEqual(private['intake'], 'http://192.168.9.10:8080/internal/v1/intake/' + workflow)
        self.assertEqual(private['issueKey'], 'A-123')
        with self.store._connect() as db:
            instruction = node_instruction(db, workflow, allocated)
            self.assertIn(self.item['reason'], instruction)
            self.assertIn('-Action Changelog', instruction)
            self.assertIn('-Action RenderedComment -CommentId', instruction)
            self.assertNotIn('api get', instruction)
        self.assertEqual(callback(self.store, workflow, private['capability'], {'decision': 'defer'}), {'decision': 'defer'})
        self.store.finish_workflow(workflow, supervisor_status='failed', response=None, error='网络不可用')
        self.assertIn('worker', self.store.machine_claims())
        self.assertIn(workflow, [row['workflow_id'] for row in self.store.jira_cleanup_candidates()])
        self.store.jira_credentials_cleared(workflow)
        self.assertNotIn('worker', self.store.machine_claims())
        self.assertEqual(self.dispatch()['pending'], 1)
