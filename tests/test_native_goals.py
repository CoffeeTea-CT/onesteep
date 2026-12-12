"""原生目标协议、可用性和无普通消息回退。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from runner.codex_appserver import CodexAppServerRPCError
from runner.util import RunnerError
from runner.v2.api import api_get, api_post
from runner.v2.direct_chat import DirectChat, codex_turns
from runner.v2.native_goals import CodexGoals, DshGoals, goal_action, is_goal_command


class NativeGoalTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='ct-native-goals-'))
        self.base = Path(temporary).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.base),
                                                     CODEX_HOME=str(self.home / '.codex')), clear=True))
        self.identity = str(uuid4())
        self.goals = CodexGoals('codex-fixture', self.base, self.home)

    def test_create_persists_an_empty_codex_thread_before_goal_mutation(self):
        created = Mock()
        created.__enter__ = Mock(return_value=created)
        created.__exit__ = Mock(return_value=False)
        state = Mock()
        state.__enter__ = Mock(return_value=state)
        state.__exit__ = Mock(return_value=False)
        goal = dict(threadId=self.identity, objective='第一行\n保留第二行', status='active')
        created.request.side_effect = [CodexAppServerRPCError('thread/goal/get', {'code': -32600,
                                                                               'message': 'thread not found'}),
                                       {'thread': dict(id=self.identity, cwd=str(self.base), ephemeral=False)}, {}]
        state.request.side_effect = [{'goal': None}, {'goal': goal}]
        with patch.object(self.goals, '_server', side_effect=[created, state]):
            received = self.goals.change(None, 'create', goal['objective'], 'read_only')
        self.assertEqual(received, dict(supported=True, goal=goal, created=self.identity))
        self.assertEqual([call.args[0] for call in created.request.call_args_list],
                         ['thread/goal/get', 'thread/start', 'thread/name/set'])
        self.assertEqual(created.request.call_args_list[1].args[1]['sandbox'], 'read-only')
        self.assertEqual(state.request.call_args.args, ('thread/goal/set', dict(
            threadId=self.identity, origin='user', status='active', objective=goal['objective'])))

    def test_disabled_native_feature_and_existing_goal_do_not_open_a_turn(self):
        server = Mock()
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock(return_value=False)
        server.request.side_effect = CodexAppServerRPCError('thread/goal/get', {
            'code': -32600, 'message': 'goals feature is disabled'})
        with patch.object(self.goals, '_server', return_value=server):
            self.assertEqual(self.goals.read(None), dict(supported=False, goal=None))
            with self.assertRaisesRegex(RunnerError, '未启用'):
                self.goals.change(None, 'create', '不会生成空会话')
        self.assertTrue(all(call.args[0] == 'thread/goal/get' for call in server.request.call_args_list))

        goal = dict(threadId=self.identity, objective='已存在', status='paused')
        server.reset_mock(side_effect=True)
        server.request.return_value = {'goal': goal}
        with patch.object(self.goals, '_server', return_value=server):
            with self.assertRaisesRegex(RunnerError, '未完成'):
                self.goals.change(self.identity, 'create', '拒绝误替换')
        self.assertEqual(server.request.call_args.args, ('thread/goal/get', {'threadId': self.identity}))

    def test_goal_mutation_rollout_context_is_not_shown_as_normal_chat(self):
        transcript = self.base / 'codex.jsonl'
        rows = [dict(type='response_item', payload=dict(type='message', role='user', content=[dict(
            type='input_text', text=text)])) for text in (
                '<codex_internal_context source="user_goal">\nUser set a goal\n</codex_internal_context>',
                '正常对话正文')]
        transcript.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
        self.assertEqual([turn['text'] for turn in codex_turns(transcript)], ['正常对话正文'])

    def test_goal_entry_cannot_fall_back_to_ordinary_chat(self):
        direct = object.__new__(DirectChat)
        for command in ('/目标', '  /goal do work', '/GOAL\n正文'):
            self.assertTrue(is_goal_command(command))
            with self.assertRaisesRegex(RunnerError, '原生目标命令'):
                direct.send(dict(agent='codex', text=command))
        for normal in ('> /goal', '解释 /goal', '/goalkeeper'):
            self.assertFalse(is_goal_command(normal))
        self.assertEqual(goal_action(dict(action='create', objective=' 行一\n行二 ', permission_mode='read_only')),
                         ('create', '行一\n行二', 'read_only'))
        with self.assertRaises(RunnerError):
            goal_action(dict(action='create', objective='不带附件的目标', attachments=['fixture']))

    def test_sdk_unsupported_config_does_not_send_query_and_api_routes_are_dedicated(self):
        dsh = DshGoals(self.base, self.home)
        dsh.executable = '/native-dsh-fixture'
        with (patch.object(dsh, '_inspect', side_effect=['0.2.2-rc.5', '- id: command-goal\n  disabled: true']),
              patch.object(dsh, '_sdk') as sdk):
            with self.assertRaisesRegex(RunnerError, '未开放原生目标'):
                dsh.change(self.identity, 'pause', None)
            sdk.assert_not_called()
        stub = Mock()
        app = SimpleNamespace(v2=Mock(), direct=stub)
        api_get(app, urlsplit('/api/v2/direct/goal?agent=codex&workspace=pm&thread_id=fixture&origin=1'))
        stub.native_goal.assert_called_once_with(dict(agent='codex', workspace='pm', thread_id='fixture', origin=True))
        body = dict(agent='codex', workspace='pm', action='create', objective='验收')
        api_post(app, '/api/v2/direct/goal', body)
        stub.native_goal.assert_called_with(body, change=True)
        stub.send.assert_not_called()

    def test_dsh_full_access_session_read_does_not_authorize_sdk_mutation(self):
        dsh = DshGoals(self.base, self.home, dict(sandbox_mode='danger-full-access'))
        dsh.executable = '/native-dsh-fixture'
        with (patch.object(dsh, '_supports', return_value=True),
              patch('runner.v2.native_goals._dsh_goal_record', return_value=None),
              patch.object(dsh, '_sdk') as sdk):
            self.assertEqual(dsh.read(self.identity), dict(supported=True, goal=None, can_change=False))
            with self.assertRaisesRegex(RunnerError, '完全权限'):
                dsh.change(self.identity, 'pause', None)
            sdk.assert_not_called()
