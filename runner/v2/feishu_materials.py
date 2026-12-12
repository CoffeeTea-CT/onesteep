"""飞书消息结构还原与逐项材料下载。"""
from collections import deque
from dataclasses import dataclass
from hashlib import file_digest, sha256
from html import unescape
import json
import mimetypes
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

from ..util import canonical, now, uid

REFERENCES = ('parent_id', 'root_id', 'upper_message_id')
ATTACHMENTS = {'image', 'file'}
ORDER = re.compile(r'(?<![A-Z0-9_-])(?:[0-9]{5,}-[A-Z0-9]+|[0-9]{6,})(?![A-Z0-9_-])', re.I)
PLACEHOLDER = re.compile(r'(?:(?:麻烦|请|帮我|帮忙|先)?(?:看(?:一)?下|看看|查(?:一)?下|处理(?:一下)?)(?:这个|这条|这个问题|个问题|一下|这单)?|帮我看个问题|请看|截图|补充|图片)[吧哈。！!？?]*')
SAFE_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')


def clean_text(value, *, strip=True):
    value = str(value or '')
    if strip:
        value = value.strip()
    if re.fullmatch(r'<p(?:\s[^>]*)?>.*</p>', value, re.I | re.S):
        value = re.sub(r'</p>\s*<p(?:\s[^>]*)?>', '\n', value, flags=re.I)
        value = re.sub(r'^<p(?:\s[^>]*)?>|</p>$', '', value, flags=re.I)
        value = re.sub(r'<br\s*/?>', '\n', value, flags=re.I)
    value = unescape(value)
    return value.strip() if strip else value


def substantive(text):
    return bool(text and not PLACEHOLDER.fullmatch(text.strip()) and re.search(r'\w', text))


def message_parts(raw):
    event = raw.get('event')
    event = event if isinstance(event, dict) else raw
    message = event.get('message')
    message = message if isinstance(message, dict) else event
    sender = event.get('sender') or message.get('sender')
    sender = sender if isinstance(sender, dict) else {}
    sender_id = sender.get('sender_id') or sender.get('id') or message.get('sender_id')
    if isinstance(sender_id, dict):
        sender_id = sender_id.get('open_id')
    message = {**message, 'parent_id': message.get('parent_id') or message.get('reply_to'),
               'message_id': message.get('message_id') or message.get('id')}
    return message, sender_id, sender.get('sender_type') or sender.get('type') or message.get('sender_type')


def _content(message):
    value = (message.get('body') or {}).get('content', message.get('content', ''))
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        return parsed if isinstance(parsed, dict) else {'text': value}
    return value if isinstance(value, dict) else {}


def unpack(message):
    """返回正文、富文本标题与附件清单。渲染后的非文本事件由详情接口还原。"""
    kind = message.get('msg_type') or message.get('message_type')
    content = _content(message)
    title, refs, lines = '', [], []
    if kind == 'text':
        return clean_text(content.get('text')), '', []
    if kind == 'post':
        if 'content' not in content:
            content = next((v for v in content.values() if isinstance(v, dict) and 'content' in v), content)
        title = clean_text(content.get('title'))
        paragraphs = content.get('content')
        for line in paragraphs if isinstance(paragraphs, list) else []:
            parts = []
            for item in line if isinstance(line, list) else []:
                if not isinstance(item, dict):
                    continue
                tag = item.get('tag')
                if tag == 'text':
                    parts.append(clean_text(item.get('text'), strip=False))
                elif tag == 'a':
                    href = item.get('href') or ''
                    parts.append(f"{clean_text(item.get('text'))} ({href})" if item.get('text') else href)
                elif tag == 'at':
                    parts.append('@' + (item.get('user_name') or item.get('user_id') or ''))
                elif tag in {'img', 'media', 'file'}:
                    refs.append(('image', item.get('image_key'), None) if tag == 'img' else
                                ('file', item.get('file_key'), item.get('file_name')))
            if parts:
                lines.append(''.join(parts))
        return '\n'.join(filter(None, [title, *lines])), title, refs
    if kind in ATTACHMENTS:
        key = content.get(kind + '_key')
        return '', '', [(kind, key, content.get('file_name'))] if key else []
    return '', '', []


