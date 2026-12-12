"""本机工作区列表和来自原生目录选择器的写入入口。"""
from pathlib import Path

from ..util import RunnerError
from .legacy_workspaces import LEGACY_DRAFT_STORAGE
from .schema import TERMINAL_TASK_STATES


def workspace_list(app, *, include_binding=False):
    registry = app.direct.registry
    rows = registry.list(include_binding=True) if include_binding else registry.list()
    result = dict(workspaces=rows, workspace_id_map=registry.legacy_ids)
    if include_binding:
        result['legacy_draft_storage'] = LEGACY_DRAFT_STORAGE
        result['draft_bindings'] = {row['id']: row.pop('binding') for row in rows}
    return result


def _workspace_changed(app):
    app.direct.invalidate_workspace_index()
    if channels := getattr(app, 'feishu_channels', None):
        channels.reconcile()
    app.direct._emit({'id': None}, 'workspaces_changed')
    return workspace_list(app, include_binding=True)


def workspace_bind(app, body):
    # HTTP 层要求与 Finder 授权相同的设备 Owner 凭据。
    if set(body) - {'path', 'create'}:
        raise RunnerError('工作区登记只接受原生目录选择')
    record = app.direct.registry.bind(body.get('path'), create=body.get('create', False))
    app.direct.files.forget_workspace(Path(record['path']))
    return _workspace_changed(app)


def workspace_unbind(app, body):
    if set(body) != {'id'} or not isinstance(workspace := body['id'], str):
        raise RunnerError('请选择要解除绑定的工作区')
    store, direct = app.v2, app.direct
    terminal = sorted(TERMINAL_TASK_STATES)
    placeholders = ','.join('?' for _ in terminal)
    with store.lock, direct.lock:
        if any(job['workspace'] == workspace for job in direct.jobs.values()) or store._row(
                f'SELECT 1 FROM v2_tasks WHERE workspace=? AND status NOT IN ({placeholders}) LIMIT 1',
                (workspace, *terminal)):
            raise RunnerError('此工作区还有未结束的任务或对话，请先结束本轮')
        removed = direct.registry.unbind(workspace)
        direct.files.forget_workspace(Path(removed['path']))
    return _workspace_changed(app)
