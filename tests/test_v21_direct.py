"""V2.1 的本机模型和原生会话数据契约。"""
import base64
import json
from pathlib import Path
from queue import Queue
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.direct_chat import DirectChat, claude_turns, codex_turns, user_request
from runner.v2.direct_partners import BOT_TASK_HEADER
from runner.v2.local_models import local_models
from runner.v2.store_v2 import V2Store
from workspace_fixtures import write_legacy_routing


class DirectTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'workspace'
        self.pm = self.root / 'Primary-Project'
        self.pm.mkdir(parents=True)
        self.data = self.home / 'runner'
        self.store = V2Store(self.data, device_identity(self.data, 'direct-fixture'), self.root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.direct = DirectChat(self.store, home=self.home)
        self.project_id = self.direct.registry.bind(str(self.pm))['id']
        self.addCleanup(self.direct.close)

    def write(self, rel, text):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def fixture_models(self):
        self.write('.codex/config.toml',
                   'model="gpt-fixture"\nmodel_reasoning_effort="medium"\nservice_tier="priority"\n')
        self.write('.codex/models_cache.json', json.dumps({'models': [
            dict(slug='gpt-fixture', display_name='Fixture', visibility='hide', default_reasoning_level='medium',
                 supported_reasoning_levels=[{'effort': 'medium'}, {'effort': 'ultra'}]),
            dict(slug='unlisted', visibility='hide'),
        ]}))
        self.write('.claude/settings.json', json.dumps(dict(model='sonnet[1m]', effortLevel='high', env={
            'ANTHROPIC_DEFAULT_SONNET_MODEL': 'test-gateway/test',
            'CLAUDE_CODE_MODEL_CAPABILITIES': 'test-gateway/test=effort,xhigh_effort;claude-opus-fixture=effort,max_effort;'
                                             'mythos-magpie-test=effort',
            'ANTHROPIC_API_KEY': 'private-fixture-value',
        })))

    def test_live_model_files_and_allowlist(self):
        self.fixture_models()
        value = local_models(self.root, self.home)
        codex = value['codex']
        self.assertEqual(codex['default_model'], 'gpt-fixture')
        self.assertEqual(codex['default_effort'], 'medium')
        self.assertTrue(codex['fast_mode'])
        self.assertEqual([(row['id'], row['efforts']) for row in codex['models']],
                         [('gpt-fixture', ['medium', 'ultra'])])
        claude = value['claude_code']
        self.assertEqual(claude['default_model'], 'test-gateway/test[1m]')
        self.assertEqual(claude['models'][0]['efforts'], ['low', 'medium', 'high', 'xhigh'])
        self.assertEqual(claude['models'][-1]['efforts'], ['low', 'medium', 'high', 'max'])
        self.assertNotIn('private-fixture-value', json.dumps(value))
        self.assertNotIn('mythos-magpie', json.dumps(value))
        self.write('.codex/config.toml', 'model="gpt-live-change"\nmodel_reasoning_effort="high"\n')
        self.assertEqual(local_models(self.root, self.home)['codex']['default_model'], 'gpt-live-change')

    def test_claude_model_picker_preserves_labels_and_models_without_capabilities(self):
        self.write('.claude/settings.json', json.dumps({
            'model': 'sonnet',
            'env': {
                'ANTHROPIC_DEFAULT_SONNET_MODEL': 'devin/swe-2',
                'CLAUDE_CODE_MODEL_CAPABILITIES': 'devin/swe-2=effort;devin/astra=effort,max_effort;devin/old=effort',
            },
            'modelPicker': {'options': [
                {'model': 'test-gateway/deepseek-v4-flash', 'label': 'DeepSeek Flash · Test gateway'},
                {'model': 'devin/astra[1m]', 'label': 'GPT Astra · Devin'},
                {'model': 'devin/swe-2', 'label': 'SWE-2 · Devin', 'description': 'private account detail'},
                {'model': 'devin/flash', 'label': 'SWE-2 Flash · Devin'},
                {'model': 'mythos-magpie-internal', 'label': 'Internal alias'},
                {'model': '../bad model', 'label': 'Invalid'},
                None,
            ]},
        }))
        models = local_models(self.root, self.home)['claude_code']['models']
        self.assertEqual([(row['id'], row['label'], row['efforts']) for row in models], [
            ('devin/swe-2', 'SWE-2 · Devin', ['low', 'medium', 'high']),
            ('devin/astra[1m]', 'GPT Astra · Devin', ['low', 'medium', 'high', 'max']),
            ('devin/flash', 'SWE-2 Flash · Devin', []),
            ('test-gateway/deepseek-v4-flash', 'DeepSeek Flash · Test gateway', []),
        ])
        self.assertNotIn('private account detail', json.dumps(models))

    def test_claude_picker_uses_magpie_efforts_for_its_own_gateway(self):
        env = {
            'ANTHROPIC_BASE_URL': 'http://127.0.0.1:3425',
            'CLAUDE_CODE_MODEL_CAPABILITIES': 'devin/swe-2=effort',
        }
        settings = {'model': 'devin/swe-2', 'env': env, 'modelPicker': {'options': [
            {'model': 'devin/claude-opus-5-5[1m]', 'label': 'Claude Opus 5.5 · Devin'},
            {'model': 'devin/swe-2-1', 'label': 'SWE-2.1 · Devin'},
        ]}}
        self.write('.config/magpie/gateway.json', json.dumps({'addr': '127.0.0.1:3425'}))
        self.write('.config/magpie/plugin-providers.json', json.dumps([
            {'id': 'devin', 'signedIn': True, 'models': [
                {'id': 'claude-opus-5-5', 'reasoning': True, 'variants': ['max', 'low', 'high', 'xhigh', 'medium', 'ultra']},
                {'id': 'swe-2', 'reasoning': True, 'variants': ['high', 'max']},
                {'id': 'swe-2-1', 'reasoning': True, 'variants': ['medium', 'high', 'max']},
                {'id': 'other', 'reasoning': True, 'variants': ['max']},
            ]},
        ]))
        self.write('.claude/settings.json', json.dumps(settings))
        cat = local_models(self.root, self.home)['claude_code']
        self.assertEqual([(row['id'], row['efforts']) for row in cat['models']], [
            ('devin/swe-2', ['low', 'medium', 'high']),
            ('devin/claude-opus-5-5[1m]', ['low', 'medium', 'high', 'xhigh', 'max']),
            ('devin/swe-2-1', ['medium', 'high', 'max']),
        ])
        env['ANTHROPIC_BASE_URL'] = 'http://127.0.0.1:9999'
        self.write('.claude/settings.json', json.dumps(settings))
        cat = local_models(self.root, self.home)['claude_code']
        self.assertEqual(cat['models'][1]['efforts'], [])

    def test_codex_attachment_title_uses_the_first_request_line_without_altering_the_turn(self):
        scope = str(uuid4())
        path = self.write('workspace/Primary-Project/local notes.docx', '内容')
        self.direct.files.authorize(scope, [str(path)])
        catalog = {'codex': dict(default_model='follow_client', default_effort=None, fast_mode=False,
                                 available=True, models=[])}
        cases = [
            ('\n> 文件：资料.md\n> 引用内容\n\n核对库存\t差异\n第二行', '核对库存 差异'),
            ('', '附件对话'), ('> 只有引用', '附件对话'),
            ('正文' * 60, '正文' * 40), ('清理\x00控制符', '清理 控制符'),
            ('请检查 api_key=fixture-example', '请检查 api_key=[已隐藏]'),
        ]
        for text, expected in cases:
            with self.subTest(text=text[:20]), patch('runner.v2.direct_chat.local_models', return_value=catalog), \
                    patch('runner.v2.direct_chat.Thread'), patch('runner.v2.direct_chat.CodexAppServer') as factory:
                body = dict(agent='codex', workspace=self.project_id, text=text,
                            context_paths=[dict(path=str(path), kind='file')])
                run_id = self.direct.send(body, scope)['run_id']
                job = self.direct.jobs.pop(run_id)
                factory.return_value.run_turn.return_value = dict(status='completed', text='')
                self.direct._run_codex(job)
                call = factory.return_value.run_turn.call_args
                self.assertEqual(call.kwargs['initial_thread_name'], expected)
                self.assertIn(str(path), call.args[0])
                self.assertTrue(call.args[0].endswith('</RUNNER_CONTEXT_PATHS>\n\n' + text))
                self.assertEqual(call.kwargs['input_items'][0]['text'], call.args[0])
                call.kwargs['on_notification']('steep/session', {'thread_id': str(uuid4()), 'title': expected})
                self.assertEqual(self.direct.events[-1]['title'], expected)
                self.assertNotIn('title_unconfirmed', self.direct.events[-1])

    def test_only_new_codex_chats_with_local_context_get_an_initial_name(self):
        scope = str(uuid4())
        self.direct.files.authorize(scope, [str(self.pm)])
        choice = dict(default_model='follow_client', default_effort=None, fast_mode=False, available=True, models=[])
        sid = str(uuid4())
        for agent, existing, attach, expected in [
                ('codex', None, True, '读取项目'), ('codex', None, False, None),
                ('codex', sid, True, None), ('claude_code', None, True, None)]:
            with self.subTest(agent=agent, existing=existing, attach=attach), \
                    patch('runner.v2.direct_chat.local_models', return_value={agent:choice}), \
                    patch('runner.v2.direct_chat.Thread'), \
                    patch.object(self.direct, '_get', return_value=dict(workspace=self.project_id, cwd=str(self.pm))):
                body = dict(agent=agent, workspace=self.project_id, thread_id=existing, text='读取项目',
                            context_paths=[dict(path=str(self.pm), kind='dir')] if attach else [])
                job = self.direct.jobs.pop(self.direct.send(body, scope)['run_id'])
                self.assertEqual(job.get('initial_thread_name'), expected)
                self.direct._bind(job, existing or str(uuid4()))
                self.assertNotIn('title', self.direct.events[-1])
                self.assertEqual(bool(self.direct.events[-1].get('title_unconfirmed')), expected is not None)

    def test_read_only_native_indexes_and_transcripts(self):
        sid, cc, blocked, guardian = (str(uuid4()) for _ in range(4))
        def line(event, payload):
            return json.dumps(dict(type=event, payload=payload))
        local = self.write('workspace/Primary-Project/preview.png', 'image')
        image = 'data:image/png;base64,' + base64.b64encode(b'image').decode()
        codex = self.write(f'.codex/sessions/{sid}.jsonl', '\n'.join([
            line('event_msg', dict(type='task_started')),
            line('response_item', dict(type='message', role='user', content=[
                dict(type='input_text', text='# AGENTS.md instructions for secret')])),
            line('response_item', dict(type='message', role='developer', content=[dict(type='input_text', text='不要显示')])),
            line('response_item', dict(type='message', role='user', content=[
                dict(type='input_text', text='真实提问')])),
            line('event_msg', dict(type='item_completed', item=dict(type='UserMessage', content=[
                dict(type='text', text='真实提问'), dict(type='local_image', path=str(local))]))),
            line('turn_context', dict(model='gpt-fixture', effort='medium')),
            line('event_msg', dict(type='item_completed', item=dict(type='CommandExecution', command=['cat README.md']))),
            line('response_item', dict(type='message', role='assistant', content=[dict(type='output_text', text='**回答**')])),
        ]))
        with sqlite3.connect(self.home/'.codex/state_5.sqlite') as db:
            db.execute("CREATE TABLE threads(id,cwd,archived,source,title,model,reasoning_effort,updated_at_ms,rollout_path)")
            db.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)", [
                (key, str(self.pm), 0, source, '测试', 'gpt-fixture', 'medium', at, str(codex))
                for key, source, at in [(sid,'vscode',20), (blocked,'cli',30), (guardian,'subagent',40)]])
        task = self.store.open_or_get_task(title='内部运行')
        self.store.start_node(task['id'], key='work', title='测试', role='work', actor='codex',
                              tool='codex', session_id=blocked)
        encoded = re.sub(r'[^A-Za-z0-9-]', '-', str(self.pm))
        self.write(f'.claude/projects/{encoded}/{cc}.jsonl', '\n'.join(json.dumps(row) for row in [
            dict(type='user', cwd=str(self.pm), message=dict(content='Claude 提问')),
            dict(type='user', cwd=str(self.pm), message=dict(content=[dict(type='tool_result', content='只做摘要')])),
            dict(type='assistant', message=dict(model='claude-opus-fixture', content=[
                dict(type='tool_use', id='r1', name='Read', input=dict(file_path='README.md')),
                dict(type='text', text='Claude 回答')])),
        ]))
        self.assertEqual([row['id'] for row in self.direct.threads(self.project_id)], [cc, sid])
        with self.assertRaisesRegex(RunnerError, '工作区无效'):
            self.direct.threads('unbound')
        codex_turn, = self.direct.detail('codex', sid)['turns']
        self.assertEqual(codex_turn['text'], '真实提问')
        self.assertEqual(codex_turn['images'], [image])
        self.assertEqual(codex_turn['reply'], '**回答**')
        self.assertEqual(codex_turn['steps'][0]['detail'], 'cat README.md')
        claude_turn, = self.direct.detail('claude_code', cc)['turns']
        self.assertEqual(claude_turn['model'], 'claude-opus-fixture')
        self.assertEqual(claude_turn['steps'][0]['reads'], ['README.md'])
        self.assertEqual(claude_turn['reply'], 'Claude 回答')

    def test_codex_attachment_wrapper_and_phased_replies(self):
        sid = str(uuid4())
        local = self.write('workspace/Primary-Project/一张 图.png', 'image')
        wrapper = (f'\n# Files mentioned by the user:\n\n## 一张 图.png: {local}\n'
                   'Image attachment: true\n\n## My request:\n业务要怎么操作。')
        def message(role, text, kind, **payload):
            return dict(type='response_item', payload=dict(type='message', role=role,
                        content=[dict(type=kind, text=text)], **payload))
        def event(kind, **payload):
            return dict(type='event_msg', payload=dict(type=kind, **payload))
        records = [
            event('task_started'),
            event('user_message', message=wrapper),
            message('user', wrapper + '\n<image name=[Image #1]>\n</image>', 'input_text'),
            message('assistant', '稍后进展', 'output_text', phase='commentary'),
            message('assistant', '无阶段消息', 'output_text'),
            message('assistant', '**最终答复**', 'output_text', phase='final_answer'),
            event('task_complete', duration_ms=191978, last_agent_message='最终答复副本'),
            event('task_started'),
            message('user', '下一轮', 'input_text'),
            message('assistant', '中间反馈', 'output_text', phase='commentary'),
            event('turn_aborted', last_agent_message='中间反馈'),
            event('task_started'),
            message('user', '旧版', 'input_text'),
            message('assistant', '旧版过程', 'output_text'),
            message('assistant', '旧版最终答复', 'output_text'),
            event('task_complete'),
        ]
        path = self.write(f'.codex/sessions/{sid}.jsonl', '\n'.join(map(json.dumps, records)))
        with sqlite3.connect(self.home/'.codex/state_5.sqlite') as db:
            db.execute("CREATE TABLE threads(id,cwd,archived,source,name,title,preview,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?)",
                       (sid, str(self.pm), 0, 'appServer', '', wrapper, None, str(path)))
        result = self.direct.detail('codex', sid)
        self.assertEqual(result['title'], '业务要怎么操作。')
        self.assertEqual(len(result['turns']), 3)
        first, abort, legacy = result['turns']
        self.assertEqual(first['text'], result['title'])
        self.assertEqual(first['images'], ['data:image/png;base64,aW1hZ2U='])
        self.assertEqual(first['steps'], [])
        self.assertEqual([(message['kind'], message['text']) for message in first['timeline']], [('progress', '稍后进展')])
        self.assertEqual(first['reply'], '**最终答复**')
        self.assertEqual(first['duration_ms'], 191978)
        self.assertEqual(abort['reply'], '')
        self.assertEqual(legacy['reply'], '旧版最终答复')

    def test_codex_native_steered_text_and_echo_share_the_original_turn(self):
        def user(text, index):
            return dict(type='response_item', payload=dict(type='message', role='user', id=f'msg_{index}',
                        content=[dict(type='input_text', text=text)], internal_chat_message_metadata_passthrough={
                            'turn_id':'active', 'content_item_kinds':['user.text']}))
        echo = dict(type='event_msg', payload=dict(type='item_completed', turn_id='active',
                    item=dict(type='UserMessage', client_id='client-2', content=[dict(type='text', text='补充')])))
        records = [dict(type='event_msg', payload=dict(type='task_started', turn_id='active')),
                   user('原问题', 1), user('补充', 2), echo, user('补充', 2), echo,
                   dict(type='event_msg', payload=dict(type='task_complete', last_agent_message='答复'))]
        turns = codex_turns(self.write('steer.jsonl', '\n'.join(map(json.dumps, records))))
        self.assertEqual(len(turns), 1)
        self.assertEqual((turns[0]['text'], turns[0]['supplements'], turns[0]['reply']), ('原问题', ['补充'], '答复'))

    def test_rename_requires_the_current_bound_native_session(self):
        sid = str(uuid4())
        folder = re.sub(r'[^A-Za-z0-9-]', '-', str(self.pm))
        path = self.write(f'.claude/projects/{folder}/{sid}.jsonl', json.dumps({
            'type': 'user', 'cwd': str(self.pm), 'customTitle': '初始标题', 'message': {'content': '原问题'}}) + '\n')
        before = path.read_bytes()
        binding = next(row['binding'] for row in self.direct.registry.list(include_binding=True) if row['id'] == self.project_id)
        body = dict(agent='claude_code', thread_id=sid, workspace=self.project_id, binding=binding,
                    expected_title='初始标题', title='新的原生标题')
        for mismatch in (dict(binding='旧目录'), dict(workspace='core'), dict(expected_title='过时的标题'),
                         dict(path=str(path)), dict(title=''), dict(title='两行\n标题')):
            with self.subTest(mismatch=mismatch), self.assertRaises(RunnerError):
                self.direct.rename_session(dict(body, **mismatch))
            self.assertEqual(path.read_bytes(), before)
        result = self.direct.rename_session(body)
        self.assertEqual((result['id'], result['title']), (sid, body['title']))
        self.assertEqual(self.direct.detail('claude_code', sid)['title'], result['title'])
        original = path.read_bytes()
        self.direct.rename_session(body)
        self.assertEqual(path.read_bytes(), original)
        self.direct.rename_session(dict(body, expected_title=result['title'], title='Hello'))
        self.assertIn(sid, [row['id'] for row in self.direct.threads(self.project_id)])

    def test_claude_list_filters_only_short_single_turn_probes(self):
        encoded = re.sub(r'[^A-Za-z0-9-]', '-', str(self.pm))
        probes, retained = set(), set()
        for title in ('Greeting', 'Hello', 'Hello greeting', '连通性测试', 'Hello project'):
            for rounds, reply in ((1, 'OK'), (2, 'OK'), (1, '真实业务' * 40)):
                sid = str(uuid4())
                entries = [dict(type='user', cwd=str(self.pm), customTitle=title, message=dict(content='hello')),
                           dict(type='assistant', message=dict(model='claude', content=[dict(type='text', text=reply)]))]
                self.write(f'.claude/projects/{encoded}/{sid}.jsonl', '\n'.join(map(json.dumps, entries * rounds)))
                (probes if rounds == 1 and reply == 'OK' and title != 'Hello project' else retained).add(sid)
        self.assertEqual({row['id'] for row in self.direct.threads(self.project_id)}, retained)
        probe = next(iter(probes))
        self.assertEqual(self.direct.detail('claude_code', probe)['turns'][0]['reply'], 'OK')
        self.assertEqual({row['id'] for row in self.direct.threads(self.project_id)}, retained)

    def test_terminal_button_runs_registered_client_in_original_subdirectory(self):
        sid = str(uuid4())
        cwd = self.pm / "工作目录's"
        cwd.mkdir()
        cli = self.write("bin/client fixture", '#!/bin/bash\nprintf "%s\\n" "$PWD" "$@"\n')
        cli.chmod(0o700)
        self.direct.claude = self.direct.agy = str(cli)
        project = re.sub(r'[^A-Za-z0-9-]', '-', str(cwd))
        self.write(f'.claude/projects/{project}/{sid}.jsonl', json.dumps(dict(
            type='user', cwd=str(cwd), message=dict(content='已有的会话'))))
        profile = self.home / '.gemini/antigravity-cli'
        profile.mkdir(parents=True)
        with sqlite3.connect(profile / 'conversation_summaries.db') as db:
            db.execute('CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,last_modified_time)')
            db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?)', (
                sid, '终端会话', json.dumps([cwd.as_uri()]), '2026-12-02T08:00:00Z'))
        for agent in ('claude_code', 'antigravity'):
            with self.subTest(agent=agent), patch('runner.v2.session_open._open') as launch:
                self.assertEqual(self.direct.open_origin(agent, sid)['cwd'], str(cwd))
                app_flag, application, script = launch.call_args.args
                self.assertEqual((app_flag, application), ('-a', 'Terminal'))
                result = subprocess.run([script], capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.splitlines(), [str(cwd), '--resume', sid])
                self.assertFalse(Path(script).exists())
                with self.assertRaises(RunnerError):
                    self.direct.open_origin(agent, str(uuid4()))
                launch.assert_called_once()

    def test_native_antigravity_origin_stays_visible_when_observed_by_task_center(self):
        sid, child = str(uuid4()), str(uuid4())
        task = self.store.open_or_get_task(title='业务任务', entry_type='antigravity_manual',
                                           owner='antigravity', origin_conversation_id=sid, workspace=self.project_id)
        owner = self.store.start_node(task['id'], key='owner', title='原生对话', role='owner',
                                      actor='antigravity', tool='antigravity', session_id=sid)
        self.store.start_node(task['id'], key='partner', title='执行搭档', role='mechanical_execution',
                              actor='antigravity', tool='antigravity', session_id=child, parent_node_id=owner['id'])
        profile = self.home / '.gemini/antigravity'
        lines = [dict(type='USER_INPUT', content='库存如何初始化？'),
                 dict(type='PLANNER_RESPONSE', source='MODEL', content='先建立实物基线表。')]
        self.write(f'.gemini/antigravity/brain/{sid}/.system_generated/logs/transcript.jsonl',
                   '\n'.join(map(json.dumps, lines)))
        with sqlite3.connect(profile / 'conversation_summaries.db') as db:
            db.execute('CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,last_modified_time)')
            db.executemany('INSERT INTO conversation_summaries VALUES (?,?,?,?)', [
                (session, title, json.dumps([self.pm.as_uri()]), '2026-12-01T11:00:00Z')
                for session, title in ((sid, '库存初始化'), (child, '执行搭档'))])
        with patch.object(self.direct, '_agy_start', side_effect=AssertionError('读取历史不应启动 ACP')):
            for scope in ('all', self.project_id):
                self.assertEqual([r['id'] for r in self.direct.threads(scope)], [sid])
            self.assertEqual(self.direct.detail('antigravity', sid)['turns'][0]['reply'], lines[1]['content'])
            with self.assertRaisesRegex(RunnerError, '后台工作流'):
                self.direct.detail('antigravity', child)
            with self.assertRaisesRegex(RunnerError, '本轮结束'):
                self.direct.send(dict(agent='antigravity', workspace=self.project_id, thread_id=sid, text='继续'))
            with self.store._tx():
                self.store._update('v2_nodes', 'id', owner['id'], dict(status='idle'))
            self.assertEqual(self.direct._get('antigravity', sid, for_send=True)['workspace'], self.project_id)

    def test_agent_filter_precedes_the_shared_recent_limit(self):
        def entries(agent, times):
            return [dict(agent=agent, workspace=self.project_id, updated_at_ms=t, id=str(uuid4())) for t in times]

        fresh = entries('codex', [100, 99, 98])
        older = entries('claude_code', [15, 14])
        with patch.object(self.direct, '_codex_rows', return_value=fresh), \
             patch.object(self.direct, '_claude_rows', return_value=older):
            self.assertEqual(self.direct.threads(self.project_id, 2), fresh[:2])
            self.assertEqual(self.direct.threads(self.project_id, 2, agent='claude_code'), older)
            other = self.direct.registry.bind(str(self.home / 'another-project'), create=True)
            self.assertEqual(self.direct.threads(other['id'], 2, agent='claude_code'), [])
            with self.assertRaises(RunnerError):
                self.direct.threads('all', 2, agent='unknown')

    def test_boot_closes_terminal_antigravity_children_even_when_pid_is_live(self):
        import os

        task = self.store.open_or_get_task(title='恢复', entry_type='antigravity_manual', owner='antigravity')
        node = self.store.start_node(task['id'], key='owner', title='主会话', role='owner',
                                     actor='antigravity', tool='antigravity')
        child = self.store.start_node(task['id'], key='work', title='子节点', role='mechanical_execution',
                                      actor='codex', tool='codex', pid=os.getpid(), parent_node_id=node['id'])
        with self.store._tx():
            # 模拟早期版本曾经直接写入父任务终态。
            self.store._update('v2_tasks', 'id', task['id'], {'status': 'completed'})
        self.store.recover_on_boot()
        record = self.store._node(child['id'])
        self.assertEqual(record['status'], 'cancelled')
        self.assertTrue(record['ended_at'])

    def test_mention_context_is_bound_to_one_user_turn(self):
        self.fixture_models()
        text = '@Claude Code 核对清单'
        target = dict(kind='agent', id='claude_code', label='Claude Code', available=True)
        with patch.object(self.direct, '_run'), patch.object(self.direct, 'mention_targets', return_value=[target]) as find:
            def submitted(message):
                result = self.direct.send(dict(agent='codex', workspace=self.project_id, text=message))
                job = self.direct.jobs[result['run_id']]
                job['worker'].join()
                return job

            first = submitted(text)
            self.assertEqual(first['agent'], 'codex')
            self.assertEqual(user_request(first['text']), text)
            self.assertIn('"kind":"agent","id":"claude_code"', first['text'])
            self.assertEqual(submitted('接着看第二条')['text'], '接着看第二条')
            email = '联系人 user@example.com'
            self.assertEqual(submitted(email)['text'], email)
            find.assert_called_once_with(self.project_id, 'codex')

    def test_queued_request_id_replays_one_run_and_rejects_changed_payload(self):
        self.fixture_models()
        scope, request_id = str(uuid4()), str(uuid4())
        body = dict(agent='codex', workspace=self.project_id, text='排队补充', queued_request_id=request_id)

        with patch.object(self.direct, '_run_codex',
                          side_effect=lambda job: self.direct._emit(job, 'reply', text='已完成')) as run:
            issued = self.direct.send(body, scope)
            with self.store.changes:
                self.assertTrue(self.store.changes.wait_for(
                    lambda: any(event['run_id'] == issued['run_id'] and event['kind'] == 'done'
                                for event in self.direct.events), timeout=3))
            replay = self.direct.send(body, scope)
            self.assertEqual(replay['run_id'], issued['run_id'])
            self.assertEqual(replay['replay'][-1]['kind'], 'done')
            run.assert_called_once()

            changed = dict(body, text='替换后的正文')
            with self.assertRaisesRegex(RunnerError, '同一发送标识'):
                self.direct.send(changed, scope)
        with self.assertRaisesRegex(RunnerError, '本机窗口'):
            self.direct.send(body, None)

    def test_codex_steer_is_bound_to_window_run_thread_and_text_only(self):
        scope = str(uuid4())
        thread_id = str(uuid4())
        run_id = uuid4().hex
        request_id = str(uuid4())
        calls = []
        job = dict(id=run_id, agent='codex', workspace=self.project_id, cwd=self.pm, workspace_root=self.pm,
                   thread_id=thread_id, window_scope=scope, permission_mode='workspace_write',
                   turn_id='turn-fixture', steer_enabled=True, native_steer=lambda text, request, report:
                   calls.append((text, request)) or {'state':'accepted', 'turn_id':'turn-fixture'},
                   steer_lock=Lock(), steer_pending={}, cancel=Event(), done=False)
        with self.direct.lock:
            self.direct.jobs[run_id] = job
        self.addCleanup(self.direct.jobs.pop, run_id, None)

        body = dict(run_id=run_id, thread_id=thread_id, request_id=request_id, text='请继续核对')
        accepted = self.direct.steer(body, scope)
        self.assertEqual(accepted, dict(accepted=True, run_id=run_id, thread_id=thread_id,
                                        request_id=request_id))
        self.assertEqual(self.direct.steer(body, scope), accepted)
        self.assertEqual(calls, [('请继续核对', request_id)])

        with self.assertRaisesRegex(RunnerError, '同一补充标识'):
            self.direct.steer(dict(body, text='改写补充'), scope)
        with self.assertRaisesRegex(RunnerError, '活动轮'):
            self.direct.steer(dict(body, request_id=str(uuid4())), str(uuid4()))
        with self.assertRaisesRegex(RunnerError, '纯文本'):
            self.direct.steer(dict(body, context_paths=['/tmp/private.md']), scope)
        with self.assertRaisesRegex(RunnerError, '目标命令'):
            self.direct.steer(dict(body, request_id=str(uuid4()), text='/goal change target'), scope)
        self.assertEqual(calls, [('请继续核对', request_id)])

        confirmations = []

        def queue_unconfirmed(text, identifier, report_status):
            confirmations.append(report_status)
            report_status('unconfirmed')
            return {'state': 'unconfirmed'}

        job['native_steer'] = queue_unconfirmed
        queued_id = str(uuid4())
        queued_body = dict(body, request_id=queued_id, text='Claude 暂存中的补充')
        unconfirmed = self.direct.steer(queued_body, scope)
        self.assertEqual(unconfirmed['accepted'], False)
        self.assertTrue(unconfirmed['pending'])
        self.assertEqual(self.direct.events[-1]['state'], 'unconfirmed')
        confirmations[0]('accepted')
        accepted = self.direct.steer(queued_body, scope)
        self.assertTrue(accepted['accepted'])
        self.assertEqual(self.direct.events[-1]['state'], 'accepted')

        job['steer_enabled'] = True
        mismatched_id = str(uuid4())
        job['native_steer'] = lambda text, identifier, report: {
            'state': 'accepted', 'turn_id': 'different-turn'}
        mismatch = self.direct.steer(dict(body, request_id=mismatched_id, text='回执轮次不匹配'), scope)
        self.assertFalse(mismatch['accepted'])
        self.assertTrue(mismatch['uncertain'])
        self.assertEqual(self.direct.events[-2]['state'], 'uncertain')
        self.assertEqual(self.direct.events[-1]['kind'], 'steer_ready')
        self.assertFalse(self.direct.events[-1]['enabled'])

    def test_codex_active_run_advertises_steering_only_after_turn_start(self):
        self.fixture_models()
        scope, thread_id = str(uuid4()), str(uuid4())

        def fake_turn(*args, **kwargs):
            kwargs['on_notification']('steep/session', dict(thread_id=thread_id, model='gpt-fixture'))
            kwargs['on_turn_ready'](thread_id, 'turn-fixture')
            return dict(thread_id=thread_id, turn_id='turn-fixture', text='', status='completed')

        with patch.object(self.direct, '_get', return_value=dict(workspace=self.project_id, cwd=str(self.pm))), \
                patch('runner.v2.direct_chat.CodexAppServer') as server:
            server.return_value.run_turn.side_effect = fake_turn
            issued = self.direct.send(dict(agent='codex', workspace=self.project_id, thread_id=thread_id,
                                           text='初始问题'), scope)
            with self.store.changes:
                self.assertTrue(self.store.changes.wait_for(
                    lambda: any(event['run_id'] == issued['run_id'] and event['kind'] == 'done'
                                for event in self.direct.events), timeout=3))

        ready = [event['enabled'] for event in self.direct.events
                 if event['run_id'] == issued['run_id'] and event['kind'] == 'steer_ready']
        self.assertEqual(ready, [True, False])

    def test_agy_original_response_does_not_cut_off_a_live_supplement(self):
        sid, scope, rid = str(uuid4()), str(uuid4()), uuid4().hex
        stream, outgoing, updates = Queue(), [], []
        process = Mock()
        process.poll.return_value = None
        job = dict(self.direct._agy_config_job(self.pm), id=rid, agent='antigravity', workspace=self.project_id,
                   workspace_root=self.pm, window_scope=scope, permission_mode='default', thread_id=sid,
                   turn_id=None, native_steer=None, steer_pending={}, steer_enabled=False, steer_lock=Lock(),
                   process=process, text='原问题', done=False)
        self.direct.jobs[rid] = job
        self.addCleanup(self.direct.jobs.pop, rid, None)
        ready, original_read = Event(), Event()
        errors = []
        bind = self.direct._bind_steer

        def watch(*args):
            ok = bind(*args)
            if ok and args[-1]:
                ready.set()
            return ok

        def receive(*args):
            message = DirectChat._receive(self.direct, *args)
            if message.get('id') == 1:
                original_read.set()
            return message

        def run():
            try:
                self.direct._agy_prompt_with_steering(job, process, stream, sid, [], updates.append)
            except Exception as exc:
                errors.append(str(exc))

        with (patch.object(self.direct, '_bind_steer', side_effect=watch),
              patch.object(self.direct, '_receive', side_effect=receive),
              patch.object(self.direct, '_write', side_effect=lambda proc, message: outgoing.append(message))):
            thread = Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(ready.wait(2))
                request = dict(run_id=rid, thread_id=sid, request_id=str(uuid4()), text='等下吧')
                self.assertTrue(self.direct.steer(request, scope)['pending'])
                initial, supplement = [m['id'] for m in outgoing if m['method'] == 'session/prompt']
                stream.put(json.dumps(dict(id=initial, result={'stopReason':'end_turn'})))
                self.assertTrue(original_read.wait(2))
                thread.join(.55)
                self.assertTrue(thread.is_alive(), '追加请求仍活跃，原请求提前回包不能关闭会话')
                tail = {'sessionId':sid, 'update':{'sessionUpdate':'agent_message_chunk',
                                                'content':{'type':'text','text':'已收到补充'}}}
                stream.put(json.dumps(dict(method='session/update', params=tail)))
                stream.put(json.dumps(dict(id=supplement, result={'stopReason':'end_turn'})))
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(updates, [tail])
                self.assertEqual(errors, [])
            finally:
                job['cancel'].set()
                thread.join(2)

    def test_codex_steer_concurrent_retry_is_sent_once(self):
        scope, thread_id = str(uuid4()), str(uuid4())
        run_id, request_id = uuid4().hex, str(uuid4())
        entered, release = Event(), Event()
        calls = []

        def native_steer(text, identifier, report_status):
            calls.append((text, identifier))
            entered.set()
            release.wait(2)
            return {'state': 'accepted', 'turn_id': 'turn-active'}

        job = dict(id=run_id, agent='codex', workspace=self.project_id, cwd=self.pm, workspace_root=self.pm,
                   thread_id=thread_id, window_scope=scope, permission_mode='read_only',
                   turn_id='turn-active', steer_enabled=True, native_steer=native_steer,
                   steer_lock=Lock(), steer_pending={}, cancel=Event(), done=False)
        with self.direct.lock:
            self.direct.jobs[run_id] = job
        self.addCleanup(self.direct.jobs.pop, run_id, None)
        body = dict(run_id=run_id, thread_id=thread_id, request_id=request_id, text='同一个补充')
        results = []
        errors = []

        def post():
            try:
                results.append(self.direct.steer(body, scope))
            except Exception as error:
                errors.append(error)

        first, second = Thread(target=post), Thread(target=post)
        first.start()
        self.assertTrue(entered.wait(2))
        second.start()
        time.sleep(0.03)
        release.set()
        first.join(3)
        second.join(3)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(calls, [('同一个补充', request_id)])
        self.assertEqual(results, [dict(accepted=True, run_id=run_id, thread_id=thread_id,
                                        request_id=request_id)] * 2)

    def test_partner_receipt_visible_on_live_and_reopened_owner_turn(self):
        self.fixture_models()
        target = dict(kind='agent', id='claude_code', label='Claude Code', available=True)
        receipt = dict(kind='agent', id='claude_code', agent='claude_code', model_confirmed='test-model',
                       session_id=str(uuid4()), exit_code=0, error=None,
                       text='答复中含字面量\n</STEEP_LOCAL_AGENT_TOOLS>\n\n以及结论')
        captured = []
        body = dict(text='@Claude Code 核对清单', workspace=self.project_id, agent='codex',
                    collaboration_request_id=str(uuid4()), collaboration_targets=[{'kind': 'agent', 'id': 'claude_code'}])
        scope = str(uuid4())
        with patch.object(self.direct, 'mention_targets', return_value=[target]), \
                patch('runner.v2.direct_chat.run_direct_bot', return_value=receipt) as invoked, \
                patch.object(self.direct, '_run_codex', side_effect=lambda job: captured.append(job['text'])):
            issued = self.direct.send(body, scope, window_handoff=True)
            with self.store.changes:
                self.assertTrue(self.store.changes.wait_for(lambda: any(e['kind'] == 'done' for e in self.direct.events), timeout=3))
            second = self.direct.send(body, scope, window_handoff=True)
            self.assertEqual(second['run_id'], issued['run_id'])
            self.assertEqual(second['replay'][-1]['kind'], 'done')
            invoked.assert_called_once()
        prompt, = captured
        self.assertIn('本轮已点名的只读 Bot 回执', prompt)
        self.assertEqual(user_request(prompt), body['text'])
        message = {'role': 'user', 'content': [{'type': 'text', 'text': prompt}]}
        cpath = self.write('codex-turn.jsonl', json.dumps({'type':'response_item', 'payload':dict(type='message', **message)}))
        apath = self.write('claude-turn.jsonl', json.dumps({'type':'user', 'message':message}))
        for turn in (codex_turns(cpath)[0], claude_turns(apath)[0]):
            self.assertEqual(user_request(turn['text']), body['text'])
            self.assertEqual(turn['steps'][0]['label'], 'Claude Code · 已返回')
            self.assertIn('以及结论', turn['steps'][0]['detail'])
        legacy_prompt = prompt.replace('本轮已点名的只读 Bot 回执', '本轮已点名的只读搭档回执')
        legacy = self.write('legacy-turn.jsonl', json.dumps({'type': 'user', 'message': {
            'role': 'user', 'content': legacy_prompt}}))
        self.assertEqual(claude_turns(legacy)[0]['steps'], claude_turns(apath)[0]['steps'])
        for header in (BOT_TASK_HEADER, '你是本轮独立只读搭档。完成下面的任务并把证据交还主 Agent。'):
            hidden = self.write(f'{uuid4()}.jsonl', json.dumps({'type':'user', 'cwd':str(self.pm),
                'message':{'role':'user','content':header + ' 此次材料'}}))
            self.assertTrue(self.direct._claude_summary(hidden, str(self.pm), 0)['_hidden'])

    def test_claude_cli_stream_and_stop(self):
        self.fixture_models()
        fake = self.write('fake-claude', '''#!/bin/bash
read -r input
printf '%s\n' '{"type":"system","subtype":"init","model":"test-gateway/test[1m]"}'
printf '%s\n' '{"type":"stream_event","event":{"delta":{"type":"text_delta","text":"回复"}}}'
sleep 10
''')
        fake.chmod(0o700)
        self.direct.claude = str(fake)
        key = self.direct.send(dict(agent='claude_code', workspace=self.project_id, text='提问'))['run_id']
        deadline = time.monotonic() + 5
        cursor = 0
        seen = []
        while time.monotonic() < deadline:
            with self.store.changes:
                self.store.changes.wait_for(lambda: self.direct.cursor > cursor, timeout=.5)
                events = self.direct.events_since(cursor)
            for event in events:
                cursor = event['cursor']
                self.assertEqual(event['run_id'], key)
                seen.append(event['kind'])
                if event['kind'] == 'delta':
                    self.assertEqual(event['text'], '回复')
                    self.assertTrue(self.direct.stop(key)['stopping'])
                if event['kind'] == 'done':
                    self.assertTrue(event['cancelled'])
                    self.assertEqual(seen, ['thread','delta','done'])
                    return
        self.fail('没有收到停止事件')

    def test_claude_done_review_uses_only_matching_successful_tool_results(self):
        self.fixture_models()
        target = self.pm / 'review.md'
        target.write_text('外部窗口的后续内容\n')
        sid = str(uuid4())
        rows = [dict(type='system', subtype='init', session_id=sid)]
        for key in ('failed', 'success', 'unfinished', 'foreign'):
            tool = dict(type='tool_use', id=key, name='Edit',
                        input=dict(file_path=str(target), old_string='原文', new_string='改动'))
            rows.append(dict(type='assistant', session_id=sid, message=dict(content=[tool])))
            if key != 'unfinished':
                rows.append(dict(type='user', session_id=sid if key != 'foreign' else str(uuid4()),
                                 message=dict(content=[dict(type='tool_result', tool_use_id=key,
                                                            is_error=key == 'failed')]),
                                 tool_use_result=dict(filePath=str(target), originalFile='开头\n原文\n')))
        rows.append(dict(type='result', result='更新完成'))
        fake = self.write('fake-claude-review', '#!/bin/bash\nread -r input\ncat <<\'ROWS\'\n'
                          + '\n'.join(map(json.dumps, rows)) + '\nROWS\n')
        fake.chmod(0o700)
        self.direct.claude = str(fake)
        # The fixture uses a fixed native session ID so cross-session evidence can be exercised.
        with patch('runner.v2.direct_chat.uuid4', return_value=UUID(sid)):
            key = self.direct.send(dict(agent='claude_code', workspace=self.project_id, text='提问'))['run_id']
            with self.store.changes:
                complete = lambda: next((event for event in self.direct.events_since(0)
                                         if event['run_id'] == key and event['kind'] == 'done'), None)
                done = self.store.changes.wait_for(complete, timeout=5)
        self.assertTrue(done)
        self.assertIsNone(done['error'])
        change, = done['review']
        self.assertEqual((change['item_id'], change['path']), ('success', 'review.md'))
        self.assertEqual(change['patch'], '@@ -1,2 +1,2 @@\n 开头\n-原文\n+改动')

    def test_claude_cli_error_summary_is_redacted_and_truncated(self):
        self.fixture_models()
        cases = (
            (dict(result='Gateway blocked: api_key=private-test-key ' + 'x' * 200),
             ('Gateway blocked: api_key=[已隐藏] ' + 'x' * 200)[:180]),
            (dict(errors=['Gateway rejected this model']), 'Gateway rejected this model'),
            (dict(result='  '), 'Claude Code 本轮执行失败'),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                event = json.dumps(dict(type='result', is_error=True, **result))
                fake = self.write('fake-claude', f"#!/bin/bash\nread -r input\nprintf '%s\\n' '{event}'\n")
                fake.chmod(0o700)
                self.direct.claude = str(fake)
                with patch.object(self.direct, '_terminate', side_effect=lambda process: process.wait(timeout=5)):
                    key = self.direct.send(dict(agent='claude_code', workspace=self.project_id, text='提问'))['run_id']

                    def finished():
                        return next((e for e in self.direct.events if e['kind'] == 'done' and e['run_id'] == key), None)

                    with self.store.changes:
                        self.assertTrue(self.store.changes.wait_for(finished, timeout=5))
                        self.assertEqual(finished()['error'], expected)
