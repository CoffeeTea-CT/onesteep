from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request
import uuid

from runner.auth import owner_token
from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2 import ct_cli
from runner.v2.legacy_workspaces import LEGACY_CREATIVE_WORKSPACE_ID
from runner.v2.client import CTClient
from runner.v2.schema import STATUS_LABELS, resolve_session_jump
from runner.v2.session_open import open_session_or_record, transcript_preview
from runner.v2.store_v2 import READONLY_ERROR, V2Store


class V2Tests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = self.root / 'local'
        self.device = device_identity(self.data, 'S1')
        self.store = Store(self.data, self.device, self.root)
        self.addCleanup(self.store.db.close)
        self.v2 = V2Store(self.store)

    def task(self, **kwargs):
        self.v2.migrate_legacy_tasks()
        return self.v2.open_or_get_task(**kwargs)

    def node(self, task, **kwargs):
        return self.v2.start_node(task['id'], key='prepare', title='准备', role='owner', actor='codex',
                                  tool=kwargs.pop('tool', 'codex'), **kwargs)

    def test_legacy_backup_import_and_mutation_rejection(self):
        task_ids = ['09c6268330004e22b7e251ec1525ae75'] + [str(i) for i in range(4)]
        old = {}
        for task_id in task_ids:
            body = dict(title='历史任务', scope='pm', workflow='managed', status='waiting_user',
                        created_at='2026-11-22', updated_at='2026-11-23', extension={'x': [1, 2]},
                        agent_runtime={'agent': 'Codex'})
            old[task_id] = json.dumps(body, ensure_ascii=False)
        self.store.db.executemany('INSERT INTO tasks VALUES(?,?)', old.items())
        result = self.v2.migrate_legacy_tasks()
        self.assertEqual(result['imported'], 5)
        backup = Path(result['backup'])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True)) as saved:
            self.assertEqual(saved.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(dict(saved.execute('SELECT * FROM tasks')), old)
            self.assertEqual(saved.execute("SELECT name FROM sqlite_master WHERE name LIKE 'v2_%'").fetchall(), [])
            self.assertIsNone(saved.execute("SELECT value FROM meta WHERE key='v2_migrated_at'").fetchone())
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM tasks')), old)
        self.assertTrue(self.store.meta('v2_migrated_at'))
        self.assertEqual(self.v2.migrate_legacy_tasks()['imported'], 0)
        self.assertEqual(list(backup.parent.glob('*.db')), [backup])
        self.assertEqual(len(self.v2.list_tasks()), 5)
        task_id = task_ids[0]
        task = self.v2.get_task_detail(task_id)
        self.assertEqual(task['legacy_body_json'], old[task_id])
        self.assertEqual((task['legacy_readonly'], task['status'], task['status_detail'],
                          task['workflow_id'], task['owner'], task['workspace'], task['created_at'], task['updated_at']),
                         (1, 'legacy_readonly', '已归档 · 只读（原状态：waiting_user）',
                          'legacy.managed', 'codex', 'pm', '2026-11-22', '2026-11-23'))
        for operation in (
            lambda: self.v2.open_or_get_task(task_id=task_id),
            lambda: self.v2.touch_task(task_id),
            lambda: self.node(task),
            lambda: self.v2.ask_question(task_id, prompt_text='可以吗'),
            lambda: self.v2.answer_question(task_id, 'old-question', version=1, answer_text='可以'),
            lambda: self.v2.lease_action(task_id, 'old-node', actor='codex', action_type='write', payload={}),
            lambda: self.v2.switch_task_owner(task_id, owner='antigravity'),
            lambda: self.v2.deliver_task(task_id, summary='交付'),
        ):
            with self.assertRaisesRegex(RunnerError, READONLY_ERROR):
                operation()
        self.assertEqual(self.v2.get_task_detail(task_id), task)

    def test_service_does_not_resume_imported_v1_tasks(self):
        self.store.setmeta('ownership', {'owner': self.device['id'], 'epoch': 1})
        legacy = {'status': 'waiting_user', 'question': {'kind': 'agent_request'}}
        queued = {'status': 'queued', 'due_at': None}
        self.store.db.executemany('INSERT INTO tasks VALUES(?,?)',
                                  [('legacy', json.dumps(legacy)), ('queued', json.dumps(queued))])
        app, url, _ = self.start_http()
        client = CTClient(self.data, self.root)
        for path in ('/api/tasks', '/api/tasks/legacy/answer', '/api/tasks/queued/resume',
                     '/api/tasks/queued/export', '/api/tasks/legacy/resume-archive'):
            with self.assertRaises(HTTPError) as response:
                request = Request(url + path, data=b'{}',
                                  headers={**client.headers, 'Content-Type': 'application/json'})
                client.opener.open(request, timeout=2)
            self.assertEqual(response.exception.code, 404)
            response.exception.close()
        self.assertEqual(client.show('legacy')['status'], 'legacy_readonly')
        self.assertEqual(client.show('queued')['status'], 'legacy_readonly')
        self.assertTrue(app.workflow_thread.is_alive())
        self.assertEqual(self.store.task('legacy'), legacy)
        self.assertEqual(self.store.task('queued'), queued)

    def test_archives_retired_workflows_and_preserves_generic_v2(self):
        generic = self.task(workflow_id='builtin.local', title='通用任务')
        historical = []
        for workflow_id in ('pm.feishu', f'{LEGACY_CREATIVE_WORKSPACE_ID}.feishu', 'other.feishu', 'core.feishu'):
            task = self.v2.open_or_get_task(workflow_id=workflow_id, title=workflow_id)
            node = self.node(task)
            question = self.v2.ask_question(task['id'], prompt_text='历史问题')
            self.v2.enqueue_feishu(kind='question', account='personal', chat_id='chat', text='历史问题',
                                   source=task['id'], task_id=task['id'], question_id=question['id'])
            self.v2.enqueue_feishu(kind='result', account='personal', chat_id='chat', text='历史结果',
                                   source=[task['id'], 'sending'], task_id=task['id'])
            self.store.db.execute("UPDATE v2_outbox SET status='sending' WHERE task_id=? AND kind='result'",
                                  (task['id'],))
            historical.append((task['id'], node['id'], question['id']))

        first = self.v2.migrate_legacy_tasks()
        self.assertTrue(Path(first['backup']).is_file())
        self.assertIsNone(self.v2.migrate_legacy_tasks()['backup'])
        self.v2.recover_on_boot()
        self.assertEqual(self.v2.get_task_detail(generic['id'])['status'], 'received')
        self.assertEqual([row['id'] for row in self.v2.list_tasks(include_legacy=False)], [generic['id']])
        for task_id, node_id, question_id in historical:
            detail = self.v2.get_task_detail(task_id)
            self.assertEqual((detail['status_label'], detail['status'], detail['needs_user']),
                             ('已归档 · 只读', 'legacy_readonly', 0))
            self.assertEqual(detail['nodes'][0]['id'], node_id)
            self.assertEqual(detail['questions'][0]['id'], question_id)
            self.assertEqual(detail['nodes'][0]['status'], 'running')
            self.assertEqual({row['kind']: row['status'] for row in detail['outbox']},
                             {'question': 'cancelled', 'result': 'unknown_needs_check'})
            self.assertEqual([event['event_type'] for event in detail['events']].count('workflow_archived'), 1)
            with self.assertRaisesRegex(RunnerError, READONLY_ERROR):
                self.v2.update_node(node_id, text='继续')
            with self.assertRaisesRegex(RunnerError, READONLY_ERROR):
                self.v2.answer_question(task_id, question_id, version=1, answer_text='继续')

    def test_late_legacy_record_is_archived_without_reimporting_old_rows(self):
        self.v2.migrate_legacy_tasks()
        original = json.dumps({'title': '旧任务', 'status': 'running'})
        self.store.db.execute('INSERT INTO tasks VALUES(?,?)', ('late', original))
        self.assertEqual(self.v2.migrate_legacy_tasks()['imported'], 1)
        self.assertEqual(self.v2.migrate_legacy_tasks()['imported'], 0)
        self.assertEqual(self.v2.get_task_detail('late')['legacy_body_json'], original)

    def test_backup_failure_prevents_v2_table_and_marker(self):
        self.store.db.execute('INSERT INTO tasks VALUES(?,?)', ('old', '{}'))
        with patch.object(self.v2, '_backup', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.v2.migrate_legacy_tasks()
        self.assertIsNone(self.store.meta('v2_migrated_at'))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_tasks'").fetchone())

    def test_open_reuses_active_conversation_without_legacy_policy(self):
        profile = self.root / '.agent/profile/user-profile.md'
        profile.parent.mkdir(parents=True)
        profile.write_text('<!-- runner-model-policy -->\n未闭合的旧版配置\n')
        task = self.task(request_id='request-1', origin_conversation_id='conversation', title='甲')
        self.assertEqual(json.loads(task['config_snapshot_json']), {})
        self.assertEqual(self.task(request_id='request-1', origin_conversation_id='conversation', title='甲'), task)
        self.assertEqual(self.task(origin_conversation_id='conversation', title='乙'), task)
        with self.assertRaisesRegex(RunnerError, '内容不一致'):
            self.task(request_id='request-1', title='乙')
        self.v2.deliver_task(task['id'], summary='已交付本机')
        new_task = self.task(origin_conversation_id='conversation')
        self.assertNotEqual(new_task['id'], task['id'])
        self.assertEqual(json.loads(new_task['config_snapshot_json']), {})
        self.assertEqual(self.v2.list_tasks(1)[0]['status_label'], STATUS_LABELS['received'])

    def test_node_truth_confirmed_models_and_transcript_without_session_id(self):
        task = self.task(title='节点')
        node = self.node(task, status_truth='inferred', model_configured='gpt-6.2-sol', effort_configured='medium')
        self.assertEqual(node['status_truth'], 'inferred')
        self.assertIsNone(node['model_confirmed'])
        update = self.v2.update_node(node['id'], text='进度', model_confirmed='gpt-6.2-sol', effort_confirmed='high',
                                     service_tier_confirmed='priority')
        self.assertEqual((update['status_truth'], update['effort_configured'], update['effort_confirmed'],
                          update['service_tier_confirmed']), ('agent_reported', 'medium', 'high', 'priority'))
        self.assertEqual(self.v2.list_tasks()[0]['doing_what'], '进度')
        transcript = self.data / 'node.jsonl'
        transcript.write_text('{"progress":true}\n')
        end = self.v2.finish_node(node['id'], status='succeeded', exit_code=0, transcript_path=str(transcript))
        self.assertEqual((end['status'], end['status_truth'], end['exit_code']), ('succeeded', 'fact', 0))
        self.assertIsNotNone(end['ended_at'])
        self.assertIn('progress', transcript_preview(self.v2, node['id'])['text'])
        self.assertEqual([e['truth_kind'] for e in self.v2.get_task_detail(task['id'])['events']],
                         ['fact', 'inferred', 'agent_reported', 'fact'])

    def test_custom_codex_home_resolves_both_session_and_transcript(self):
        sid = str(uuid.uuid4())
        custom = self.root / 'codex data'
        rollout = custom / 'sessions/2026' / f'rollout-date-{sid}.jsonl'
        rollout.parent.mkdir(parents=True)
        rollout.write_text('custom session')
        default = self.root / '.codex/sessions' / rollout.name
        default.parent.mkdir(parents=True)
        default.write_text('wrong session')
        with patch('pathlib.Path.home', return_value=self.root), patch.dict(os.environ, CODEX_HOME=str(custom)):
            task = self.task()
            node = self.node(task, session_id=sid)
            jump = resolve_session_jump('codex', sid, 'completed')
            self.assertEqual(jump['transcript_path'], str(rollout.resolve()))
            self.assertEqual(transcript_preview(self.v2, node['id'])['text'], 'custom session')
            rollout.unlink()
            self.assertFalse(resolve_session_jump('codex', sid, 'completed')['can_open_origin'])

    def test_session_jump_codex_claude_antigravity_and_cursor(self):
        sid = str(uuid.uuid4())
        codex = self.root / '.codex'
        rollout = codex / 'sessions/2026' / f'rollout-date-{sid}.jsonl'
        claude = self.root / '.claude/projects/project' / f'{sid}.jsonl'
        ag = self.root / '.gemini/antigravity/brain' / sid / '.system_generated/logs/transcript.jsonl'
        for transcript in (rollout, claude, ag):
            transcript.parent.mkdir(parents=True)
            transcript.write_text('{}\n')
        with patch('pathlib.Path.home', return_value=self.root), patch.dict(os.environ, CODEX_HOME=''):
            fallback = resolve_session_jump('codex', sid, 'completed')
            self.assertEqual((fallback['jump_target'], fallback['fallback_cli'], fallback['transcript_path']),
                             (f'codex://threads/{sid}', f'codex resume {sid}', str(rollout.resolve())))
            database_id = str(uuid.uuid4())
            with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db:
                db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
                db.execute('INSERT INTO threads VALUES (?,?)', (database_id, str(rollout)))
                db.commit()
            self.assertTrue(resolve_session_jump('codex', database_id, 'completed')['can_open_origin'])
            self.assertFalse(resolve_session_jump('codex', str(uuid.uuid4()), 'completed', transcript_path=ag)['can_open_origin'])
            self.assertEqual(resolve_session_jump('codex', str(uuid.uuid4()), 'running')['jump_kind'], 'none')
            for state in ('running', 'starting'):
                self.assertEqual(resolve_session_jump('claude_code', sid, state)['jump_kind'], 'transcript')
            jump = resolve_session_jump('claude_code', sid, 'succeeded', cwd=str(self.root))
            self.assertEqual((jump['jump_kind'], jump['cwd']), ('claude_terminal_resume', str(self.root)))
            self.assertEqual(resolve_session_jump('antigravity', sid, 'running')['jump_target'], str(ag.resolve()))
            ag_jump = resolve_session_jump('antigravity', sid, 'succeeded', cwd=str(self.root))
            self.assertEqual((ag_jump['jump_kind'], ag_jump['jump_target'], ag_jump['transcript_path']),
                             ('antigravity_ide', sid, str(ag.resolve())))
            self.assertEqual(resolve_session_jump('cursor', sid, 'succeeded', transcript_path=ag)['jump_kind'], 'transcript')
            self.assertEqual(resolve_session_jump('cursor', sid, 'succeeded')['jump_kind'], 'none')

    def test_session_open_registered_paths_only_and_quoted_launcher(self):
        sid = str(uuid.uuid4())
        claude = self.root / '.claude/projects/project' / f'{sid}.jsonl'
        claude.parent.mkdir(parents=True)
        claude.write_text('transcript')
        directory = self.root / "quoted cwd's"
        directory.mkdir()
        task = self.task()
        with patch('pathlib.Path.home', return_value=self.root), patch('runner.v2.session_open.shutil.which', return_value='/bin/echo'), patch('runner.v2.session_open.subprocess.run') as run:
            node = self.node(task, tool='claude_code', session_id=sid, cwd=str(directory))
            preview = open_session_or_record(self.v2, node['id'])
            self.assertEqual(preview['preview_url'], f"/api/v2/sessions/{node['id']}/transcript")
            self.assertFalse(preview['opened'])
            self.v2.finish_node(node['id'], status='succeeded')
            open_session_or_record(self.v2, node['id'])
            args = run.call_args.args[0]
            self.assertEqual(args[:3], ['/usr/bin/open', '-a', 'Terminal'])
            launcher = Path(args[-1])
            self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)
            self.assertIn('quoted cwd', launcher.read_text())
            self.assertIn(f'exec /bin/echo --resume {sid}', launcher.read_text())
            run.reset_mock()
            outside = self.root / 'outside.jsonl'
            outside.write_text('outside')
            blocked = self.data / 'symlink.jsonl'
            blocked.symlink_to(outside)
            node = self.node(task, tool='cursor', transcript_path=str(blocked))
            with self.assertRaisesRegex(RunnerError, '范围内'):
                open_session_or_record(self.v2, node['id'], mode='open')
            with self.assertRaisesRegex(RunnerError, '不存在'):
                open_session_or_record(self.v2, str(claude))
            run.assert_not_called()

    def test_question_version_and_superseded_answer(self):
        task = self.task()
        first = self.v2.ask_question(task['id'], prompt_text='先回答这个')
        second = self.v2.ask_question(task['id'], prompt_text='请回答新版')
        with self.assertRaisesRegex(RunnerError, '已被新问题替代'):
            self.v2.answer_question(task['id'], first['id'], version=first['version'], answer_text='迟到的回答')
        with self.assertRaisesRegex(RunnerError, '版本已变更'):
            self.v2.answer_question(task['id'], second['id'], version=0, answer_text='旧版本')
        self.assertEqual(self.v2.get_task_detail(task['id'])['needs_user_summary'], '请回答新版')
        updated = self.v2.answer_question(task['id'], second['id'], version=1, answer_text='定了')
        self.assertEqual((updated['status'], updated['version']), ('answered', 2))
        self.assertEqual(self.v2.get_task_detail(task['id'])['needs_user'], 0)

    def test_action_actor_dedupe_and_unknown_prevents_replay(self):
        task = self.task()
        node = self.node(task)
        args = dict(task_id=task['id'], node_id=node['id'], actor='codex', action_type='fixture', payload={'x': 1})
        with self.assertRaisesRegex(RunnerError, '指定执行者'):
            self.v2.lease_action(**args, lease_owner='else')
        lease = self.v2.report('action.lease', args, 'lease-fixture')
        self.assertTrue(lease['acquired'])
        self.assertFalse(self.v2.lease_action(**args)['acquired'])
        with self.assertRaisesRegex(RunnerError, '持有人'):
            self.v2.complete_action(lease['idempotency_key'], actor='else', status='succeeded')
        result = self.v2.mark_action_unknown(lease['idempotency_key'], actor='codex', error='timeout')
        self.assertEqual(result['status'], 'unknown_needs_check')
        for operation in (lambda: self.v2.lease_action(**args),
                          lambda: self.v2.report('action.lease', args, 'lease-fixture')):
            with self.assertRaisesRegex(RunnerError, '禁止自动重新领取'):
                operation()
        self.assertEqual(self.v2.get_task_detail(task['id'])['status'], 'waiting_user')

    def test_recovery_classifies_orphans_live_pid_manual_and_uncertain_actions(self):
        orphan, live, manual, uncertain = self.task(), self.task(), self.task(owner='antigravity'), self.task()
        orphan_node = self.node(orphan, status_truth='inferred')
        live_node = self.node(live, pid=os.getpid())
        self.node(manual, tool='antigravity')
        leased_node = self.node(uncertain)
        lease = self.v2.lease_action(uncertain['id'], leased_node['id'], actor='codex', action_type='test', payload=None)
        self.assertTrue(lease['acquired'])
        self.assertEqual(self.v2.recover_on_boot(), {'interrupted': 3})
        d = self.v2.get_task_detail(orphan['id'])
        self.assertEqual(d['status'], 'interrupted')
        self.assertEqual((d['nodes'][0]['id'], d['nodes'][0]['status_truth']), (orphan_node['id'], 'fact'))
        self.assertEqual(self.v2.get_task_detail(live['id'])['nodes'][0]['id'], live_node['id'])
        self.assertEqual(self.v2.get_task_detail(live['id'])['nodes'][0]['status'], 'running')
        self.assertEqual(self.v2.get_task_detail(manual['id'])['status_detail'], '后台已重启，等待会话下次上报')
        remainder = self.v2.get_task_detail(uncertain['id'])
        self.assertEqual((remainder['status'], remainder['needs_user'], remainder['actions'][0]['status']),
                         ('waiting_user', 1, 'unknown_needs_check'))
        self.assertEqual(self.v2.recover_on_boot(), {'interrupted': 0})

    def start_http(self):
        app = App(self.store, Mock(), Mock(), self.root / 'ui')
        app.background = lambda execute: None
        thread = threading.Thread(target=app.serve, kwargs={'port': 0}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not app.http_server and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(app.http_server)

        def stop():
            if thread.is_alive():
                app.http_server.shutdown()
                thread.join(5)
                self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        url = f'http://127.0.0.1:{app.http_server.server_port}'
        overlay = patch('runner.v2.client.BASE_URL', url)
        overlay.start()
        self.addCleanup(overlay.stop)
        return app, url, stop

    def test_http_cli_csrf_and_raw_endpoints(self):
        app, url, _ = self.start_http()
        client = CTClient(self.data, self.root)
        browser = app.auth.exchange(app.auth.ticket())
        token = owner_token(self.device)
        body = json.dumps({'operation': 'task.open', 'arguments': {'title': 'HTTP'}, 'request_id': 'csrf'}).encode()
        for auth, extra in [(browser, {'X-Runner-CLI': '1'}), (token, {}), (token, {'X-Runner-CLI': '1', 'Origin': 'https://elsewhere.invalid'})]:
            request = Request(url + '/api/v2/report', data=body, headers={
                'Authorization': 'Bearer ' + auth, 'Content-Type': 'application/json', **extra})
            with self.assertRaises(HTTPError) as error:
                client.opener.open(request, timeout=2)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        request = Request(url + '/api/v2/report', data=body, headers={
            'Authorization': 'Bearer ' + browser, 'Content-Type': 'application/json',
            'X-Runner-CSRF': app.csrf})
        with client.opener.open(request, timeout=2) as response:
            self.assertIn("img-src 'self' data: blob:", response.headers['Content-Security-Policy'])
            task = json.load(response)
        image = self.data / 'materials/image.png'
        image.parent.mkdir()
        image.write_bytes(b'png fixture')
        with self.store.tx():
            self.store.db.execute(
                'INSERT INTO v2_materials(id,message_id,item_index,kind,local_path,mime_type,status,created_at) '
                'VALUES (?,?,?,?,?,?,?,?)', ('m', 's', 0, 'image', str(image), 'image/png', 'ready', 'today'))
        with client.opener.open(Request(url + '/api/v2/materials/m/raw', headers=client.headers), timeout=2) as response:
            self.assertEqual((response.headers['Content-Type'], response.read()), ('image/png', b'png fixture'))
        with self.assertRaisesRegex(RunnerError, '仅接受'):
            client._http('/api/v2/sessions/open', json.dumps({'id': 'm', 'path': str(image)}).encode())
        transcript = self.data / 'history.jsonl'
        transcript.write_text('历史记录')
        node = self.node(task, tool='cursor', transcript_path=str(transcript))
        opened = client._http('/api/v2/sessions/open', json.dumps({'id': node['id'], 'mode': 'preview'}).encode())
        self.assertEqual(client._http(opened['preview_url'])['text'], '历史记录')

    def test_http_timeout_after_commit_and_connection_refused_share_wal(self):
        _, _, stop = self.start_http()
        client = CTClient(self.data, self.root)
        self.assertEqual(client.status()['transport'], 'http')
        task = client.report('task.open', title='在线')
        http = client._http

        def committed_then_timeout(path, body):
            http(path, body)
            raise TimeoutError()

        with patch.object(client, '_http', side_effect=committed_then_timeout):
            node = client.report('node.start', report_id='node-1', task_id=task['id'], key='build',
                                 title='建库', role='owner', actor='codex', tool='codex')
        self.assertEqual(len(client.show(task['id'])['nodes']), 1)
        stop()
        self.assertEqual(client.status()['transport'], 'sqlite')
        with patch.dict(os.environ, {'STEEP_TASK_ID': task['id']}), patch('builtins.print') as output:
            rc = ct_cli.main(['--data-dir', str(self.data), '--workspace-root', str(self.root),
                              'task', 'touch', '--text', '断连期间已登记', '--truth', 'fact'])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output.call_args.args[0])['id'], task['id'])
        end = client.report('node.finish', node_id=node['id'], status='succeeded', summary='离线完成')
        with closing(sqlite3.connect(self.data / 'runner.db')) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone(), ('wal',))
            self.assertEqual(connection.execute('SELECT status FROM v2_nodes').fetchone(), ('succeeded',))
        self.assertEqual(end['status'], 'succeeded')
        self.assertEqual(client.tasks(1)[0]['doing_what'], '离线完成')
        with self.assertRaisesRegex(RunnerError, '任务不存在'):
            client.show('missing')


if __name__ == '__main__':
    unittest.main()
