"""从本机客户端配置生成模型目录。仅投影模型相关字段。"""
import json
import os
import subprocess
from dataclasses import dataclass, field
from threading import Event, Lock, Thread
from time import time
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit

from ..collaboration_matrix import COLLABORATION_TARGETS, TARGETS
from ..util import atomic
from .agy_partner_access import agy_executable, agy_selection
from .schema import codex_directory

AGENTS = TARGETS
MODEL_ID = re.compile(r'[\w./:-]+(?:\[1m\])?', re.ASCII)
SYNTHETIC_MODELS = ('<synthetic>',)
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')
CLAUDE_EFFORTS = EFFORTS[:-1]
AGENT_CAPABILITIES = {
    'background_owner': TARGETS,
    'rename': TARGETS,
    'aside': COLLABORATION_TARGETS,
    'fork': ('codex',),
    'subagents': ('codex',),
    'questions': ('codex',),
    'goals': ('codex', 'dsh'),
    'open_origin': ('codex', 'claude_code', 'antigravity'),
    'fast_mode': ('codex',),
    'turn_review': ('codex', 'claude_code', 'antigravity'),
}


def _read(path, parse, kind=dict):
    try:
        data = parse(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return kind()
    return data if isinstance(data, kind) else kind()


def _id(value):
    return value if isinstance(value, str) and MODEL_ID.fullmatch(value) else None


def resolve_catalog_model(model_ids, transcript_model):
    if not isinstance(transcript_model, str) or not transcript_model:
        return None
    ids = {model for model in model_ids if isinstance(model, str) and model}
    if transcript_model in ids:
        return transcript_model
    base = transcript_model.removesuffix('[1m]')
    for model in (base + '[1m]', base):
        if model in ids:
            return model
    if '/' not in transcript_model:
        matches = {model for model in ids if model.rsplit('/', 1)[-1].removesuffix('[1m]') == base}
        if len(matches) == 1:
            return matches.pop()
    return None


def _effort(value):
    return value if value in EFFORTS else None


def _entry(model, label, default, levels, fast):
    return dict(id=model, label=label or model, default_effort=default,
                efforts=list(dict.fromkeys(levels)), supports_fast_mode=fast)


def codex_model_entry(model, label, default, levels):
    entry = _entry(model, label, _effort(default), (level for level in levels if level in EFFORTS), True)
    # 持续模式只允许用户在 Codex 主对话里开启，不进入角色、后台任务或其他客户端的普通档位。
    if 'persistent' in levels and entry['efforts']:
        entry['supports_persistent'] = True
    return entry


def _codex(home, root):
    codex_dir = codex_directory(home)
    config = _read(codex_dir / 'config.toml', tomllib.loads)
    default = _id(config.get('model'))
    effort = _effort(config.get('model_reasoning_effort'))
    tier = config.get('service_tier')
    required = {}
    if default:
        required[default] = effort
    cache = _read(codex_dir / 'models_cache.json', json.loads).get('models', [])
    models = {}
    for row in cache if isinstance(cache, list) else []:
        if not isinstance(row, dict):
            continue
        model = _id(row.get('slug') or row.get('id'))
        if not model or (row.get('visibility') != 'list' and model not in required):
            continue
        raw_levels = row.get('supported_reasoning_levels')
        levels = [x.get('effort') if isinstance(x, dict) else x
                  for x in (raw_levels if isinstance(raw_levels, list) else [])]
        models[model] = codex_model_entry(model, row.get('display_name'), row.get('default_reasoning_level'), levels)
    for model, level in required.items():
        if model not in models:
            models[model] = dict(_entry(model, model, level, [level] if level else [], True),
                                 from_config_only=True)
    return dict(default_model=default, default_effort=effort, service_tier=tier if tier in ('priority', 'flex') else None,
                fast_mode=tier == 'priority', models=list(models.values()))


def _magpie_efforts(home, base_url):
    if not isinstance(base_url, str):
        return {}
    try:
        endpoint = urlsplit(base_url)
    except ValueError:
        return {}
    config = home / '.config/magpie'
    gateway = _read(config / 'gateway.json', json.loads)
    if endpoint.scheme not in ('http', 'https') or not endpoint.netloc or endpoint.netloc != gateway.get('addr'):
        return {}
    efforts = {}
    for provider in _read(config / 'plugin-providers.json', json.loads, list):
        if not isinstance(provider, dict) or provider.get('signedIn') is not True:
            continue
        source = _id(provider.get('id'))
        rows = provider.get('models')
        if not source or not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get('reasoning') is not True:
                continue
            model = _id(row.get('id'))
            variants = row.get('variants')
            if model and isinstance(variants, list):
                efforts[f'{source}/{model}'] = [level for level in CLAUDE_EFFORTS if level in variants]
    return efforts


def _claude(home):
    settings = _read(home / '.claude/settings.json', json.loads)
    raw_env = settings.get('env')
    if not isinstance(raw_env, dict):
        raw_env = {}
    keys = ('ANTHROPIC_MODEL', 'CLAUDE_CODE_EFFORT_LEVEL', 'CLAUDE_CODE_MODEL_CAPABILITIES',
            *(f'ANTHROPIC_DEFAULT_{name}_MODEL' for name in ('SONNET', 'OPUS', 'HAIKU')))
    env = {key: raw_env[key] for key in keys if isinstance(raw_env.get(key), str)}
    default = _id(settings.get('model') or env.get('ANTHROPIC_MODEL'))
    if default and default.removesuffix('[1m]') in ('sonnet', 'opus', 'haiku'):
        base = default.removesuffix('[1m]')
        resolved = _id(env.get(f'ANTHROPIC_DEFAULT_{base.upper()}_MODEL'))
        if resolved:
            default = resolved + ('[1m]' if default.endswith('[1m]') and not resolved.endswith('[1m]') else '')
        else:
            default = _id(env.get('ANTHROPIC_MODEL')) or default
    effort = _effort(settings.get('effortLevel') or env.get('CLAUDE_CODE_EFFORT_LEVEL')) or 'high'
    caps = {}
    for row in env.get('CLAUDE_CODE_MODEL_CAPABILITIES', '').split(';'):
        model, sep, value = row.partition('=')
        model = _id(model.strip())
        if sep and model and (model == default or not model.startswith('mythos-magpie-')):
            caps[model] = {x.strip() for x in value.split(',')}
    picker = settings.get('modelPicker')
    options = picker.get('options') if isinstance(picker, dict) else None
    labels = {}
    for row in options if isinstance(options, list) else []:
        if not isinstance(row, dict):
            continue
        model = _id(row.get('model'))
        if model and (model == default or not model.startswith('mythos-magpie-')):
            label = row.get('label')
            labels.setdefault(model, label if isinstance(label, str) else model)
    if labels:
        # 新会话先展示与默认模型同一来源的选项，来源内沿用客户端菜单顺序。
        provider = default.split('/', 1)[0] + '/' if default and '/' in default else ''
        ids = sorted(labels, key=lambda model: not model.startswith(provider))
    else:
        ids = list(caps)
    ids = list(dict.fromkeys(([default] if default else []) + ids))
    gateway_efforts = _magpie_efforts(home, raw_env.get('ANTHROPIC_BASE_URL'))
    models = []
    for model in ids:
        base = model.removesuffix('[1m]')
        flags = caps.get(model, caps.get(base))
        if flags is None:
            levels = gateway_efforts.get(base, [])
        else:
            levels = ['low', 'medium', 'high'] if 'effort' in flags else []
            levels += [level for level in ('xhigh', 'max') if level + '_effort' in flags]
        preferred = effort if effort in levels else (levels[-1] if levels else None)
        models.append(_entry(model, labels.get(model), preferred, levels, False))
    return dict(default_model=default, default_effort=effort, fast_mode=False, models=models)


def claude_model_ids(home):
    return [model['id'] for model in _claude(home)['models']]


def local_models(root, home=None, *, include_direct=False, refresh_antigravity=False, wait_antigravity=False):
    home = Path(home or Path.home())
    from .dsh_runtime import dsh_catalog

    result = dict(codex=_codex(home, Path(root)), claude_code=_claude(home), dsh=dsh_catalog(home))
    from .workspace_collaboration import agent_binary
    for agent in ('codex', 'claude_code'):
        result[agent]['available'] = bool(agent_binary(agent, home))
    if include_direct:
        result['antigravity'] = agy_catalog(home, refresh=refresh_antigravity, wait=wait_antigravity)
    for agent, entry in result.items():
        entry['capabilities'] = agent_capabilities(agent)
    return result


def agent_capabilities(agent):
    return {name: agent in supported for name, supported in AGENT_CAPABILITIES.items()}


def agent_default(catalog, agent):
    entry = catalog[agent]
    model = entry['default_model']
    selected = next((row for row in entry['models'] if row['id'] == model), None)
    return dict(agent=agent, model=model, effort=(entry['default_effort'] if selected and
                entry['default_effort'] in selected['efforts'] else (selected or {}).get('default_effort')),
                fast_mode=entry['fast_mode'])


# 官方 ACP 仅用于用户主动打开的直接对话。后台 AGENTS 只包含可无人值守的提供方。
DIRECT_AGENTS = COLLABORATION_TARGETS
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_AGY_CACHE = {}
_AGY_LOCK = Lock()
_AGY_STALE_AFTER = 1800
_AGY_REFRESH_INTERVAL = 300
_AGY_EMPTY_RETRY_INTERVAL = 5
_AGY_UPGRADE_GRACE = 7 * 86400
_AGY_FETCH_TIMEOUT = 8


@dataclass
class _AgyCache:
    identity: dict
    updated_at: float = 0
    models: list = field(default_factory=list)
    attempted_at: float = 0
    pending: Event | None = None
    upgraded: bool = False


def _agy_cache_path(home):
    return home / '.cache/steep/agy_models_cache.json'


def _agy_identity(executable):
    try:
        executable = str(Path(executable).resolve())
        info = Path(executable).stat()
    except (OSError, RuntimeError):
        return None
    return dict(executable=executable, mtime_ns=info.st_mtime_ns, size=info.st_size)


def _read_agy_cache(home, identity):
    record = _read(_agy_cache_path(home), json.loads)
    executable = record.get('executable')
    if not isinstance(executable, str) or not executable:
        return _AgyCache(identity)
    try:
        record['executable'] = str(Path(executable).resolve())
    except (OSError, RuntimeError, ValueError):
        return _AgyCache(identity)
    models, updated_at = record.get('models'), record.get('updated_at')
    if (record['executable'] == identity['executable']
            and type(updated_at) in (int, float) and 0 < updated_at <= time()
            and isinstance(models, list) and models
            and all(isinstance(row, dict) and isinstance(row.get('id'), str)
                    and isinstance(row.get('label'), str) and isinstance(row.get('efforts'), list)
                    and 'default_effort' in row for row in models)):
        upgraded = any(record.get(key) != value for key, value in identity.items())
        # 同路径原地升级时仍可使用最近一次成功目录，同时按新版本立即复核。
        if not upgraded or (executable == identity['executable'] and time() - updated_at < _AGY_UPGRADE_GRACE):
            return _AgyCache(identity, updated_at, models, upgraded=upgraded)
    return _AgyCache(identity)


def parse_agy_models(raw):
    models = {}
    for line in _ANSI.sub('', raw).splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) != 2 or not re.fullmatch(r'[a-z][a-z0-9.-]*-[a-z0-9.-]+', fields[0]):
            continue
        model, label = fields
        family, level = agy_selection(model)
        if not level:
            models[model] = _entry(model, label, None, [], False)
            continue
        row = models.setdefault(family, _entry(family, re.sub(r'\s+\(\w+\)$', '', label), None, [], False))
        row.setdefault('model_ids', {})[level] = model
    for row in models.values():
        row['efforts'] = [level for level in EFFORTS if level in row.get('model_ids', {})]
        if row['efforts']:
            row['default_effort'] = 'medium' if 'medium' in row['efforts'] else row['efforts'][0]
    return list(models.values())