def response_data(payload):
    if not isinstance(payload, dict):
        raise ValueError('飞书返回格式无效')
    if payload.get('ok') is False or payload.get('code', 0) != 0 or payload.get('identity', 'bot') != 'bot':
        raise ValueError('飞书返回失败或身份不匹配')
    data = payload.get('data', payload)
    if not isinstance(data, dict):
        raise ValueError('飞书数据格式无效')
    return data


def platform_rejected(payload):
    # HTTP 网关错误和本机错误没有飞书业务拒绝凭据。
    if not isinstance(payload, dict) or payload.get('identity', 'bot') != 'bot':
        return False
    error = payload.get('error')
    code = payload.get('code') or (error.get('code') if isinstance(error, dict) else None)
    if isinstance(error, dict) and error.get('type') in {'network', 'timeout', 'transport'}:
        return False
    return str(code).isdigit() and int(code) >= 10000


class CLIError(Exception):
    def __init__(self, message, *, rejected=False):
        super().__init__(message)
        self.rejected = rejected


@dataclass(frozen=True)
class MaterialItem:
    kind: str
    status: str = 'ready'
    title: str | None = None
    text_content: str | None = None
    file_key: str | None = None
    local_path: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    error_reason: str | None = None


@dataclass(frozen=True)
class MaterialBundle:
    items: list
    source_account: str
    version: int = 1

    @property
    def readiness(self):
        usable = any(row['status'] == 'ready' and
                     (row['kind'] in ATTACHMENTS or substantive(row['text_content'])) for row in self.items)
        if not usable:
            return 'missing_critical'
        return 'partial' if any(row['status'] == 'failed' for row in self.items) else 'ready'

    @property
    def summary(self):
        parts = []
        texts = [row['text_content'] for row in self.items if row['status'] == 'ready' and row['text_content']]
        if any(row['kind'] in {'quoted_text', 'forward_item'} and row['status'] == 'ready' for row in self.items):
            parts.append('同事原文已保留')
        elif any(map(substantive, texts)):
            parts.append('正文已保留')
        orders = list(dict.fromkeys(ORDER.findall('\n'.join(texts))))
        if orders:
            parts.append('订单号 ' + '、'.join(orders))
        labels = {'image': '截图', 'file': '文件', 'quoted_text': '引用原文', 'forward_item': '转发原文'}
        counts = dict.fromkeys(labels, 0)
        for row in self.items:
            kind = row['kind']
            if kind in ATTACHMENTS or row['status'] == 'failed':
                counts[kind] += 1
                label = f'{labels[kind]} {counts[kind]}'
                if kind == 'file' and row['title']:
                    label += f"《{row['title']}》"
                if row['status'] == 'failed':
                    verb = '未下载' if kind in ATTACHMENTS else '未取得'
                    parts.append(f"{label} {verb}（{row['error_reason']}），请重发{label}")
                else:
                    parts.append(f'{label} 已下载')
        return '，'.join(parts) or '请补充业务说明、单号或截图'

    @property
    def title(self):
        candidates = [row for row in self.items if substantive(row['text_content'])]
        if not candidates:
            return '飞书材料待补充'
        business = [row for row in candidates if not ORDER.fullmatch(row['text_content'].strip())]
        first = next((row for row in business if row['title']),
                     next(iter(business or candidates)))
        value = first['title'] or first['text_content'].splitlines()[0]
        value = re.sub(r'^\s*(?:请|帮我|麻烦)?(?:看一下|看下|看看)\s*', '', value)
        value = re.sub(r'\s+', ' ', value).strip()
        order = next(iter(ORDER.findall('\n'.join(row['text_content'] for row in candidates))), None)
        if order and order not in value[:48]:
            suffix = f' ({order})'
            return value[:48-len(suffix)].rstrip() + suffix if len(suffix) < 48 else value[:48]
        return value[:48] or '飞书业务问题'


