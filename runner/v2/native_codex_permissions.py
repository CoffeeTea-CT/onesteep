"""Resolve the local Codex desktop permission picker without updating native state."""
from contextlib import closing
import json
import re
import sqlite3
import tomllib

from .schema import codex_directory

_OWNER = re.compile(r'[a-f0-9]{64}')
_SELECTION = 'permission-selection-by-host-id:local'
_RENDERER = 'electron-renderer-content-owner'
_GRANULAR = {'granular': {'sandbox_approval': False, 'rules': False, 'skill_approval': False,
                          'request_permissions': True, 'mcp_elicitations': True}}
_MODES = {
    'granular': ('granular', 'workspace-write', _GRANULAR, 'user'),
    'auto': ('ask_approval', 'workspace-write', 'on-request', 'user'),
    'guardian-approvals': ('auto_review', 'workspace-write', 'on-request', 'auto_review'),
    'read-only': ('read_only', 'read-only', 'on-request', 'user'),
    'full-access': ('full_access', 'danger-full-access', 'never', 'user'),
}


def _sqlite_selection(directory):
    path = directory / '.codex-global-state.sqlite'
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
        owner = db.execute('SELECT value FROM settings WHERE scope=? AND key=?', ('global', _RENDERER)).fetchone()
        owner = json.loads(owner[0]) if owner else None
        if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
            return {}
        scope = 'electron-owner-atoms:' + owner
        selected = db.execute('SELECT value FROM settings WHERE scope=? AND key=?', (scope, _SELECTION)).fetchone()
        return json.loads(selected[0]) if selected else {}


def _json_selection(directory):
    state = json.loads((directory / '.codex-global-state.json').read_bytes())
    owner = state.get(_RENDERER) if isinstance(state, dict) else None
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        return {}
    atoms = state.get('electron-owner-atoms:' + owner)
    return atoms.get(_SELECTION) if isinstance(atoms, dict) else {}


def native_codex_permissions(home):
    directory = codex_directory(home)
    try:
        selected = _sqlite_selection(directory)
        if selected is None:
            selected = _json_selection(directory)
    except (OSError, ValueError, sqlite3.Error):
        selected = {}
    if isinstance(selected, dict) and selected.get('kind') == 'profile':
        profile = selected.get('profileId')
        if isinstance(profile, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', profile):
            return dict(mode='custom_profile', sandbox=None, approval_policy=None, approvals_reviewer=None,
                        permission_profile=profile)
    mode = (selected.get('agentMode') if isinstance(selected, dict) and selected.get('kind') == 'agent-mode' else None)
    if not isinstance(mode, str) or mode not in _MODES:
        return dict(mode='default', sandbox=None, approval_policy=None, approvals_reviewer=None)
    label, sandbox, approval, reviewer = _MODES[mode]
    if mode == 'guardian-approvals':
        try:
            config = tomllib.loads((directory / 'config.toml').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            config = {}
        if config.get('sandbox_mode') == 'read-only' and config.get('approval_policy') in (None, 'on-request'):
            sandbox = 'read-only'
    return dict(mode=label, sandbox=sandbox, approval_policy=approval, approvals_reviewer=reviewer)
