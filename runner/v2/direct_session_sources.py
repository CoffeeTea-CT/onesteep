"""直接对话的本机历史正文查找与引用验证。"""
from hashlib import sha256
import re
from pathlib import Path
from time import monotonic

from ..util import RunnerError
from .dsh_sessions import dsh_history


_PAGE_SIZE = 20
_PAGE_SESSIONS = 32
_PREVIEW_BUDGET = 45_000


def _digest(text):
    return sha256(text.encode('utf-8', errors='replace')).hexdigest()


def _clean(text):
    return text.replace('\r\n', '\n').replace('\r', '\n') if isinstance(text, str) else ''


def _integer(value, *, limit=10_000_000):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 12:
        value = int(value)
    if type(value) is not int or not 0 <= value <= limit:
        raise RunnerError('会话消息位置无效，请重新查找')
    return value


def _binding(direct, workspace):
    if not isinstance(workspace, str):
        raise RunnerError('请选择已绑定的工作区')
    item = next((item for item in direct.registry.list(include_binding=True) if item['id'] == workspace), None)
    if not item:
        raise RunnerError('工作区已解绑或无法访问')
    return item['binding']


def _catalog(direct, workspace, agent):
    from .direct_chat import DIRECT_AGENTS

    if agent not in ('all', *DIRECT_AGENTS):
        raise RunnerError('历史搜索的 Agent 无效')
    hidden = direct._internal()
    groups = {
        'codex': lambda: direct._codex_rows(workspace=workspace, blocked=hidden),
        'claude_code': lambda: direct._claude_rows(workspace=workspace, blocked=hidden, limit=100_000),
        'dsh': lambda: direct._dsh_rows(workspace, hidden),
        'antigravity': lambda: direct._agy_rows(workspace=workspace, blocked=hidden),
    }
    rows = {}
    for owner, get in groups.items():
        if agent not in ('all', owner):
            continue
        for row in get():
            if row['workspace'] == workspace and (owner, row['id']) not in hidden:
                rows.setdefault((owner, row['id']), row)
    return sorted(rows.values(), key=lambda row: (-row['updated_at_ms'], row['agent'], row['id']))


def _local_turns(direct, row):
    from .direct_chat import agy_turns, claude_turns, codex_turns, dsh_turns

    agent, thread = row['agent'], row['id']
    path = direct._agy_transcript(thread) if agent == 'antigravity' else row['path']
    if not path or not Path(path).is_file():
        return None
    source = direct._history_source(row, path)
    if source is None or not direct._history_allowed(source, agent=agent, thread_id=thread, origin=False, verify_owner=True):
        return None
    stamp = source.stamp()
    if not stamp or not stamp[0]:
        return None
    if agent == 'dsh':
        history = row.get('_history') or dsh_history(thread, direct.home, defer_images=True)
        if not history or not history.get('_history_consistent') or Path(history['transcript_path']) != Path(path):
            return None
        turns = dsh_turns(history)
    elif agent == 'codex':
        state = {}
        try:
            inherited = direct.forks.inherited(row)
        except RunnerError:
            return None
        turns = codex_turns(path, read_state=state, inherited=inherited)
        if not state.get('read_ok'):
            return None
    elif agent == 'claude_code':
        turns = claude_turns(path)
    else:
        turns = agy_turns(path)
    if source.stamp() != stamp or not direct._history_allowed(source, agent=agent, thread_id=thread, origin=False, verify_owner=True):
        return None
    return turns


def _summary(row):
    return {key: row[key] for key in ('agent', 'id', 'workspace', 'title', 'cwd', 'updated_at_ms')}


def _parts(turn):
    yield 'user', None, _clean(turn.get('text'))
    supplements = turn.get('supplements') or []
    if turn.get('timeline'):
        for position, entry in enumerate(turn['timeline']):
            if entry['kind'] == 'progress':
                yield 'progress', position, _clean(entry['text'])
            elif entry['kind'] == 'supplement':
                index = entry['index']
                yield 'supplement', index, _clean(supplements[index])
    else:
        for index, text in enumerate(supplements):
            yield 'supplement', index, _clean(text)
    yield 'reply', None, _clean(turn.get('reply'))


def _location(row, turn, index, region, supplement, text):
    return dict(agent=row['agent'], thread=row['id'], turn=index, region=region, supplement=supplement,
                fingerprint=_digest(text), prompt_fingerprint=_digest('\x1f'.join(
                    (turn.get('text') or '', str(turn.get('created_at') or ''), str(turn.get('turn_id') or '')))))


def _locate(row, turns, ref):
    index = _integer(ref.get('turn'))
    if index >= len(turns):
        raise RunnerError('来源消息已经移动或删除，请重新选择')
    for region, supplement, text in _parts(turn := turns[index]):
        if (ref.get('region'), ref.get('supplement')) != (region, supplement):
            continue
        actual = _location(row, turn, index, region, supplement, text)
        if any(actual[key] != ref.get(key) for key in ('fingerprint', 'prompt_fingerprint')):
            break
        return text
    raise RunnerError('来源消息已变更，请重新选择')


def _source(direct, workspace, agent, thread):
    row = direct._get(agent, thread)
    if row['workspace'] != workspace:
        raise RunnerError('来源会话与当前工作区不一致')
    turns = _local_turns(direct, row)
    if turns is None:
        raise RunnerError('这条会话的原文当前不可在本机读取')
    return row, turns