def _fetch_agy(home, cache, finished):
    executable = cache.identity['executable']
    snapshot = None
    try:
        result = subprocess.run([executable, 'models'], capture_output=True, text=True, check=True,
                                timeout=_AGY_FETCH_TIMEOUT, env={**os.environ, 'HOME': str(home)})
        models = parse_agy_models(result.stdout)
        if not models or _agy_identity(executable) != cache.identity:
            return
        updated_at = time()
        with _AGY_LOCK:
            if _AGY_CACHE.get(home) is not cache:
                return
        snapshot = updated_at, models
        try:
            atomic(_agy_cache_path(home), json.dumps(dict(cache.identity, updated_at=updated_at, models=models),
                                                    ensure_ascii=False).encode('utf-8'))
        except OSError:
            pass
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return
    finally:
        # 包括解析异常在内的所有退出路径都必须释放等待者，允许原窗口重试。
        with _AGY_LOCK:
            if snapshot and _AGY_CACHE.get(home) is cache:
                cache.updated_at, cache.models = snapshot
                cache.upgraded = False
            cache.pending = None
            finished.set()


def agy_catalog(home, *, refresh=False, wait=False, retry=False):
    """Serve a known directory immediately, revalidating it in the background."""
    home = Path(home).resolve()
    executable = agy_executable(home)
    identity = _agy_identity(executable) if executable else None
    models, pending = [], None
    with _AGY_LOCK:
        if identity is None:
            _AGY_CACHE.pop(home, None)
        else:
            cache = _AGY_CACHE.get(home)
            if cache is None or cache.identity != identity:
                cache = _AGY_CACHE[home] = _read_agy_cache(home, identity)
            now = time()
            if cache.upgraded and now - cache.updated_at >= _AGY_UPGRADE_GRACE:
                cache.models, cache.upgraded = [], False
            stale = cache.models and now - cache.updated_at >= _AGY_STALE_AFTER
            elapsed = now - (cache.attempted_at if cache.upgraded else max(cache.updated_at, cache.attempted_at))
            interval = _AGY_REFRESH_INTERVAL if cache.models else _AGY_EMPTY_RETRY_INTERVAL
            due = (refresh or stale or cache.upgraded) and elapsed >= interval
            if cache.pending is None and (due or (retry and not cache.models)):
                cache.attempted_at = now
                cache.pending = Event()
                try:
                    Thread(target=_fetch_agy, args=(home, cache, cache.pending), daemon=True).start()
                except RuntimeError:
                    cache.pending = None
                    raise
            models, pending = cache.models, cache.pending
    if wait and pending and not models:
        pending.wait(_AGY_FETCH_TIMEOUT + 1)
        with _AGY_LOCK:
            if _AGY_CACHE.get(home) is cache:
                models, pending = cache.models, cache.pending
    try:
        raw = (home / '.gemini/antigravity/antigravity_state.pbtxt').read_text(encoding='utf-8')
        match = re.search(r'^last_selected_agent_model:\s*"?([\w.-]+)', raw, re.M)
    except (OSError, UnicodeError):
        match = None
    model, effort = agy_selection(match[1] if match else None)
    selected = next((row for row in models if row['id'] == model), None)
    if identity is None:
        model, effort, models = None, None, []
    else:
        if selected is None:
            model, effort = 'follow_client', None
        elif effort not in selected['efforts']:
            effort = selected['default_effort']
        models = [_entry('follow_client', '跟随客户端', None, [], False), *models]
    return dict(default_model=model, default_effort=effort, fast_mode=False, models=models,
                available=identity is not None, loading=bool(pending))
