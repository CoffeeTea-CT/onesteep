"""读取原生 Agent 的上下文窗口快照，独立于累计调用用量。"""
import json
from hashlib import sha256
from pathlib import Path
import re

from ..util import atomic

_MAX_TOKEN_COUNT = 2**53 - 1


def _count(value):
    return type(value) is int and 0 <= value <= _MAX_TOKEN_COUNT


def context_usage(used, limit, source=None):
    if not _count(used) or not _count(limit) or not limit:
        return None
    value = dict(used_tokens=used, limit_tokens=limit,
                 percent=min(100, (200 * used + limit) // (2 * limit)))
    if isinstance(source, str) and source:
        value['source'] = source
    return value


def last_input_usage(used):
    if not _count(used):
        return None
    return dict(used_tokens=used, limit_tokens=None, percent=None, source='last_input')


def normalize_context_usage(value):
    value = _object(value)
    source = value.get('source')
    if source == 'last_input' and value.get('limit_tokens') is None and value.get('percent') is None:
        return last_input_usage(value.get('used_tokens'))
    normalized = context_usage(value.get('used_tokens'), value.get('limit_tokens'), source)
    if normalized and (value.get('percent') is None or value.get('percent') == normalized['percent']):
        for key in ('model', 'provider_model', 'model_match'):
            if isinstance(value.get(key), str):
                normalized[key] = value[key]
        return normalized
    return None


def _object(value):
    return value if isinstance(value, dict) else {}


def request_input_usage(usage, input_key, *cache_keys):
    """最近一次请求的输入计量。只累加同次调用的各类输入。"""
    usage = _object(usage)
    counts = [usage.get(input_key), *(usage.get(key, 0) for key in cache_keys)]
    if all(_count(value) for value in counts):
        return last_input_usage(sum(counts))
    return None


def codex_context(value, *, rollout=False):
    value = _object(value)
    if rollout:
        last = _object(value.get('last_token_usage'))
        return context_usage(last.get('total_tokens'), value.get('model_context_window'))
    last = _object(value.get('last'))
    return context_usage(last.get('totalTokens'), value.get('modelContextWindow'))


def acp_context(update):
    if update.get('sessionUpdate') == 'usage_update':
        return context_usage(update.get('used'), update.get('size'))
    return None


def claude_context(response, result):
    # Prefer the current model's full window. maxTokens is a Claude client budget that may
    # reflect its compaction threshold, so expose that denominator with an explicit basis.
    response = _object(response)
    model = response.get('model')
    if isinstance(model, str):
        selected = _object(_object(_object(result).get('modelUsage')).get(model))
        if usage := context_usage(response.get('totalTokens'), selected.get('contextWindow'), 'model_context_window'):
            usage['model'] = model
            return usage
    usage = context_usage(response.get('totalTokens'), response.get('maxTokens'), 'claude_client_budget')
    if usage and isinstance(model, str):
        usage['model'] = model
    return usage


def claude_summary_context(response):
    """Use only explicit fields from a local get_context_usage(summary) response."""
    response = _object(response)
    model = response.get('model') if isinstance(response.get('model'), str) else None
    model_usage = _object(response.get('modelUsage'))
    selected = _object(model_usage.get(model)) if model else {}
    if usage := context_usage(response.get('totalTokens'), selected.get('contextWindow'), 'model_context_window'):
        if model:
            usage['model'] = model
        return usage
    usage = context_usage(response.get('totalTokens'), response.get('maxTokens'), 'claude_client_budget')
    if usage and model:
        usage['model'] = model
    return usage


def claude_has_local_summary(version):
    # 旧客户端可能把无法识别的 detail 参数按 full 处理，触发额外的计数请求。
    if not isinstance(version, str) or not (match := re.match(r'^(\d+)\.(\d+)\.(\d+)\b', version)):
        return False
    return tuple(map(int, match.groups())) >= (2, 1, 332)


def dsh_context_pressure(value):
    # 与 DSH 桌面端使用同一份投影，依照原生计算还原 projectedTokens。
    pressure = value.get('pressureTokens')
    surface, sampled = value.get('surfaceTokens'), value.get('sampledSurfaceTokens')
    if all(_count(value) for value in (pressure, surface, sampled)):
        pressure = max(0, pressure + surface - sampled)
    return context_usage(pressure, value.get('contextWindow'), 'dsh_context_window')


def transcript_revision(path):
    if not path:
        return None
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _claude_final_revision(path, thread_id, previous, current):
    # Claude 正常退出会追加费用快照。仅允许这一种与上下文无关的记录跨过版本校验。
    if not previous or not current or previous[:2] != current[:2] or not 0 < current[2] - previous[2] <= 64 * 1024:
        return None
    try:
        with Path(path).open('rb') as transcript:
            transcript.seek(previous[2])
            lines = transcript.read(current[2] - previous[2]).splitlines()
        for line in lines:
            entry = _object(json.loads(line))
            if entry.get('type') != 'cost-state' or entry.get('sessionId') != thread_id:
                return None
    except (OSError, ValueError):
        return None
    return current if lines and transcript_revision(path) == current else None


class ContextUsageSnapshots:
    """仅保存原生实时接口返回的数字，正文发生变化时丢弃旧快照。"""

    def __init__(self, data_dir):
        self.directory = data_dir / 'direct-context'

    def _path(self, agent, thread_id):
        key = sha256(f'{agent}/{thread_id}'.encode()).hexdigest()
        return self.directory / (key + '.json')

    def load(self, agent, thread_id, path, *, model=None):
        if not (revision := transcript_revision(path)):
            return None
        try:
            with self._path(agent, thread_id).open('rb') as snapshot:
                value = _object(json.loads(snapshot.read(2048)))
        except (OSError, ValueError):
            return None
        if value.get('revision') == revision and transcript_revision(path) == revision:
            usage = normalize_context_usage(value.get('usage'))
            if usage and model and usage.get('model') and usage['model'] != model:
                return None
            return usage
        return None

    def save(self, agent, thread_id, path, revision, usage):
        current = transcript_revision(path)
        if current != revision and agent == 'claude_code':
            revision = _claude_final_revision(path, thread_id, revision, current)
        if revision is None or revision != current:
            return
        usage = normalize_context_usage(usage) if usage is not None else None
        try:
            atomic(self._path(agent, thread_id), json.dumps(dict(revision=revision, usage=usage)).encode())
        except OSError:
            # 计量持久化是附加能力，硬盘问题不影响已经收到的答复。
            pass
