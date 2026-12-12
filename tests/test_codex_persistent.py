"""持续模式的目录、提交、原生核验、超时及取消边界。"""
from pathlib import Path
import json
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner import RunnerError
from runner.codex_appserver import CodexAppServer, CodexAppServerProtocolError, CodexAppServerTimeout
from runner.v2.local_models import agent_default, local_models
from runner.v2.native_goals import is_goal_command
import test_v21_direct as direct_fixture


class PersistentCatalogTests(unittest.TestCase):
    setUp = direct_fixture.DirectTests.setUp
    write = direct_fixture.DirectTests.write

    def fixture(self, native='ultra'):
        self.write('.codex/config.toml', f'model="native-model"\nmodel_reasoning_effort="{native}"\n')
        self.write('.codex/models_cache.json', json.dumps({'models': [
            dict(slug='native-model', visibility='list', default_reasoning_level='high',
                 supported_reasoning_levels=[dict(effort='high'), dict(effort='ultra'), dict(effort='persistent')]),
            dict(slug='gpt-6.3-astra', visibility='list', default_reasoning_level='low',
                 supported_reasoning_levels=['low', 'high']),
            dict(slug='retired', visibility='hide', supported_reasoning_levels=['low', 'persistent']),
            dict(slug='other', visibility='list', supported_reasoning_levels=['low', 'future', 'persistent']),
        ]}))
        return local_models(self.root, self.home, include_direct=True)

    def test_native_capability_is_per_model_not_an_ordinary_role_effort(self):
        models = self.fixture()
        capable, ordinary, other = models['codex']['models']
        self.assertTrue(capable['supports_persistent'])
        self.assertTrue(other['supports_persistent'])
        self.assertNotIn('supports_persistent', ordinary)
        self.assertEqual(capable['efforts'], ['high', 'ultra'])
        self.assertEqual(agent_default(models, 'codex')['effort'], 'ultra')
        for catalog in models.values():
            self.assertTrue(all('persistent' not in entry['efforts'] for entry in catalog['models']))
        self.assertEqual(agent_default(self.fixture('persistent'), 'codex')['effort'], 'high')

    def test_activation_rejected_for_wrong_model_client_or_missing_explicit_choice(self):
        self.fixture()
        scope = str(uuid4())
        body = dict(agent='codex', workspace=self.project_id, text='隔离验收', effort='persistent')
        with patch('runner.v2.direct_chat.Thread') as start:
            for extra in ({}, dict(model='gpt-6.3-astra'), dict(model='follow_client'),
                          dict(model='retired'), dict(agent='claude_code', model='native-model')):
                with self.subTest(extra=extra), self.assertRaises(RunnerError):
                    self.direct.send(dict(body, **extra), scope)
            start.assert_not_called()
            self.assertFalse(self.direct.jobs)

    def test_mode_is_explicit_and_frozen_by_queue_identity(self):
        self.fixture()
        scope = str(uuid4())
        body = dict(agent='codex', model='native-model', workspace=self.project_id, text='保留附加材料',
                    effort='persistent', permission_mode='follow_native', fast_mode=True, queued_request_id=str(uuid4()))
        with patch('runner.v2.direct_chat.Thread') as spawn:
            with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
                self.direct.send(body, scope)
            run = self.direct.send(body, scope, window_handoff=True)
            job = self.direct.jobs[run['run_id']]
            self.assertEqual((job['effort'], job['fast_mode'], job['permission_mode']),
                             ('persistent', True, 'follow_native'))
            self.assertEqual(self.direct.send(body, scope, window_handoff=True)['run_id'], run['run_id'])
            with self.assertRaisesRegex(RunnerError, '不能替换|同一发送标识'):
                self.direct.send(dict(body, effort='high'), scope, window_handoff=True)
            self.assertEqual(spawn.call_count, 1)
            self.direct.jobs.clear()

    def test_unsupported_or_raw_slash_intent_never_falls_through_as_a_prompt(self):
        for command in ['/persistent', '/持续\n任务', '  /PERSISTENT off', '/goal example', '/目标 暂停']:
            self.assertTrue(is_goal_command(command))
            with self.assertRaisesRegex(RunnerError, '原生目标命令'):
                self.direct.send(dict(agent='codex', text=command))
        for text in ['> /persistent 只是引文', '普通文字 /持续', '/persistent-id', '`/persistent`', '/持续性']:
            self.assertFalse(is_goal_command(text))

    def test_existing_catalog_cannot_force_hidden_persistent_or_assume_cache_availability(self):
        self.fixture()
        self.write('.codex/models_cache.json', '{"models":[]}')
        entry = self.direct.model_catalog()['codex']['models'][0]
        self.assertNotIn('supports_persistent', entry)
        with self.assertRaisesRegex(RunnerError, '不支持持续模式'):
            self.direct.send(dict(agent='codex', model='native-model', workspace=self.project_id,
                                  text='桌面模型目录已更新', effort='persistent'))

    def test_missing_configured_model_recovers_from_the_desktop_client_only_on_demand(self):
        self.fixture()
        self.write('.codex/models_cache.json', '{"models":[]}')
        with patch.object(CodexAppServer, 'desktop') as desktop:
            server = desktop.return_value.__enter__.return_value
            server.find_model.return_value = dict(id='native-model', displayName='Native',
                defaultReasoningEffort='high', supportedReasoningEfforts=[
                    dict(reasoningEffort=value) for value in ('high', 'ultra', 'persistent')])
            self.assertTrue(self.direct.model_catalog()['codex']['models'][0]['from_config_only'])
            desktop.assert_not_called()
            entry = self.direct.model_catalog(refresh_codex=True)['codex']['models'][0]
            self.assertEqual(entry['efforts'], ['high', 'ultra'])
            self.assertTrue(entry['supports_persistent'])
            self.assertEqual(self.direct.model_catalog()['codex']['models'][0], entry)
            server.find_model.assert_called_once_with('native-model')
            self.write('.codex/config.toml', 'model="changed"')
            self.assertNotIn('supports_persistent', self.direct.model_catalog()['codex']['models'][0])

    def test_code_and_non_command_text_are_preserved(self):
        for text in ('    /persistent 代码', '\t/goal 代码', '> /持续 引用', '`/goal`'):
            self.assertFalse(is_goal_command(text))

    def test_incomplete_file_keeps_same_default_during_refresh_but_respects_native_removal(self):
        self.fixture()
        initial = self.direct.model_catalog()['codex']['models'][0]
        self.assertTrue(initial['supports_persistent'])
        self.write('.codex/models_cache.json', '{"models":[]}')
        with patch.object(CodexAppServer, 'desktop') as desktop:
            cached = self.direct.model_catalog()['codex']['models'][0]
            self.assertEqual(cached, dict(initial, needs_codex_refresh=True))
            desktop.assert_not_called()
            desktop.return_value.__enter__.return_value.find_model.return_value = None
            lost = self.direct.model_catalog(refresh_codex=True)['codex']['models'][0]
            self.assertTrue(lost['from_config_only'])
            self.assertNotIn('supports_persistent', lost)
            self.assertNotIn('supports_persistent', self.direct.model_catalog()['codex']['models'][0])

    def test_last_good_model_is_not_kept_forever_after_an_incomplete_catalog(self):
        self.fixture()
        with patch('runner.v2.direct_chat.monotonic', return_value=10) as clock:
            self.direct.model_catalog()
            self.write('.codex/models_cache.json', '{"models":[]}')
            clock.return_value = 311
            self.assertNotIn('supports_persistent', self.direct.model_catalog()['codex']['models'][0])

    def test_other_agents_never_start_a_persistent_job_even_with_misleading_metadata(self):
        for agent in ('dsh', 'claude_code', 'antigravity'):
            entry = dict(available=True, default_effort=None, fast_mode=False, default_model='fixture',
                         models=[dict(id='fixture', default_effort=None, efforts=['persistent'],
                                      supports_persistent=True)])
            with self.subTest(agent=agent), patch.object(self.direct, 'model_catalog', return_value={agent:entry}), \
                    patch('runner.v2.direct_chat.Thread') as spawn:
                with self.assertRaisesRegex(RunnerError, '不支持持续模式'):
                    self.direct.send(dict(agent=agent, workspace=self.project_id, text='核对清单',
                                          effort='persistent', model='fixture'))
                spawn.assert_not_called()


class PersistentProtocolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.server = CodexAppServer('/fixture/codex', self.root, None)
        self.server.process = Mock()
        self.server.request = Mock(side_effect=self.request)
        self.server._dispatch_one = self.dispatch
        self.clock = 0.
        self.enterContext(patch('runner.codex_appserver.time', SimpleNamespace(monotonic=lambda: self.clock)))
        self.thread = str(uuid4())
        self.turn = str(uuid4())
        self.row = dict(id='selected', model='selected', supportedReasoningEfforts=[
            dict(reasoningEffort='high'), dict(reasoningEffort='persistent')])
        self.returned_model = 'selected'
        self.previous_effort = 'ultra'
        self.cancelled = Event()
        self.interrupt = False
        self.pages = [dict(data=[self.row])]
        self.ticks = 0

    def request(self, method, params, **kwargs):
        if method == 'model/list':
            return self.pages.pop(0)
        if method in ('thread/start', 'thread/resume'):
            return dict(thread=dict(id=self.thread), model=self.returned_model, sandbox=dict(type='readOnly'),
                        reasoningEffort=self.previous_effort,
                        approvalPolicy='on-request', approvalsReviewer='user')
        if method == 'turn/start':
            return dict(turn=dict(id=self.turn))
        if method == 'turn/interrupt':
            self.interrupt = True
            kwargs['on_notification']('turn/completed', dict(threadId=self.thread, turn=dict(
                id=self.turn, status='interrupted')))
            return {}
        raise AssertionError(method)

    def dispatch(self, **kwargs):
        self.ticks += 1
        if self.ticks == 1:
            self.clock += 1201
        else:
            kwargs['on_notification']('turn/completed', dict(threadId=self.thread, turn=dict(
                id=self.turn, status='completed')))
        return 0.

    def run_choice(self, effort='persistent', **options):
        return self.server.run_turn('合成文本', 'selected', effort, cancelled=self.cancelled.is_set,
            cancel_before_turn=True, sandbox='read-only', approval_policy='on-request', approvals_reviewer='user',
            verify_sandbox=True, fast_mode=True, **options)

    def methods(self):
        return [c.args[0] for c in self.server.request.call_args_list]

    def test_persistent_survives_ordinary_deadline_and_preserves_native_settings(self):
        self.pages.insert(0, dict(data=[], nextCursor='next'))
        self.assertEqual(self.run_choice(thread_id=self.thread)['status'], 'completed')
        self.assertEqual(self.methods(), ['model/list','model/list','thread/resume','turn/start'])
        self.assertEqual(self.server.request.call_args_list[1].args[1]['cursor'], 'next')
        thread, turn = [c.args[1] for c in self.server.request.call_args_list[-2:]]
        self.assertEqual(thread['sandbox'], 'read-only')
        self.assertEqual(thread['approvalPolicy'], 'on-request')
        self.assertEqual(thread['approvalsReviewer'], 'user')
        self.assertEqual(turn['effort'], 'persistent')
        self.assertEqual(turn['serviceTierForTurn'], 'priority')
        self.assertEqual(turn['threadId'], self.thread)
        self.assertEqual(turn['input'], [dict(type='text', text='合成文本')])

    def test_ordinary_timeout_and_explicit_test_deadline_are_still_enforced(self):
        with self.assertRaises(CodexAppServerTimeout):
            self.run_choice('high')
        self.assertNotIn('model/list', self.methods())
        self.ticks = 0
        with self.assertRaises(CodexAppServerTimeout):
            self.run_choice(timeout=1)

    def test_expired_catalog_or_circular_page_does_not_start_a_turn(self):
        for pages in [[dict(data=[dict(self.row, supportedReasoningEfforts=[])])],
                      [dict(data=[dict(self.row, hidden=True)])], [dict(data=[])],
                      [dict(data=[], nextCursor='repeat')] * 2, [dict(data='wrong')]]:
            self.pages = pages
            with self.assertRaises(CodexAppServerProtocolError):
                self.run_choice()
        self.assertEqual(set(self.methods()), {'model/list'})

    def test_mismatched_thread_model_never_receives_prompt(self):
        self.returned_model = 'different'
        with self.assertRaisesRegex(CodexAppServerProtocolError, '未确认'):
            self.run_choice()
        self.assertEqual(self.methods(), ['model/list','thread/start'])

    def test_inherited_persistence_requires_explicit_user_selection(self):
        self.previous_effort = 'persistent'
        with self.assertRaisesRegex(CodexAppServerProtocolError, '明确选择'):
            self.run_choice(None, thread_id=self.thread)
        self.assertEqual(self.methods(), ['thread/resume'])

    def test_user_stop_is_still_live_after_old_timeout(self):
        def tick(**kwargs):
            self.clock += 1201
            self.cancelled.set()
            return 0.
        self.server._dispatch_one = tick
        self.assertEqual(self.run_choice()['status'], 'interrupted')
        self.assertEqual(self.methods().count('turn/interrupt'), 1)
        self.assertEqual(self.server.request.call_args.args[1], dict(threadId=self.thread, turnId=self.turn))

    def test_blocking_question_pauses_ordinary_timeout(self):
        self.server.waiting_on_question = lambda: self.ticks == 0
        self.assertEqual(self.run_choice('high')['status'], 'completed')
