"""One-time import of role data from the prior workspace layout."""
import json
from pathlib import Path

from ..collaboration_matrix import PARTNER_KINDS, validate_partner_roles
from ..legacy_install import INSTALL_MIGRATION_RECEIPT
from ..util import RunnerError, atomic, process_lock
from .role_library import (_document, _metadata, _read, _serialize, _target,
                           load_library, user_roles_file, validate_binding)

LEGACY_ROLE_LIBRARY = '.agent/profile/roles.json'
LEGACY_CONFIG_DIRECTORY = '.coffeetea'
LEGACY_ROUTING_FENCE = 'coffeetea-routing'
LEGACY_PROMPT_TAG = 'COFFEETEA_LOCAL_AGENT_TOOLS'


def migrate_legacy_roles(registry, legacy_root):
    if legacy_root is None:
        installation = _read(registry.data_dir / INSTALL_MIGRATION_RECEIPT)
        if installation is None:
            return
        try:
            previous_workspace = json.loads(installation)['workspace']
        except (KeyError, TypeError, ValueError) as exc:
            raise RunnerError('旧版安装迁移记录无效') from exc
        if previous_workspace is not None:
            legacy_root = previous_workspace
        else:
            legacy_root = registry.data_dir / 'workspace'
    source = Path(legacy_root) / LEGACY_ROLE_LIBRARY
    target = user_roles_file(registry.data_dir)
    receipt = registry.data_dir / 'roles-migration.json'
    with process_lock(target.with_suffix('.lock')):
        if receipt.is_file():
            return
        raw = _read(source)
        if raw is not None:
            legacy = _document(raw)
            current = load_library(registry.data_dir)
            roles = dict(current['roles'])
            for role, spec in legacy['roles'].items():
                if not isinstance(spec, dict):
                    raise RunnerError(f'旧版角色 {role} 的配置无效')
                binding = _target(spec)
                if binding and binding.get('agent') != 'codex':
                    binding['fast_mode'] = False
                definition = validate_partner_roles({role: _metadata(spec)})[role]
                imported = {**definition, **(validate_binding(binding, role) if binding else {})}
                if role in roles and roles[role] != imported:
                    raise RunnerError(f'旧版角色 {role} 与本机现有定义冲突')
                roles[role] = imported
            defaults = dict(current['default_roles'])
            for kind in PARTNER_KINDS:
                if kind in roles and 'agent' in roles[kind] and roles[kind].get('kind') == kind:
                    defaults.setdefault(kind, kind)
            atomic(target, _serialize(dict(current, roles=roles, default_roles=defaults)))
        atomic(receipt, b'{"version":1}\n')
