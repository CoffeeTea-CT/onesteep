"""Codex 和 Claude Code 原生会话的本机标题写入。"""
import json
import os
from pathlib import Path
from stat import S_ISREG

from ..codex_appserver import CodexAppServerError
from ..util import RunnerError
from .native_goals import CodexGoals
from .schema import session_uuid


_CLAUDE_TITLE_WINDOW = 64 * 1024


def _check_target(agent, thread_id, title, thread):
    if (not session_uuid(thread_id) or thread.get('id') != thread_id or thread.get('agent') != agent
            or not isinstance(title, str) or not title or title.strip() != title
            or title.splitlines() != [title] or '\x00' in title):
        raise RunnerError('原生会话标识或标题无效')


def rename_codex(thread_id, title, thread, *, executable, home):
    _check_target('codex', thread_id, title, thread)
    try:
        cwd = Path(thread['cwd']).resolve(strict=True)
        path = Path(thread['path']).resolve(strict=True)
        with CodexGoals(executable, cwd, home)._server() as server:
            def read():
                result = server.request('thread/read', {'threadId': thread_id, 'includeTurns': False}, timeout=8)
                native = result['thread']
                if (native.get('id') != thread_id or Path(native['cwd']).resolve(strict=True) != cwd
                        or Path(native['path']).resolve(strict=True) != path):
                    raise RunnerError('Codex 原生会话的目录或记录已变化')
                return native.get('name')

            if read() == title:
                return title
            server.request('thread/name/set', {'threadId': thread_id, 'name': title}, timeout=8)
            if read() == title:
                return title
            raise RunnerError('Codex 未读回新标题，请重新打开会话后重试')
    except (CodexAppServerError, OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError) as exc:
        raise RunnerError('无法更新 Codex 原生标题，请核对本机客户端与会话状态') from exc


def _claude_current_title(fd, size, thread_id):
    # Claude Agent SDK 从尾部窗口读取标题，同名重试也以该窗口为准。
    start = max(0, size - _CLAUDE_TITLE_WINDOW)
    tail = os.pread(fd, size - start, start)
    if not tail.endswith(b'\n'):
        raise RunnerError('Claude Code 原生会话记录写入未结束，请稍后重试')
    if start:
        tail = tail.partition(b'\n')[2]
    for line in reversed(tail.splitlines()):
        if b'"customTitle"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get('customTitle'), str) and entry['customTitle']:
            if entry.get('type') == 'custom-title' and entry.get('sessionId') == thread_id:
                return entry['customTitle']
            break
    return None


def rename_claude(thread_id, title, thread, *, home):
    _check_target('claude_code', thread_id, title, thread)
    try:
        projects = Path(home).resolve() / '.claude/projects'
        path = Path(thread['path'])
        expected = thread.get('_source_stamp')
        if not expected or path.parent.parent != projects or path.name != thread_id + '.jsonl':
            raise RunnerError('Claude Code 原生会话路径已变化')

        # 官方 Claude Agent SDK 的 rename_session 也以独立 JSONL 元数据行追加本机标题。
        record = dict(type='custom-title', customTitle=title, sessionId=thread_id)
        data = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(path.name, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not S_ISREG(info.st_mode) or not info.st_size:
                    raise RunnerError('Claude Code 原生会话尚未落盘')
                identity = (info.st_dev, info.st_ino)
                if identity != tuple(expected[:2]):
                    raise RunnerError('Claude Code 原生会话记录已变化，请重新打开会话后重试')
                if _claude_current_title(fd, info.st_size, thread_id) != title:
                    if os.write(fd, data) != len(data):
                        raise RunnerError('Claude Code 标题写入不完整，请检查本机存储')
                    end = os.lseek(fd, 0, os.SEEK_CUR)
                    if os.pread(fd, len(data), end - len(data)) != data:
                        raise RunnerError('Claude Code 未读回新标题，请重新打开会话后重试')
                current = path.stat(follow_symlinks=False)
                if (current.st_dev, current.st_ino) != identity:
                    raise RunnerError('Claude Code 原生会话记录已变化，请重新打开会话后重试')
                return title
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RunnerError('无法更新 Claude Code 原生标题，请核对本机会话记录') from exc
