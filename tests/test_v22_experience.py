"""V2.2 文档边界、公开模型目录及前台 ACP 请求契约。"""
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import unittest
from unittest.mock import Mock, patch
from workspace_fixtures import write_legacy_routing

from runner.util import RunnerError
from runner.v2.direct_chat import DirectChat, agy_turns, context_directories, context_prompt, user_request
from runner.v2.local_models import AGENTS, agy_selection, parse_agy_models
from runner.v2.workspace_files import MAX_DOCUMENT, FileConflict, WorkspaceFiles


class DocumentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'Demo-Workspace'
        self.root.mkdir()
        self.scope = str(uuid4())
        self.notify = Mock()
        self.files = WorkspaceFiles(self.root, self.notify)

    def make(self, path, content='测试'):
        file = self.base / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode())
        return file

    def test_document_round_trip_cas_and_external_change(self):
        frontmatter = '\ufeff---\r\nname: Steep\r\n---\r\n'
        file = self.make('Demo-Workspace/Primary-Project/报告.md', frontmatter + '# 报告\n')
        first = self.files.read('报告.md', cwd='Primary-Project')
        self.assertEqual(first['content'], frontmatter + '# 报告\n')
        self.assertEqual(first['relative_path'], 'Primary-Project/报告.md')
        result = self.files.write(dict(path=str(file), content=frontmatter + '# 新版\n', expected_sha256=first['sha256']))
        self.assertEqual(file.read_bytes(), (frontmatter + '# 新版\n').encode())
        self.notify.assert_called_once_with('file_updated', path=str(file), scope=None)
        with self.assertRaises(FileConflict) as context:
            self.files.write(dict(path=str(file), content='旧版', expected_sha256=first['sha256']))
        self.assertEqual(context.exception.disk['sha256'], result['sha256'])
        self.assertEqual(context.exception.disk['content'], frontmatter + '# 新版\n')

    def test_project_search_uses_current_directory_and_workspace_boundaries(self):
        project = self.root / 'Primary-Project'
        cwd = project / '仓储'
        other_workspace = cwd / '另一工作区'
        private = cwd / 'runner-app-data'
        first = self.make('Demo-Workspace/Primary-Project/仓储/设计/退货.md')
        second = self.make('Demo-Workspace/Primary-Project/仓储/验证/退货.md')
        self.make('Demo-Workspace/Primary-Project/其他项目/退货.md')
        self.make('Demo-Workspace/Primary-Project/仓储/另一工作区/退货.md')
        self.make('Demo-Workspace/Primary-Project/仓储/runner-app-data/退货.md')
        self.make('Demo-Workspace/Primary-Project/仓储/.git/退货.md')
        outside = self.make('outside/退货.md')
        (cwd / '外部退货.md').symlink_to(outside)

        class Registry:
            data_dir = private

            def descendant_boundaries(self, _cwd):
                return [other_workspace]

            def for_path(self, path):
                if path.is_relative_to(other_workspace):
                    return {'path': str(other_workspace)}
                if path.is_relative_to(project):
                    return {'path': str(project)}
                return None

        files = WorkspaceFiles(self.root, registry=Registry())
        matches = files.search_project(cwd, project, '退货')
        self.assertEqual({(item['relative'], item['path']) for item in matches},
                         {('设计/退货.md', str(first)), ('验证/退货.md', str(second))})
        self.assertEqual(files.search_project(cwd, project, '设计/退货'), matches[:1])
        self.assertEqual(files.search_project(outside.parent, project, '退货'), [])
        picked = dict(path=str(first), kind='file', project_workspace='pm', project_identity=matches[0]['identity'])
        scope = dict(project_cwd=cwd, workspace_root=project, workspace='pm')
        self.assertEqual(files.context([picked], **scope), [(first, 'file')])
        with self.assertRaisesRegex(RunnerError, '当前会话目录'):
            files.context([picked], **dict(scope, project_cwd=second.parent))
        first.rename(first.with_suffix('.bak'))
        first.write_text('同路径的新文件')
        with self.assertRaisesRegex(RunnerError, '替换'):
            files.context([picked], **scope)
        first.unlink()
        first.symlink_to(other_workspace / first.name)
        with self.assertRaisesRegex(RunnerError, '替换'):
            files.context([picked], **scope)

    def test_restored_path_checks_existing_window_permission(self):
        allowed = self.make('Demo-Workspace/报告.md')
        external = self.make('outside/蓝图.md')
        missing = external.with_name('移动后找不到.md')
        paths = [{'path': str(path), 'kind': 'file'} for path in [allowed, external, missing]]
        self.files.authorize(self.scope, [str(external)])
        first = self.files.validate_context(paths, self.scope)
        second = self.files.validate_context(paths, str(uuid4()))
        self.assertEqual(first[:2], [None, None])
        self.assertIn('不存在', first[2])
        self.assertIsNone(second[0])
        self.assertIn('Finder', second[1])

    def test_relative_markdown_reference_resolves_only_one_visible_workspace_match(self):
        project = self.root / 'Primary-Project'
        project.mkdir()
        filename = 'WMS-8.2.3 接口映射清单.md'
        intended = self.make('Demo-Workspace/Primary-Project/projects/DemoProject/PRD-附件/' + filename,
                             '目标附件')
        hidden = self.make('Demo-Workspace/Primary-Project/.private/' + filename, '隐藏副本')
        nested_workspace = project / 'nested-workspace'
        nested_workspace.mkdir()
        self.make('Demo-Workspace/Primary-Project/nested-workspace/' + filename, '嵌套工作区副本')
        private_root = project / 'runner-private'
        private_root.mkdir()
        private_file = private_root / filename
        private_file.write_text('App 私有副本', encoding='utf-8')
        symlink_target = self.base / 'outside'
        symlink_target.mkdir()
        (symlink_target / filename).write_text('符号链接副本', encoding='utf-8')
        (project / 'alias').symlink_to(symlink_target, target_is_directory=True)

        class Registry:
            data_dir = private_root

            def for_path(registry_self, path):
                path = Path(path)
                if path.is_relative_to(nested_workspace):
                    return {'path': str(nested_workspace)}
                if path.is_relative_to(project):
                    return {'path': str(project)}
                return None

            def descendant_boundaries(registry_self, cwd):
                return [nested_workspace] if Path(cwd) == project else []

        scoped_files = WorkspaceFiles(self.root, registry=Registry())
        result = scoped_files.read(filename, cwd=str(project))
        self.assertEqual(Path(result['path']), intended.resolve())
        self.assertEqual(result['content'], '目标附件')

        def inaccessible(*args, **kwargs):
            kwargs['onerror'](PermissionError('fixture'))
            return iter(())

        with patch('runner.v2.workspace_files.os.walk', side_effect=inaccessible):
            with self.assertRaisesRegex(RunnerError, '无法检查的目录'):
                scoped_files.read(filename, cwd=str(project))

        duplicate = self.make('Demo-Workspace/Primary-Project/other/' + filename, '可见副本')
        with self.assertRaisesRegex(RunnerError, '多个同名文件'):
            scoped_files.read(filename, cwd=str(project))
        exact = project / filename
        exact.write_text('cwd exact', encoding='utf-8')
        self.assertEqual(scoped_files.read(filename, cwd=str(project))['content'], 'cwd exact')
        exact.unlink()
        self.assertEqual(scoped_files.read('projects/DemoProject/PRD-附件/' + filename,
                                           cwd=str(project))['path'], str(intended.resolve()))
        with self.assertRaisesRegex(RunnerError, '找不到 Markdown 文件'):
            scoped_files.read('missing/' + filename, cwd=str(project))
        with self.assertRaisesRegex(RunnerError, '找不到 Markdown 文件'):
            scoped_files.read('./' + filename, cwd=str(project))

        external_directory = self.base / 'Downloads'
        external_directory.mkdir()
        external = external_directory / 'other.md'
        external.write_text('外部文件', encoding='utf-8')
        scope = str(uuid4())
        scoped_files.authorize(scope, [str(external_directory)])
        with self.assertRaisesRegex(RunnerError, '找不到 Markdown 文件'):
            scoped_files.read(filename, scope, str(external_directory))
        self.assertTrue(hidden.is_file())
        self.assertTrue(private_file.is_file())
        self.assertTrue(duplicate.is_file())

    def test_agent_references_use_exact_entries_and_folders_open_in_finder(self):
        workflow = self.make('Demo-Workspace/.agent/workflows/10-mock-review.md', 'workflow')
        skill = self.make('Demo-Workspace/.agent/skills/prd-mock-review/SKILL.md', 'skill')
        role = self.make('Demo-Workspace/.agent/roles/产品决策角色/角色提示词.md', 'role').parent
        self.assertEqual(self.files.read('workflows/10-mock-review.md')['path'], str(workflow))
        self.assertEqual(self.files.read('skills/prd-mock-review')['path'], str(skill))
        exact = self.make('Demo-Workspace/workflows/10-mock-review.md', 'exact')
        self.assertEqual(self.files.read('workflows/10-mock-review.md')['path'], str(exact))
        self.assertEqual(self.files.read('.agent/roles/产品决策角色'),
                         dict(kind='directory', path=str(role)))
        with patch('runner.v2.workspace_files.subprocess.run') as launch:
            launch.return_value.returncode = 0
            self.assertEqual(self.files.open(dict(path=str(role), mode='directory')), {'opened': True})
            self.assertEqual(launch.call_args.args[0], ['/usr/bin/open', str(role)])
            with self.assertRaises(RunnerError):
                self.files.open(dict(path=str(self.base), mode='directory'))
            self.assertEqual(launch.call_count, 1)

    def test_scope_and_sensitive_paths(self):
        ext = self.make('Downloads/原始文档.markdown')
        for path in ('.agent/private/readme.md', 'runner-sync/status.txt', '.env.local.txt', 'credentials.json'):
            denied = self.make(f'Demo-Workspace/{path}')
            with self.assertRaises(RunnerError):
                self.files.read(str(denied))
        alias = self.root / 'alias.md'
        alias.symlink_to(ext)
        with self.assertRaises(RunnerError):
            self.files.read(str(alias))
        self.files.authorize(self.scope, [str(ext.parent)])
        self.assertEqual(self.files.read(ext.as_uri(), self.scope)['content'], '测试')
        with self.assertRaises(RunnerError):
            self.files.read(str(ext), str(uuid4()))
        paths = self.files.context([dict(path=str(ext), kind='file'), dict(path=str(ext.parent), kind='dir')], self.scope)
        self.assertEqual(context_directories(paths, self.root), [str(ext.parent)])
        self.assertEqual(user_request(context_prompt('本轮问题', paths)), '本轮问题')
        with self.assertRaises(RunnerError):
            self.files.context([dict(path=str(ext), kind='dir')], self.scope)

    def test_code_and_other_utf8_preview(self):
        for name, count in [('Save Hook.tsx', 315), ('transfer_order.go', 124)]:
            content = '\n'.join('行 ' + str(n) for n in range(1, count + 1))
            file = self.make(f'Demo-Workspace/Primary-Project/{name}', content)
            result = self.files.read(file.as_uri())
            self.assertTrue(result['editable'])
            self.assertEqual(result['content'].splitlines()[count - 1], f'行 {count}')
            self.assertEqual(self.files.read(name, cwd='Primary-Project')['content'], content)
        unknown = self.make('Demo-Workspace/Makefile', '目标：整理')
        result = self.files.read(str(unknown))
        self.assertEqual(result['content'], '目标：整理')
        self.assertFalse(result['editable'])
        with self.assertRaises(RunnerError):
            self.files.write(dict(path=str(unknown), content='変更', expected_sha256=result['sha256']))
        for data in (b'zero\0byte', b'\xff', b'a' * (MAX_DOCUMENT + 1)):
            unknown.write_bytes(data)
            with self.assertRaises(RunnerError):
                self.files.read(str(unknown))


