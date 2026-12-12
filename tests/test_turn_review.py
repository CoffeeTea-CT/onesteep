import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from runner.v2.turn_review import ClaudeTurnDiff, CodexTurnDiff, agy_changes, codex_changes


class TurnReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = self.root / '工作区'
        self.workspace.mkdir()
        self.cwd = self.workspace / '非 Git 目录'
        self.cwd.mkdir()
        self.target = self.cwd / '需求 文档.md'
        self.target.write_text('外部窗口正在编辑这一份。\n')
        self.other = self.root / '另一绑定目录'
        self.other.mkdir()
        self.job = dict(cwd=self.cwd, workspace_root=self.workspace, workspace='qa')

        def binding(path):
            if path.is_relative_to(self.other):
                return {'id': 'other'}
            if path.is_relative_to(self.workspace):
                return {'id': 'qa'}
            return None

        self.direct = SimpleNamespace(registry=SimpleNamespace(for_path=binding))

    @staticmethod
    def diff(path, added='Agent 可验证增量'):
        return f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-旧版\n+{added}\n'

    def test_codex_uses_explicit_patch_with_cwd_and_preserves_line_numbers(self):
        obvious = self.diff(self.target.name)
        other = self.diff(str(self.other / '未知文件.md'), '另一个工作区')
        binary = 'diff --git a/image.png b/image.png\nBinary files a/image.png and b/image.png differ\n'
        reviewed = codex_changes(self.direct, self.job, obvious + other + binary)
        self.assertEqual([item['path'] for item in reviewed], ['非 Git 目录/需求 文档.md'])
        self.assertEqual(reviewed[0]['patch'], '@@ -1 +1 @@\n-旧版\n+Agent 可验证增量')
        self.assertNotIn('外部窗口', reviewed[0]['patch'])
        self.assertEqual(codex_changes(self.direct, self.job, ''), [])

    def test_only_latest_snapshot_with_matching_thread_and_completed_turn_is_used(self):
        capture = CodexTurnDiff()
        result = dict(status='completed', thread_id='target', turn_id='turn')
        job = dict(self.job, thread_id='target')
        capture.observe('target', dict(threadId='other', turnId='turn', diff=self.diff(self.target.name)))
        capture.observe('target', dict(threadId='target', turnId='old', diff=self.diff(self.target.name)))
        self.assertEqual(capture.changes(self.direct, job, result), [])
        capture.observe('target', dict(threadId='target', turnId='turn', diff=self.diff(self.target.name)))
        self.assertEqual(len(capture.changes(self.direct, job, result)), 1)
        capture.observe('target', dict(threadId='target', turnId='turn', diff=''))
        self.assertEqual(capture.changes(self.direct, job, result), [])

    def test_only_successful_acp_calls_with_exact_before_and_after_are_reviewable(self):
        def update(identifier, status, **patch):
            return dict(toolCallId=identifier, status=status, content=[dict(type='diff', path=str(self.target), **patch)])

        evidence = {
            'path-only': update('old', 'completed', newText='只有新内容也不足够'),
            'in-progress': update('pending', 'in_progress', oldText='暂态', newText='临时写入'),
            'failed': update('failed', 'failed', oldText='失败时前值', newText='失败时后值'),
            'success': update('success', 'completed', oldText='有证据的原文\n', newText='有证据的变化\n'),
        }
        reviewed = agy_changes(self.direct, self.job, evidence)
        self.assertEqual([item['item_id'] for item in reviewed], ['success'])
        self.assertEqual(reviewed[0]['patch'], '@@ -1 +1 @@\n-有证据的原文\n+有证据的变化')
        self.assertEqual(reviewed[0]['path'], '非 Git 目录/需求 文档.md')

    def test_claude_multiedit_uses_ordered_edits_and_checks_legacy_snapshot(self):
        review = ClaudeTurnDiff(self.direct, self.job)
        before = '保留上文\n现有\n现有\n'
        after = '保留上文\n最终\n最终\n'
        self.target.write_text(before)
        edits = [dict(old_string='现有', new_string='中间', replace_all=True),
                 dict(old_string='中间', new_string='最终', replace_all=True)]
        block = dict(type='tool_use', id='multi', name='MultiEdit', input=dict(file_path=str(self.target), edits=edits))
        review.call(block)
        self.target.write_text(after)
        result = dict(type='tool_result', tool_use_id='multi')
        review.results([result], None)
        review.results([result], None)
        change, = review.changes
        self.assertEqual(change['patch'], '@@ -1,3 +1,3 @@\n 保留上文\n-现有\n-现有\n+最终\n+最终')
        self.assertEqual(change['item_id'], 'multi')
        self.target.write_text(before)
        review.call(dict(block, id='concurrent'))
        self.target.write_text(after + '其他窗口的内容\n')
        review.results([dict(result, tool_use_id='concurrent')], None)
        self.assertEqual(review.changes, [change])

    def test_claude_write_uses_native_original_and_text_for_update_and_create(self):
        review = ClaudeTurnDiff(self.direct, self.job)
        for call, name, old in [('write', self.target.name, '原文\n'), ('create', '新建.md', None)]:
            path = self.cwd / name
            review.call(dict(type='tool_use', id=call, name='Write', input=dict(file_path=str(path), content='提议\n')))
            review.results([dict(type='tool_result', tool_use_id=call)],
                           dict(filePath=str(path), originalFile=old, content='实际写入\n', userModified=True))
        self.assertIn('-原文\n+实际写入', review.changes[0]['patch'])
        self.assertIsNone(review.changes[1]['old_path'])
        self.assertIn('+实际写入', review.changes[1]['patch'])

    def test_claude_partial_tool_input_can_capture_legacy_prewrite_snapshot(self):
        review = ClaudeTurnDiff(self.direct, self.job)
        self.target.write_text('写入前\n')
        review.stream(dict(type='content_block_start', index=1, content_block=dict(
            type='tool_use', id='write', name='Write', input={})))
        raw = json.dumps(dict(file_path=str(self.target), content='写入后\n'))
        for chunk in (raw[:30], raw[30:]):
            review.stream(dict(type='content_block_delta', index=1,
                               delta=dict(type='input_json_delta', partial_json=chunk)))
        review.stream(dict(type='content_block_stop', index=1))
        self.target.write_text('写入后\n')
        review.results([dict(type='tool_result', tool_use_id='write')], None)
        change, = review.changes
        self.assertEqual(change['patch'], '@@ -1 +1 @@\n-写入前\n+写入后')
