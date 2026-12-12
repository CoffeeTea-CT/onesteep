import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
from unittest.mock import MagicMock, patch
from uuid import uuid4

from runner.v2.context_usage import claude_summary_context, context_usage, last_input_usage, transcript_revision
from runner.v2.direct_chat import DirectChat, claude_turns, codex_turns
from runner.v2.dsh_sessions import dsh_history
from runner.v2.native_history import HistorySource, directory_identity
from runner.v2.api import api_get


class DirectContextTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='ct-context-test-'))
        self.root = Path(temporary).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        workspace = self.root / 'fixture-workspace'
        workspace.mkdir()
        self.enterContext(patch.dict(os.environ, dict(HOME=str(self.home), DSH_HOME=str(self.home / '.dsh'),
                                                      CODEX_HOME=str(self.root / 'codex'), TMPDIR=str(self.root))))
        self.store = MagicMock(workspace=workspace, data_dir=self.root / 'data')
        self.chat = DirectChat(self.store, home=self.home)
        self.sid = str(uuid4())
        self.job = dict(id='run', thread_id=self.sid, workspace='fixture', cwd=workspace, agent='codex', text='问题',
                        files=[], directories=[], model='follow_client', effort=None, fast_mode=False,
                        started=monotonic(), cancel=Event(), process=None)

    def write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        return path

    def test_codex_rollout_refreshes_after_real_compaction_marker_and_never_uses_cumulative_tokens(self):
        def event(kind, **fields):
            return dict(type='event_msg', payload=dict(type=kind, **fields))

        def sample(used, limit):
            return event('token_count', info=dict(model_context_window=limit, last_token_usage=dict(total_tokens=used),
                                                 total_token_usage=dict(total_tokens=500_000)))

        records = [event('task_started', model_context_window=100_000),
                   event('user_message', message='续聊'), sample(91_000, 100_000)]
        rollout = self.root / 'rollout.jsonl'
        for entry, expected in (
            (None, context_usage(91_000, 100_000)),
            (dict(type='compacted', payload={'replacement_history': []}), None),
            (sample(12_000, 100_000), context_usage(12_000, 100_000)),
            (event('token_count', info=None), context_usage(12_000, 100_000)),
            (event('task_started', model_context_window=200_000), None),
        ):
            if entry is not None:
                records.append(entry)
            context = {}
            turns = codex_turns(self.write(rollout, records), context)
            self.assertEqual(len(turns), 1)
            self.assertEqual(context['usage'], expected)

    def test_codex_live_uses_the_main_thread_and_latest_window(self):
        def local_turn(*args, **kwargs):
            notify = kwargs['on_notification']
            for thread_id, used, total in ((self.sid, 92, 182), ('subagent', 99, 211)):
                notify('thread/tokenUsage/updated', dict(threadId=thread_id, tokenUsage=dict(
                    last=dict(totalTokens=used), total=dict(totalTokens=total), modelContextWindow=100)))
            notify('item/completed', dict(threadId=self.sid, item=dict(type='contextCompaction')))
            notify('thread/tokenUsage/updated', dict(threadId=self.sid, tokenUsage=dict(
                last=dict(totalTokens=16), total=dict(totalTokens=198), modelContextWindow=100)))
            return {'status': 'completed', 'text': '本机夹具'}

        with patch('runner.v2.direct_chat.CodexAppServer') as server:
            server.return_value.run_turn.side_effect = local_turn
            self.chat._run(self.job)
        updates = [item['context_usage'] for item in self.chat.events if item['kind'] == 'context_usage']
        self.assertEqual(updates, [context_usage(92, 100), None, context_usage(16, 100)])
        self.assertEqual(self.chat.events[-1]['context_usage'], context_usage(16, 100))
        self.assertEqual(self.chat.events[-1]['usage'], {'total_tokens': 108})

    def test_claude_native_summary_is_persisted_for_same_transcript_and_uses_model_window(self):
        transcript = self.write(self.home / '.claude' / 'fixture.jsonl', [dict(type='user')])
        interpreter = self.root / 'python'
        interpreter.symlink_to(sys.executable)
        binary = self.root / 'claude-fixture'
        binary.write_text(f'#!{interpreter}\n' + """
import json, sys
def send(value):
    print(json.dumps(value), flush=True)
assert json.loads(sys.stdin.readline())['type'] == 'user'
send(dict(type='system', subtype='init', model='fixture-model', claude_code_version='2.1.332'))
send(dict(type='result', result='local reply', usage={'input_tokens': 99_000},
          modelUsage={'fixture-model': {'contextWindow': 200_000}, 'subagent': {'contextWindow': 999_999}}))
ctl = json.loads(sys.stdin.readline())
assert ctl['request'] == {'subtype': 'get_context_usage', 'detail': 'summary'}
send(dict(type='control_response', response=dict(subtype='success', request_id='some-other-request',
    response=dict(model='fixture-model', totalTokens=88_000, maxTokens=100_000))))
send(dict(type='control_response', response=dict(subtype='success', request_id=ctl['request_id'],
    response=dict(model='fixture-model', totalTokens=5_000, maxTokens=100_000))))
""", encoding='utf-8')
        binary.chmod(0o700)
        self.chat.claude = str(binary)
        self.job['agent'] = 'claude_code'
        with patch.object(self.chat, '_claude_candidates', return_value=[(transcript, None, None)]):
            self.chat._run(self.job)
        self.assertIsNone(self.chat.events[-1]['error'])
        expected = dict(context_usage(5_000, 200_000, 'model_context_window'), model='fixture-model')
        self.assertEqual(self.chat.events[-1]['context_usage'], expected)
        reopened = DirectChat(self.store, home=self.home)
        self.assertEqual(reopened.context_snapshots.load('claude_code', self.sid, transcript), expected)
        self.assertIsNone(reopened.context_snapshots.load('claude_code', str(uuid4()), transcript))
        with transcript.open('a', encoding='utf-8') as log:
            log.write('{"type":"system","subtype":"compact_boundary"}\n')
        self.assertIsNone(reopened.context_snapshots.load('claude_code', self.sid, transcript))

    def test_claude_history_exposes_only_the_latest_request_input_as_partial(self):
        transcript = self.write(self.home / '.claude/projects/workspace/history.jsonl', [
            {'type':'user','cwd':str(self.job['cwd']),'message':{'content':'本机夹具'}},
            {'type':'assistant','message':{'id':'a1','model':'swe-2','usage':{
                'input_tokens':31_000,'cache_read_input_tokens':56_000,'cache_creation_input_tokens':0,
                'output_tokens':800},'content':[{'type':'text','text':'fixture'}]}},
            {'type':'user','cwd':str(self.job['cwd']),'message':{'content':'下一轮夹具'}},
            {'type':'assistant','message':{'id':'a2','model':'swe-2','usage':{
                'input_tokens':1_000,'cache_read_input_tokens':45_987,'cache_creation_input_tokens':0,
                'output_tokens':0},'content':[{'type':'text','text':'fixture'}]}},
            {'type':'assistant','message':{'id':'a3','model':'swe-2','usage':{
                'input_tokens':622,'cache_read_input_tokens':46_016,'cache_creation_input_tokens':0,
                'output_tokens':381},'content':[{'type':'text','text':'fixture'}]}},
        ])
        context = {}
        turns = claude_turns(transcript, context)
        self.assertEqual([turn['usage']['total_tokens'] for turn in turns], [87_800, 94_006])
        self.assertEqual(context['usage'], last_input_usage(46_638))

    def test_claude_detail_prefers_same_revision_native_snapshot_and_drops_it_after_compaction(self):
        transcript = self.write(self.home / '.claude/projects/workspace' / (self.sid + '.jsonl'), [
            {'type':'user','cwd':str(self.job['cwd']),'message':{'content':'fixture'}},
            {'type':'assistant','message':{'id':'assistant-1','model':'swe-2','usage':{
                'input_tokens':622,'cache_read_input_tokens':46_016,'cache_creation_input_tokens':0,
                'output_tokens':381},'content':[{'type':'text','text':'fixture'}]}},
        ])
        native_snapshot = dict(context_usage(46_831,262_000,'claude_client_budget'),
                               model='swe-2', provider_model='devin/swe-2',
                               model_match='local_provider_alias')
        self.chat.context_snapshots.save('claude_code', self.sid, transcript,
                                         transcript_revision(transcript), native_snapshot)
        row = dict(agent='claude_code', id=self.sid, cwd=str(self.job['cwd']), workspace='fixture',
                   directory='fixture', path=transcript, model='swe-2', title='fixture', updated_at_ms=1)
        source = HistorySource(transcript, self.job['cwd'], 'fixture', directory_identity(self.job['cwd']))
        with patch.object(self.chat, '_get', return_value=row), \
             patch.object(self.chat, '_history_source', return_value=source), \
             patch('runner.v2.direct_chat.claude_model_catalog', return_value={'models':[{'id':'devin/swe-2'}]}):
            detail = self.chat.detail('claude_code', self.sid)
            self.assertEqual(detail['context_usage'], native_snapshot)
            self.assertEqual(detail['context_usage_partial'], last_input_usage(46_638))
            with transcript.open('a', encoding='utf-8') as log:
                log.write(json.dumps({'type':'system','subtype':'compact_boundary','sessionId':self.sid}) + '\n')
            compacted = self.chat.detail('claude_code', self.sid)
        self.assertIsNone(compacted['context_usage'])
        self.assertIsNone(compacted['context_usage_partial'])

    def test_claude_client_budget_uses_max_tokens_with_explicit_basis_and_model(self):
        response = {'model':'devin/swe-2','totalTokens':33_492,'maxTokens':262_000}
        self.assertEqual(claude_summary_context(response),
                         dict(context_usage(33_492,262_000,'claude_client_budget'),model='devin/swe-2'))
        self.assertIsNone(claude_summary_context({'model':'devin/swe-2','totalTokens':33_492}))

    def test_context_summary_get_route_forwards_history_revision_and_origin_without_body(self):
        direct = MagicMock()
        direct.history_context_usage.return_value = {'context_usage': last_input_usage(46_638)}
        app = SimpleNamespace(v2=object(), direct=direct)
        revision = 'a' * 64
        url = urlsplit(f'/api/v2/direct/context-usage?agent=claude_code&thread_id={self.sid}'
                       f'&history_revision={revision}&origin=1&refresh=1')
        result = api_get(app, url)
        direct.history_context_usage.assert_called_once_with('claude_code', self.sid, revision,
                                                              origin=True, refresh=True)
        self.assertEqual(result, {'context_usage': last_input_usage(46_638)})

    def test_promptless_claude_history_summary_is_scoped_cached_and_does_not_save_a_prompt(self):
        transcript = self.write(self.home / '.claude/projects/workspace' / (self.sid + '.jsonl'), [
            {'type':'user','cwd':str(self.job['cwd']),'message':{'content':'fixture'}},
            {'type':'assistant','sessionId':self.sid,'message':{'id':'assistant-1','model':'devin/swe-2',
                'usage':{'input_tokens':31_000,'cache_read_input_tokens':2_231,'cache_creation_input_tokens':0,
                         'output_tokens':100},'content':[{'type':'text','text':'fixture'}]}},
        ])
        call_log = self.root / 'control-requests.jsonl'
        interpreter = self.root / 'python'
        interpreter.symlink_to(sys.executable)
        binary = self.root / 'claude-context-fixture'
        binary.write_text(f'#!{interpreter}\n' + """
import json, os, sys
if '--version' in sys.argv:
    print('2.1.332 (Claude Code)', flush=True)
    raise SystemExit(0)
args = sys.argv[1:]
assert '--resume' in args and args[args.index('--resume')+1] == os.environ['CLAUDE_CONTEXT_PROBE_ID']
assert '--no-session-persistence' in args
assert '--strict-mcp-config' in args and json.loads(args[args.index('--mcp-config')+1]) == {'mcpServers':{}}
assert json.loads(args[args.index('--settings')+1])['disableAllHooks'] is True
assert args[args.index('--tools')+1] == ''
request = json.loads(sys.stdin.readline())
assert request['type'] == 'control_request'
assert request['request'] == {'subtype':'get_context_usage','detail':'summary'}
with open(os.environ['CLAUDE_CONTEXT_PROBE_LOG'], 'a', encoding='utf-8') as log:
    log.write(json.dumps({'type':request['type'], 'request':request['request']}) + '\\n')
print(json.dumps({'type':'control_response','response':{'subtype':'success','request_id':request['request_id'],
    'response':{'session_id':os.environ.get('CLAUDE_CONTEXT_RESPONSE_SESSION',os.environ['CLAUDE_CONTEXT_PROBE_ID']),
                'model':'devin/swe-2','totalTokens':33_492,'maxTokens':262_000}}}), flush=True)
""", encoding='utf-8')
        binary.chmod(0o700)
        self.chat.claude = str(binary)
        row = dict(agent='claude_code', id=self.sid, cwd=str(self.job['cwd']), workspace='fixture',
                   path=transcript, model='swe-2', title='fixture')
        source = HistorySource(transcript, self.job['cwd'], 'fixture', directory_identity(self.job['cwd']))
        revision = source.revision(source.stamp())
        original_transcript = transcript_revision(transcript)
        catalog = {'models':[{'id':'devin/swe-2'}]}
        with patch.dict(os.environ, {'CLAUDE_CONTEXT_PROBE_LOG': str(call_log),
                                     'CLAUDE_CONTEXT_PROBE_ID': self.sid}), \
             patch('runner.v2.direct_chat.claude_model_catalog', return_value=catalog), \
             patch.object(self.chat, '_get', return_value=row), \
             patch.object(self.chat, '_history_source', return_value=source), \
             patch.object(self.chat, '_history_allowed', return_value=True):
            key = ('claude_code', self.sid, revision)
            self.chat.context_usage_inflight.add(key)
            self.assertTrue(self.chat.history_context_usage('claude_code', self.sid, revision)['pending'])
            self.chat.context_usage_inflight.remove(key)
            self.assertTrue(self.chat.history_context_usage('claude_code', self.sid, 'b' * 64)['stale'])
            result = self.chat.history_context_usage('claude_code', self.sid, revision)
            self.assertEqual(result['context_usage'],
                dict(context_usage(33_492, 262_000, 'claude_client_budget'), model='swe-2',
                     provider_model='devin/swe-2', model_match='local_provider_alias'))
            self.assertEqual(self.chat.history_context_usage('claude_code', self.sid, revision)['cached'], True)
            self.assertEqual(self.chat.context_snapshots.load('claude_code', self.sid, transcript,
                                                              model='swe-2'), result['context_usage'])
            self.assertIsNone(self.chat.context_snapshots.load('claude_code', self.sid, transcript,
                                                               model='devin/astra'))
            self.assertEqual(transcript_revision(transcript), original_transcript)
            mismatch_env = {'CLAUDE_CONTEXT_RESPONSE_SESSION':str(uuid4())}
            with patch.dict(os.environ, mismatch_env):
                mismatch = self.chat.history_context_usage('claude_code', self.sid, revision, refresh=True)
            self.assertTrue(mismatch['session_mismatch'])
            self.assertIsNone(mismatch['context_usage'])
        self.assertEqual(len(call_log.read_text(encoding='utf-8').splitlines()), 2)
        with patch('runner.v2.direct_chat.claude_model_catalog', return_value={
            'models':[{'id':'devin/swe-2'},{'id':'other/swe-2'}]}):
            self.assertIsNone(self.chat._claude_model_relation('swe-2','devin/swe-2'))

    def test_antigravity_live_only_accepts_protocol_window_for_the_active_session(self):
        def rpc(job, process, stream, method, params, update=None, **kwargs):
            if method == 'session/prompt':
                for session, used in ((self.sid, 12), (str(uuid4()), 49)):
                    update(dict(sessionId=session, update=dict(sessionUpdate='usage_update', used=used, size=50)))
                return dict(stopReason='end_turn', usage=dict(totalTokens=999_999))
            return {}

        self.job.update(agent='antigravity', agy_model='follow_client')
        with patch.object(self.chat, '_agy_start', return_value=(None, None)), patch.object(self.chat, '_agy_rpc', rpc):
            self.chat._run(self.job)
        self.assertEqual(self.chat.events[-1]['context_usage'], context_usage(12, 50))

    def test_claude_snapshot_retains_its_context_after_the_cli_flushes_cost_metadata(self):
        transcript = self.write(self.root / 'claude-log.jsonl', [dict(type='user')])
        original = transcript_revision(transcript)
        snapshots = self.chat.context_snapshots
        usage = context_usage(15_000, 100_000)
        with transcript.open('a', encoding='utf-8') as log:
            log.write(json.dumps(dict(type='cost-state', sessionId=self.sid, totalCostUSD=1)) + '\n')
        snapshots.save('claude_code', self.sid, transcript, original, usage)
        self.assertEqual(snapshots.load('claude_code', self.sid, transcript), usage)
        before_compaction = transcript_revision(transcript)
        with transcript.open('a', encoding='utf-8') as log:
            log.write(json.dumps(dict(type='system', subtype='compact_boundary', sessionId=self.sid)) + '\n')
        snapshots.save('claude_code', self.sid, transcript, before_compaction, usage)
        self.assertIsNone(snapshots.load('claude_code', self.sid, transcript))

    def test_dsh_reads_only_the_native_pressure_projection_for_the_current_log_tail(self):
        dsh = self.home / '.dsh'
        transcript = dsh / 'sessions' / 'fixture' / self.sid / 'session.v4.jsonl'
        projection = dsh / 'storages/session_projcache/sessions' / (self.sid + '.json')
        rows = [dict(type='session', id=self.sid, cwd=str(self.job['cwd']), seq=0),
                dict(type='turn/end', seq=1, data={})]
        self.write(transcript, rows)
        self.write(projection, [dict(version=7, record=dict(rows=dict(contextPressure=dict(
            seq=1, ver=5, val=dict(pressureTokens=78_000, surfaceTokens=5_000, sampledSurfaceTokens=45_000,
                                   contextWindow=100_000)))))])
        self.assertEqual(dsh_history(self.sid, self.home)['context_usage'],
                         context_usage(38_000, 100_000, 'dsh_context_window'))
        self.write(transcript, rows + [dict(type='turn/start', seq=2, data={})])
        self.assertIsNone(dsh_history(self.sid, self.home)['context_usage'])