class AntigravityTests(unittest.TestCase):
    def test_model_families(self):
        rows = parse_agy_models('\x1b[2KGemini models:\n'
                                'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
                                'gemini-4-neon-low\tGemini 4 Neon (Low)\n'
                                'gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n')
        self.assertEqual(rows[0]['label'], 'Gemini 4 Neon')
        self.assertEqual(rows[0]['efforts'], ['low', 'xhigh'])
        self.assertEqual(rows[0]['model_ids']['xhigh'], 'gemini-4-neon-xhigh')
        self.assertEqual(rows[1]['id'], 'gpt-oss-120b-medium')
        self.assertEqual(rows[1]['efforts'], [])
        self.assertEqual(agy_selection('claude-opus-5-5-medium'), ('claude-opus-5-5', 'medium'))
        self.assertNotIn('antigravity', AGENTS)

    def test_scoped_local_index_and_transcript_without_acp(self):
        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            root = home / 'Mobile Documents'
            cwd = root / 'Primary-Project'
            cwd.mkdir(parents=True)
            sid = str(uuid4())
            path = home / '.gemini/antigravity/brain' / sid / '.system_generated/logs/transcript.jsonl'
            path.parent.mkdir(parents=True)
            messages = [
                dict(type='USER_INPUT', content='<SYSTEM_MESSAGE>不展示</SYSTEM_MESSAGE>\n'
                     '<CONTEXT_SUMMARY>不展示</CONTEXT_SUMMARY>\n<USER_REQUEST>测试原话</USER_REQUEST>'),
                dict(type='PLANNER_RESPONSE', source='MODEL', model='gemini-4-neon-xhigh', content='回答'),
            ]
            path.write_text('\n'.join(map(json.dumps, messages)))
            client = DirectChat(Mock(workspace=root, data_dir=home / 'data'), home=home)
            project_id = client.registry.bind(str(cwd))['id']
            db_path = home / '.gemini/antigravity/conversation_summaries.db'
            db = sqlite3.connect(db_path)
            try:
                db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, '
                           'workspace_uris TEXT, last_modified_time TEXT)')
                db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?)',
                           (sid, '测试标题', json.dumps([cwd.as_uri()]), '2026-11-27 10:30:00+00:00'))
                db.commit()
            finally:
                db.close()
            with patch.object(client, '_agy_start', side_effect=AssertionError('列表不能启动 ACP')), \
                 patch.object(client, '_internal', return_value=set()), \
                 patch.object(client, '_codex_rows', return_value=[]), \
                 patch.object(client, '_claude_rows', return_value=[]), \
                 patch.object(client, '_dsh_rows', return_value=[]):
                for _ in range(3):
                    row, = client.threads(project_id)
                    self.assertEqual((row['id'], row['title']), (sid, '测试标题'))
                self.assertEqual(client._get('antigravity', sid)['id'], sid)
            self.assertEqual(row['cwd'], str(cwd))
            self.assertEqual(row['workspace'], project_id)
            turn, = agy_turns(path)
            self.assertEqual((turn['text'], turn['reply'], turn['effort']), ('测试原话', '回答', 'xhigh'))

    def test_acp_mount_and_prompt(self):
        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            root = home / 'workspace'
            root.mkdir()
            direct = DirectChat(Mock(workspace=root, data_dir=home / 'data'), home=home)
            sid = str(uuid4())
            job = direct._agy_config_job(root)
            job.update(id='run', agent='antigravity', workspace='core', thread_id=None, directories=['/some/folder'],
                       files=[], model='gemini-4-neon', effort='high', agy_model='gemini-4-neon-high', text='原话')

            def reply(job, process, stream, method, params, on_update=None, **kwargs):
                if method == 'session/new':
                    return {'sessionId': sid}
                if method == 'session/prompt':
                    on_update(dict(sessionId=sid, update=dict(sessionUpdate='agent_message_chunk',
                                                               content=dict(type='text', text='回复'))))
                return {}

            with patch.object(direct, '_spawn', return_value=(Mock(), Mock())) as spawn, patch.object(
                direct, '_agy_rpc', side_effect=reply
            ) as rpc, patch.object(direct, '_emit') as emit:
                direct.agy = '/fixture/agy'
                direct._run_agy(job)
            self.assertEqual(spawn.call_args.args[1], ['/fixture/agy', 'acp', '--app-data-dir', 'antigravity', '--add-dir', '/some/folder'])
            calls = {call.args[3]: call.args[4] for call in rpc.call_args_list}
            self.assertEqual(calls['session/new']['additionalDirectories'], ['/some/folder'])
            self.assertEqual(calls['session/set_model'], dict(sessionId=sid, modelId='gemini-4-neon-high'))
            self.assertEqual(calls['session/prompt']['prompt'], [dict(type='text', text='原话')])
            self.assertEqual(emit.call_args.kwargs['text'], '回复')

            cli_sid = '22222222-2222-4222-8222-222222222222'
            (home / '.gemini/antigravity-cli/brain' / cli_sid).mkdir(parents=True)
            self.assertEqual(direct._agy_app_data_dir(cli_sid), 'antigravity-cli')
            self.assertEqual(direct._agy_app_data_dir('33333333-3333-4333-8333-333333333333'), 'antigravity')

    def test_acp_same_session_steering_uses_prompt_rpc_and_native_transcript_ack(self):
        from threading import Condition, Event, Lock, Thread
        from time import monotonic, sleep
        from queue import Empty, Queue

        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            root = home / 'workspace'
            pm = root / 'Primary-Project'
            pm.mkdir(parents=True)
            legacy = {'accounts': {'work': 'pm'}, 'workspaces': {
                'pm': {'directory': 'Primary-Project'}, 'core': {'directory': '.'}}}
            store = Mock(workspace=root, data_dir=home / 'data')
            store.changes = Condition()
            direct = DirectChat(store, home=home)
            project_id = direct.registry.bind(str(pm))['id']
            sid, scope, run_id = str(uuid4()), str(uuid4()), uuid4().hex
            process, stream = Mock(), object()
            process.poll.return_value = None
            job = direct._agy_config_job(pm)
            job.update(id=run_id, agent='antigravity', workspace=project_id, workspace_root=pm, cwd=pm,
                       thread_id=None, window_scope=scope, permission_mode='default',
                       model='follow_client', effort=None, agy_model='follow_client', text='原始问题',
                       files=[], directories=[], process=process, turn_id=None, steer_enabled=False,
                       steer_lock=Lock(), native_steer=None, steer_pending={})
            with direct.lock:
                direct.jobs[run_id] = job

            prompt_written, steer_written, ready, accepted = (Event() for _ in range(4))
            incoming, outgoing = Queue(), []
            transcript = home / '.gemini/antigravity-cli/brain' / sid / '.system_generated/logs/transcript.jsonl'

            def rpc(_job, _process, _stream, method, _params, _on_update=None, **_kwargs):
                return {'sessionId': sid} if method == 'session/new' else {}

            def write(_process, message):
                outgoing.append(message)
                if message.get('method') == 'session/prompt' and not prompt_written.is_set():
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    transcript.write_text(json.dumps(dict(type='USER_INPUT', source='USER_EXPLICIT',
                                                          content='原始问题', step_index=0)) + '\n')
                    prompt_written.set()
                elif message.get('method') == 'session/prompt':
                    steer_written.set()

            def receive(_job, _stream):
                try:
                    return incoming.get(timeout=.03)
                except Empty:
                    return {}

            original_emit = direct._emit

            def observe_emit(event_job, kind, **payload):
                original_emit(event_job, kind, **payload)
                if kind == 'steer_ready' and payload.get('enabled'):
                    ready.set()
                elif kind == 'steer_status' and payload.get('state') == 'accepted':
                    accepted.set()

            def wait_status(request_id, state):
                deadline = monotonic() + 3
                while monotonic() < deadline:
                    if any(event['kind'] == 'steer_status' and event.get('request_id') == request_id
                           and event.get('state') == state for event in direct.events):
                        return True
                    sleep(.01)
                return False

            failures = []

            def run():
                try:
                    direct._run_agy(job)
                except Exception as exc:
                    failures.append(exc)

            try:
                with patch.object(direct, '_agy_start', return_value=(process, stream)), \
                     patch.object(direct, '_agy_rpc', side_effect=rpc), \
                     patch.object(direct, '_write', side_effect=write), \
                     patch.object(direct, '_receive', side_effect=receive), \
                     patch.object(direct, '_emit', side_effect=observe_emit):
                    worker = Thread(target=run)
                    worker.start()
                    self.assertTrue(ready.wait(3),
                                    f'原 prompt 写入后应立即开放插话: events={direct.events} failures={failures} job={job}')
                    body = dict(run_id=run_id, thread_id=sid, request_id=str(uuid4()), text='补充句')
                    receipt = direct.steer(body, scope)
                    self.assertFalse(receipt['accepted'])
                    self.assertTrue(receipt['pending'])
                    self.assertTrue(steer_written.wait(2))
                    with transcript.open('a') as log:
                        log.write(json.dumps(dict(type='USER_INPUT', source='USER_EXPLICIT',
                                                  content='补充句', step_index=1)) + '\n')
                    self.assertTrue(accepted.wait(3), '新 transcript USER_INPUT 应确认补充')
                    first_steer_prompt = [m for m in outgoing if m.get('method') == 'session/prompt'][1]
                    incoming.put(dict(jsonrpc='2.0', id=first_steer_prompt['id'],
                                      result={'stopReason': 'end_turn'}))

                    rejected_id = str(uuid4())
                    steer_written.clear()
                    rejected_receipt = direct.steer(dict(run_id=run_id, thread_id=sid,
                                                          request_id=rejected_id, text='拒绝回执补充'), scope)
                    self.assertTrue(rejected_receipt['pending'])
                    self.assertTrue(steer_written.wait(2))
                    rejected_prompt = [m for m in outgoing if m.get('method') == 'session/prompt'][-1]
                    incoming.put(dict(jsonrpc='2.0', id=rejected_prompt['id'],
                                      error={'code': -32600, 'message': 'rejected'}))
                    self.assertTrue(wait_status(rejected_id, 'rejected'))

                    empty_id = str(uuid4())
                    steer_written.clear()
                    empty_receipt = direct.steer(dict(run_id=run_id, thread_id=sid,
                                                       request_id=empty_id, text='空回执补充'), scope)
                    self.assertTrue(empty_receipt['pending'])
                    self.assertTrue(steer_written.wait(2))
                    empty_prompt = [m for m in outgoing if m.get('method') == 'session/prompt'][-1]
                    incoming.put(dict(jsonrpc='2.0', id=empty_prompt['id'], result={}))

                    original_prompt = next(m for m in outgoing if m.get('method') == 'session/prompt')
                    incoming.put(dict(jsonrpc='2.0', id=original_prompt['id'],
                                      result={'stopReason': 'end_turn'}))
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(failures, [])

                    prompts = [m for m in outgoing if m.get('method') == 'session/prompt']
                    self.assertEqual(len(prompts), 4)
                    self.assertEqual([m['params']['sessionId'] for m in prompts], [sid] * 4)
                    self.assertEqual(len({m['id'] for m in prompts}), 4)
                    states = [e['enabled'] for e in direct.events if e['kind'] == 'steer_ready']
                    self.assertEqual(states, [True, False])
                    for request_id, expected in ((body['request_id'], 'accepted'),
                                                 (rejected_id, 'rejected'), (empty_id, 'uncertain')):
                        self.assertEqual([event['state'] for event in direct.events
                                          if event['kind'] == 'steer_status'
                                          and event.get('request_id') == request_id], ['unconfirmed', expected])
                    with self.assertRaises(RunnerError):
                        direct.steer(dict(run_id=run_id, thread_id=sid, request_id=str(uuid4()),
                                          text='晚到的补充'), scope)
            finally:
                with direct.lock:
                    direct.jobs.pop(run_id, None)
                direct.close()

    def test_acp_cancelled_steering_result_is_uncertain_not_accepted(self):
        from threading import Condition, Event, Lock, Thread
        from time import monotonic, sleep
        from queue import Empty, Queue

        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            root = home / 'workspace'
            pm = root / 'Primary-Project'
            pm.mkdir(parents=True)
            legacy = {'accounts': {'work': 'pm'}, 'workspaces': {
                'pm': {'directory': 'Primary-Project'}, 'core': {'directory': '.'}}}
            store = Mock(workspace=root, data_dir=home / 'data')
            store.changes = Condition()
            direct = DirectChat(store, home=home)
            project_id = direct.registry.bind(str(pm))['id']
            sid, scope, run_id = str(uuid4()), str(uuid4()), uuid4().hex
            process, stream = Mock(), object()
            process.poll.return_value = None
            job = direct._agy_config_job(pm)
            job.update(id=run_id, agent='antigravity', workspace=project_id, workspace_root=pm, cwd=pm,
                       thread_id=None, window_scope=scope, permission_mode='default',
                       model='follow_client', effort=None, agy_model='follow_client', text='原始问题',
                       files=[], directories=[], process=process, turn_id=None, steer_enabled=False,
                       steer_lock=Lock(), native_steer=None, steer_pending={})
            with direct.lock:
                direct.jobs[run_id] = job
            ready, steer_written = Event(), Event()
            incoming, outgoing = Queue(), []
            transcript = home / '.gemini/antigravity-cli/brain' / sid / '.system_generated/logs/transcript.jsonl'

            def rpc(_job, _process, _stream, method, _params, _on_update=None, **_kwargs):
                return {'sessionId': sid} if method == 'session/new' else {}

            def write(_process, message):
                outgoing.append(message)
                if message.get('method') == 'session/prompt' and len(outgoing) == 1:
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    transcript.write_text(json.dumps(dict(type='USER_INPUT', source='USER_EXPLICIT',
                                                          content='原始问题', step_index=0)) + '\n')
                elif message.get('method') == 'session/prompt':
                    steer_written.set()

            def receive(_job, _stream):
                try:
                    return incoming.get(timeout=.03)
                except Empty:
                    return {}

            original_emit = direct._emit

            def observe_emit(event_job, kind, **payload):
                original_emit(event_job, kind, **payload)
                if kind == 'steer_ready' and payload.get('enabled'):
                    ready.set()

            failures = []

            def run():
                try:
                    direct._run_agy(job)
                except Exception as exc:
                    failures.append(exc)

            worker = None
            try:
                with patch.object(direct, '_agy_start', return_value=(process, stream)), \
                     patch.object(direct, '_agy_rpc', side_effect=rpc), \
                     patch.object(direct, '_write', side_effect=write), \
                     patch.object(direct, '_receive', side_effect=receive), \
                     patch.object(direct, '_emit', side_effect=observe_emit):
                    worker = Thread(target=run)
                    worker.start()
                    self.assertTrue(ready.wait(3))
                    request_id = str(uuid4())
                    receipt = direct.steer(dict(run_id=run_id, thread_id=sid,
                                                request_id=request_id, text='已取消补充'), scope)
                    self.assertTrue(receipt['pending'])
                    self.assertTrue(steer_written.wait(2))
                    prompts = [m for m in outgoing if m.get('method') == 'session/prompt']
                    incoming.put(dict(jsonrpc='2.0', id=prompts[1]['id'],
                                      result={'stopReason': 'cancelled'}))
                    incoming.put(dict(jsonrpc='2.0', id=prompts[0]['id'],
                                      result={'stopReason': 'end_turn'}))
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(failures, [])
                    states = [e['state'] for e in direct.events if e['kind'] == 'steer_status'
                              and e.get('request_id') == request_id]
                    self.assertEqual(states, ['unconfirmed', 'uncertain'])
                    self.assertNotIn('accepted', states)
            finally:
                if worker and worker.is_alive():
                    job['cancel'].set()
                    worker.join(2)
                with direct.lock:
                    direct.jobs.pop(run_id, None)
                direct.close()

    def test_acp_stop_sends_cancel_notification(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            direct = DirectChat(Mock(workspace=root, data_dir=root / 'data'), home=root)
            sid = str(uuid4())
            process = Mock()
            process.poll.return_value = None
            job = direct._agy_config_job(root)
            job.update(id='cancel', thread_id=sid, directories=[], files=[], agent='antigravity',
                       workspace='core', model='gemini-4-neon', agy_model='gemini-4-neon-low', effort='low', text='取消')

            def reply(job, process, stream, method, params, on_update=None, **kwargs):
                if method == 'session/prompt':
                    job['cancel'].set()
                return {}

            with patch.object(direct, '_agy_start', return_value=(process, Mock())), patch.object(
                direct, '_agy_rpc', side_effect=reply
            ), patch.object(direct, '_emit'), patch.object(direct, '_write') as write:
                direct._run_agy(job)
            write.assert_called_once_with(process, dict(jsonrpc='2.0', method='session/cancel',
                                                       params=dict(sessionId=sid)))
            process.stdin.close.assert_called_once()
