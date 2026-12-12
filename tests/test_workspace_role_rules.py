import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from runner import RunnerError
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_registry import WorkspaceRegistry
from runner.v2.workspace_role_rules import RULE_PATH, read_for, routing_for, save_for


class WorkspaceDivisionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.registry = WorkspaceRegistry(base / 'data/workspace', base / 'data')
        self.project = base / 'project'
        self.ws = self.registry.bind(str(self.project), create=True)
        self.id = self.ws['id']
        self.path = self.project / RULE_PATH
        preview = library_settings(self.registry)
        settings = preview['settings']
        settings['partner_roles']['ui'] = dict(name='UI', kind='execution')
        settings['role_defaults']['ui'] = dict(agent='codex', model='follow_client', effort=None, fast_mode=False)
        save_library(self.registry, settings, preview['revision'])

    def write(self, text, revision=None):
        return save_for(self.registry, dict(workspace=self.id, text=text,
                        revision=revision or read_for(self.registry, self.id)['revision']))

    def test_missing_rule_stays_absent_until_explicit_valid_save(self):
        original = read_for(self.registry, self.id)
        self.assertFalse(original['exists'])
        self.assertEqual(list(self.project.iterdir()), [])
        with self.assertRaisesRegex(RunnerError, '不存在'):
            self.write('编制题图时调用 @role:missing')
        self.assertEqual(list(self.project.iterdir()), [])
        result = self.write('编制题图时调用 @role:ui。')
        self.assertTrue(result['exists'])
        self.assertEqual(self.path.read_text(), result['text'])
        with self.assertRaisesRegex(RunnerError, '已更新'):
            self.write('过期草稿', original['revision'])
        self.assertEqual(self.path.read_text(), result['text'])

    def test_explicit_id_and_ordinary_prose_are_checked_separately(self):
        mapping = {'execution': {'codex': None, '*': 'ui'}}
        doc = '## 分工\n\n```steep-routing\n' + json.dumps(mapping) + '\n```\n'
        self.write(doc)
        self.assertEqual(routing_for(self.ws), mapping)
        with self.assertRaisesRegex(RunnerError, '类型'):
            self.write(doc.replace('"execution"', '"peer"'))
        state = library_settings(self.registry)
        for field in ('partner_roles','role_defaults'):
            del state['settings'][field]['ui']
        with self.assertRaisesRegex(RunnerError, '仍引用'):
            save_library(self.registry, state['settings'], state['revision'])
        self.write('本区由主 Agent 直接完成。')
        save_library(self.registry, state['settings'], state['revision'])

    def test_replaced_or_linked_rule_cannot_overwrite_other_files(self):
        self.write('旧版\r\n')
        seen = read_for(self.registry, self.id)
        result = self.write('一\n二\n', seen['revision'])
        self.assertIn(b'\r\n', self.path.read_bytes())
        self.path.write_text('外部修改')
        with self.assertRaisesRegex(RunnerError, '已更新'):
            self.write('旧窗口保存', result['revision'])
        outside = self.project.parent / 'existing.md'
        outside.write_text('保留')
        self.path.unlink()
        self.path.symlink_to(outside)
        with self.assertRaises(RunnerError):
            self.write('覆盖')
        self.path.unlink()
        os.link(outside, self.path)
        with self.assertRaises(RunnerError):
            read_for(self.registry, self.id)
        self.assertEqual(outside.read_text(), '保留')
