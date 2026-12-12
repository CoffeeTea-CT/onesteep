"""Claude Code 的历史模型和两个终端入口沿用本机目录 ID。"""
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from runner.sync import device_identity
from runner.util import atomic
from runner.v2.api import api_get
from runner.v2.claude_session_index import INDEX_NAME, source_stamp
from runner.v2.direct_chat import DirectChat
from runner.v2.local_models import resolve_catalog_model
from runner.v2.session_open import open_session_or_record
from runner.v2.store_v2 import V2Store


RECORDED = 'devin/claude-opus-5-5'
CATALOG = RECORDED + '[1m]'
SYNTHETIC = '<synthetic>'


class ModelResolutionTests(unittest.TestCase):
    def test_exact_suffix_alias_ambiguity_and_missing_model(self):
        cases = (
            ([CATALOG, RECORDED], RECORDED, RECORDED),
            ([RECORDED, CATALOG], CATALOG, CATALOG),
            ([CATALOG], RECORDED, CATALOG),
            ([RECORDED], CATALOG, RECORDED),
            ([CATALOG], 'claude-opus-5-5', CATALOG),
            ([RECORDED], 'claude-opus-5-5[1m]', RECORDED),
            ([RECORDED, CATALOG], 'claude-opus-5-5', None),
            ([CATALOG, 'other/claude-opus-5-5'], 'claude-opus-5-5', None),
            ([CATALOG], 'other/claude-opus-5-5', None),
            ([CATALOG], 'missing', None),
            ([CATALOG], None, None),
        )
        for ids, transcript, expected in cases:
            with self.subTest(ids=ids, transcript=transcript):
                self.assertEqual(resolve_catalog_model(ids, transcript), expected)


class DirectModelResumeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.tmp, self.workspace = (self.base / name for name in ('home', 'tmp', 'workspace'))
        for directory in (self.home, self.tmp, self.workspace):
            directory.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), TMPDIR=str(self.tmp),
                                     CODEX_HOME=str(self.home / '.codex'), PATH='/usr/bin:/bin'))
        self.claude = self.home / '.local/bin/claude'
        self.claude.parent.mkdir(parents=True)
        self.claude.write_text(
            '#!/bin/bash\nread -r input\nprintf "%s\\n" "$@" > "$TMPDIR/claude-argv"\n'
            """printf '%s\\n' '{"type":"result","result":"fixture reply"}'\n""",
            encoding='utf-8',
        )
        self.claude.chmod(0o700)
        settings = self.home / '.claude/settings.json'
        settings.parent.mkdir()
        settings.write_text(json.dumps(dict(model='sonnet', env={'ANTHROPIC_DEFAULT_SONNET_MODEL': 'devin/swe-2'},
                                             modelPicker={'options': [{'model': CATALOG, 'label': 'Claude Opus'}]})),
                            encoding='utf-8')
        data = self.base / 'data'
        self.store = V2Store(data, device_identity(data, 'model-resume-fixture'), self.workspace)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.direct = DirectChat(self.store, claude=self.claude, home=self.home)
        self.addCleanup(self.direct.close)
        self.workspace_id = self.direct.registry.bind(str(self.workspace))['id']
        self.app = SimpleNamespace(v2=self.store, direct=self.direct)

    def transcript(self, *models):
        project = re.sub(r'[^A-Za-z0-9-]', '-', str(self.workspace))
        path = self.home / '.claude/projects' / project / f'{uuid4()}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            dict(type='user', cwd=str(self.workspace), message=dict(content='原会话提问')),
            *(dict(type='assistant', message=dict(model=model, content=f'原会话答复 {index}'))
              for index, model in enumerate(models)),
            dict(type='assistant', isSidechain=True, message=dict(model='devin/swe-2', content='子会话答复')),
        ]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        return path

    def test_history_keeps_recorded_model_and_app_resume_passes_catalog_model(self):
        path = self.transcript('devin/swe-2', RECORDED)
        prefix = '/api/v2/direct/threads'
        detail = api_get(self.app, urlsplit(f'{prefix}/claude_code/{path.stem}'))
        listing = api_get(self.app, urlsplit(f'{prefix}?agent=claude_code'))
        for thread in (detail, listing[0]):
            self.assertEqual(thread['model'], RECORDED)
            self.assertEqual(thread['model_choice'], CATALOG)
        self.assertIn('--model', detail['resume_command'])
        # The fixture exits after emitting its result. Wait for it without signaling a process group.
        self.enterContext(patch.object(self.direct, '_terminate',
                                       side_effect=lambda process: process.wait(timeout=3) if process else None))
        run_id = self.direct.send(dict(agent='claude_code', workspace=self.workspace_id, thread_id=path.stem,
                                       model=detail['model_choice'], text='继续对话'))['run_id']

        def completed():
            return next((event for event in self.direct.events_since(0)
                         if event['run_id'] == run_id and event['kind'] == 'done'), None)

        with self.store.changes:
            done = self.store.changes.wait_for(completed, timeout=5)
        self.assertTrue(done, '模拟 Claude 未收到本轮完成事件')
        self.assertFalse(done.get('error'), done)
        argv = (self.tmp / 'claude-argv').read_text(encoding='utf-8').splitlines()
        self.assertEqual(argv[argv.index('--model') + 1], CATALOG)
        self.assertEqual(argv[argv.index('--resume') + 1], path.stem)

    def test_two_terminal_entries_pass_model_only_when_resolved(self):
        for recorded, model in ((RECORDED, CATALOG), ('unknown/model', None)):
            with self.subTest(recorded=recorded):
                path = self.transcript('devin/swe-2', recorded)
                self.assertEqual(self.direct.detail('claude_code', path.stem)['model_choice'], model)
                self.assert_terminal_model(path, model)

    def assert_terminal_model(self, path, model):
        expected = [str(self.claude), '--resume', path.stem]
        if model:
            expected += ['--model', model]
        with patch('runner.v2.direct_chat.open_terminal_session') as terminal:
            self.direct.open_origin('claude_code', path.stem)
            terminal.assert_called_once_with(self.store.data_dir, self.workspace, path.stem, expected)
        task = self.store.open_or_get_task(title=f'终端续聊 {path.stem}')
        node = self.store.start_node(task['id'], key='owner', title='终端续聊', role='owner',
                                     actor='claude_code', tool='claude_code', session_id=path.stem,
                                     cwd=str(self.workspace), transcript_path=str(path))
        self.store.finish_node(node['id'], status='succeeded', transcript_path=str(path))
        with patch('runner.v2.session_open.open_terminal_session') as terminal:
            open_session_or_record(self.store, node['id'], mode='origin')
            terminal.assert_called_once_with(self.store.data_dir, self.workspace, path.stem, expected)

    def test_synthetic_tail_keeps_real_model_in_history_and_terminals(self):
        path = self.transcript(RECORDED, SYNTHETIC)
        self.assert_history_model(path, RECORDED, CATALOG)
        self.assert_terminal_model(path, CATALOG)

    def test_synthetic_only_leaves_history_and_terminals_on_default(self):
        path = self.transcript(SYNTHETIC)
        self.assert_history_model(path, None, None)
        self.assert_terminal_model(path, None)

    def assert_history_model(self, path, recorded, choice):
        prefix = '/api/v2/direct/threads'
        listing = api_get(self.app, urlsplit(f'{prefix}?agent=claude_code'))
        detail = api_get(self.app, urlsplit(f'{prefix}/claude_code/{path.stem}'))
        for thread in (detail, next(row for row in listing if row['id'] == path.stem)):
            self.assertEqual(thread['model'], recorded)
            self.assertEqual(thread['model_choice'], choice)

    def test_synthetic_cache_entries_are_reparsed_by_detail_and_list(self):
        prefix = '/api/v2/direct/threads'
        for models, recorded, choice in (((RECORDED, SYNTHETIC), RECORDED, CATALOG),
                                         ((SYNTHETIC,), None, None)):
            path = self.transcript(*models)
            cached = {str(path): [source_stamp(path.stat()), dict(
                cwd=str(self.workspace), title='旧缓存标题', model=SYNTHETIC)]}
            for entry in ('detail', 'list'):
                with self.subTest(models=models, entry=entry):
                    atomic(self.store.data_dir / INDEX_NAME, json.dumps(cached).encode('utf-8'))
                    self.direct.claude_index.entries = None
                    if entry == 'detail':
                        thread = api_get(self.app, urlsplit(f'{prefix}/claude_code/{path.stem}'))
                    else:
                        listing = api_get(self.app, urlsplit(f'{prefix}?agent=claude_code'))
                        thread = next(row for row in listing if row['id'] == path.stem)
                    self.assertEqual(thread['model'], recorded)
                    self.assertEqual(thread['model_choice'], choice)
