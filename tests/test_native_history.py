from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.api import api_get
from runner.v2.direct_chat import DirectChat
from runner.v2.native_history import CodexHistoryCache
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_registry import WorkspaceRegistry


class NativeHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='ct-native-history-'))
        self.root = Path(temporary).resolve()
        self.home = self.root / 'home'
        self.workspace = self.root / 'workspace'
        self.pm = self.workspace / 'Primary-Project'
        self.pm.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.root),
                                                      CODEX_HOME=str(self.home / '.codex'))))
        data = self.root / 'data'
        self.store = V2Store(data, device_identity(data, 'native history fixture'), self.workspace)
        self.addCleanup(self.store.db.close)
        registry = WorkspaceRegistry(self.store.workspace, self.store.data_dir)
        self.project_id = registry.bind(str(self.pm))['id']
        self.store.migrate_legacy_tasks()
        self.chat = DirectChat(self.store, home=self.home)
        self.addCleanup(self.chat.close)
        self.sid = str(uuid4())
        self.codex = self.home / '.codex'
        self.log = self.codex / 'sessions' / (self.sid + '.jsonl')
        self.log.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.codex / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id,cwd,archived,source,title,updated_at_ms,rollout_path)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                       (self.sid, str(self.pm), 0, 'vscode', '原生会话夹具', 1, str(self.log)))
        self.image = self.pm / 'fixture.png'
        self.image.write_bytes(b'fixture image')
        self.write(self.log, self.turn('第一问', '第一答', picture=str(self.image)) + self.turn('第二问'))

    @staticmethod
    def record(event, **fields):
        return dict(type='event_msg', payload=dict(type=event, **fields))

    @classmethod
    def turn(cls, question, reply=None, picture=None):
        content = [dict(type='input_text', text=question)]
        if picture:
            content.append(dict(type='localImage', path=picture))
        events = [cls.record('task_started'), dict(type='response_item',
                  payload=dict(type='message', role='user', content=content))]
        if reply:
            events.append(cls.record('task_complete', last_agent_message=reply))
        return events

    @staticmethod
    def write(path, events, mode='w'):
        with path.open(mode, encoding='utf-8') as file:
            file.writelines(json.dumps(event) + '\n' for event in events)

    def test_deferred_fork_capability_keeps_completed_turns_off_the_cli_probe_path(self):
        events = self.turn('首屏已有完整问答', '可以阅读')
        events[0]['payload']['turn_id'] = str(uuid4())
        self.write(self.log, events)
        with patch('runner.v2.direct_chat.supports_turn_fork', return_value=True) as probe:
            first = self.chat.detail('codex', self.sid, defer_fork=True)
            self.assertTrue(first['turns'][0]['native_turn_completed'])
            self.assertTrue(first['fork_probe'])
            probe.assert_not_called()
            self.assertTrue(self.chat.detail('codex', self.sid)['fork_available'])
            probe.assert_called_once()

    def test_native_append_only_materializes_the_changed_tail_and_wakes_the_wait(self):
        starting = self.chat.detail('codex', self.sid)
        revision = starting['history_revision']
        self.assertTrue(starting['turns'][0]['images'][0].startswith('data:image/png;base64,'))
        with patch.object(self.chat, '_attachment_url', side_effect=AssertionError('旧附件被重新读取')):
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(self.chat.history_changes, 'codex', self.sid, revision, timeout=2)
                sleep(.10)
                self.write(self.log, [self.record('task_complete', last_agent_message='从外部续写')], 'a')
                update = pending.result(timeout=1)
        self.assertEqual(update['replace_from'], 1)
        self.assertEqual(update['thread']['turns'][0]['reply'], '从外部续写')
        self.assertNotEqual(update['thread']['history_revision'], revision)

    def test_codex_detail_reuses_complete_parsed_snapshot_and_checks_access_again(self):
        events = []
        output = 'simulated tool output ' * 500
        for number in range(220):
            events.extend(self.turn(f'长对话问题 {number}', f'长对话答复 {number}',
                                    picture=str(self.image) if number == 0 else None))
            events.insert(len(events) - 1, self.record('item_completed', item=dict(
                type='CommandExecution', id=f'command-{number}', command=['cat', 'README.md'],
                aggregated_output=output)))
        self.write(self.log, events)

        from runner.v2.direct_chat import codex_turns
        with patch('runner.v2.direct_chat.codex_turns', wraps=codex_turns) as parser:
            cold = self.chat.detail('codex', self.sid)
            hot = self.chat.detail('codex', self.sid)
        self.assertEqual(cold, hot)
        self.assertEqual(len(hot['turns']), 220)
        self.assertEqual(parser.call_count, 1)
        self.assertEqual(len(self.chat.codex_history_cache.entries), 1)
        self.assertLessEqual(self.chat.codex_history_cache.size_bytes,
                             self.chat.codex_history_cache.max_bytes)
        previous_image = cold['turns'][0]['images'][0]
        self.image.write_bytes(b'updated fixture image')
        refreshed_image = self.chat.detail('codex', self.sid)['turns'][0]['images'][0]
        self.assertNotEqual(previous_image, refreshed_image)
        self.assertEqual(parser.call_count, 1)

        self.write(self.log, [self.record('task_complete', last_agent_message='追加后的尾部')], 'a')
        appended = self.chat.detail('codex', self.sid)
        self.assertEqual(len(appended['turns']), 220)
        self.assertEqual(appended['turns'][-1]['reply'], '追加后的尾部')
        self.assertNotEqual(appended['history_revision'], cold['history_revision'])

        with patch.object(self.chat.registry, 'for_path', return_value=None), \
                patch.object(self.chat.codex_history_cache, 'get', wraps=self.chat.codex_history_cache.get) as read_cache:
            with self.assertRaisesRegex(RunnerError, '找不到本机工作区会话'):
                self.chat.detail('codex', self.sid)
            read_cache.assert_not_called()

    def test_codex_detail_invalidates_rewrite_replacement_truncation_and_read_failure(self):
        self.write(self.log, self.turn('原始问题', '原始答复'))
        self.chat.detail('codex', self.sid)

        self.write(self.log, self.turn('改写问题', '改写答复'))
        rewritten = self.chat.detail('codex', self.sid)
        self.assertEqual([(turn['text'], turn['reply']) for turn in rewritten['turns']],
                         [('改写问题', '改写答复')])

        replacement = self.log.with_suffix('.replacement')
        self.write(replacement, self.turn('替换问题', '替换答复'))
        os.replace(replacement, self.log)
        replaced = self.chat.detail('codex', self.sid)
        self.assertEqual([(turn['text'], turn['reply']) for turn in replaced['turns']],
                         [('替换问题', '替换答复')])

        self.write(self.log, self.turn('截短后的唯一问题'))
        shortened = self.chat.detail('codex', self.sid)
        self.assertEqual([turn['text'] for turn in shortened['turns']], ['截短后的唯一问题'])

        row = self.chat._get('codex', self.sid)
        source = self.chat._history_source(row, row['path'])
        key = (self.sid, False, str(source.path), str(source.cwd), source.workspace, source.directory_identity)
        self.chat.codex_history_cache.invalidate(key)
        with patch.object(Path, 'open', side_effect=PermissionError('fixture read failure')):
            unreadable = self.chat.detail('codex', self.sid)
        self.assertEqual(unreadable['turns'], [])
        self.assertIsNone(self.chat.codex_history_cache.get(key, source.stamp()[0]))

        readable = self.chat.detail('codex', self.sid)
        self.assertEqual([turn['text'] for turn in readable['turns']], ['截短后的唯一问题'])

    def test_codex_file_mentioned_attachment_is_resolved_again_on_every_open(self):
        attachment = self.pm / 'mentioned.png'
        attachment.write_bytes(b'first image')
        request = (f'# Files mentioned by the user:\n\n## mentioned.png: {attachment}\n'
                   'Image attachment: true\n\n## My request:\n请看图片。')
        events = [self.record('task_started'), dict(type='response_item', payload=dict(
            type='message', role='user', content=[dict(type='input_text', text=request)])),
            self.record('task_complete', last_agent_message='看过了')]
        self.write(self.log, events)

        first = self.chat.detail('codex', self.sid)
        self.assertEqual(len(first['turns'][0]['images']), 1)
        attachment.unlink()
        second = self.chat.detail('codex', self.sid)
        self.assertEqual(second['turns'][0]['images'], [])
        self.assertEqual(self.chat.codex_history_cache.entries, {})

        request = (f'# Files mentioned by the user:\n\n## README.md: {self.pm / "README.md"}\n'
                   '\n## My request:\n请阅读说明。')
        self.write(self.log, [self.record('task_started'), dict(type='response_item', payload=dict(
            type='message', role='user', content=[dict(type='input_text', text=request)]))])
        third = self.chat.detail('codex', self.sid)
        self.assertEqual(third['turns'][0]['images'], [])
        self.assertEqual(len(self.chat.codex_history_cache.entries), 1)

    def test_codex_history_cache_has_entry_byte_and_mutation_limits(self):
        cache = CodexHistoryCache(max_entries=2, max_bytes=512)
        self.assertTrue(cache.put('first', (1,), [{'text': 'original'}], {}, (b'a' * 16,)))
        read = cache.get('first', (1,))
        read[0][0]['text'] = 'mutated'
        self.assertEqual(cache.get('first', (1,))[0][0]['text'], 'original')
        self.assertTrue(cache.put('second', (2,), [], {}, ()))
        self.assertTrue(cache.put('third', (3,), [], {}, ()))
        self.assertLessEqual(len(cache.entries), 2)
        self.assertIsNone(cache.get('first', (1,)))
        self.assertFalse(cache.put('large', (4,), [{'text': 'x' * 1000}], {}, (b'b' * 16,)))
        self.assertLessEqual(cache.size_bytes, cache.max_bytes)

    def test_idle_check_does_not_load_or_serialize_full_native_thread(self):
        revision = self.chat.detail('codex', self.sid)['history_revision']
        started = monotonic()
        with patch.object(self.chat, 'detail', side_effect=AssertionError('空闲订阅重新读了全量历史')):
            result = self.chat.history_changes('codex', self.sid, revision, timeout=.25)
        self.assertEqual(result, {'unchanged': True})
        self.assertGreaterEqual(monotonic() - started, .24)

    def test_incomplete_native_record_waits_and_renamed_log_gets_new_revision(self):
        revision = self.chat.detail('codex', self.sid)['history_revision']
        completion = json.dumps(self.record('task_complete', last_agent_message='完整回复'))
        with self.log.open('a', encoding='utf-8') as file:
            file.write(completion[:len(completion) // 2])
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.chat.history_changes, 'codex', self.sid, revision, timeout=2)
            sleep(.4)
            self.assertFalse(pending.done())
            with self.log.open('a', encoding='utf-8') as file:
                file.write(completion[len(completion) // 2:] + '\n')
            first = pending.result(timeout=1)
        self.assertEqual(first['thread']['turns'][0]['reply'], '完整回复')
        replacement = self.log.with_suffix('.tmp')
        self.write(replacement, self.turn('替换后的问题', '替换后的回答'))
        os.replace(replacement, self.log)
        second = self.chat.history_changes('codex', self.sid, first['thread']['history_revision'], timeout=1)
        self.assertEqual(second['replace_from'], 0)
        self.assertEqual(second['thread']['turns'][0]['reply'], '替换后的回答')

    def test_unknown_revision_has_full_fallback_but_unknown_thread_has_no_access(self):
        self.chat.detail('codex', self.sid)
        stale = self.chat.history_changes('codex', self.sid, 'a' * 64, timeout=1)
        self.assertNotIn('replace_from', stale)
        self.assertEqual(len(stale['thread']['turns']), 2)
        self.assertEqual(self.chat.history_changes('codex', str(uuid4()), 'a' * 64), {'unavailable': True})
        with self.assertRaisesRegex(RunnerError, '会话版本'):
            self.chat.history_changes('codex', self.sid, str(self.log))

    def test_exit_or_revoked_binding_releases_the_wait_and_prevents_readback(self):
        revision = self.chat.detail('codex', self.sid)['history_revision']
        real_lookup = self.chat.registry.for_path
        revoked = Event()
        with patch.object(self.chat.registry, 'for_path',
                          side_effect=lambda path: None if revoked.is_set() else real_lookup(path)):
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(self.chat.history_changes, 'codex', self.sid, revision, timeout=3)
                sleep(.12)
                revoked.set()
                self.assertEqual(pending.result(timeout=1), {'unavailable': True})
        self.chat.close()
        self.assertEqual(self.chat.history_changes('codex', self.sid, revision), {'unavailable': True})

    def test_antigravity_without_local_file_is_never_opened_by_a_subscription(self):
        row = self.chat._summary('antigravity', self.sid, str(self.pm), '历史', None, None, 1, None)
        with patch.object(self.chat, '_get', return_value=row):
            with patch.object(self.chat, '_agy_history', return_value=[]):
                self.assertIsNone(self.chat.detail('antigravity', self.sid)['history_revision'])
            with patch.object(self.chat, '_agy_history', side_effect=AssertionError('主动监听不能调用 ACP')):
                result = self.chat.history_changes('antigravity', self.sid, 'b' * 64)
        self.assertEqual(result, {'unavailable': True})

    def test_claude_and_antigravity_use_their_local_files_without_launching_an_agent(self):
        claude_project = self.home / '.claude/projects' / re.sub(r'[^A-Za-z0-9-]', '-', str(self.pm))
        agy_workspace = self.home / '.gemini/antigravity-cli/brain' / self.sid / '.system_generated/logs'
        for directory in (claude_project, agy_workspace):
            directory.mkdir(parents=True)
        claude = claude_project / (self.sid + '.jsonl')
        agy = agy_workspace / 'transcript.jsonl'
        self.write(claude, [dict(type='user', cwd=str(self.pm), message=dict(content='Claude 原生夹具'))])
        self.write(agy, [dict(type='USER_INPUT', content='Antigravity 原生夹具')])
        summary = self.chat._summary('antigravity', self.sid, str(self.pm), '历史', None, None, 1, agy)
        with patch.object(self.chat, '_agy_rows', side_effect=lambda **kwargs: iter([summary])), \
                patch.object(self.chat, '_spawn', side_effect=AssertionError('本地同步不应启动 Agent')):
            for agent, path, reply in (
                ('claude_code', claude, dict(type='assistant', message=dict(model='fixture',
                    content=[dict(type='text', text='本机新增')]))),
                ('antigravity', agy, dict(type='PLANNER_RESPONSE', source='MODEL', content='本机新增')),
            ):
                start = self.chat.detail(agent, self.sid)
                self.write(path, [reply], 'a')
                updated = self.chat.history_changes(agent, self.sid, start['history_revision'], timeout=1)
                self.assertEqual(updated['replace_from'], 0)
                self.assertEqual(updated['thread']['turns'][0]['reply'], '本机新增')

    def test_dsh_projection_can_update_context_without_resending_turns(self):
        dsh_root = self.home / '.dsh'
        transcript = dsh_root / 'sessions/fixture' / self.sid / 'session.v4.jsonl'
        projection = dsh_root / 'storages/session_projcache/sessions' / (self.sid + '.json')
        transcript.parent.mkdir(parents=True)
        projection.parent.mkdir(parents=True)
        self.write(transcript, [dict(type='session', id=self.sid, cwd=str(self.pm), seq=0),
                                dict(type='user/message', seq=1, data={'content': [
                                    {'type': 'text', 'text': 'DeepSeek 原生夹具'}]})])
        with patch.dict(os.environ, {'DSH_HOME': str(dsh_root)}):
            start = self.chat.detail('dsh', self.sid)
            self.write(projection, [dict(version=7, record=dict(rows=dict(contextPressure=dict(seq=1, ver=5,
                val=dict(pressureTokens=2500, contextWindow=10000)))))])
            updated = self.chat.history_changes('dsh', self.sid, start['history_revision'], timeout=1)
        self.assertEqual(updated['replace_from'], 1)
        self.assertEqual(updated['thread']['turns'], [])
        self.assertEqual(updated['thread']['context_usage']['percent'], 25)

    def test_bounded_concurrency_and_api_origin(self):
        revision = self.chat.detail('codex', self.sid)['history_revision']
        slots = self.chat.history_revisions.slots
        for _ in range(8):
            self.assertTrue(slots.acquire(blocking=False))
        try:
            self.assertEqual(self.chat.history_changes('codex', self.sid, revision), {'busy': True})
        finally:
            for _ in range(8):
                slots.release()
        route = Mock()
        app = SimpleNamespace(v2=None, direct=route)
        api_get(app, urlsplit(f'/api/v2/direct/threads/codex/{self.sid}/changes?since={revision}&origin=1'))
        route.history_changes.assert_called_once_with('codex', self.sid, revision, True)
