"""只回收本系统拥有的终态旧运行日志，永不清理业务正文。"""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager

from .util import RunnerError, tree_size


def local_task_snapshot(store):
    """Read committed local records without waiting for the sync writer's Python lock."""
    uri = (store.directory / 'runner.db').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
        return [json.loads(row[0]) for row in db.execute('SELECT body FROM tasks')]


def storage_usage(directory):
    """Local installation size, separate from task records; never traverse iCloud."""
    directory = Path(directory)
    program_names = {'runtime', 'app', 'app-previous', 'app-legacy-before-managed',
                     'cloud-helper', 'cloud-helper.sha256', 'runner', 'steep', 'ct'}
    sizes = {'program_bytes': 0, 'task_bytes': 0, 'database_journal_bytes': 0,
             'other_bytes': 0}
    for child in directory.iterdir():
        if child.is_symlink():
            continue
        size = tree_size(child) if child.is_dir() else child.stat().st_size
        if child.name in program_names:
            key = 'program_bytes'
        elif child.name in {'runner.db-wal', 'runner.db-shm'}:
            key = 'database_journal_bytes'
        elif child.name in {'runner.db', 'runs'}:
            key = 'task_bytes'
        else:
            key = 'other_bytes'
        sizes[key] += size
    sizes['local_bytes'] = sum(sizes.values())
    return sizes


@contextmanager
def _run_directory(directory, run_id):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    runs = os.open(directory / 'runs', flags)
    try:
        run = os.open(run_id, flags, dir_fd=runs)
        try:
            yield run
        finally:
            os.close(run)
    finally:
        os.close(runs)


def _log_identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        return None
    return dict(dev=info.st_dev, ino=info.st_ino, bytes=info.st_size, mtime_ns=info.st_mtime_ns)


def cleanup_plan(store, days=14, *, locked=False):
    if type(days) is not int or days < 1:
        raise RunnerError('保留期至少1天')
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError:
        raise RunnerError('保留期超出支持范围') from None
    candidates = []
    # 只认记录明确归属、已结束任务的运行目录。未知目录不猜测删除。
    for task in (store.tasks() if locked else local_task_snapshot(store)):
        if task['status'] not in {'succeeded', 'cancelled', 'failed'}:
            continue
        if datetime.fromisoformat(task['updated_at']) >= cutoff:
            continue
        run_id = task.get('run_id', '')
        if not isinstance(run_id, str) or len(run_id) != 32 or not all(c in '0123456789abcdef' for c in run_id):
            continue
        try:
            with _run_directory(store.directory, run_id) as run:
                for name in ('events.jsonl', 'stderr.log'):
                    try:
                        identity = _log_identity(os.stat(name, dir_fd=run, follow_symlinks=False))
                    except FileNotFoundError:
                        continue
                    if identity:
                        path = store.directory / 'runs' / run_id / name
                        candidates.append(dict(path=str(path), task_id=task['id'], version=task['version'], **identity))
        except (FileNotFoundError, NotADirectoryError):
            continue
    return {'days': days, 'candidates': candidates, 'reclaimable_bytes': sum(c['bytes'] for c in candidates),
            **storage_usage(store.directory), 'sync_cleanup': '同步交接链暂不自动裁剪，避免离线设备丢失恢复依据'}


def cleanup(store, days=14):
    # 重新计算候选且持锁复核，不信任客户端传来的任意路径。
    with store.lock:
        plan = cleanup_plan(store, days, locked=True)
        cleared, reclaimed = [], 0
        for c in plan['candidates']:
            p = Path(c['path'])
            task = store.task(c['task_id'])
            if task['version'] != c['version'] or task.get('run_id') != p.parent.name:
                continue
            # 打开时不截断。只对已复核的同一个文件描述符执行清空。
            try:
                with _run_directory(store.directory, p.parent.name) as run:
                    fd = os.open(p.name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=run)
                    try:
                        identity = _log_identity(os.fstat(fd))
                        if not identity or any(c[k] != v for k, v in identity.items()):
                            continue
                        os.ftruncate(fd, 0)
                    finally:
                        os.close(fd)
            except (FileNotFoundError, NotADirectoryError):
                continue
            cleared.append(c['path'])
            reclaimed += c['bytes']
        return {'cleared': cleared, 'reclaimed_bytes': reclaimed}