def search(direct, workspace, agent, query, cursor=''):
    binding = _binding(direct, workspace)
    query = query.strip()
    if len(query) > 120:
        raise RunnerError('搜索词最多 120 个字')
    rows = _catalog(direct, workspace, agent)
    generation = _digest(repr((workspace, binding, agent, query, [(row['agent'], row['id']) for row in rows])))[:24]
    at = offset = part_at = 0
    if cursor:
        fields = cursor.split(':')
        if len(fields) != 4 or fields[0] != generation:
            raise RunnerError('本机会话列表已更新，请重新搜索')
        at, offset, part_at = (_integer(value) for value in fields[1:])
    bound = min(len(rows), at + _PAGE_SESSIONS)
    until = monotonic() + 1.2
    matches = []
    unavailable = 0
    seen = 0
    pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
    while at < bound and (seen == 0 or monotonic() < until):
        row = rows[at]
        seen += 1
        if not pattern:
            item = _summary(row)
            path = direct._agy_transcript(row['id']) if row['agent'] == 'antigravity' else row['path']
            item['local'] = bool(path and Path(path).is_file())
            matches.append(item)
        else:
            turns = _local_turns(direct, row)
            if turns is None:
                unavailable += 1
            else:
                for index in range(offset, len(turns)):
                    turn = turns[index]
                    parts = list(_parts(turn))
                    start_part = part_at if offset == index else 0
                    for part_index in range(start_part, len(parts)):
                        region, supplement, text = parts[part_index]
                        hit = pattern.search(text)
                        if not hit:
                            continue
                        start, end = hit.span()
                        matches.append(dict(**_summary(row), at=turn.get('created_at'),
                            ref=_location(row, turn, index, region, supplement, text),
                            before=('…' if start > 55 else '') + text[max(0, start - 55):start],
                            match=text[start:end],
                            after=text[end:end + 95] + ('…' if end + 95 < len(text) else '')))
                        if len(matches) >= _PAGE_SIZE:
                            offset, part_at = ((index, part_index + 1) if part_index + 1 < len(parts)
                                               else (index + 1, 0))
                            break
                    if len(matches) >= _PAGE_SIZE:
                        break
                else:
                    offset = part_at = 0
                if (offset or part_at) and offset < len(turns):
                    break
        at += 1
        offset = part_at = 0
        if len(matches) >= _PAGE_SIZE:
            break
    if binding != _binding(direct, workspace):
        raise RunnerError('工作区绑定已变更，请重新搜索')
    return dict(rows=matches, next=f'{generation}:{at}:{offset}:{part_at}' if at < len(rows) else None,
                unreadable=unavailable, scanned=seen)


def preview(direct, workspace, agent, thread, offset=0, region=None, supplement=None):
    binding = _binding(direct, workspace)
    row, turns = _source(direct, workspace, agent, thread)
    at = _integer(offset)
    budget = _PREVIEW_BUDGET
    items = []
    for index in range(at, min(at + 14, len(turns))):
        turn = turns[index]
        fragments = []
        for kind, number, text in _parts(turn):
            if not text or (region and (kind, number) != (region, supplement)):
                continue
            ref = _location(row, turn, index, kind, number, text)
            shown = text[:min(24_500 if region else 4500, max(0, budget))]
            if shown:
                fragments.append(dict(text=shown, truncated=len(shown) < len(text), ref=ref))
                budget -= len(shown)
        items.append(dict(turn=index, at=turn.get('created_at'), messages=fragments))
        if region or budget < 4500:
            break
    if binding != _binding(direct, workspace):
        raise RunnerError('工作区绑定已变更，请重新选择')
    next_turn = items[-1]['turn'] + 1 if items else at
    result = dict(session=_summary(row), binding=binding, turns=items, next=next_turn if next_turn < len(turns) else None)
    return result


def verify(direct, workspace, references, *, outgoing=None):
    if not isinstance(references, list) or len(references) > 24:
        raise RunnerError('每轮最多选择 24 段会话来源')
    binding = _binding(direct, workspace)
    sources = {}
    for entry in references:
        if not isinstance(entry, dict) or entry.get('binding') != binding or entry.get('workspace') != workspace:
            raise RunnerError('跨会话引用的原工作区已更换，请重新选择')
        agent, thread = entry.get('agent'), entry.get('thread')
        if not isinstance(agent, str) or not isinstance(thread, str):
            raise RunnerError('跨会话引用来源无效')
        key = (agent, thread)
        if key not in sources:
            sources[key] = _source(direct, workspace, *key)
        row, turns = sources[key]
        text = _locate(row, turns, entry)
        start, end = _integer(entry.get('start')), _integer(entry.get('end'))
        excerpt = entry.get('text')
        if not isinstance(excerpt, str) or not excerpt.strip() or end <= start or text[start:end] != excerpt:
            raise RunnerError('跨会话引用原文已变更，请重新选择')
        quoted = '\n'.join('> ' + line for line in excerpt.split('\n'))
        if outgoing is not None and quoted not in outgoing:
            raise RunnerError('发送内容中的跨会话引用与来源不一致')
    if binding != _binding(direct, workspace):
        raise RunnerError('工作区绑定已变更，请重新选择')
    return {'valid': True}
