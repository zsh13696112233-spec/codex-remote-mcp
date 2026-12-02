import asyncio
import json
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from tests import test_workflow_documents
from tests.test_workflow_store import serial_workflow
from workflow_document_chat import accept, messages, read, workspace
from workflow_resources import release_if_stopped


class StepChatTests(unittest.TestCase):
    setUp = test_workflow_documents.DocumentStoreTests.setUp
    workflow = 'serial-demo'

    def bind_step(self, node_id):
        self.store.attach_node_job(self.workflow, node_id, {
            'status': 'running', 'thread_id': 'original-' + node_id, 'job_id': 'job-' + node_id,
            'cwd': '/work/' + node_id, 'model': 'original-model',
        })

    def finish(self, status='completed'):
        with self.store._connect() as db:
            db.execute('UPDATE workflows SET status=? WHERE workflow_id=?', (status, self.workflow))
            db.execute('UPDATE workflow_execution_guards SET stopped=1 WHERE workflow_id=?', (self.workflow,))
            release_if_stopped(db, self.workflow)

    def flags(self):
        return [node['canContinueChat'] for node in self.store.get_workflow(self.workflow)['nodes']]

    def test_entry_requires_terminal_stop_and_source(self):
        self.bind_step('a')
        body = {'messageId': str(uuid.uuid4()), 'text': '继续'}
        self.assertEqual(self.flags(), [False, False, False])
        with self.assertRaises(ValueError):
            accept(self.store, self.workflow, 'step:1', body)
        with self.store._connect() as db:
            db.execute("UPDATE workflows SET status='cancelled'")
        self.assertEqual(self.flags(), [False, False, False])
        self.assertFalse(read(self.store, self.workflow, 'step:1')['available'])
        with self.assertRaises(RuntimeError):
            accept(self.store, self.workflow, 'step:1', body)
        for status in ('completed', 'failed', 'cancelled'):
            self.finish(status)
            self.assertEqual(self.flags(), [True, False, False])
            self.assertFalse(read(self.store, self.workflow, 'step:2')['available'])
        with self.assertRaises(ValueError):
            accept(self.store, self.workflow, 'step:2', body)

    def test_cancelled_step_late_stop_record_belongs_to_same_job(self):
        self.store.attach_node_job(self.workflow, 'a', {
            'status': 'running', 'job_id': 'current-job', 'cwd': '/work',
        })
        self.store.finish_workflow(self.workflow, supervisor_status='interrupted', response=None, error=None)
        self.store.sync_node_job(self.workflow, 'a', {
            'status': 'cancelled', 'job_id': 'current-job', 'thread_id': 'late-thread',
            'turn_id': 'last-turn', 'execution_stopped': True,
        })
        self.assertTrue(self.flags()[0])
        _, target = accept(self.store, self.workflow, 'step:1', {
            'messageId': str(uuid.uuid4()), 'text': '说明之前的进展',
        })
        self.assertEqual(target['threadId'], 'late-thread')

    def test_two_steps_on_one_machine_resume_separately_while_other_workflow_runs(self):
        # 没有交付文档。两个步骤冻结同一执行机上不同的会话和实际目录。
        for node in ('a', 'b'):
            self.bind_step(node)
            self.store.sync_node_job(self.workflow, node, {
                'status': 'completed', 'job_id': 'job-' + node, 'response': '原步骤结果',
            })
        self.finish()
        self.assertEqual(self.flags(), [True, True, False])
        self.store.create_workflow({**serial_workflow(), 'workflowId': 'other'})
        self.assertEqual(self.store.claim_next_workflow('local')['workflowId'], 'other')
        self.store.prepare_node_dispatch('other', 'a')
        claims = self.store.machine_claims()
        dispatched = []
        finished = threading.Event()

        async def dispatch(**kwargs):
            dispatched.append(kwargs)
            done = asyncio.Event()
            done.set()
            snapshot = dict(status='completed', execution_stopped=True, job_id='reply',
                            thread_id=kwargs['thread_id'], turn_id='reply-turn')
            return SimpleNamespace(status='completed', completed=done, job_id='reply', turn_id='reply-turn',
                                   response=json.dumps({'text': '已答复'}), snapshot=lambda: snapshot)

        orchestrator = SimpleNamespace(
            get_agent=lambda _: SimpleNamespace(cwd='/default', allow_cwd_override=True), dispatch=dispatch)
        gateway = SimpleNamespace(store=self.store, assistant_orchestrator=orchestrator,
                                  _schedule_pending=AsyncMock(side_effect=finished.set))
        base = '/workflows/{workflow_id}/steps/{step_number:int}'
        app = Starlette(routes=[Route(base + '/messages', messages, methods=['GET', 'POST']),
                                Route(base + '/workspace', workspace, methods=['GET', 'POST', 'DELETE'])])
        app.state.gateway = gateway
        base = '/workflows/serial-demo/steps/'
        with TestClient(app) as client:
            upload = client.post(base + '1/workspace?action=upload&name=notes.txt', content='资料'.encode())
            self.assertEqual(upload.status_code, 201)
            file_id = upload.json()['id']
            self.assertEqual(client.get(base + '2/workspace?action=file&id=' + file_id).status_code, 400)
            for position, node in enumerate(('a', 'b'), 1):
                finished.clear()
                url = base + str(position) + '/messages'
                self.assertEqual(client.get(url).json()['messages'], [])
                body = {'messageId': str(uuid.uuid4()), 'text': '请解释' + node,
                        'attachmentIds': [file_id] if position == 1 else []}
                self.assertEqual(client.post(url, json=body).status_code, 202)
                self.assertTrue(finished.wait(5))
                self.assertEqual(client.post(url, json=body).status_code, 202)
                self.assertEqual(len(dispatched), position)
                args = dispatched[-1]
                self.assertEqual((args['agent_id'], args['thread_id'], args['cwd'], args['model']),
                                 ('local', 'original-' + node, '/work/' + node, 'original-model'))
                self.assertEqual((args['write'], args['permission_profile']), (False, 'read_only'))
                self.assertEqual('资料' in args['prompt'], position == 1)
                self.assertEqual(self.store.machine_claims(), claims)
                result = client.get(url).json()
                self.assertNotIn('original-' + node, json.dumps(result))
                self.assertEqual([(m['text'], m['reply']) for m in result['messages']], [(body['text'], '已答复')])
                self.assertEqual(client.get(url + '?after=' + str(result['messages'][0]['sequence'])).json()['messages'], [])
            self.assertEqual(client.get(base + '4/messages').status_code, 400)
        summary = self.store.get_workflow(self.workflow)
        self.assertEqual(summary['status'], 'completed')
        self.assertEqual([n['response'] for n in summary['nodes'][:2]], ['原步骤结果'] * 2)

    def test_step_and_document_share_machine_slot(self):
        from workflow_document_chat import bind
        self.bind_step('a')
        test_workflow_documents.DocumentStoreTests.sync(self, self.item)
        doc = self.store.documents(self.workflow, 'a')[0]['id']
        with self.store._connect() as db:
            bind(db, self.workflow, 'a', None, {}, {'document': {'name': '方案.md', 'path': 'plan.md'}})
        self.finish()
        body = {'messageId': str(uuid.uuid4()), 'text': '继续沟通'}
        accept(self.store, self.workflow, 'step:1', body)
        self.assertTrue(read(self.store, self.workflow, doc)['busy'])
        self.assertEqual(read(self.store, self.workflow, doc)['messages'], [])
        with self.assertRaises(RuntimeError):
            accept(self.store, self.workflow, doc, {**body, 'messageId': str(uuid.uuid4())})
        with self.assertRaises(ValueError):
            accept(self.store, self.workflow, doc, body)
        self.assertEqual(self.store.unresolved_resource_executions(), [])
