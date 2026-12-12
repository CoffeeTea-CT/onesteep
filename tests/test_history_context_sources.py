import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from runner.v2.context_usage import context_usage, last_input_usage
from runner.v2.direct_chat import agy_turns
from runner.v2.dsh_sessions import dsh_history


class HistoryContextSources(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.sid = str(uuid4())

    def test_agy_latest_input_and_cache_without_accumulating_previous_planner_steps(self):
        path = self.home / 'transcript.jsonl'
        rows = [dict(type='USER_INPUT', content='fixture'),
                dict(type='PLANNER_RESPONSE', source='MODEL', input_tokens=500, model='first'),
                dict(type='PLANNER_RESPONSE', source='MODEL', input_tokens=24, cache_read_tokens=3000,
                     output_tokens=600, model='first')]

        def read():
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            context = {}
            agy_turns(path, context)
            return context.get('usage')

        self.assertEqual(read(), last_input_usage(3024))
        rows.append(dict(type='CHECKPOINT', source='SYSTEM', input_tokens=10000))
        self.assertIsNone(read())
        rows.append(dict(type='PLANNER_RESPONSE', source='MODEL', input_tokens=0, model='second'))
        self.assertEqual(read(), last_input_usage(0))
        rows.append(dict(type='PLANNER_RESPONSE', source='MODEL', input_tokens=8, cache_read_tokens=-2))
        self.assertIsNone(read())

    def test_dsh_tail_meter_when_pressure_projection_is_missing_or_delayed(self):
        root = self.home / '.dsh'
        path = root / 'sessions' / 'fixture' / self.sid / 'session.v4.jsonl'
        path.parent.mkdir(parents=True)
        rows = [dict(type='session', id=self.sid, seq=0, cwd=str(self.home)),
                dict(type='assistant/message', seq=1, data=dict(usage=dict(
                    inputTokens=125, cacheReadTokens=2000, cacheWriteTokens=35, outputTokens=800,
                    totalTokens=2960))), dict(type='turn/end', seq=2)]

        def read():
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            return dsh_history(self.sid, self.home).get('context_usage')

        self.assertEqual(read(), last_input_usage(2160))
        projection = root / 'storages/session_projcache/sessions' / (self.sid + '.json')
        projection.parent.mkdir(parents=True)
        pressure = dict(ver=5, seq=1, val=dict(pressureTokens=6000, surfaceTokens=2200,
                                                sampledSurfaceTokens=2000, contextWindow=12000))
        def project():
            projection.write_text(json.dumps(dict(version=7, record=dict(rows=dict(contextPressure=pressure)))))

        project()
        self.assertEqual(read(), last_input_usage(2160))
        pressure['seq'] = 2
        project()
        self.assertEqual(read(), context_usage(6200, 12000, 'dsh_context_window'))
        rows.append(dict(type='compaction/start', seq=3))
        self.assertIsNone(read())
