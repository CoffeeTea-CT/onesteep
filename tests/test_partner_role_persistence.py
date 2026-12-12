"""Role validation, CLI delegation and isolated partner turn behavior."""
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zlib import compress, crc32

from runner import RunnerError
from runner.collaboration_matrix import partner_roles_for, validate_partner_role_id, validate_partner_roles
from runner.v2.adapters import ClaudeCodeRunner, CodexRunner, TurnResult, _isolated
from runner.v2.collab_mentions import mention_context, mention_targets
from runner.v2.ct_cli import main
from runner.v2.dsh_runtime import DshRunner
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_collaboration import collaboration_snapshot
from runner.v2.workspace_registry import WorkspaceRegistry


def _avatar(width=1, *, samples=None, extra=b''):
    def chunk(kind, data):
        return pack('>I', len(data)) + kind + data + pack('>I', crc32(kind + data))

    pixels = bytes(1 + 4 * width) if samples is None else samples
    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', pack('>IIBBBBB', width, 1, 8, 6, 0, 0, 0))
           + (chunk(b'iCCP', extra) if extra else b'') + chunk(b'IDAT', compress(pixels)) + chunk(b'IEND', b''))
    return 'data:image/png;base64,' + b64encode(png).decode('ascii')


class PartnerRolePersistenceTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory(prefix='steep-role-directory-'))).resolve()
        self.root = base / 'workspace'
        self.root.mkdir()
        self.home = base / 'test-home'
        self.home.mkdir()
        self.data = base / 'runner-data'
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'TMPDIR': str(base),
                                                 'CODEX_HOME': str(base / 'test-codex')}, clear=True))
        self.registry = WorkspaceRegistry(self.root, self.data)

    def save_roles(self, settings, default_role=None):
        previous = library_settings(self.registry)
        settings.update(default_owner=None, owners={})
        if default_role:
            settings['default_roles'] = {'execution': default_role}
        return save_library(self.registry, settings, previous['revision'])

    def test_names_ids_kind_and_explicit_zero(self):
        self.assertEqual(validate_partner_roles({}), {})
        self.assertEqual(partner_roles_for({'partner_roles': {}}), {})
        for invalid in ('owner', 'default', 'constructor', 'prototype', '__proto__', 'A', '研发', 'a'*33):
            with self.subTest(invalid=invalid), self.assertRaises(RunnerError):
                validate_partner_role_id(invalid)
        for name in ('', ' ', 'x'*65, 'a\nb', 'a\x9fb'):
            with self.subTest(name=name), self.assertRaises(RunnerError):
                validate_partner_roles({'a': {'name': name, 'kind': 'execution'}})
        with self.assertRaisesRegex(RunnerError, '不能更改'):
            validate_partner_roles({'peer': {'name': '仍是 Peer', 'kind': 'execution'}})
        self.assertEqual(validate_partner_roles({'peer': {'name': '复核', 'kind': 'peer'}})['peer']['name'], '复核')

    def test_avatar_validation_checks_pixels_and_removes_ancillary_data(self):
        profile = dict(name='复核', kind='peer', purpose='  核对事实  ', deliverable='差异清单')
        accepted = validate_partner_roles({'peer': dict(profile, avatar=_avatar(extra=b'private comment'))})['peer']
        self.assertEqual(accepted, dict(profile, purpose='核对事实', avatar=_avatar()))
        exaggerated = 'data:image/png;base64,' + 'A' * 45000
        for invalid in ('https://example.invalid/image.png', 'data:image/svg+xml;base64,PHN2Zz4=',
                        'data:image/png;base64,eA==', _avatar(129), _avatar(samples=b'\x05\0\0\0\0'),
                        _avatar(samples=bytes(10000)), exaggerated, _avatar()[:-5] + 'AAAA='):
            with self.subTest(avatar=invalid[:60]), self.assertRaisesRegex(RunnerError, '有效 PNG'):
                validate_partner_roles({'peer': dict(profile, avatar=invalid)})

    def test_role_first_workspace_cli_and_mentions_share_bindings_without_exposing_avatar_to_model(self):
        folder = self.root / 'Project'
        self.registry.bind(str(folder), create=True)
        project = self.registry.for_path(folder)
        target = dict(agent='codex', model='gpt-shared', effort='high', fast_mode=False, trigger='')
        roles = dict(version=1, default_owner=None, owners={},
                     partner_roles={'execution': dict(name='核对', kind='execution', purpose='核对事实',
                                                      deliverable='差异清单', avatar=_avatar())},
                     role_defaults={'execution': target})
        self.save_roles(roles, default_role='execution')
        available = [{'id': 'codex', 'available': True}]
        ui_role = mention_targets(roles, 'dsh', available)[1]
        self.assertEqual((ui_role['available'], ui_role['avatar'], ui_role['purpose']), (True, _avatar(), '核对事实'))
        self.assertNotIn('data:image', mention_context('@role:execution 核对订单', [ui_role]))
        self.assertNotIn('data:image', collaboration_snapshot(roles))
        prefix = ['--data-dir', str(self.data), '--workspace-root', str(self.root)]
        scope = ['--workspace', project['id']]
        output = StringIO()
        with (redirect_stdout(output), patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.adapters.CodexRunner.run', return_value=TurnResult(text='完成')) as run):
            self.assertEqual(main([*prefix, 'agents', *scope]), 0)
            self.assertNotIn('data:image', output.getvalue())
            self.assertEqual(main([*prefix, 'delegate', *scope, '--role', 'execution', '--prompt', '核对订单']), 0)
            self.assertEqual(main([*prefix, 'exec', *scope, '核对订单']), 0)
            for call in run.call_args_list:
                turn = call.args[0]
                self.assertEqual((turn.model, turn.cwd, turn.sandbox), ('gpt-shared', folder, 'danger_full_access'))
                self.assertIn('核对事实', turn.prompt)
                self.assertIn('具体动作和交付由本轮任务', turn.prompt)
                self.assertNotIn('差异清单', turn.prompt)
                self.assertNotIn('data:image', turn.prompt)

    def test_delegate_mode_changes_this_turn_without_changing_role_or_authorization(self):
        folder = self.root / 'project'
        entry = self.registry.bind(str(folder), create=True)
        target = dict(agent='codex', trigger='', model='gpt-fixture', effort='high', fast_mode=False)
        roles = dict(version=1, default_owner='codex', owners={}, partner_roles={
            'read': dict(name='材料复核', kind='execution', purpose='核对记录', deliverable='旧交付物'),
            'challenge': dict(name='方案复核', kind='peer'),
        }, role_defaults=dict(read=target, challenge=target))
        self.save_roles(roles)
        base = ['--data-dir', str(self.data), '--workspace-root', str(self.root), 'delegate',
                '--workspace', entry['id'], '--prompt', '本轮交付风险清单']
        calls = []

        def reply(turn, _observe):
            if turn.delegation_mode == 'brief':
                self.assertEqual(list(turn.cwd.iterdir()), [])
            calls.append(turn)
            return TurnResult(text='完成')

        output, error = StringIO(), StringIO()
        with (redirect_stdout(output), redirect_stderr(error),
              patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.adapters.CodexRunner.run', side_effect=reply) as run):
            self.assertEqual(main([*base, '--agent', 'codex', '--mode', 'brief']), 2)
            self.assertEqual(main([*base, '--tier', 'execution', '--role', 'read', '--mode', 'brief']), 2)
            for mode in ('brief', 'workspace-read'):
                self.assertEqual(main([*base, '--role', 'read', '--mode', mode, '--write']), 2)
            run.assert_not_called()
            self.assertEqual(main([*base, '--role', 'read', '--mode', 'brief']), 0)
            self.assertEqual(main([*base, '--role', 'challenge', '--mode', 'workspace-read']), 0)
            self.assertEqual(main([*base, '--role', 'challenge']), 0)

        brief, read, legacy = calls
        self.assertEqual((brief.delegation_mode, brief.independent, brief.sandbox), ('brief', True, 'read_only'))
        self.assertFalse(brief.cwd.is_relative_to(folder))
        self.assertFalse(brief.cwd.exists())
        self.assertIn('本轮交付风险清单', brief.prompt)
        self.assertIn('核对记录', brief.prompt)
        self.assertNotIn('旧交付物', brief.prompt)
        self.assertEqual((read.delegation_mode, read.independent, read.sandbox, read.cwd),
                         ('workspace-read', False, 'read_only', folder))
        self.assertIsNone(legacy.delegation_mode)
        self.assertTrue(legacy.independent)
        brief_receipt, read_receipt, legacy_receipt = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual((brief_receipt['role_kind'], brief_receipt['mode'], brief_receipt['isolation']),
                         ('execution', 'brief', 'brief_only'))
        self.assertEqual((read_receipt['role_kind'], read_receipt['mode']), ('peer', 'workspace-read'))
        self.assertNotIn('mode', legacy_receipt)

    def test_brief_disables_tools_and_workspace_read_keeps_native_permissions(self):
        from dataclasses import replace
        from runner.v2.adapters import AgentTurn

        folder, scratch = self.root / 'project', self.root.parent / 'temporary-materials'
        folder.mkdir()
        scratch.mkdir()
        read = AgentTurn('任务', folder, 'task', 'node', 'codex', 'execution', 'read_only', {}, self.data, 'local',
                         workspace_root=folder, subagent_role='execution', native_workspace=True,
                         delegation_mode='workspace-read')
        brief = replace(read, delegation_mode='brief', cwd=scratch, independent=True, subagent_role='peer')
        codex = CodexRunner('/fixture/codex')
        read_codex, brief_codex = [codex.command(turn) for turn in (read, brief)]
        self.assertEqual(read_codex, codex.command(replace(read, delegation_mode=None)))
        profile = next(arg for arg in brief_codex if arg.startswith('permissions.steep_independent.filesystem='))
        self.assertIn(f'{json.dumps(str(folder))}="deny"', profile)
        self.assertIn('permissions.steep_independent.network={enabled=false}', brief_codex)
        self.assertIn('features.shell_tool=false', brief_codex)
        self.assertIn('--ephemeral', brief_codex)
        claude = ClaudeCodeRunner('/fixture/claude')
        read_claude, brief_claude = [claude.command(replace(turn, actor='claude_code')) for turn in (read, brief)]
        self.assertEqual(read_claude, claude.command(replace(read, actor='claude_code', delegation_mode=None)))
        self.assertEqual(brief_claude[brief_claude.index('--tools') + 1], '')
        self.assertIn('--no-session-persistence', brief_claude)
        self.assertIn(str(folder), _isolated(brief_claude, replace(brief, actor='claude_code'))[2])

        dsh = DshRunner('/fixture/dsh', home=self.home)
        dsh_brief = replace(brief, actor='dsh')
        dsh_read = replace(read, actor='dsh')
        self.assertEqual(dsh._private_command(dsh_read, ['/fixture/dsh'], scratch), ['/fixture/dsh'])
        patches = json.loads(dsh._patch(dsh_brief, 'headless', scratch, {}, {}, []).read_text())
        self.assertTrue(next(patch for patch in patches if patch['id'] == 'tool-fs')['disabled'])
        self.assertTrue(next(patch for patch in patches if patch['id'] == 'tool-working-directory')['disabled'])
        scope_profile = dsh._private_command(dsh_brief, ['/fixture/dsh'], scratch)[2]
        self.assertIn('deny file-read-data (require-not', scope_profile)
        self.assertIn(str(folder), scope_profile)
