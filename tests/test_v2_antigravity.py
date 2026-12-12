from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import uuid

from runner.sync import device_identity
from runner.v2.codex_wrapper import parse_exec
from runner.v2.workspace_registry import WorkspaceRegistry


HERE = Path(__file__).resolve().parents[1]
ENTRY = '''
import errno
import sys
from runner.v2 import client, ct_cli

def offline(*args, **kwargs):
    raise ConnectionRefusedError(errno.ECONNREFUSED, 'fixture offline')

client.CTClient._http = offline
sys.exit(ct_cli.main())
'''
FAKE_CODEX = '''
from datetime import datetime, timezone
import json, os, pathlib, sys, time

args = sys.argv[1:]
if args[0] != 'exec' or '--help' in args or '--json' not in args:
    print(json.dumps(args))
    sys.exit(0)
thread = os.environ['FIXTURE_THREAD']
now = datetime.now(timezone.utc)
day = pathlib.Path(os.environ['CODEX_HOME']) / 'sessions' / now.astimezone().strftime('%Y/%m/%d')
day.mkdir(parents=True, exist_ok=True)
path = day / ('rollout-fixture-' + thread + '.jsonl')
def record(kind, payload):
    return dict(timestamp=datetime.now(timezone.utc).isoformat(), type=kind, payload=payload)
with path.open('a') as stream:
    for row in (
        record('session_meta', dict(id=thread, cwd=os.getcwd())),
        record('turn_context', dict(cwd=os.getcwd(),model='gpt-6.2-sol',effort='medium')),
        record('event_msg', dict(type='thread_settings_applied',
            thread_settings=dict(model='gpt-6.2-sol',reasoning_effort='medium',service_tier='priority'))),
        record('event_msg', dict(type='exec_command_end',exit_code=0,
            parsed_cmd=[dict(type='read',path='workflow.md')])),
        record('token_usage_record', dict(usage=dict(input_tokens=42, output_tokens=7))),
    ):
        stream.write(json.dumps(row) + '\\n')
def emit(event):
    print(json.dumps(event, separators=(', ', ':  ')), flush=True)
emit(dict(type='thread.started', thread_id=thread))
emit(dict(type='item.started', item=dict(type='command_execution')))
if '-' in args:
    assert sys.stdin.read() == 'stdin title\\nsecond line\\n'
emit(dict(type='item.completed', item=dict(type='agent_message', text='draft')))
emit(dict(type='item.completed', item=dict(type='agent_message', text='S2_EVIDENCE_OK')))
if not os.environ.get('FIXTURE_ROLLOUT_USAGE_ONLY'):
    emit(dict(type='turn.completed', usage=dict(input_tokens=12, output_tokens=3)))
if '-o' in args:
    pathlib.Path(args[args.index('-o') + 1]).write_text('S2_EVIDENCE_OK')
print('native stderr', file=sys.stderr)
sys.exit(int(os.environ.get('FIXTURE_EXIT', '0')))
'''


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.root = self.home / 'work'
        self.pm = self.root / 'test-project'
        self.flow = self.pm / '.agent/workflows/7-investigate-issue.md'
        self.flow.parent.mkdir(parents=True)
        self.flow.write_text('# Problem investigation\n')
        self.data = self.home / 'data'
        device_identity(self.data, 'S2 fixture')
        self.workspace = WorkspaceRegistry(self.root, self.data).bind(str(self.pm))['id']
        self.transcript = self.data / 'antigravity.jsonl'
        self.transcript.touch()
        self.thread = str(uuid.uuid4())
        executable = self.home / 'codex'
        program = self.home / 'fake_codex.py'
        program.write_text(FAKE_CODEX)
        executable.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(program))} "$@"\n')
        executable.chmod(0o700)
        tmp = self.home / 'tmp'
        tmp.mkdir()
        self.env = {
            'HOME': str(self.home), 'CODEX_HOME': str(self.home / '.codex'), 'TMPDIR': str(tmp),
            'PATH': str(self.home) + ':/usr/bin:/bin', 'PYTHONPATH': str(HERE),
            'FIXTURE_THREAD': self.thread,
        }

    def ct(self, *args, payload=None, env=None, cwd=None, stdin=None, check=True):
        return subprocess.run(
            [sys.executable, '-B', '-c', ENTRY, '--data-dir', str(self.data),
             '--workspace-root', str(self.root), *args],
            input=json.dumps(payload) if payload is not None else stdin,
            env=env or self.env, cwd=cwd or self.pm, text=True, check=check, capture_output=True, timeout=15,
        )

    def hook(self, event, **fields):
        payload = dict(conversationId='s2-conversation', workspacePaths=[str(self.pm)], cwd=str(self.pm),
                       modelName='ag-model', transcriptPath=str(self.transcript), lastUserInput='业务问题\n补充')
        payload.update(fields)
        result = self.ct('hook', '--client', 'antigravity', '--event', event, payload=payload)
        self.assertEqual(json.loads(result.stdout), {'decision': 'allow'} if event == 'PreToolUse' else {})
        self.assertEqual(result.stderr, '')
        return payload

    def read_workflow(self, **fields):
        return self.hook('PostToolUse', toolCall=dict(id='read-1', name='read_file',
                         args={'Path': str(self.flow)}), **fields)

    def open_task(self, title='主动建单', *args):
        self.ct('task', 'open', '--title', title, *args, env=self.delegated_env())

    def tasks(self):
        return json.loads(self.ct('tasks').stdout)

    def detail(self):
        tasks = self.tasks()
        self.assertEqual(len(tasks), 1)
        return json.loads(self.ct('show', tasks[0]['id']).stdout)

    def delegated_env(self, call_id='codex-1', *, nested=True):
        metadata = dict(conversationId='s2-conversation', stepIndex=17, toolCall={'id': call_id})
        return dict(self.env, ANTIGRAVITY_CONVERSATION_ID='s2-conversation',
                    ANTIGRAVITY_SOURCE_METADATA=json.dumps({'tool': metadata} if nested else metadata))

    def test_private_conversations_and_unrelated_workspaces_are_ignored(self):
        self.hook('PreInvocation')
        self.hook('Stop')
        bare = dict(id='private-bare', name='run_command', args={'CommandLine': 'codex exec private'})
        self.hook('PreToolUse', toolCall=bare)
        self.hook('PostToolUse', toolCall=bare)
        self.read_workflow(workspacePaths=[str(self.home)])
        self.read_workflow(error='file read failed')
        self.read_workflow()
        self.assertEqual(self.tasks(), [])
        metadata = self.delegated_env()
        result = self.ct('codex', 'exec', 'unrelated', env=metadata, cwd=self.home)
        self.assertEqual(json.loads(result.stdout), ['exec', 'unrelated'])
        result = self.ct('codex', 'exec', 'prompt', env=metadata)
        self.assertEqual(json.loads(result.stdout), ['exec', 'prompt'])
        self.assertEqual(self.tasks(), [])

    def test_workflow_owner_and_delivery_lifecycle(self):
        self.open_task('业务问题')
        self.hook('PreInvocation')
        detail = self.detail()
        owner, = detail['nodes']
        ag_session, = detail['sessions']
        self.assertEqual(detail['title'], '业务问题')
        self.assertEqual(detail['workflow_id'], 'antigravity.manual')
        self.assertEqual(detail['owner_source'], 'fixed_workflow')
        self.assertEqual((owner['status'], owner['status_truth']), ('running', 'inferred'))
        self.assertEqual((ag_session['transcript_path'], ag_session['jump_label']),
                         (str(self.transcript), '查看执行记录'))
        self.hook('Stop')
        idle = self.detail()
        self.assertEqual(idle['nodes'][0]['status'], 'idle')
        self.assertEqual(idle['nodes'][0]['status_truth'], 'inferred')
        self.assertTrue(idle['turn_ended'])
        self.assertEqual((idle['status'], idle['status_label']), ('running', '本轮已结束'))
        self.assertTrue(self.tasks()[0]['turn_ended'])
        self.assertGreater(idle['last_activity_at'], detail['last_activity_at'])
        self.assertEqual(idle['last_activity_source'], 'Antigravity Stop')
        self.hook('PreInvocation', modelName='ag-better')
        self.assertEqual(self.detail()['nodes'][0]['model_confirmed'], 'ag-better')
        self.assertFalse(self.tasks()[0]['turn_ended'])
        self.ct('task', 'deliver', '--summary', '已完成调查', env=self.delegated_env())
        completed = self.detail()
        self.assertEqual((completed['status'], completed['status_truth']), ('completed', 'agent_reported'))
        self.assertFalse(completed['turn_ended'])
        self.assertEqual(completed['nodes'][0]['status'], 'succeeded')
        self.assertEqual(json.loads(completed['delivery_receipt_json'])['channel'], 'origin_conversation')
        self.hook('Stop')
        self.read_workflow()
        self.assertEqual(self.detail(), completed)

    def test_stop_with_live_partner_is_still_processing_until_partner_returns(self):
        from runner.v2.store_v2 import V2Store

        self.open_task()
        detail = self.detail()
        store = V2Store(self.data, device_identity(self.data, 'S2 fixture'), self.root)
        self.addCleanup(store.db.close)
        child = store.start_node(detail['id'], key='delegate.fixture', title='核对清单', role='mechanical_execution',
                                 actor='codex', tool='codex', parent_node_id=detail['nodes'][0]['id'])
        self.hook('Stop')
        for row in (store.list_tasks()[0], store.get_task_detail(detail['id'])):
            self.assertFalse(row['turn_ended'])
            self.assertIn('核对清单', row['doing_what'])
        store.finish_node(child['id'], status='succeeded', summary='已核对', exit_code=0)
        self.assertTrue(store.list_tasks()[0]['turn_ended'])

    def test_wrapper_links_observations_and_preserves_stdout_and_output_file(self):
        self.open_task()
        tool = dict(id='codex-1', name='run_command', args={'CommandLine': 'ct codex exec "prompt"'})
        self.hook('PreToolUse', toolCall=tool)
        output = self.home / 'answer.txt'
        result = self.ct('codex', 'exec', '-sread-only', '--model=gpt-6.2-sol',
                         '-c', 'model_reasoning_effort="medium"', '-o', str(output),
                         '--cd', str(self.pm), 'prompt', env=self.delegated_env())
        self.assertEqual(result.stdout, 'S2_EVIDENCE_OK\n')
        self.assertEqual(result.stderr, 'native stderr\n')
        self.assertEqual(output.read_text(), 'S2_EVIDENCE_OK')
        detail = self.detail()
        owner, node = detail['nodes']
        self.assertEqual(node['parent_node_id'], owner['id'])
        self.assertEqual((node['external_call_id'], node['step_index']), ('codex-1', 17))
        self.assertEqual(node['sandbox'], 'read-only')
        self.assertEqual((node['session_id'], node['status'], node['status_truth']), (self.thread, 'succeeded', 'fact'))
        self.assertEqual(tuple(node[key] for key in ('model_confirmed', 'effort_confirmed', 'service_tier_confirmed')),
                         ('gpt-6.2-sol', 'medium', 'priority'))
        self.assertEqual(json.loads(node['usage_json']), {'input_tokens': 12, 'output_tokens': 3})
        self.assertEqual(json.loads(node['read_files_json']), [str(self.pm / 'workflow.md')])
        session = next(session for session in detail['sessions'] if session['tool'] == 'codex')
        self.assertEqual((session['jump_label'], session['jump_target']), ('打开原会话', 'codex://threads/' + self.thread))
        self.assertEqual(detail['status_truth'], 'inferred')
        self.hook('PostToolUse', toolCall=tool)
        after = self.detail()
        self.assertEqual(len(after['nodes']), 2)
        self.assertEqual(after['last_activity_source'], 'Antigravity PostToolUse run_command')
        self.assertEqual(after['last_progress_source'], 'ct codex exec 进程退出')

    def test_wrapper_preserves_native_stdin_json_and_exit_without_opening_task(self):
        env = dict(self.delegated_env(nested=False), FIXTURE_EXIT='23')
        result = self.ct('codex', 'exec', '--json', '-', env=env,
                         stdin='stdin title\nsecond line\n', check=False)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertIn('S2_EVIDENCE_OK', result.stdout)
        self.assertEqual(result.stderr, 'native stderr\n')
        self.assertEqual(self.tasks(), [])

    def test_wrapper_reports_failure_and_usage_to_explicit_task_with_stdin(self):
        self.open_task('显式任务')
        env = dict(self.delegated_env(nested=False), FIXTURE_EXIT='23', FIXTURE_ROLLOUT_USAGE_ONLY='1')
        result = self.ct('codex', 'exec', '--model', 'gpt-6.2-sol', '--json', '-', env=env,
                         stdin='stdin title\nsecond line\n', check=False)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0],
                         '{"type":  "thread.started", "thread_id":  "' + self.thread + '"}')
        detail = self.detail()
        self.assertEqual((detail['title'], detail['title_source']), ('显式任务', 'manual'))
        self.assertEqual(detail['workflow_id'], 'antigravity.manual')
        node = detail['nodes'][1]
        self.assertEqual(node['model_configured'], 'gpt-6.2-sol')
        self.assertEqual(node['sandbox'], 'danger-full-access')
        self.assertEqual((node['status'], node['exit_code']), ('failed', 23))
        self.assertEqual(json.loads(node['usage_json']), {'input_tokens': 42, 'output_tokens': 7})
        self.assertEqual(detail['status'], 'running')
        result = self.ct('codex', '--version', env=env)
        self.assertEqual(json.loads(result.stdout), ['--version'])

    def test_bare_fallback_uses_time_and_cwd_and_marks_result_inferred(self):
        self.open_task()
        tool = dict(id='bare-1', name='run_command', args={'CommandLine': 'cd . && codex exec "prompt"'})
        self.hook('PreToolUse', toolCall=tool)
        self.hook('PreToolUse', toolCall=tool)
        node = self.detail()['nodes'][1]
        self.assertEqual((node['status'], node['status_truth']), ('running', 'fact'))
        now = datetime.now(timezone.utc)
        day = self.home / '.codex/sessions' / now.astimezone().strftime('%Y/%m/%d')
        day.mkdir(parents=True)
        for thread, at, cwd in ((self.thread, now, self.pm),
                                (str(uuid.uuid4()), now, self.root),
                                (str(uuid.uuid4()), now - timedelta(minutes=2), self.pm)):
            (day / f'rollout-fake-{thread}.jsonl').write_text(json.dumps(
                dict(timestamp=at.isoformat(), type='session_meta', payload=dict(id=thread, cwd=str(cwd)))) + '\n')
        self.hook('PostToolUse', toolCall=tool)
        self.hook('PostToolUse', toolCall=tool)
        owner, node = self.detail()['nodes']
        self.assertEqual((node['session_id'], node['status'], node['status_truth']),
                         (self.thread, 'succeeded', 'inferred'))

    def test_explicit_open_and_hook_malformed_payload(self):
        self.ct('task', 'open', '--title', '主动建单', env=self.delegated_env())
        self.assertEqual(self.detail()['title'], '主动建单')
        malformed = self.ct('hook', '--client', 'antigravity', '--event', 'PreToolUse', stdin='{')
        self.assertEqual(json.loads(malformed.stdout), {'decision': 'allow'})
        self.assertIn('JSONDecodeError', (self.data / 'antigravity-reporter.log').read_text())

    def test_legacy_reporters_cannot_create_a_task(self):
        from runner.v2.store_v2 import V2Store

        store = V2Store(self.data, device_identity(self.data, 'S2 fixture'), self.root)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        for source in ('PostToolUse', 'ct exec', 'ct peer-plan', 'ct codex exec'):
            with self.subTest(source=source):
                self.assertIsNone(store.antigravity_owner_event(
                    's2-conversation', source=source, workspace=self.workspace, workflow_id='antigravity.manual'))
        self.assertEqual(store.list_tasks(), [])

    def test_legacy_implicit_task_resumes_reporting_after_explicit_registration(self):
        from runner.v2.store_v2 import V2Store

        store = V2Store(self.data, device_identity(self.data, 'S2 fixture'), self.root)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        task = store.open_or_get_task(
            workspace=self.workspace, workflow_id='antigravity.manual', title='旧任务', owner='antigravity',
            owner_source='fixed_workflow', entry_type='antigravity_manual', origin_conversation_id='s2-conversation')
        store.start_node(task['id'], key='owner', title='Antigravity', role='owner',
                         actor='antigravity', tool='antigravity', status_truth='inferred')
        before = self.detail()
        self.read_workflow()
        self.hook('Stop')
        result = self.ct('codex', 'exec', 'prompt', env=self.delegated_env())
        self.assertEqual(json.loads(result.stdout), ['exec', 'prompt'])
        self.assertEqual(self.detail(), before)
        self.open_task()
        self.hook('PreInvocation')
        self.assertEqual(self.detail()['id'], task['id'])
        self.assertEqual(self.detail()['last_activity_source'], 'Antigravity PreInvocation')

    def test_native_arg_parsing(self):
        options = parse_exec(['-mgpt-example', '-cmodel_reasoning_effort="medium"', '--sandbox=read-only',
                              '--cd=.', '-o', 'answer.txt', '--', '--json'], base=self.pm)
        self.assertEqual((options.model, options.effort, options.sandbox, options.output, options.cwd),
                         ('gpt-example', 'medium', 'read-only', 'answer.txt', str(self.pm)))
        self.assertEqual((options.prompt, options.json_output), ('--json', False))
if __name__ == '__main__':
    unittest.main()
