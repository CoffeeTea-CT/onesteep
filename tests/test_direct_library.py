import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from uuid import uuid4

from runner.v2.direct_library import DirectLibrary


class Registry:
    def __init__(self):
        self.rows = {
            'work': {'id': 'work', 'path': '/fixture/work', 'binding': '42:7'},
            'other': {'id': 'other', 'path': '/fixture/other', 'binding': '42:9'},
        }

    def list(self, *, include_binding):
        return list(self.rows.values())

    def for_path(self, path):
        return next((row for row in self.rows.values() if Path(path).is_relative_to(row['path'])), None)


class LocalDirectChat:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)
        self.registry = Registry()
        self.jobs = {}
        self.lock = Lock()
        self.internal = set()
        self.native_rows = {}

    def _internal(self):
        return self.internal

    def _codex_rows(self, thread_id, **kwargs):
        row = self.native_rows.get(('codex', thread_id))
        if row:
            yield row

    def _public(self, row):
        return {key: value for key, value in row.items() if key != 'path'}


class SessionLibraryTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.chat = LocalDirectChat(Path(temporary.name))
        self.library = DirectLibrary(self.chat)
        self.first, self.second = str(uuid4()), str(uuid4())
        for session, workspace in ((self.first, 'work'), (self.second, 'other')):
            row = dict(agent='codex', id=session, workspace=workspace,
                       cwd=f'/fixture/{workspace}', path='/fixture/local-history.jsonl', title='较早的会话')
            self.chat.native_rows['codex', session] = row

    def job(self, session=None):
        job = dict(agent='codex', id=uuid4().hex, workspace='work', workspace_root=Path('/fixture/work'),
                   thread_id=session or self.first, cancel=Event())
        self.library.remember_binding(job)
        self.chat.jobs[job['id']] = job
        return job

    def test_retained_can_lookup_old_chat_by_identity_without_loading_transcript(self):
        kept = ['codex/' + self.first, 'codex/' + self.second]
        result = self.library.snapshot(workspace='work', agent='codex', retained=kept)
        self.assertEqual([self.first], [row['id'] for row in result['retained']])
        self.assertNotIn('path', result['retained'][0])
        self.chat.internal.add(('codex', self.first))
        self.assertEqual([], self.library.snapshot(retained=kept, workspace='work')['retained'])
        del self.chat.registry.rows['other']
        self.assertEqual([], self.library.snapshot(retained=kept)['retained'])

    def test_only_live_job_with_a_real_question_is_waiting(self):
        job = self.job()
        row = self.library.snapshot()['activity'][0]
        self.assertTrue(row['running'])
        self.assertFalse(row['waiting'])
        job['pending_question'] = {'request_id': 'native-question-1', 'private': 'request payload'}
        row = self.library.snapshot()['activity'][0]
        self.assertTrue(row['waiting'])
        self.assertNotIn('pending_question', row)
        job['cancel'].set()
        self.assertEqual([], self.library.snapshot()['activity'])

    def test_completion_stores_only_reply_marker_and_checks_directory_identity(self):
        job = self.job()
        self.library.record(job, 'delta', {'text': '早期过程'})
        self.library.record(job, 'reply', {'text': '本轮最终答案'})
        del self.chat.jobs[job['id']]
        self.library.record(job, 'done', {})
        first = self.library.snapshot()['activity'][0]
        self.assertEqual(job['id'], first['completion_id'])
        self.assertNotIn('running', first)
        stored = self.library.path.read_text()
        self.assertNotIn('本轮最终答案', stored)
        self.assertNotIn('早期过程', stored)
        self.assertEqual(first, DirectLibrary(self.chat).snapshot()['activity'][0])
        self.chat.registry.rows['work']['binding'] = '42:8'
        self.assertEqual([], DirectLibrary(self.chat).snapshot()['activity'])

    def test_failed_or_stopped_runs_do_not_advertise_a_new_reply(self):
        for outcome in ({'error': 'stopped'}, {'cancelled': True}):
            job = self.job()
            self.library.record(job, 'reply', {'text': '未交付内容'})
            self.library.record(job, 'done', outcome)
            del self.chat.jobs[job['id']]
        self.assertEqual([], self.library.snapshot()['activity'])
        self.assertFalse(self.library.path.exists())
