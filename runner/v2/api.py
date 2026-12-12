"""本机 App v2 接口，沿用 Runner 的认证与写入保护。"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import parse_qs, quote, unquote

from .. import __version__
from ..collaboration_matrix import TARGETS
from ..util import RunnerError, canonical, now, uid
from .chat import add_app_message, attachment_ids, begin_round, upload
from .direct_chat import safe_text
from .local_models import agent_capabilities, agy_catalog, local_models
from .routing import adaptive_route, route_task
from .schema import TERMINAL_TASK_STATES
from .session_open import material_raw, node_session_jump, open_session_or_record, transcript_preview
from .workflows import build_config_snapshot, load_yaml, validate_role_configs

OWNERS = TARGETS
MANUAL_OWNER_SOURCES = {'manual', 'fixed', 'app_explicit', 'feishu_explicit'}


def _read(path):
    return path.read_text(encoding='utf-8')


def _json_file(path):
    try:
        data = json.loads(_read(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _probe(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=2)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _health(app):
    home = Path.home()
    claude = _json_file(home / '.claude/settings.json')
    env = claude.get('env')
    env = env if isinstance(env, dict) else {}
    ag = _json_file(home / 'Library/Application Support/Antigravity IDE/User/settings.json')
    hook = _json_file(home / '.gemini/config/hooks.json').get('steep-runner')
    hook = hook if isinstance(hook, dict) else {}
    try:
        ag_state = _read(home / '.gemini/antigravity/antigravity_state.pbtxt')
    except OSError:
        ag_state = ''
    ag_selection = re.search(r'^last_selected_agent_model:\s*([A-Za-z0-9_.-]+)', ag_state, re.M)
    with app.s.lock:
        observed = {tool: app.v2._row(
            'SELECT model_confirmed,effort_confirmed,updated_at FROM v2_nodes WHERE tool=? '
            'AND model_confirmed IS NOT NULL ORDER BY updated_at DESC LIMIT 1', (tool,))
            for tool in ('claude_code', 'antigravity')}
    codex = app.engine.executable
    claude_bin = shutil.which('claude') or home / '.local/bin/claude'
    codex_version = _probe([str(codex), '--version']) if codex else None
    claude_version = _probe([str(claude_bin), '--version'])
    codex_login = _probe([str(codex), 'login', 'status']) if codex_version else None
    claude_auth = {}
    if claude_version:
        try:
            claude_auth = json.loads(_probe([str(claude_bin), 'auth', 'status', '--json']) or '{}')
        except ValueError:
            pass
    launch = _probe(['/bin/launchctl', 'print', f'gui/{os.getuid()}/dev.steep.app'])
    launch_running = bool(launch and re.search(r'^\s*state = running\s*$', launch, re.M))
    dispatching = (app.execution_enabled and app.bootstrap_ready and not app.s.meta('paused', False)
                   and app.s.owner()['can_execute'])
    return dict(
        codex=dict(version=codex_version, ready=bool(codex_version), login_confirmed=bool(codex_login)),
        claude_code=dict(version=claude_version, ready=bool(claude_version),
                         login_confirmed=isinstance(claude_auth, dict) and claude_auth.get('loggedIn') is True,
                         gateway_configured=bool(env.get('ANTHROPIC_BASE_URL') and
                                                 any(key in env for key in ('ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY'))),
                         model=claude.get('model') or env.get('ANTHROPIC_MODEL'),
                         effort=claude.get('effortLevel') or env.get('CLAUDE_CODE_EFFORT_LEVEL'),
                         observed=observed['claude_code']),
        antigravity=dict(hook_configured=all(hook.get(key) for key in ('PreInvocation', 'Stop', 'PreToolUse', 'PostToolUse')),
                         model=ag.get('antigravity.model') or ag.get('model'),
                         selected_model_id=ag_selection[1] if ag_selection else None,
                         observed=observed['antigravity']),
        channels=app.feishu_states(),
        launch_agent=dict(registered=launch is not None, running=launch_running),
        dispatching=dispatching,
    )


def _settings(app, *, health=True):
    root = Path(app.v2.workspace).resolve()
    from .workspace_collaboration import load_collaboration

    defaults = {}
    for project in app.direct.registry.list():
        try:
            defaults[project['id']] = load_collaboration(project, registry=app.direct.registry)['default_owner']
        except (OSError, RunnerError):
            defaults[project['id']] = None
    result = dict(models=local_models(root, include_direct=True), default_owners=defaults)
    if health:
        result['health'] = _health(app)
    return result


def _text(body, key, limit, *, optional=False):
    value = body.get(key, '' if optional else None)
    if not isinstance(value, str) or (not optional and not value.strip()) or len(value) > limit:
        raise RunnerError(f'{key} 需要有效文字，最多 {limit} 字')
    return value.strip()


def _new_task(app, body):
    store = app.v2
    goal = _text(body, 'goal', 25_000, optional=True)
    ids = attachment_ids(body)
    if not goal and not ids:
        raise RunnerError('请输入消息或添加附件')
    title = _text(body, 'title', 160, optional=True)
    request_id = _text(body, 'request_id', 100)
    space, owner, mode = (body.get(key, default) for key, default in
                          [('workspace', 'auto'), ('owner', 'auto'), ('mode', 'auto')])
    roles = validate_role_configs(body.get('role_configs', {}), partial=True)
    if set(roles) - {'owner'}:
        raise RunnerError('Bot 由工作区配置确定')
    if 'owner' in roles:
        owner = roles['owner']['agent']
    registry = app.direct.registry
    if space == 'auto':
        bound = registry.list()
        if len(bound) != 1:
            raise RunnerError('请选择一个已绑定的工作区')
        space = bound[0]['id']
    elif not registry.get(space):
        raise RunnerError('工作区已移除或不可用，请重新绑定或选择其他工作区')
    if owner not in ('auto', *OWNERS) or mode not in ('auto', 'direct'):
        raise RunnerError('主 Agent 或对话模式无效')

    def create():
        routing = route_task(goal, 'app', store.workspace, explicit=space,
                             registry=registry,
                             honor_text_overrides=False, task_overrides=(
                                 dict(owner=owner, owner_source='app_explicit') if owner != 'auto' else {}))
        if not registry.get(routing['workspace']):
            raise RunnerError('该任务匹配的工作区已移除，请选择其他工作区或重新绑定')
        routing.update(source_account=None, desensitize_required=False, role_overrides=roles)
        routing.update(source='app_explicit', reason='在 App 指定工作区')
        adaptive_route(routing, mode, goal)
        snapshot = build_config_snapshot(store.workspace, routing['workflow_path'], routing)
        task = store.open_or_get_task(title=title or (goal.splitlines()[0][:60] if goal else '附件对话'), goal=goal,
                                     entry_type='app', title_source='app_explicit' if title else 'goal',
                                     owner=routing['owner'], owner_source=routing['owner_source'],
                                     workspace=routing['workspace'], workflow_id=routing['workflow_id'])
        mid, task = add_app_message(store, task, goal, ids)
        routing.update(round_no=1, round_message_id=mid)
        return store._bump(task['id'], status='material_ready', status_detail='等待开始本轮回复',
                           status_truth='fact', last_activity_source='App',
                           dual_plan=int(routing['dual_plan']), dual_plan_source=routing['dual_plan_source'],
                           routing_json=canonical(routing), config_snapshot_json=canonical(snapshot))

    with app.settings_lock, store._tx():
        return store._replay('app.new_task', request_id, body, create)


def _owner_options(task):
    if task['entry_type'] not in {'app', 'feishu'} or task['legacy_readonly']:
        return []
    snapshot = json.loads(task['config_snapshot_json'])
    allowed = load_yaml(snapshot['workflow_yaml'])['owner']['allowed'] if 'workflow_yaml' in snapshot else OWNERS
    if snapshot.get('workflow_path') == 'builtin.local':
        from .workspace_collaboration import discover_agents
        allowed = set(allowed) & {row['id'] for row in discover_agents() if row['background'] and row['available']}
    return [owner for owner in OWNERS if owner in allowed and owner != task['owner']]


def _send_chat(store, task, body, *, answer=False):
    task_id = task['id']
    if task['entry_type'] not in {'app', 'feishu'}:
        raise RunnerError('请在原会话中继续此任务')
    ids = attachment_ids(body)
    text = _text(body, 'answer_text' if answer else 'text', 25_000, optional=True)
    if not text and not ids:
        raise RunnerError('请输入消息或添加附件')
    request_id = _text(body, 'request_id', 100, optional=True)

    def send():
        owner = body.get('owner')
        if owner and owner != task['owner'] and owner not in _owner_options(task):
            raise RunnerError('该工作流不允许选择此主 Agent')
        question = store._row("SELECT * FROM v2_questions WHERE task_id=? AND status='pending' ORDER BY rowid DESC LIMIT 1",
                              (task_id,))
        if answer and (not question or question['id'] != body.get('question_id') or question['version'] != body.get('version')):
            raise RunnerError('问题已变更，请刷新后重试')
        mid, updated = add_app_message(store, task, text, ids)
        result = begin_round(store, updated, mid, answer_to=question, answer_text=text, owner=owner)
        if question:
            store.answer_question(task_id, question['id'], version=question['version'],
                                  answer_text=text or '请查看随附材料', answer_message_id=mid)
            result = store._task(task_id)
        return result

    return store._replay('app.chat:' + task_id, request_id, body, send)


_ARCHIVE_REPORTS = ('artifacts', 'intermediate_artifacts')
_ARCHIVE_SOURCES = ('source_artifacts', 'input_artifacts')
_ARCHIVE_SOURCE_ROLES = {'input_baseline', 'inbox_manifest', 'inbox_attachment', 'conflict_snapshot', 'archive_file'}


def _archive_evidence(task):
    if not task['legacy_readonly'] or not task['legacy_body_json']:
        return
    historical = json.loads(task['legacy_body_json'])
    for group in (*_ARCHIVE_REPORTS, *_ARCHIVE_SOURCES):
        items = historical.get(group)
        if not isinstance(items, list):
            continue
        for item in items:
            if (isinstance(item, dict) and isinstance(item.get('id'), str) and item['id']
                    and (group in _ARCHIVE_REPORTS or item.get('role') in _ARCHIVE_SOURCE_ROLES)):
                yield group, item


def _read_archive_evidence(store, task_id, group, evidence_id):
    from ..inputs import archive_source_content

    with store.lock:
        task = store._task(task_id)
        matches = [item for kind, item in _archive_evidence(task) if kind == group and item['id'] == evidence_id]
        if len(matches) != 1:
            raise RunnerError('该归档任务没有此证据')
        evidence = matches[0]
        if group in _ARCHIVE_SOURCES:
            return archive_source_content(store.s, evidence)
        return store.s.artifact_content(evidence).encode(), 'text/plain; charset=utf-8'


def _detail(store, task_id):
    task = store.get_task_detail(task_id)
    task['archive_evidence'] = [
        dict(id=item['id'], group=group, name=item['name'] if isinstance(item.get('name'), str) and item['name'] else item['id'],
             download_url=f'/api/v2/tasks/{quote(task_id, safe="")}/archive-evidence/{group}/{quote(item["id"], safe="")}')
        for group, item in _archive_evidence(task)
    ]
    task['transfer_owners'] = _owner_options(task)
    task['question_sent'] = int(any(row['status'] == 'pending' and row['feishu_message_id']
                                    for row in task['questions']))
    task['material_summary'] = task['material_bundles'][-1]['summary'] if task['material_bundles'] else None
    task['result_outbox_status'] = next((row['status'] for row in reversed(task['outbox'])
                                         if row['kind'] == 'result'), None)
    observed_nodes = {event['node_id'] for event in task['events']}
    for node in task['nodes']:
        node['session_jump'] = node_session_jump(store, node['id'], events=node['id'] in observed_nodes)
    snapshot = json.loads(task['config_snapshot_json'])
    task['workflow_version'] = (load_yaml(snapshot['workflow_yaml']).get('version')
                                if 'workflow_yaml' in snapshot else None)
    return task


def _check_owner_edit(previous, current):
    if (not isinstance(current, dict) or
            {k: v for k, v in previous.items() if k != 'default_owner'} !=
            {k: v for k, v in current.items() if k != 'default_owner'}):
        raise RunnerError('Bot 设置已迁入共享角色库，请刷新后在「角色」里修改')


def api_get(app, url, scope=None):
    store = app.v2
    parts = url.path.split('/')
    if url.path == '/api/v2/sync-directory':
        from ..sync import get_sync_directory
        return {'path': get_sync_directory(store.data_dir)}
    if url.path == '/api/v2/workspaces':
        from .workspace_api import workspace_list
        return workspace_list(app, include_binding=True)
    if url.path == '/api/v2/roles':
        from .role_library import library_settings
        with app.settings_lock:
            return library_settings(app.direct.registry)
    if url.path == '/api/v2/workspaces/role-rules':
        from .workspace_role_rules import read_for
        return read_for(app.direct.registry, parse_qs(url.query).get('workspace', [''])[0])
    if url.path == '/api/v2/workspace-collaboration':
        from .workspace_collaboration import settings_for
        with app.settings_lock:
            return settings_for(app.direct.registry, parse_qs(url.query).get('workspace', [''])[0])
    if url.path == '/api/v2/role-workflows':
        from .workspace_role_workflows import read_for

        query = parse_qs(url.query)
        with app.settings_lock:
            return read_for(app.direct.registry, query.get('workspace', [''])[0], query.get('id', [None])[0])
    if url.path == '/api/v2/feishu/channels':
        return app.feishu_channels.state()
    if url.path == '/api/v2/state':
        return dict(service_ready=True, transport='http', schema_version=2, device_id=app.s.device['id'],
                    runtime=dict(version=__version__, python=sys.executable, code=str(Path(__file__).resolve().parents[2])),
                    workspace_bootstrap_ready=app.bootstrap_ready, tasks=store.list_tasks(include_legacy=True),
                    foreground_delegations=app.foreground.count(),
                    channels=app.feishu_states())
    if url.path == '/api/v2/tasks':
        limit = parse_qs(url.query).get('limit', [None])[0]
        return store.list_tasks(int(limit) if limit is not None else None)
    if url.path == '/api/v2/default-owners':
        with app.settings_lock:
            return _settings(app, health=False)['default_owners']
    if url.path == '/api/v2/direct/mention-targets':
        query = parse_qs(url.query)
        return {'targets': app.direct.mention_targets(query.get('workspace', [''])[0], query.get('owner', [''])[0])}
    if url.path == '/api/v2/direct/project-files':
        query = parse_qs(url.query)
        workspace = query.get('workspace', [''])[0]
        root = cwd = app.direct._cwd(workspace)
        if thread_id := query.get('thread_id', [None])[0]:
            thread = app.direct._get(query.get('owner', [''])[0], thread_id, query.get('origin') == ['1'])
            if thread['workspace'] != workspace:
                raise RunnerError('会话绑定的工作区不可变更')
            cwd = thread['cwd']
        return {'files': app.direct.files.search_project(cwd, root, query.get('q', [''])[0])}
    if url.path in ('/api/v2/direct/history-search', '/api/v2/direct/history-preview'):
        from . import direct_session_sources

        query = parse_qs(url.query)
        workspace = query.get('workspace', [''])[0]
        if url.path.endswith('history-search'):
            return direct_session_sources.search(app.direct, workspace, query.get('owner', ['all'])[0],
                                                 query.get('q', [''])[0], query.get('cursor', [''])[0])
        supplement = query.get('supplement', [None])[0]
        return direct_session_sources.preview(app.direct, workspace, query.get('owner', [''])[0],
                                              query.get('thread_id', [''])[0], query.get('offset', ['0'])[0],
                                              query.get('region', [None])[0],
                                              int(supplement) if supplement is not None else None)
    if url.path == '/api/v2/direct/goal':
        query = parse_qs(url.query)
        return app.direct.native_goal(dict(agent=query.get('agent', [None])[0],
                                           workspace=query.get('workspace', [None])[0],
                                           thread_id=query.get('thread_id', [None])[0],
                                           origin=query.get('origin') == ['1']))
    if url.path == '/api/v2/direct/context-usage':
        query = parse_qs(url.query)
        return app.direct.history_context_usage(
            query.get('agent', [''])[0], query.get('thread_id', [''])[0],
            query.get('history_revision', [''])[0], origin=query.get('origin') == ['1'],
            refresh=query.get('refresh') == ['1'])
    if url.path == '/api/v2/direct/threads':
        query = parse_qs(url.query)
        options = {'preview_scope': scope} if scope else {}
        return app.direct.threads(query.get('workspace', ['all'])[0], int(query.get('limit', ['60'])[0]),
                                  agent=query.get('agent', ['all'])[0], **options)
    if url.path == '/api/v2/direct/list-progress':
        return app.direct.list_progress(scope)
    if url.path == '/api/v2/direct/project-threads':
        query = parse_qs(url.query)
        return app.direct.library.project_page(query.get('workspace', [''])[0], query.get('binding', [''])[0],
                                               query.get('agent', ['all'])[0], query.get('cursor', [''])[0])
    if url.path == '/api/v2/direct/library':
        query = parse_qs(url.query)
        return app.direct.library.snapshot(query.get('workspace', ['all'])[0], query.get('agent', ['all'])[0],
                                           query.get('keep', []))
    if url.path == '/api/v2/direct/subagents':
        from .direct_subagents import snapshot

        return snapshot(app.direct, parse_qs(url.query))
    if url.path == '/api/v2/direct/question':
        query = parse_qs(url.query)
        return app.direct.questions.read({key: query.get(key, [None])[0]
                                          for key in ('run_id', 'request_id', 'thread_id')}, scope)
    if url.path == '/api/v2/direct/fork-capability':
        from .direct_forks import supported
        return {'supported': supported(app.direct.codex)}
    if len(parts) == 6 and parts[3:5] == ['direct', 'media']:
        return app.direct.read_media(parts[5], scope)
    if len(parts) == 7 and parts[3:5] == ['direct', 'threads']:
        query = parse_qs(url.query)
        local_workspace = query.get('local_workspace', [None])[0]
        options = {'local_workspace': local_workspace} if local_workspace is not None else {}
        if query.get('media') == ['lazy'] and scope is not None:
            options['media_scope'] = scope
            if query.get('fork') == ['deferred']:
                options['defer_fork'] = True
            if (known_revision := query.get('known_revision', [None])[0]) is not None:
                options['known_revision'] = known_revision
        return app.direct.detail(unquote(parts[5]), unquote(parts[6]), query.get('origin') == ['1'], **options)
    if len(parts) == 8 and parts[3:5] == ['direct', 'threads'] and parts[7] == 'changes':
        query = parse_qs(url.query)
        options = {'media_scope': scope} if query.get('media') == ['lazy'] and scope is not None else {}
        return app.direct.history_changes(unquote(parts[5]), unquote(parts[6]),
                                          query.get('since', [None])[0], query.get('origin') == ['1'], **options)
    if url.path == '/api/v2/files/read':
        query = parse_qs(url.query)
        return app.direct.files.read(query.get('path', [None])[0], scope, query.get('cwd', [None])[0])
    if url.path == '/api/v2/files/image':
        query = parse_qs(url.query)
        return {'data': app.direct.files.image(query.get('path', [None])[0], scope)}
    if url.path == '/api/v2/models':
        query = parse_qs(url.query)
        refresh = query.get('refresh') == ['antigravity']
        if query.get('agent') == ['antigravity']:
            entry = agy_catalog(app.direct.home, refresh=refresh, retry=query.get('refresh') == ['retry'])
            return {'antigravity': dict(entry, capabilities=agent_capabilities('antigravity'))}
        if query.get('refresh') == ['codex']:
            return app.direct.model_catalog(include_direct=True, refresh_codex=True)
        return app.direct.model_catalog(include_direct=True, refresh_antigravity=refresh)
    if url.path == '/api/v2/health':
        return _health(app)
    if url.path == '/api/v2/settings':
        with app.settings_lock:
            settings = _settings(app, health=False)
        return settings if parse_qs(url.query).get("health") == ["0"] else dict(settings, health=_health(app))
    if len(parts) == 8 and parts[3] == 'tasks' and parts[5] == 'archive-evidence':
        return _read_archive_evidence(store, unquote(parts[4]), parts[6], unquote(parts[7]))
    if len(parts) == 5 and parts[3] == 'tasks':
        return _detail(store, unquote(parts[4]))
    if len(parts) == 6 and parts[3] == 'sessions' and parts[5] == 'transcript':
        record = transcript_preview(store, unquote(parts[4]), include_events=True)
        record['text'] = safe_text(record['text'])
        return record
    if len(parts) == 6 and parts[3] == 'materials' and parts[5] == 'raw':
        return material_raw(store, unquote(parts[4]))
    raise RunnerError('未知 v2 接口')


def api_post(app, path, body, scope=None):
    store = app.v2
    if path == '/api/v2/direct/rename':
        return app.direct.rename_session(body)
    if path == '/api/v2/direct/codex-fast-mode':
        return app.direct.set_codex_fast_mode(body)
    if path == '/api/v2/direct/fork':
        return app.direct.forks.create(body, scope)
    if path == '/api/v2/roles':
        from .role_library import save_library
        if set(body) != {'settings', 'revision'}:
            raise RunnerError('请提供角色定义和当前版本')
        with app.settings_lock:
            return save_library(app.direct.registry, body['settings'], body['revision'])
    if path == '/api/v2/workspaces/role-rules':
        from .workspace_role_rules import save_for
        with app.settings_lock, app.direct.files.lock:
            return save_for(app.direct.registry, body)
    if path == '/api/v2/workspaces/bind':
        from .workspace_api import workspace_bind
        return workspace_bind(app, body)
    if path == '/api/v2/workspaces/unbind':
        from .workspace_api import workspace_unbind
        return workspace_unbind(app, body)
    if path == '/api/v2/workspace-collaboration':
        from .workspace_collaboration import save_for, settings_for
        with app.settings_lock:
            current = settings_for(app.direct.registry, body.get('workspace'))
            _check_owner_edit(current['settings'], body.get('settings'))
            return save_for(app.direct.registry, body.get('workspace'), body.get('settings'), body.get('revision'))
    if path == '/api/v2/role-workflows':
        from .workspace_role_workflows import write_for

        with app.settings_lock, app.direct.files.lock:
            return write_for(app.direct.registry, body)
    if path == '/api/v2/feishu/channels':
        return app.feishu_channels.configure(body)
    if path == '/api/v2/files/authorize':
        return app.direct.files.authorize(body.get('window'), body.get('paths'))
    if path == '/api/v2/direct/check-paths':
        return {'errors': app.direct.files.validate_context(body.get('paths'), scope)}
    if path == '/api/v2/files/write':
        return app.direct.files.write(body, scope)
    if path == '/api/v2/files/open':
        return app.direct.files.open(body, scope)
    if path == '/api/v2/direct/send':
        return app.direct.send(body, scope)
    if path == '/api/v2/direct/steer':
        return app.direct.steer(body, scope)
    if path == '/api/v2/direct/goal':
        return app.direct.native_goal(body, change=True)
    if path == '/api/v2/direct/stop':
        return app.direct.stop(body.get('run_id'), scope)
    if path == '/api/v2/direct/answer':
        return app.direct.questions.answer(body, scope)
    if path == '/api/v2/direct/open-codex':
        return app.direct.open_origin('codex', body.get('thread_id'), body.get('origin') is True)
    if path == '/api/v2/direct/open-origin':
        return app.direct.open_origin(body.get('agent'), body.get('thread_id'), body.get('origin') is True)
    if path == '/api/v2/attachments':
        return upload(store, body)
    if path == '/api/v2/sync-directory':
        from ..sync import get_sync_directory, set_sync_directory
        if set(body) != {'path'} or not (body['path'] is None or isinstance(body['path'], str)):
            raise RunnerError('同步目录需要路径或 null')
        with app.settings_lock:
            set_sync_directory(store.data_dir, body['path'])
            return {'path': get_sync_directory(store.data_dir)}
    if path == '/api/v2/sessions/open':
        if set(body) <= {'node_id', 'mode'} and isinstance(body.get('node_id'), str):
            if body.get('mode') not in ('origin', 'finder'):
                raise RunnerError('请选择打开原会话或在 Finder 显示记录')
            return open_session_or_record(store, body['node_id'], body['mode'])
        if set(body) <= {'id', 'mode'} and isinstance(body.get('id'), str):
            return open_session_or_record(store, body['id'], body.get('mode', 'preview'))
        raise RunnerError('仅接受已登记的会话或节点 ID')
    if path == '/api/v2/report':
        result = store.report(body.get('operation'), body.get('arguments'), body.get('request_id'))
    elif path == '/api/v2/tasks':
        result = _new_task(app, body)
    else:
        parts = path.split('/')
        if len(parts) != 6 or parts[3] != 'tasks':
            raise RunnerError('未知 v2 接口')
        task_id, action = unquote(parts[4]), parts[5]
        with store._tx():
            task = store._task(task_id, mutable=True)
            if action == 'chat' or (action == 'answer' and task['entry_type'] in {'app', 'feishu'}):
                result = _send_chat(store, task, body, answer=action == 'answer')
            elif action == 'answer':
                result = store.answer_question(task_id, body['question_id'], version=body['version'],
                                               answer_text=_text(body, 'answer_text', 25_000))
            elif action == 'stop':
                result = app.workflow_engine.stop_task(task_id, expected_round=body.get('round_no'))
            elif action == 'owner':
                if body.get('owner') not in _owner_options(task):
                    raise RunnerError('此任务当前无法转交给所选主 Agent')
                result = store.switch_task_owner(task_id, owner=body['owner'])
            elif action == 'resolve-action':
                key = _text(body, 'key', 100)
                note = _text(body, 'note', 2_000)
                state = body.get('status')
                pending = store._row('SELECT * FROM v2_actions WHERE task_id=? AND idempotency_key=?',
                                     (task_id, key))
                if not pending or pending['status'] != 'unknown_needs_check' or state not in ('succeeded', 'failed'):
                    raise RunnerError('此动作当前无法登记核查结果')
                result = store.complete_action(key, actor=pending['assigned_actor'], status=state,
                                               result={'source': 'app_user', 'note': note})
                store._event(task_id, 'action_checked_in_app', note, pending['node_id'])
            else:
                raise RunnerError('未知任务操作')
    app.workflow_engine.wake.set()
    return result
