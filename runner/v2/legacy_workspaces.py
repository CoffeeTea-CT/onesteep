"""One-time workspace registration and reference migration."""
import json
from os.path import normpath
from pathlib import Path
from uuid import uuid4

from ..util import RunnerError, canonical
from .workflows import load_yaml

LEGACY_ROUTING_PATH = '.agent/automation/coffeetea-app/routing.yaml'
LEGACY_COLLABORATION_DIR = '.coffeetea'
LEGACY_DRAFT_STORAGE = 'coffeetea-direct-drafts'
LEGACY_CREATIVE_WORKSPACE_ID = 'selfmedia'
LEGACY_WORKSPACE_IDS = frozenset({'core', 'pm', LEGACY_CREATIVE_WORKSPACE_ID, 'other'})
RETIRED_WORKFLOWS = ('pm.feishu', f'{LEGACY_CREATIVE_WORKSPACE_ID}.feishu', 'other.feishu', 'core.feishu')


def read_legacy_routing(root):
    if root is not None:
        path = Path(root) / LEGACY_ROUTING_PATH
        try:
            return load_yaml(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            pass
    return {}


def _presets(root, allowed, identity):
    rules = read_legacy_routing(root).get('workspaces', {})
    if not isinstance(rules, dict):
        raise RunnerError('旧工作区路由格式无效')
    rows = []
    for key, row in rules.items():
        if key not in LEGACY_WORKSPACE_IDS or not isinstance(row, dict):
            continue
        relative = row.get('directory')
        if not isinstance(relative, str) or '\x00' in relative:
            continue
        path = Path(normpath(root / relative))
        if path.is_relative_to(root) and allowed(path):
            device, inode = identity(path) or (None, None)
            rows.append(dict(id=key, path=str(path), device=device, inode=inode, active=True))
    return rows


def migrate_registration(value, root, *, allowed, identity, valid_id):
    if isinstance(value, list):
        old_rows = value
        presets = _presets(root, allowed, identity)
    elif isinstance(value, dict) and value.get('version') == 2 and isinstance(value.get('workspaces'), list):
        # Version 2 has already consumed the old route. Its tombstones are authoritative.
        old_rows = value['workspaces']
        presets = []
    else:
        raise RunnerError('本机工作区登记格式无效')
    entries, aliases, paths = {}, {}, {}
    for row in [*old_rows, *presets]:
        if not isinstance(row, dict) or not isinstance(row.get('path'), str) or not isinstance(row.get('id'), str):
            raise RunnerError('本机工作区登记格式无效')
        old_id, path = row['id'], Path(row['path'])
        legacy = old_id in LEGACY_WORKSPACE_IDS
        if not (legacy or valid_id(old_id)):
            raise RunnerError('本机工作区登记格式无效')
        if not allowed(path) or '..' in path.parts:
            continue
        if legacy and old_id in aliases:
            continue
        if path in paths:
            if legacy:
                aliases[old_id] = paths[path]
            continue
        workspace = f'ws-{uuid4()}' if legacy else old_id
        if workspace in entries:
            continue
        entries[workspace] = dict(id=workspace, path=str(path), name=path.name,
                                  device=row.get('device'), inode=row.get('inode'),
                                  active=row.get('active') is not False)
        paths[path] = workspace
        if legacy:
            aliases[old_id] = workspace
    return entries, aliases


def _routing_references(raw, aliases):
    value = json.loads(raw)
    if not isinstance(value, dict):
        return raw
    changed = False
    for key in ('workspace', 'account_default'):
        old = value.get(key)
        if isinstance(old, str) and old in aliases:
            value[key] = aliases[old]
            changed = True
    for key in ('routing', 'pending_route', 'snapshot'):
        if isinstance(value.get(key), dict):
            original = canonical(value[key])
            updated = _routing_references(original, aliases)
            if updated != original:
                value[key] = json.loads(updated)
                changed = True
    return canonical(value) if changed else raw


def migrate_workspace_references(store, registry):
    """Rewrite live task routing and workspace keys, preserving frozen task evidence."""
    aliases = registry.legacy_ids
    if not aliases:
        return
    with store._tx():
        # A sync pass may import additional historical tasks after first launch.
        for old, new in aliases.items():
            store.db.execute('UPDATE v2_tasks SET workspace=? WHERE workspace=?', (new, old))
            store.db.execute("UPDATE v2_messages SET link_reason=? WHERE link_rule='workspace_pending' AND link_reason=?",
                             (new, old))
        completed = store.s.meta('workspace_reference_ids_v3', {})
        pending = {old: new for old, new in aliases.items() if completed.get(old) != new}
        if not pending:
            return
        for ident, routing, config in store.db.execute(
                'SELECT id,routing_json,config_snapshot_json FROM v2_tasks').fetchall():
            updated = (_routing_references(routing, pending), _routing_references(config, pending))
            if updated != (routing, config):
                store.db.execute('UPDATE v2_tasks SET routing_json=?,config_snapshot_json=? WHERE id=?',
                                 (*updated, ident))
        store.s.setmeta('workspace_reference_ids_v3', dict(completed, **pending))
