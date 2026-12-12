"""只解析本轮 Bot 提及，提供候选和诊断，不执行委派。"""
import json
import re

from .. import RunnerError
from ..collaboration_matrix import BOT_ROLE_ID, RESERVED_BOT_IDS, bot_bindings, bot_roles_for

_AGENT_NAMES = {'codex': 'Codex', 'claude_code': 'Claude Code', 'dsh': 'DSH', 'antigravity': 'Antigravity'}
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
_QUOTE = re.compile(r'^ {0,3}>')
_BLOCK_START = re.compile(r'^ {0,3}(?:#{1,6}(?:\s|$)|[-+*]\s|\d{1,9}[.)]\s)')
_INDENT = re.compile(r'^(?: {4}| {0,3}\t)')
_LINK_REFERENCE = re.compile(r'^ {0,3}\[[^\]\r\n]+\]:')
_INLINE_CODE = re.compile(r'(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)', re.S)
_HTML_LITERAL = re.compile(r'<(blockquote|pre|code)\b[^>]*>.*?(?:</\1\s*>|\Z)', re.I | re.S)
_LINK_DESTINATION = re.compile(r'(?<=\])\((?:\\.|[^()\n]|\([^()\n]*\))*\)')
_EMAIL = re.compile(r'(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
_QUALIFIER = re.compile(r'(agent|role):', re.I | re.ASCII)
_ID_TEXT = re.compile(r'[A-Za-z0-9_-]+')
_PATH_CHAR = re.compile(r'[A-Za-z0-9_/\\%+@-]')
_DUPLICATE_DOTS = re.compile(r'\.[A-Za-z0-9_.-]')
_OPAQUE_QUOTES = re.compile(
    r'“[^”]*(?:”|\Z)|「[^」]*(?:」|\Z)|『[^』]*(?:』|\Z)|‘[^’]*(?:’|\Z)|«[^»]*(?:»|\Z)'
    r'|(?<![A-Za-z0-9])"[^"\r\n]*"|(?<![A-Za-z0-9])\'[^\'\r\n]*\''
)
_OPAQUE_LINKS = re.compile(r'!?\[[^\[\]\r\n]*\](?:\((?:\\.|[^()\n]|\([^()\n]*\))*\)|\[[^\[\]\r\n]*\])')
_SENTENCE_BOUNDARY = re.compile(r'[。！？!?；;\r\n]|(?<!e\.g)(?<!i\.e)\.(?=\s|$)', re.I)
_CLAUSE_BOUNDARY = re.compile(r'[。！？!?；;，,\r\n]|(?<!e\.g)(?<!i\.e)\.(?=\s|$)', re.I)
_LIST_JOIN = re.compile(r'[ \t*_~]*(?:[、，,&]|以及|与|及|和|并|and)?[ \t*_~]*', re.I)
_ASSIGNMENT_END = re.compile(
    r'(?:(?:请|麻烦|拜托|让|由|叫|找|安排|交给|交由|委派给|委托给|用)|'
    r'\b(?:please|ask|have|let|delegate\s+to))\s*$', re.I
)
_EXAMPLE_FRAME = re.compile(
    r'^\s*(?:[#>*_-]+\s*)?(?:(?:这里|这段|此处|下文|以下|下面)?(?:只是|仅是|仅为|用作|只作|这是)?(?:一个|个)?)?'
    r'(?:(?:例如|举例|示例|比如|例子|引述|引用|转述|摘录|原文)(?=[\s：:，,。]|$)|假如|假设|'
    r'\be\.g\.(?=\s|$)|\b(?:for example|such as|suppose|quotation)\b)', re.I
)
_EXAMPLE_LEAD = re.compile(r'^\s*(?:例如|比如|举例|示例|假如|假设)')
_NEGATED_ASSIGNMENT_END = re.compile(
    r'(?:(?:不(?:要|必|用|需要|允许|可以|可|能|想|打算|准)?|别|无需|请勿|禁止)'
    r'\s*(?:(?:再|先|去|尝试|主动|替我|为我|帮我|给我)\s*)*'
    r'(?:让|请|叫|找|喊|用|派|调|调用|启动|运行|安排|委派(?:给)?|委托(?:给)?)?|'
    r"\b(?:do not|don['’]t|never|no need to|not asking)(?:\s+(?:ask|use|call|run|have|let|delegate to))?)\s*$",
    re.I,
)
_DISCUSSION = re.compile(
    r'要不要|是否|可不可以|考虑(?:让|请|用)|讨论(?:让|请|用|能否)|'
    r'\b(?:consider|wonder whether|talk about)\b', re.I
)
_CANCEL_TASK = re.compile(
    r'^(?:(?:先|暂时|现在|这轮|本轮)\s*)?(?:不(?:要|用|必|需要)|别|无需|请勿|禁止)\s*'
    r'(?:启动|运行|调用|叫|执行|处理|做|参与|接手|回复|响应|委派|派单)'
    r'(?:\s*(?:这次|本轮|此任务|这件事|(?:这个\s*)?(?:Bot|搭档)|此 Agent|这条消息))?\s*$|'
    r"^(?:please\s+)?(?:do not|don['’]t|never)\s+(?:start|run|invoke|reply|delegate)(?:\s+(?:this|at all|now))?\s*$",
    re.I
)


def _role_id(value):
    return bool(isinstance(value, str) and BOT_ROLE_ID.fullmatch(value)
                and value not in RESERVED_BOT_IDS)


def mention_targets(settings, owner, agents):
    """返回当前主 Agent 可点名的 Bot，保留客户端与角色各自的标识。"""
    available = {row['id']: row.get('available') is True for row in agents
                 if isinstance(row, dict) and row.get('id') in _AGENT_NAMES}
    targets = [dict(kind='agent', id=agent, label=_AGENT_NAMES[agent], available=ready)
               for agent, ready in available.items()]
    if settings is None:
        return targets
    bindings = bot_bindings(settings, owner)
    for role, definition in bot_roles_for(settings).items():
        target = bindings.get(role)
        agent = target.get('agent') if isinstance(target, dict) else None
        role_target = dict(kind='role', id=role, label=definition['name'],
                           available=available.get(agent, False))
        if agent in _AGENT_NAMES:
            role_target['agent'] = agent
        for field in ('avatar', 'purpose'):
            if field in definition:
                role_target[field] = definition[field]
        targets.append(role_target)
    return targets


def _blank(match):
    return ''.join('\n' if char == '\n' else ' ' for char in match.group())


def _visible_text(text):
    text = _HTML_LITERAL.sub(_blank, text)
    visible = []
    fence = None
    quoted = False
    for line in text.splitlines(keepends=True):
        block = _FENCE.match(line.rstrip('\r\n'))
        if fence is not None:
            if block and block[1][0] == fence[0] and len(block[1]) >= len(fence) and not block[2].strip():
                fence = None
        elif _QUOTE.match(line):
            quoted = True
        elif not line.strip():
            quoted = False
        elif block:
            fence = block[1]
            quoted = False
        elif _INDENT.match(line) or _LINK_REFERENCE.match(line) or (quoted and not _BLOCK_START.match(line)):
            pass
        else:
            quoted = False
            visible.append(line)
            continue
        visible.append('\n' if line.endswith('\n') else '')
    plain = _INLINE_CODE.sub(_blank, ''.join(visible))
    return _EMAIL.sub(_blank, _LINK_DESTINATION.sub(_blank, plain))


def _ends_reference(text, end):
    return end >= len(text) or not (_PATH_CHAR.match(text[end]) or _DUPLICATE_DOTS.match(text, end))


def _index(targets):
    by_id, labels = {}, {}
    for target in targets or ():
        kind, identifier, label = target.get('kind'), target.get('id'), target.get('label')
        valid = (isinstance(identifier, str) and identifier in _AGENT_NAMES if kind == 'agent'
                 else kind == 'role' and _role_id(identifier))
        if not valid or not isinstance(label, str) or not label:
            continue
        key = (kind, identifier)
        by_id.setdefault(key, target)
        labels.setdefault(label.casefold(), {})[key] = label
    # 最长名称优先。同名的 Agent 和角色仍作为同一个歧义集合。
    ordered = sorted(labels.values(), key=lambda group: -len(next(iter(group.values()))))
    return by_id, ordered


def _anchors(text):
    for marker in re.finditer('@', text):
        at = marker.start()
        if at and (_PATH_CHAR.match(text[at - 1]) or text[at - 1] == '.'):
            continue
        start = at + 1
        if start == len(text) or text[start].isspace() or text[start] in '/\\':
            continue
        qualifier = _QUALIFIER.match(text, start)
        word = _ID_TEXT.match(text, qualifier.end() if qualifier else start)
        if word and word.end() < len(text) and text[word.end()] in '/\\':
            continue
        yield at


def _references(text, labels, anchors):
    used_until = 0
    for at in anchors:
        if at < used_until:
            continue
        start = at + 1
        qualifier = _QUALIFIER.match(text, start)
        if qualifier:
            identifier = _ID_TEXT.match(text, qualifier.end())
            kind = qualifier[1].lower()
            if identifier is None:
                yield [], dict(kind=kind, reason='invalid_id'), (at, qualifier.end())
            elif _ends_reference(text, identifier.end()):
                used_until = identifier.end()
                value = identifier.group()
                if _role_id(value):
                    yield [(kind, value)], None, (at, used_until)
                else:
                    yield [], dict(kind=kind, reason='invalid_id'), (at, used_until)
            continue
        for group in labels:
            matches = [key for key, label in group.items()
                       if text[start:start + len(label)].casefold() == label.casefold()
                       and _ends_reference(text, start + len(label))]
            if matches:
                used_until = start + max(len(group[key]) for key in matches)
                yield matches, None, (at, used_until)
                break


def _identifier(target):
    kind, identifier = target
    return dict(kind=kind, id=identifier)


def _context_text(candidates, diagnostics):
    resolved = json.dumps(dict(candidates=candidates, diagnostics=diagnostics),
                          ensure_ascii=False, separators=(',', ':'))
    return (
        '本轮正文中提到的 Bot\n' + resolved +
        '\n先根据用户意图区分讨论、否定、举例和明确派工。仅在本轮明确派工时拆分任务并委派。'
        '委派使用 ct delegate 的 --agent 或 --role 参数，按候选标识选择。'
        '遇到重名、未知标识、未绑定、对象不可用或目录暂不可读时，向用户说明原因，等其明确选择。'
    )


def mention_context(text, targets):
    """返回只含安全标识的模型提示，未解析到候选或诊断时返回空字符串。"""
    if not isinstance(text, str) or '@' not in text:
        return ''
    plain = _visible_text(text)
    anchors = list(_anchors(plain))
    if not anchors:
        return ''
    if callable(targets):
        try:
            targets = targets()
        except (OSError, RunnerError, ValueError):
            return _context_text([], [dict(reason='directory_unavailable')])
    by_id, labels = _index(targets)
    candidates, diagnostics = {}, {}
    for matches, problem, _ in _references(plain, labels, anchors):
        if len(matches) > 1:
            problem = dict(reason='ambiguous', options=[_identifier(key) for key in matches])
        elif matches:
            key = matches[0]
            target = by_id.get(key)
            if target and target.get('available') is True:
                candidates[key] = _identifier(key)
                continue
            reason = 'unknown' if target is None else 'unavailable'
            if target and key[0] == 'role' and not target.get('agent'):
                reason = 'unbound'
            problem = dict(_identifier(key), reason=reason)
        if problem:
            diagnostics[json.dumps(problem, sort_keys=True)] = problem
    if not candidates and not diagnostics:
        return ''
    return _context_text(list(candidates.values()), list(diagnostics.values()))


def _requested_keys(requested):
    if not isinstance(requested, list) or not requested:
        raise RunnerError('本轮授权至少需要一个已选 Bot')
    keys = {}
    for row in requested:
        if (not isinstance(row, dict) or set(row) != {'kind', 'id'}
                or row['kind'] not in ('agent', 'role') or not _role_id(row['id'])):
            raise RunnerError('本轮 Bot 授权含有无效标识，请重新选择')
        keys[(row['kind'], row['id'])] = None
    return keys


def _mention_groups(text, references):
    keys = set()
    start = end = 0
    for matches, _, (at, tail) in references:
        if keys and not _LIST_JOIN.fullmatch(text[end:at]):
            yield keys, start, end
            keys = set()
        if not keys:
            start = at
        keys.update(matches)
        end = tail
    if keys:
        yield keys, start, end


def _prefix_start(text, regex, end):
    return max((item.end() for item in regex.finditer(text, 0, end)), default=0)


def _next_text(text, start):
    boundary = _CLAUSE_BOUNDARY.search(text, start)
    return text[start:boundary.start() if boundary else len(text)], boundary


def _check_assignment(text, start, end):
    """接受明确点名后有任务的句式。语义不清时交还用户明确确认。"""
    clause_start = _prefix_start(text, _CLAUSE_BOUNDARY, start)
    intro = text[clause_start:start].strip(' \t*_~：:')
    adjacent = ''
    if clause_start > 0 and text[clause_start - 1] in ('，', ','):
        adjacent = text[_prefix_start(text, _CLAUSE_BOUNDARY, clause_start - 1):clause_start - 1].strip()
    sentence_intro = text[_prefix_start(text, _SENTENCE_BOUNDARY, start):start]
    line_start = text.rfind('\n', 0, start)
    prior_heading = text[text.rfind('\n', 0, line_start) + 1:line_start].strip() if line_start >= 0 else ''
    if (_EXAMPLE_FRAME.match(sentence_intro) or _EXAMPLE_LEAD.match(sentence_intro) or _EXAMPLE_LEAD.match(intro)
            or (prior_heading.endswith(('：', ':')) and _EXAMPLE_FRAME.match(prior_heading))
            or _CANCEL_TASK.match(adjacent) or _NEGATED_ASSIGNMENT_END.search(intro) or _DISCUSSION.search(intro)):
        raise RunnerError('所选 Bot 出现在否定、讨论、举例或引用中，请另写明确的派工指令')
    if intro and not _ASSIGNMENT_END.search(intro):
        raise RunnerError('所选 Bot 尚未被明确派工，请在正文中写明要它完成的任务')
    suffix, boundary = _next_text(text, end)
    task = suffix.strip(' \t*_~：:')
    if not task and boundary and boundary.group() in ('，', ',', '\r', '\n'):
        tail = text[boundary.end():]
        start = len(tail) - len(tail.lstrip())
        task = _next_text(tail, start)[0].strip(' \t*_~：:')
    if _CANCEL_TASK.match(task) or _EXAMPLE_FRAME.match(task):
        raise RunnerError('所选 Bot 后没有明确的派工指令，请补充实际任务')
    if task.startswith('@') or not any(char.isalnum() for char in task):
        raise RunnerError('所选 Bot 后需要明确的任务文字')


def authorized_mentions(text, targets, requested):
    """核对已授权的 Bot 名单。任一项无法确定时整批拒绝。"""
    selected = _requested_keys(requested)
    by_id, labels = _index(targets)
    for key in selected:
        target = by_id.get(key)
        if target is None:
            raise RunnerError('所选 Bot 已移除或无法识别，请重新选择')
        if key[0] == 'role' and not target.get('agent'):
            raise RunnerError('所选 Bot 未绑定客户端，请重新选择')
        if target.get('available') is not True:
            raise RunnerError('所选 Bot 当前不可用，请重新选择')
    if not isinstance(text, str) or not text.strip():
        raise RunnerError('本轮正文缺少 Bot 名称和任务文字')
    plain = _OPAQUE_LINKS.sub(_blank, text)
    plain = _OPAQUE_QUOTES.sub(_blank, _visible_text(plain))
    references = list(_references(plain, labels, _anchors(plain)))
    for matches, _, _ in references:
        if len(matches) > 1 and set(matches).intersection(selected):
            raise RunnerError('正文中的 Bot 名称存在歧义，请使用明确的 Agent 或角色标识')
    found = set()
    for keys, start, end in _mention_groups(plain, references):
        authorized = keys.intersection(selected)
        if authorized:
            _check_assignment(plain, start, end)
            found.update(authorized)
    if found != set(selected):
        raise RunnerError('正文未明确提及所选 Bot，引用、链接和代码中的文字不能派工')
    return [dict(_identifier(key), label=by_id[key]['label']) for key in selected]
