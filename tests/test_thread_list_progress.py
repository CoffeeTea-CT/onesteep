"""慢来源索引期间，列表可提前显示已授权摘要，并保持最终顺序。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from runner.v2.direct_chat import DirectChat


class ThreadListProgressTests(TestCase):
    def test_partial_is_private_current_and_final_order_matches_the_regular_list(self):
        chat = DirectChat.__new__(DirectChat)
        chat.registry = Mock()
        binding = {'id':'pm', 'binding':'original'}
        chat.registry.get.return_value = binding
        chat.registry.list.side_effect = lambda **options: [binding.copy()]
        chat._internal = set
        chat.lock = Lock()
        chat.list_previews = {}
        def row(agent, updated):
            return {'agent':agent, 'workspace':'pm', 'updated_at_ms':updated, 'id':str(uuid4()), 'path':'private'}
        codex, claude, ag = row('codex', 5), row('claude_code', 7), row('antigravity', 7)
        chat._codex_rows = lambda **kwargs: iter([codex])
        chat._agy_rows = lambda **kwargs: iter([ag])
        chat._dsh_rows = lambda *args: iter([])
        partial_ready, finish = Event(), Event()
        def slow(**kwargs):
            partial_ready.set()
            if not finish.wait(4):
                raise AssertionError('慢来源夹具未释放')
            yield claude
        chat._claude_rows = slow
        scope = str(uuid4())
        with ThreadPoolExecutor(1) as pool:
            full = pool.submit(chat.threads, 'pm', 60, 'all', preview_scope=scope)
            try:
                self.assertTrue(partial_ready.wait(4))
                self.assertEqual([r['id'] for r in chat.list_progress(scope)], [ag['id'], codex['id']])
                self.assertNotIn('path', chat.list_progress(scope)[0])
                self.assertEqual(chat.list_progress(str(uuid4())), [])
                binding['binding'] = 'different directory'
                self.assertEqual(chat.list_progress(scope), [])
                binding['binding'] = 'original'
            finally:
                finish.set()
            result = full.result()
        self.assertEqual([r['id'] for r in result], [claude['id'], ag['id'], codex['id']])
        self.assertEqual(chat.threads('pm'), result)
        self.assertEqual(chat.list_progress(scope), [])
