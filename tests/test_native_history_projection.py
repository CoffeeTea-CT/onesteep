from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from runner.v2.claude_session_index import projected_summary


class ClaudeSummaryProjectionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'local-history.jsonl'

    def test_extracts_first_user_and_latest_eligible_metadata(self):
        rows = [
            dict(type='user', message={'content':'第一条'}, cwd='old'),
            dict(type='assistant', message={'model':'model-old'}, cwd='old'),
            dict(type='user', message={'content':'第二条'}, cwd='new'),
            dict(type='assistant', message={'model':'model-new'}),
            dict(type='custom-title', customTitle='正式标题'),
            dict(type='assistant', message={'model':'不选这个'}, cwd='无效', isMeta=True),
            dict(customTitle='无效标题', isSidechain=True),
            dict(cwd='仍须忽略', isCompactSummary=True),
        ]
        self.path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
        self.assertEqual(projected_summary(self.path, 'fallback', lambda message: message['content']),
                         ('第一条', '正式标题', 'new', 'model-new'))

    def test_delegates_legacy_json_forms_and_over_budget_to_full_parser(self):
        for sample in [b'{"\\u0063wd":"escaped"}\n', b'{"cwd":"a"}\r{"cwd":"b"}',
                       b'{"type":"\\u0075ser"}\n']:
            self.path.write_bytes(sample)
            self.assertIsNone(projected_summary(self.path, '', str))
        with patch('runner.v2.claude_session_index._MAX_PROJECTION_BYTES', 5):
            self.assertIsNone(projected_summary(self.path, '', str))
