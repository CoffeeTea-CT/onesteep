"""Registered workspace routing, frozen local snapshots and Agent adapter regressions."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import unittest
from unittest.mock import patch

from runner.util import RunnerError
from runner.v2.adapters import AgentTurn, ClaudeCodeRunner, CodexRunner, TurnResult, _isolated
from runner.v2.routing import (FEISHU_SCOPE_HISTORY, FEISHU_SCOPE_MISSING, FEISHU_SCOPE_OTHER,
                               adaptive_route, explicit_overrides, explicit_workspace, route_task)
from runner.v2.workspace_registry import WorkspaceRegistry
from runner.v2.workflows import build_config_snapshot, validate_workflow_definition

DECISION = dict(divergences=['整单发货与逐行处理'], adoption_basis='订单样本存在部分发货',
                final_plan='逐行处理')
RESULT = '已核对，支持按订单行处理。'


def use_local_model_fixture(case, home):
    codex = home / '.codex'
    claude = home / '.claude'
    binaries = home / 'fixture-bin'
    codex.mkdir()
    claude.mkdir()
    binaries.mkdir()
    for name in ('codex', 'claude', 'dsh'):
        executable = binaries / name
        executable.write_text(
            '#!/bin/sh\n'
            'if [ "$#" -eq 1 ] && [ "$1" = --version ]; then\n'
            f'  printf "%s\\n" "{name} fixture"\n'
            '  exit 0\n'
            'fi\n'
            'exit 125\n',
            encoding='utf-8',
        )
        executable.chmod(0o700)
    (codex / 'config.toml').write_text(
        'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n', encoding='utf-8')
    (codex / 'models_cache.json').write_text(json.dumps({'models': [
        dict(slug='gpt-6.2-astra', visibility='list', supported_reasoning_levels=[{'effort': 'high'}]),
        dict(slug='gpt-6.1-sol', visibility='list', supported_reasoning_levels=[{'effort': 'high'}]),
    ]}), encoding='utf-8')
    (claude / 'settings.json').write_text(json.dumps(dict(
        model='test-gateway/deepseek-v4-pro[1m]', effortLevel='high',
        env={'CLAUDE_CODE_MODEL_CAPABILITIES': 'test-gateway/deepseek-v4-pro=effort'},
    )), encoding='utf-8')
    case.enterContext(patch('pathlib.Path.home', return_value=home))
    case.enterContext(patch.dict(os.environ, {
        'PATH': os.pathsep.join((str(binaries), os.environ.get('PATH', os.defpath))),
        'CODEX_HOME': str(codex),
        'STEEP_RUNNER_CODEX': str(binaries / 'codex'),
    }))


class FakeRunner:
    def __init__(self, store, calls, lock, overrides):
        self.store = store
        self.calls = calls
        self.lock = lock
        self.overrides = overrides

    def run(self, turn, observe):
        with self.store.lock:
            node = self.store._node(turn.node_id)
        session = turn.session_id or str(uuid4())
        with self.lock:
            self.calls.append((node['node_key'], turn, session))
        observe(session_id=session, model_confirmed=f'observed-{turn.actor}')
        key = node['node_key']
        if key in self.overrides:
            return self.overrides[key](turn, session)
        output = {
            'plan_owner': 'Owner 方案全文，使用订单级。', 'plan_peer': 'Peer 方案全文，使用订单行级。',
            'decide': json.dumps(DECISION, ensure_ascii=False), 'work': '证据：订单支持多行。',
            'verify': json.dumps(dict(verified=True, summary='核对样本', result_text=RESULT, desensitized=True)),
            'deliver': json.dumps(dict(result_text=RESULT)),
            'mechanical_execution': '逐项核对通过',
            'analysis': json.dumps(dict(verdict='做', five_questions='五问判定表',
                                        baseline='目标基线', reply='需求已取证'), ensure_ascii=False),
            'specs': 'PRD 已成稿并复验，路径：项目/需求PRD.md',
        }[key]
        return TurnResult(output, session)


class BoundTaskRoutingTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        data = self.base / 'data'
        self.registry = WorkspaceRegistry(data / 'workspace', data)
        self.primary = self.bind('客户项目')
        self.other = self.bind('独立项目')
        self.enterContext(patch('runner.v2.local_workflow.discover_agents', return_value=[
            dict(id='codex', available=True, background=True),
            dict(id='claude_code', available=True, background=True),
        ]))

    def bind(self, relative):
        path = self.base / relative
        path.mkdir(parents=True)
        return self.registry.bind(str(path))

    def route(self, text, account='app', **options):
        return route_task(text, account, registry=self.registry, default_workspace=self.primary['id'], **options)

    def test_app_and_feishu_use_bound_project_without_content_dispatch(self):
        message = '出两套产品设计方案并写 PRD，再做 WMS 与自媒体选题'
        for account in ('app', 'bot-fixture'):
            with self.subTest(account=account):
                route = adaptive_route(self.route(message, account), 'auto', message)
                self.assertEqual((route['workspace'], route['workflow_id'], route['chat_mode'], route['directory']),
                                 (self.primary['id'], 'builtin.local', 'direct', self.primary['path']))
                self.assertIsNone(route['start_workflow'])
                self.assertFalse(route['dual_plan'])
                self.assertFalse(route['desensitize_required'])
        with self.assertRaisesRegex(RunnerError, '直接处理'):
            adaptive_route(self.route(message), 'requirements', message)
        with self.assertRaisesRegex(RunnerError, '已绑定'):
            route_task(message, 'app')

    def test_explicit_app_selection_and_owner(self):
        route = self.route(f'另开任务：/workspace {self.other["id"]}\n请用 Claude Code 负责')
        self.assertEqual((route['workspace'], route['owner']), (self.other['id'], 'claude_code'))
        route = self.route(f'{self.other["name"]}：正文', honor_text_overrides=False)
        self.assertEqual(route['workspace'], self.primary['id'])
        self.assertEqual(explicit_overrides('请用 DSH 负责'), dict(owner='dsh', owner_source='feishu_explicit'))
        self.assertEqual(explicit_overrides('要求双方案'), {})

    def test_feishu_rejects_cross_workspace_and_preserves_valid_reply(self):
        for text in (f'{self.other["name"]}：请处理', f'/workspace {self.other["id"]}\n请处理'):
            with self.assertRaisesRegex(RunnerError, FEISHU_SCOPE_OTHER):
                self.route(text, 'bot-fixture')
        with self.assertRaisesRegex(RunnerError, FEISHU_SCOPE_HISTORY):
            self.route('请继续', 'bot-fixture', inherited=self.other['id'])
        route = self.route('请继续', 'bot-fixture', inherited=self.primary['id'])
        self.assertEqual((route['workspace'], route['source']), (self.primary['id'], 'reply_inherited'))
        self.registry.unbind(self.primary['id'])
        with self.assertRaisesRegex(RunnerError, FEISHU_SCOPE_MISSING):
            self.route(f'{self.other["name"]}：请处理', 'bot-fixture')

    def test_detached_unknown_and_duplicate_selectors_reject(self):
        first = self.bind('a/重复标题')
        self.bind('b/重复标题')
        with self.assertRaisesRegex(RunnerError, '名称重复'):
            explicit_workspace('重复标题：正文', self.registry)
        self.assertEqual(self.route(f'/workspace {first["id"]}\n正文')['workspace'], first['id'])
        self.registry.unbind(first['id'])
        for text, error in ((f'/workspace {first["id"]}\n正文', '已解绑'),
                            ('工作区：未知目录\n正文', '已绑定'),
                            ('/workspace', '填写已绑定')):
            with self.assertRaisesRegex(RunnerError, error):
                self.route(text)

    def test_frozen_local_snapshot_and_retired_specialized_definition(self):
        route = self.route('在目录内工作')
        snap = build_config_snapshot(self.registry.root, route['workflow_path'], route)
        self.assertEqual(snap['workflow_sha256'], hashlib.sha256(snap['workflow_yaml'].encode()).hexdigest())
        self.assertEqual(snap['role_configs']['owner']['agent'], route['owner'])
        self.assertEqual(snap['routing']['workspace'], self.primary['id'])
        with self.assertRaisesRegex(RunnerError, '已归档'):
            build_config_snapshot(self.registry.root, 'specialized.yaml', route)

    def test_role_and_execution_safety_remains_validated(self):
        for role in ('independent_plan', 'owner_decide', 'review'):
            with self.subTest(role=role), self.assertRaisesRegex(RunnerError, role):
                validate_workflow_definition({'nodes': [{'id': 'invalid', 'role': role, 'tier': 'execution'}]}, {})
        for invalid, reason in (({'delegation': {'tier': 'execution'}}, 'mechanical_acceptance'),
                                ({'side_effects': True}, 'owner_assigned_only')):
            with self.assertRaisesRegex(RunnerError, reason):
                validate_workflow_definition({'nodes': [{'id': 'work', **invalid}]}, {'execution': {'model': 'x'}})


class AdapterTests(unittest.TestCase):
    def test_claude_non_object_stream_payloads_preserve_result(self):
        runner = ClaudeCodeRunner('claude')
        turn = AgentTurn('测试', Path('/tmp'), 'task', 'node', 'claude_code', 'main',
                         'read_only', {}, Path('/tmp'), 'work', session_id=str(uuid4()))

        def events(command, turn, observe, consume, observe_stderr):
            consume({'type': 'system', 'subtype': 'init', 'model': 'deepseek-v4-pro'})
            consume({'type': 'system', 'message': 'tool progress'})
            consume({'type': 'assistant', 'message': {'content': [
                'progress', {'type': 'tool_use', 'name': 'Read', 'input': 'partial'},
                {'type': 'text', 'text': '草稿'},
            ]}})
            consume({'type': 'result', 'result': '最终稿'})
            return 0

        with patch.object(runner, '_events', side_effect=events):
            result = runner.run(turn, lambda **facts: None)
        self.assertEqual((result.exit_code, result.model_confirmed, result.text),
                         (0, 'deepseek-v4-pro', '最终稿'))

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需在 macOS 验证文件隔离')
    def test_independent_os_sandbox_hides_plans_and_workspace_writes(self):
        import subprocess
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / 'workspace'
            workspace.mkdir()
            data = root / 'data'
            plans = data / 'plans'
            plans.mkdir(parents=True)
            owner_draft = plans / 'plan_owner.md'
            owner_draft.write_text('隔离验证')
            turn = AgentTurn('', workspace, 'task', 'node', 'claude_code', 'main', 'read_only',
                             {}, data, 'personal', independent=True)
            blocked_read = subprocess.run(_isolated(['/bin/cat', str(owner_draft)], turn), capture_output=True)
            self.assertNotEqual(blocked_read.returncode, 0)
            blocked_write = subprocess.run(_isolated(['/usr/bin/touch', str(workspace / 'blocked')], turn),
                                           capture_output=True)
            self.assertNotEqual(blocked_write.returncode, 0)
            self.assertFalse((workspace / 'blocked').exists())

    def test_cli_arguments_keep_sandbox_and_attach_images_on_resume(self):
        policy = {'main': {'model': 'gpt-6.2-sol', 'effort': 'medium'},
                  'execution': {'model': 'gpt-6-luna', 'effort': 'max', 'instructions': '机械执行约束'}}
        turn = AgentTurn('测试', Path('/tmp'), 'task', 'node', 'codex', 'main', 'read_only',
                         policy, Path('/private/tmp/data'), 'personal', image_paths=('/tmp/fixture.png',))
        codex = CodexRunner('codex')
        first = codex.command(turn)
        self.assertIn('read-only', first)
        self.assertIn('service_tier="priority"', first)
        self.assertIn('fast_mode', first)
        independent = codex.command(replace(turn, independent=True))
        self.assertIn('default_permissions="steep_independent"', independent)
        self.assertIn('permissions.steep_independent.network={enabled=false}', independent)
        self.assertTrue(any('"/private/tmp/data/plans"="deny"' in argument for argument in independent))
        self.assertNotIn('-s', independent)
        resume = codex.command(replace(turn, resume=True, session_id='T'))
        self.assertEqual(resume[:3], ['codex', 'exec', 'resume'])
        self.assertIn('sandbox_mode="read-only"', resume)
        self.assertIn('/tmp/fixture.png', resume)
        self.assertIn('developer_instructions="机械执行约束"', codex.command(replace(turn, tier='execution')))
        claude = ClaudeCodeRunner('claude')
        first = claude.command(replace(turn, session_id='S'))
        self.assertIn('--session-id', first)
        self.assertIn('plan', first)
        self.assertIn('--resume', claude.command(replace(turn, session_id='S', resume=True)))