class MaterialParser:
    def __init__(self, config, root, transport):
        self.config = config
        self.root = Path(root)
        self.cli = transport

    def _detail(self, mid):
        if not SAFE_ID.fullmatch(mid):
            raise ValueError('消息标识无效')
        data = response_data(self.cli(['api', 'GET', '/open-apis/im/v1/messages/' + quote(mid),
                                       '--as', 'bot', '--format', 'json']))
        items = data.get('items')
        if (not isinstance(items, list) or not items or
                not all(isinstance(item, dict) for item in items) or items[0].get('deleted')):
            raise ValueError('引用消息不可读取')
        return items

    def _download(self, origin, shell, kind, key, title):
        directory = self.root / origin
        try:
            if not SAFE_ID.fullmatch(origin) or not SAFE_ID.fullmatch(shell) or not key:
                raise ValueError('缺少消息 ID 或资源键')
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.resolve().parent != self.root.resolve() or directory.is_symlink():
                raise ValueError('材料目录无效')
            suffix = Path(title or '').suffix.lower()
            if not re.fullmatch(r'\.[a-z0-9]{1,10}', suffix):
                suffix = '.png' if kind == 'image' else '.bin'
            name = sha256(canonical([shell, kind, key]).encode()).hexdigest()[:24] + suffix
            target = directory / name
            temporary = directory / (uid() + suffix)
            try:
                response_data(self.cli(['im', '+messages-resources-download', '--message-id', shell,
                                       '--file-key', key, '--type', kind, '--output', temporary.name,
                                       '--as', 'bot', '--format', 'json'], cwd=directory))
                if temporary.is_symlink() or not temporary.is_file():
                    raise ValueError('平台未返回文件')
                with temporary.open('rb') as stream:
                    size = temporary.stat().st_size
                    checksum = file_digest(stream, 'sha256').hexdigest()
                    if kind == 'image':
                        stream.seek(0)
                        signature = stream.read(12)
                        mime = ('image/jpeg' if signature.startswith(b'\xff\xd8\xff') else
                                'image/gif' if signature.startswith(b'GIF8') else
                                'image/webp' if signature[8:12] == b'WEBP' else
                                'image/png' if signature.startswith(b'\x89PNG\r\n\x1a\n') else
                                'application/octet-stream')
                    else:
                        mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
                temporary.replace(target)
                return MaterialItem(kind, title=title, file_key=key, local_path=str(target),
                                    mime_type=mime, size_bytes=size, sha256=checksum)
            finally:
                temporary.unlink(missing_ok=True)
        except Exception as error:
            reason = ('资源下载超时' if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) else
                      '本机无法保存资源' if isinstance(error, OSError) else '平台返回无权限或资源已过期')
            return MaterialItem(kind, 'failed', title=title, file_key=key, error_reason=reason)

    def parse(self, raw, *, skip_references=(), allow_reference=None):
        message, _, _ = message_parts(raw)
        origin = message['message_id']
        items, visited = [], {origin, *skip_references}
        queue = deque((message.get(key), 1) for key in REFERENCES)

        def append(payload, kind, shell):
            text, title, resources = unpack(payload)
            if text:
                items.append(MaterialItem(kind, title=title or None, text_content=text))
            for media_type, key, name in resources:
                items.append(self._download(origin, shell, media_type, key, name))

        def expand(detail, kind, shell):
            if (detail[0].get('msg_type') or detail[0].get('message_type')) == 'merge_forward':
                if len(detail) == 1:
                    items.append(MaterialItem('forward_item', 'failed', error_reason='平台未返回转发子消息'))
                for child in detail[1:]:
                    append(child, 'forward_item', shell)
            else:
                append(detail[0], kind, shell)

        kind = message.get('msg_type') or message.get('message_type')
        text, _, resources = unpack(message)
        needs_detail = kind == 'merge_forward' or (kind in ATTACHMENTS and not resources) or (
            kind == 'post' and not text and not resources)
        if needs_detail:
            try:
                detail = self._detail(origin)
            except Exception:
                items.append(MaterialItem(kind if kind in ATTACHMENTS else 'forward_item', 'failed',
                                          error_reason='平台未返回完整消息'))
            else:
                expand(detail, 'text', origin)
                queue.extend((detail[0].get(key), 1) for key in REFERENCES)
        else:
            append(message, 'text', origin)

        while queue:
            mid, depth = queue.popleft()
            if not mid or mid in visited or depth > 5 or (allow_reference is not None and not allow_reference(mid)):
                continue
            visited.add(mid)
            try:
                detail = self._detail(mid)
            except Exception:
                items.append(MaterialItem('quoted_text', 'failed', error_reason='平台返回无权限或消息已过期'))
                continue
            expand(detail, 'quoted_text', mid)
            queue.extend((detail[0].get(key), depth + 1) for key in REFERENCES)
        rows = [dict(vars(item), id=uid(), message_id=origin, item_index=i, task_id=None,
                     source_account=self.config['account'], created_at=now()) for i, item in enumerate(items, 1)]
        return MaterialBundle(rows, self.config['account'])
