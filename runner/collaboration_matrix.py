"""主 Agent 和协作 Bot 的角色、绑定与头像校验。"""
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
import os
import re
from struct import unpack_from
from unicodedata import category
import zlib

from . import RunnerError

SNAPSHOT_ENV = 'STEEP_COLLABORATION_SNAPSHOT'
TARGETS = ('codex', 'claude_code', 'dsh')
COLLABORATION_TARGETS = (*TARGETS, 'antigravity')
CALLERS = ('antigravity', *TARGETS)
DSH_MODEL = re.compile(r'(?:follow_client|[A-Za-z0-9_.:+-]+/[A-Za-z0-9_./:+-]+)')
DSH_EFFORT = re.compile(r'[A-Za-z0-9_-]{1,32}')
MODEL_ID = re.compile(r'[A-Za-z0-9._:/\[\]-]{1,120}')
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')
AG_ENV = ('ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA', 'ANTIGRAVITY_AGENT')
CLAUDE_ENV = ('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_SESSION_ID')
DSH_ENV = ('DSH_SHELL', 'DSH_SESSION_ID', 'DSH_PTY_SESSION_ID')
CODEX_ENV = ('CODEX_THREAD_ID', 'CODEX_SANDBOX', 'CODEX_CI', 'CODEX_MANAGED_BY_NPM')
BOT_ROLE_LABELS = {'peer': '方案 Bot', 'execution': '执行 Bot'}
BOT_KINDS = tuple(BOT_ROLE_LABELS)
BOT_ROLE_ID = re.compile(r'[a-z][a-z0-9_-]{0,31}', re.ASCII)
RESERVED_BOT_IDS = frozenset({'default', 'owner', 'constructor', 'prototype', '__proto__'})
_AVATAR_PREFIX = 'data:image/png;base64,'
_AVATAR_MAX_BYTES = 32 * 1024
_PNG_FORMATS = {0: (1, (1, 2, 4, 8, 16)), 2: (3, (8, 16)), 3: (1, (1, 2, 4, 8)),
                4: (2, (8, 16)), 6: (4, (8, 16))}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
          (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def validate_bot_role_id(value):
    if (not isinstance(value, str) or not BOT_ROLE_ID.fullmatch(value)
            or value in RESERVED_BOT_IDS):
        raise RunnerError('Bot 角色须使用可用的小写 ASCII 标识，不能使用保留标识')
    return value


def _png_avatar(value):
    if not isinstance(value, str) or not value.startswith(_AVATAR_PREFIX):
        return None
    encoded = value[len(_AVATAR_PREFIX):]
    if len(encoded) > (_AVATAR_MAX_BYTES + 2) // 3 * 4:
        return None
    try:
        raw = b64decode(encoded, validate=True)
    except (ValueError, Base64Error):
        return None
    if not 45 <= len(raw) <= _AVATAR_MAX_BYTES or raw[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    if unpack_from('>I4s', raw, 8) != (13, b'IHDR'):
        return None
    width, height, depth, color, compression, filter_mode, interlace = unpack_from('>IIBBBBB', raw, 16)
    channels, depths = _PNG_FORMATS.get(color, (0, ()))
    if (not 1 <= width <= 128 or not 1 <= height <= 128 or depth not in depths
            or compression or filter_mode or interlace not in (0, 1)):
        return None
    offset, pixels, palette, ended, after_pixels = 8, bytearray(), 0, False, False
    image = bytearray(raw[:8])
    transparent = False
    while offset + 12 <= len(raw):
        size, chunk = unpack_from('>I4s', raw, offset)
        start, end = offset + 8, offset + 8 + size
        if (end + 4 > len(raw) or not re.fullmatch(rb'[A-Za-z]{2}[A-Z][A-Za-z]', chunk)
                or zlib.crc32(raw[offset + 4:end]) != unpack_from('>I', raw, end)[0]):
            return None
        if chunk == b'IDAT':
            if after_pixels or (color == 3 and not palette):
                return None
            pixels.extend(raw[start:end])
        elif chunk == b'IEND':
            ended = size == 0 and end + 4 == len(raw)
            image.extend(raw[offset:end + 4])
            break
        else:
            after_pixels = bool(pixels)
            if chunk == b'PLTE':
                if palette or after_pixels or color in (0, 4) or not 0 < size <= 768 or size % 3:
                    return None
                palette = size // 3
                if color == 3 and palette > 2 ** depth:
                    return None
            elif chunk == b'tRNS':
                allowed = size == 2 if color == 0 else size == 6 if color == 2 else color == 3 and 0 < size <= palette
                if transparent or after_pixels or not allowed:
                    return None
                transparent = True
            elif offset != 8 and not 97 <= chunk[0] <= 122:
                return None
        # 头像只保留实际像素和透明度块，避免将压缩的配置文件、文本等附带内容交给渲染器。
        if chunk in (b'IHDR', b'PLTE', b'tRNS', b'IDAT'):
            image.extend(raw[offset:end + 4])
        offset = end + 4
    if not ended or not pixels:
        return None
    passes = _ADAM7 if interlace else ((0, 0, 1, 1),)
    rows = []
    for x, y, dx, dy in passes:
        if width > x and height > y:
            columns = (width - x + dx - 1) // dx
            rows.extend([1 + (columns * channels * depth + 7) // 8] * ((height - y + dy - 1) // dy))
    expected = sum(rows)
    try:
        stream = zlib.decompressobj()
        samples = stream.decompress(pixels, expected + 1)
    except zlib.error:
        return None
    if len(samples) != expected or not stream.eof or stream.unused_data:
        return None
    offset = 0
    for size in rows:
        if samples[offset] > 4:
            return None
        offset += size
    return _AVATAR_PREFIX + b64encode(image).decode('ascii')


def validate_bot_roles(value):
    if not isinstance(value, dict):
        raise RunnerError('Bot 角色目录须为映射')
    catalog = {}
    for role, definition in value.items():
        validate_bot_role_id(role)
        if (not isinstance(definition, dict) or not {'name', 'kind'}.issubset(definition)
                or set(definition) - {'name', 'kind', 'purpose', 'deliverable', 'avatar'}
                or not isinstance(definition['name'], str) or not definition['name'].strip()
                or len(definition['name']) > 64 or any(category(char) in {'Cc', 'Cs'} for char in definition['name'])
                or definition['kind'] not in BOT_KINDS):
            raise RunnerError(f'Bot 角色 {role} 的名称或执行语义无效')
        if role in BOT_KINDS and definition['kind'] != role:
            raise RunnerError(f'内置 Bot 角色 {role} 的执行语义不能更改')
        label = dict(name=definition['name'], kind=definition['kind'])
        for key in ('purpose', 'deliverable'):
            if key not in definition:
                continue
            description = definition[key]
            if (not isinstance(description, str) or len(description) > 2000
                    or any(category(char) in {'Cc', 'Cs'} and char not in '\t\r\n' for char in description)):
                raise RunnerError(f'Bot 角色 {role} 的职责和交付说明各最多 2,000 字')
            if description.strip():
                label[key] = description.strip()
        if 'avatar' in definition:
            avatar = _png_avatar(definition['avatar'])
            if not avatar:
                raise RunnerError(f'Bot 角色 {role} 的头像须为有效 PNG，最大 128×128 像素且不超过 32 KiB')
            label['avatar'] = avatar
        catalog[role] = label
    return catalog


def bot_roles_for(settings):
    # 设置接口、工作流和已有任务快照沿用 partner_roles，避免迁移用户数据。
    return validate_bot_roles(settings.get('partner_roles', {}))


def runtime_collaboration(settings):
    return dict(settings, partner_roles={role: {key: value for key, value in definition.items() if key != 'avatar'}
                                        for role, definition in settings.get('partner_roles', {}).items()})


def bot_bindings(settings, owner):
    targets = {**settings.get('role_defaults', {}), **settings.get('owners', {}).get(owner, {})}
    return {role: target for role, target in targets.items() if target is not None}


def bot_default_prompt(definition):
    purpose = (definition or {}).get('purpose')
    return ('\n\n【角色默认提示词】\n'
            '以下是此角色的默认视角。具体动作和交付由本轮任务及适用的工作区流程步骤决定，'
            '使用已有权限。\n' + purpose) if purpose else ''


def validate_role(item, label, *, allow_foreground=False, allow_native=False):
    error = f'{label} 的 Agent、模型、思考档位或快速模式无效'
    if not isinstance(item, dict) or set(item) - {'agent', 'model', 'effort', 'fast_mode'}:
        raise RunnerError(error)
    agent, model, effort = item.get('agent'), item.get('model'), item.get('effort')
    targets = COLLABORATION_TARGETS if allow_foreground else TARGETS
    if agent not in targets or type(item.get('fast_mode', True)) is not bool:
        raise RunnerError(error)
    if agent == 'antigravity':
        if (model is not None and (not isinstance(model, str) or not MODEL_ID.fullmatch(model))
                or effort not in (*EFFORTS, None) or item.get('fast_mode') is True):
            raise RunnerError(error)
        return dict(item, model=model or 'follow_client', effort=effort, fast_mode=False)
    if model == 'follow_client' or (allow_native and model is None):
        if (effort is not None and (not isinstance(effort, str)
                or not (DSH_EFFORT.fullmatch(effort) if agent == 'dsh' else effort in EFFORTS))):
            raise RunnerError(error)
        return dict(item, model=model, effort=effort,
                    fast_mode=False if agent == 'dsh' else item.get('fast_mode', False))
    if not isinstance(model, str):
        raise RunnerError(error)
    if agent == 'dsh':
        if (len(model) > 240 or not DSH_MODEL.fullmatch(model) or
                (effort is not None and (not isinstance(effort, str) or not DSH_EFFORT.fullmatch(effort)))):
            raise RunnerError(error)
        return dict(item, effort=effort, fast_mode=False)
    if not MODEL_ID.fullmatch(model) or effort not in (*EFFORTS, None):
        raise RunnerError(error)
    return dict(item, effort=effort, fast_mode=item.get('fast_mode', True))


def detect_caller(env=os.environ, explicit=None):
    for owner in (explicit, env.get('STEEP_TASK_OWNER')):
        if owner in CALLERS:
            return owner
    if env.get('DSH_SHELL') == '1' or env.get('DSH_SESSION_ID'):
        return 'dsh'
    if any(env.get(key) for key in AG_ENV):
        return 'antigravity'
    if env.get('CLAUDECODE') == '1' or any(env.get(key) for key in CLAUDE_ENV[1:]):
        return 'claude_code'
    if any(env.get(key) for key in CODEX_ENV):
        return 'codex'
    return None
