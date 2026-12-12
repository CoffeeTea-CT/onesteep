"""在 DSH 桌面退出后，为 Steep 会话补登记原生工作区。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
from uuid import uuid4

from ..util import RunnerError, atomic, process_lock
from .dsh_sessions import dsh_home, dsh_session_id, dsh_session_summary


def _desktop_stopped():
    # CLI 也可能用同一个 Electron 可执行文件，等这些进程一并退出再写。
    try:
        result = subprocess.run(['/bin/ps', '-axo', 'comm='], capture_output=True,
                                text=True, timeout=2, check=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    executable = '/Contents/MacOS/DeepSeek Harness'
    return bool(result.stdout.strip()) and not any(
        line.strip().endswith(executable) or line.strip() == 'DeepSeek Harness'
        for line in result.stdout.splitlines()
    )


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


class DshWorkspaceAttachments:
    def __init__(self, data_dir, home):
        self.home = home
        self.registry = dsh_home(home) / 'storages/workspace.json'
        self.pending = data_dir / 'direct-context/pending-attach.json'
        self.lockfile = self.pending.with_suffix('.lock')
        self.lock = Lock()
        self.wake = Event()
        self.stop = Event()
        self.worker = None
        if self.pending.is_file():
            self._start()

    def _start(self):
        if self.worker is None:
            self.worker = Thread(target=self._run, name='dsh-workspace-attach', daemon=True)
            self.worker.start()

    def _pending(self):
        try:
            pending = json.loads(self.pending.read_bytes())
        except FileNotFoundError:
            return {}
        if not isinstance(pending, dict):
            raise ValueError('DSH 待归组记录格式无效')
        return pending

    def enqueue(self, session_id, cwd):
        if not dsh_session_id(session_id):
            return
        try:
            with self.lock, process_lock(self.lockfile):
                pending = self._pending()
                if session_id not in pending:
                    pending[session_id] = str(Path(cwd).resolve())
                    atomic(self.pending, _json_bytes(pending))
                self._start()
                self.wake.set()
        except (OSError, ValueError, RuntimeError, RunnerError):
            # 归组失败不影响原生会话及本轮答复。
            return

    def _run(self):
        delay = 0
        while not self.stop.is_set():
            self.wake.wait(delay)
            self.wake.clear()
            if self.stop.is_set():
                return
            try:
                delay = 1 if self.flush() else None
            except (OSError, ValueError, RuntimeError, RunnerError):
                delay = 5

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=3)

    def flush(self):
        """处理已落盘的会话。返回是否还需要继续检查。"""
        with self.lock, process_lock(self.lockfile):
            pending = self._pending()
            if not pending or not _desktop_stopped():
                return bool(pending)
            if self.registry.is_symlink() or not self.registry.is_file():
                return True
            original = self.registry.read_bytes()
            registry = json.loads(original)
            if not isinstance(registry, dict) or registry.get('unit') != {'name': 'workspace', 'version': 2}:
                return True
            state = registry.get('global')
            tables = registry.get('tables')
            workspaces = tables.get('workspaces') if isinstance(tables, dict) else None
            if (not isinstance(state, dict) or state.get('initialized') is not True
                    or state.get('pendingMutation') is not None
                    or not isinstance(state.get('workspaceIds'), list) or not isinstance(workspaces, dict)
                    or any(not isinstance(row, dict) or not isinstance(row.get('sessionIds'), list)
                           for row in workspaces.values())):
                return True

            remaining = pending.copy()
            registered = {sid for row in workspaces.values() for sid in row['sessionIds'] if isinstance(sid, str)}
            archived = state.get('archivedSessionIds')
            if isinstance(archived, list):
                registered.update(sid for sid in archived if isinstance(sid, str))
            now = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            changed = False
            for sid, cwd in pending.items():
                if not dsh_session_id(sid) or not isinstance(cwd, str) or sid in registered:
                    del remaining[sid]
                    continue
                summary = dsh_session_summary(sid, self.home)
                if not summary:
                    continue
                del remaining[sid]
                path = Path(summary['cwd']).resolve()
                if str(path) != cwd or not path.is_dir():
                    continue
                # 原生 attachSession 会先把会话头里的 cwd 解析为真实路径。
                path = str(path)
                workspace = next((row for row in workspaces.values() if row.get('path') == path), None)
                if workspace is None:
                    workspace_id = str(uuid4())
                    workspace = dict(path=path, title=Path(path).name or path, sessionIds=[],
                                     createdAt=now, updatedAt=now)
                    workspaces[workspace_id] = workspace
                    state['workspaceIds'].append(workspace_id)
                workspace['sessionIds'].insert(0, sid)
                workspace['updatedAt'] = now
                changed = True

            if changed:
                # 文件锁协调 Steep 自身。DSH 不参与这把锁，替换前再次核对进程与旧内容。
                if not _desktop_stopped() or self.registry.read_bytes() != original:
                    return True
                backup = self.registry.with_name(f'workspace.json.bak.{now.replace(":", "")}.{uuid4().hex}')
                atomic(backup, original, exclusive=True)
                if not _desktop_stopped() or self.registry.read_bytes() != original:
                    return True
                atomic(self.registry, _json_bytes(registry))
            if remaining != pending:
                atomic(self.pending, _json_bytes(remaining))
            return bool(remaining)
