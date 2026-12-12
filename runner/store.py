"""本机 SQLite 事务、设备状态与历史记录的存储。"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .util import RunnerError, canonical, digest


class Store:
    def __init__(self, directory, device, workspace=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.device = device
        self.workspace = workspace
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.directory / 'runner.db', isolation_level=None, check_same_thread=False)
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS received(id TEXT PRIMARY KEY, digest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifact_objects(hash TEXT PRIMARY KEY, content TEXT NOT NULL);
        ''')

    def artifact_meta(self, artifact):
        result = dict(artifact)
        content = result.pop('content', None)
        key = result.get('sha256')
        if not result.get('id') or not isinstance(key, str) or len(key) != 64:
            raise RunnerError('产物ID或hash不完整')
        if content is not None:
            if not isinstance(content, str) or not content.strip() or digest(content.encode()) != key:
                raise RunnerError('产物正文与hash不一致')
            previous = self.db.execute('SELECT content FROM artifact_objects WHERE hash=?', (key,)).fetchone()
            if previous and previous[0] != content:
                raise RunnerError('本机同hash产物内容冲突，停止写入')
            self.db.execute('INSERT OR IGNORE INTO artifact_objects VALUES (?,?)', (key, content))
        elif not self.db.execute('SELECT 1 FROM artifact_objects WHERE hash=?', (key,)).fetchone():
            raise RunnerError('产物正文尚未收齐')
        result['content_ref'] = key
        return result

    def artifact_content(self, artifact):
        with self.lock:
            key = artifact.get('sha256')
            row = self.db.execute('SELECT content FROM artifact_objects WHERE hash=?', (key,)).fetchone()
            content = row[0] if row else artifact.get('content')
            if not isinstance(content, str) or digest(content.encode()) != key:
                raise RunnerError('产物正文缺失或校验失败')
            return content

    @contextmanager
    def tx(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    def meta(self, key, default=None):
        with self.lock:
            row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def setmeta(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, canonical(value)))

    def owner(self):
        value = self.meta('ownership', {'owner': None, 'epoch': 0})
        return {**value, 'can_execute': value['owner'] == self.device['id'] and not self.meta('relinquished', False) and not self.meta('authority_blocked', False)}

    def guard(self):
        if not self.owner()['can_execute']:
            raise RunnerError('本机不是执行主机；请先同步并完成交接')

    def task(self, task_id):
        with self.lock:
            row = self.db.execute('SELECT body FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not row:
                raise RunnerError('任务不存在')
            return json.loads(row[0])

    def tasks(self):
        with self.lock:
            return sorted((json.loads(r[0]) for r in self.db.execute('SELECT body FROM tasks')), key=lambda t: t.get('updated_at') or '', reverse=True)

    def snapshot(self):
        with self.lock:
            return {'tasks': self.tasks(), 'actions': [json.loads(r[0]) for r in self.db.execute('SELECT body FROM actions')],
                    'requests': [list(r) for r in self.db.execute('SELECT * FROM requests')], 'paused': self.meta('paused', False),
                    'channels': {k: json.loads(v) for k, v in self.db.execute("SELECT key,value FROM meta WHERE key LIKE 'feishu:%'")}}

    def load_snapshot(self, data):
        self.db.execute('DELETE FROM tasks')
        self.db.execute('DELETE FROM requests')
        self.db.execute('DELETE FROM actions')
        for t in data['tasks']:
            t = dict(t)
            t['artifacts'] = [self.artifact_meta(a) for a in t.get('artifacts', [])]
            t['source_artifacts'] = [self.artifact_meta(a) for a in t.get('source_artifacts', [])]
            t['intermediate_artifacts'] = [self.artifact_meta(a) for a in t.get('intermediate_artifacts', [])]
            if 'input_artifacts' in t:
                t['input_artifacts'] = [self.artifact_meta(a) for a in t['input_artifacts']]
            self.db.execute('INSERT INTO tasks VALUES (?,?)', (t['id'], canonical(t)))
        for r in data['requests']:
            self.db.execute('INSERT INTO requests VALUES (?,?,?)', r)
        for a in data['actions']:
            self.db.execute('INSERT INTO actions VALUES (?,?)', (a['id'], canonical(a)))
        self.setmeta('paused', data['paused'])
        for key, value in data.get('channels', {}).items():
            if key in {'feishu:work', 'feishu:personal'}:
                self.setmeta(key, value)
