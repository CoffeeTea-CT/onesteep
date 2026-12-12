"""Route requests within explicitly registered projects."""
import re
from pathlib import Path

from ..legacy_install import default_data_dir
from ..util import RunnerError

NEW_SELECTOR_PREFIX = re.compile(r'^(?:另开任务|新任务)[：:，,]\s*')
BOUND_COMMAND = re.compile(r'^(?:/workspace\s+|工作区[：:]\s*)([^\r\n：:]{1,160})(?=$|[\r\n：:])', re.I)
BOUND_MARKER = re.compile(r'^(?:/workspace(?=\s|$)|工作区[：:])', re.I)
BOUND_LABEL = re.compile(r'^([^\r\n：:]{1,160})[：:]')
FEISHU_SCOPE_MISSING = '此飞书通道未绑定可用工作区，请在 App 设置中重新绑定。'
FEISHU_SCOPE_OTHER = '此飞书通道只处理已绑定的工作区。请到 App 或目标工作区的通道重新发起。'
FEISHU_SCOPE_HISTORY = '这条历史任务不在此通道当前绑定的工作区内。请在 App 打开原任务继续。'
OWNER = re.compile(r'(?:(?:这单\s*)?用\s*(Codex|Claude(?: Code)?|DSH|DeepSeek Harness)\s*负责|切\s*(Codex|Claude(?: Code)?|DSH|DeepSeek Harness))', re.I)


def workspace_root(value):
    return Path(value).resolve() if value else default_data_dir() / 'workspace'


def explicit_workspace(text, registry=None):
    text = text.strip()
    if registry is not None:
        text = NEW_SELECTOR_PREFIX.sub('', text, count=1)
        if BOUND_MARKER.match(text):
            command = BOUND_COMMAND.match(text)
            if not command or not (name := command[1].strip()):
                raise RunnerError('请在工作区指令后填写已绑定的名称或 ID')
            return name
        if label := BOUND_LABEL.match(text):
            name = label[1].strip()
            if name.startswith('ws-') or registry.find_by_label(name):
                return name
    return None


def explicit_overrides(text):
    owner = OWNER.search(text)
    result = {}
    if owner:
        name = (owner[1] or owner[2]).lower()
        agent = {'codex': 'codex', 'claude': 'claude_code', 'claude code': 'claude_code',
                 'dsh': 'dsh', 'deepseek harness': 'dsh'}[name]
        result.update(owner=agent,
                      owner_source='feishu_explicit')
    return result


def feishu_workspace(registry, bound_workspace, *, text='', explicit=None, inherited=None):
    entry = registry.get(bound_workspace)
    if entry is None:
        raise RunnerError(FEISHU_SCOPE_MISSING)
    if inherited and inherited != entry['id']:
        raise RunnerError(FEISHU_SCOPE_HISTORY)
    if chosen := explicit or explicit_workspace(text, registry):
        requested = registry.find_by_label(chosen)
        if requested is None or requested['id'] != entry['id']:
            raise RunnerError(FEISHU_SCOPE_OTHER)
    return entry


def route_task(text, account, workspace=None, *, explicit=None, inherited=None, task_overrides=None,
               referenced_text='', honor_text_overrides=True, registry=None, default_workspace=None):
    if registry is None:
        raise RunnerError('请选择已绑定的工作区')
    from .local_workflow import route

    chosen = explicit or (explicit_workspace(text, registry) if honor_text_overrides else None)
    default = default_workspace
    if account == 'app':
        target = chosen or inherited or default
        entry = registry.find_by_label(target) if chosen else registry.get(target)
        if not entry:
            raise RunnerError('请选择已绑定的工作区')
        source, reason = 'app_explicit', '在 App 指定工作区'
    else:
        entry = feishu_workspace(registry, default, explicit=chosen, inherited=inherited)
        source, reason = 'feishu_binding', '使用飞书通道绑定的工作区'
        if inherited:
            source, reason = 'reply_inherited', '继承当前通道内的原任务工作区'
    overrides = explicit_overrides(text) if honor_text_overrides else {}
    result = route(entry, account, {**overrides, **(task_overrides or {})}, root=registry.root, registry=registry)
    result.update(source=source, reason=reason)
    return result


def adaptive_route(route, mode, text, *, continuation=False):
    if mode not in ('auto', 'direct'):
        raise RunnerError('请选择直接处理，或在工作区规则中定义流程')
    return route
