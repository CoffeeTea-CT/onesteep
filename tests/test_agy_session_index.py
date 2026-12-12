"""Synthetic Antigravity summary databases. No native account or messages."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.v2 import agy_session_index as index_module
from runner.v2.agy_session_index import AgySessionIndex


SCHEMA = '''CREATE TABLE conversation_summaries (
    conversation_id TEXT, title TEXT, workspace_uris TEXT, last_modified_time TEXT,
    status TEXT, parent_conversation_id TEXT, raw_summary TEXT
)'''
RECENT = '2026-12-01 10:56:54.386627+00:00'
EARLIER = '2026-11-30 21:01:19.000123+00:00'


class AgySessionIndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.scratch = self.root / 'agy-snapshots'
        self.project = self.root / 'project 一'
        self.project.mkdir()
        self.other = self.root / 'other'
        self.other.mkdir()
        self.index = AgySessionIndex(self.home, self.scratch)

    def location(self, profile='antigravity-cli'):
        path = self.home / '.gemini' / profile / 'conversation_summaries.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def database(self, path=None, *, wal=False, archived=False):
        db = sqlite3.connect(path or self.location())
        try:
            if wal:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
                db.execute('PRAGMA wal_autocheckpoint=0')
            db.execute(SCHEMA)
            if archived:
                db.execute('ALTER TABLE conversation_summaries ADD COLUMN archived INTEGER')
            db.commit()
        except BaseException:
            db.close()
            raise
        return db

    def add(self, db, sid=None, title='合成标题', workspace=None, updated=RECENT, *, raw=None, archived=None):
        sid = sid or str(uuid4())
        if workspace is None:
            workspace = json.dumps([self.project.as_uri()])
        db.execute('''INSERT INTO conversation_summaries
                      (conversation_id,title,workspace_uris,last_modified_time,status,parent_conversation_id,raw_summary)
                      VALUES (?,?,?,?,?,?,?)''', (sid, title, workspace, updated, None, str(uuid4()), raw))
        if archived is not None:
            db.execute('UPDATE conversation_summaries SET archived=? WHERE conversation_id=?', (archived, sid))
        return sid

    @staticmethod
    def stamp(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def test_no_wal_reads_only_summary_columns_and_reuses_fingerprint(self):
        path = self.location()
        with closing(self.database(path)) as db:
            sid = self.add(db, raw='not sidebar metadata' * 1000)
            db.commit()
        before = self.stamp(path)
        real_connect = sqlite3.connect
        columns = set()

        def observe_read(action, table, column, _db, _source):
            if action == sqlite3.SQLITE_READ and table == 'conversation_summaries':
                columns.add(column)
                if column == 'raw_summary':
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            db.set_authorizer(observe_read)
            return db

        with patch.object(index_module.sqlite3, 'connect', side_effect=connect) as query:
            rows = self.index.rows()
            self.assertEqual(self.index.rows(), rows)
            query.assert_called_once()
            self.assertIn('immutable=1', query.call_args.args[0])
        self.assertEqual(columns, {'conversation_id', 'title', 'workspace_uris', 'last_modified_time'})
        self.assertEqual(rows, [dict(id=sid, cwd=str(self.project), title='合成标题', profile='antigravity-cli',
                                     updated_at_ms=int(datetime.fromisoformat(RECENT).timestamp() * 1000))])
        self.assertEqual(self.stamp(path), before)
        self.assertEqual([entry.name for entry in path.parent.iterdir()], [path.name])
        if sys.platform == 'darwin':
            self.assertFalse(self.scratch.exists())

    def test_active_wal_keeps_commits_and_never_touches_original_shm(self):
        path = self.location()
        wal, shm = (path.with_name(path.name + suffix) for suffix in ('-wal', '-shm'))
        with closing(self.database(path, wal=True)) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            sid = self.add(db, title='来自尚未 checkpoint 的 WAL')
            db.commit()
            uncommitted = self.add(db, title='不能显示未提交数据')
            self.assertGreater(wal.stat().st_size, 0)
            before = [self.stamp(file) for file in (path, wal, shm)]
            rows = self.index.rows()
            self.assertEqual([row['id'] for row in rows], [sid])
            self.assertEqual([self.stamp(file) for file in (path, wal, shm)], before)
            self.assertEqual(list(self.scratch.iterdir()), [])

            db.commit()
            self.assertEqual({row['id'] for row in self.index.rows()}, {sid, uncommitted})
        self.assertFalse(wal.exists())
        self.assertFalse(shm.exists())
        self.assertEqual(self.index.rows(), AgySessionIndex(self.home, self.scratch).rows())

    def test_snapshot_retries_after_source_changes_and_never_caches_torn_snapshot(self):
        path = self.location()
        with closing(self.database(path, wal=True)) as db:
            sid = self.add(db, title='最早')
            db.commit()
            snapshot_file = index_module._snapshot_file
            changed = False

            def capture(fd, dest, name):
                nonlocal changed
                snapshot_file(fd, dest, name)
                if name.endswith('-wal') and not changed:
                    db.execute('UPDATE conversation_summaries SET title=? WHERE conversation_id=?', ('已刷新', sid))
                    db.commit()
                    changed = True

            with patch.object(index_module, '_snapshot_file', side_effect=capture) as copies:
                self.assertEqual(self.index.rows()[0]['title'], '已刷新')
                self.assertEqual(copies.call_count, 4)
            self.assertEqual(list(self.scratch.iterdir()), [])

    def test_corrupt_or_missing_schema_fails_closed_and_later_reopens(self):
        path = self.location()
        self.assertEqual(self.index.rows(), [])
        path.write_bytes(b'invalid database')
        self.assertEqual(self.index.rows(), [])
        path.unlink()
        with closing(sqlite3.connect(path)) as decoy:
            decoy.execute('CREATE TABLE messages (message TEXT)')
            decoy.execute("CREATE VIEW conversation_summaries AS SELECT message AS title FROM messages")
        self.assertEqual(self.index.rows(), [])
        path.unlink()
        with closing(self.database(path)) as db:
            sid = self.add(db)
            db.commit()
        self.assertEqual([row['id'] for row in self.index.rows()], [sid])
        path.unlink()
        self.assertEqual(self.index.rows(), [])

    def test_verified_local_paths_empty_fields_and_dedup_across_known_profiles(self):
        sid = str(uuid4())
        allowed = json.dumps([self.project.as_uri(), self.other.as_uri(), self.project.as_uri()])
        with closing(self.database(self.location('antigravity'))) as db:
            self.add(db, sid, '旧标题', allowed, EARLIER)
            db.commit()
        with closing(self.database(self.location('antigravity-cli'))) as db:
            self.add(db, sid, '新标题', json.dumps([self.project.as_uri()]))
            self.add(db, 'invalid-id')
            self.add(db, workspace='[]')
            self.add(db, workspace='not json')
            self.add(db, workspace=json.dumps(['https://host/project', 'file://remote' + str(self.project),
                                               f'{self.project.as_uri()}?query=x', 'file:///var/%ZZ',
                                               f'{self.project.as_uri()}/../other', 'file:///',
                                               self.project.as_uri().replace('project', 'proje\nct')]))
            db.commit()
        with closing(self.database(self.location('antigravity-ide'))) as db:
            unknown_time = self.add(db, title=None, updated=None)
            db.execute('INSERT INTO conversation_summaries (conversation_id) VALUES (?)', (str(uuid4()),))
            db.commit()
        with closing(self.database(self.location('antigravity-extra'))) as db:
            self.add(db, title='未支持的配置目录')
            db.commit()
        result = self.index.rows()
        self.assertEqual([(r['id'], r['cwd'], r['title']) for r in result],
                         [(sid, str(self.project), '新标题'), (sid, str(self.other), '旧标题'),
                          (unknown_time, str(self.project), '')])
        self.assertEqual(result[-1]['updated_at_ms'], 0)
        self.other.rmdir()
        self.other.symlink_to(self.project, target_is_directory=True)
        self.assertEqual({r['cwd'] for r in self.index.rows()}, {str(self.project)})

    def test_database_and_profile_symlinks_and_invalid_wal_are_ignored(self):
        outside = self.root / 'external'
        outside.mkdir()
        path = self.location()
        target = outside / path.name
        with closing(self.database(target)) as db:
            self.add(db)
            db.commit()
        path.symlink_to(target)
        (path.parent.parent / 'antigravity-ide').symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.index.rows(), [])
        path.unlink()
        target.rename(path)
        wal = path.with_name(path.name + '-wal')
        wal.write_bytes(b'not a WAL')
        self.assertEqual(self.index.rows(), [])
        wal.unlink()
        self.assertEqual(len(self.index.rows()), 1)

    def test_copy_fallback_and_explicit_archived_field(self):
        path = self.location()
        with closing(self.database(path, wal=True, archived=True)) as db:
            hidden = self.add(db, archived=1)
            visible = self.add(db, archived=0)
            unknown = self.add(db)
            db.commit()
            with patch.object(index_module, '_CLONE', None):
                result = self.index.rows()
            self.assertEqual({row['id'] for row in result}, {visible, unknown})
            self.assertNotIn(hidden, {row['id'] for row in result})
            self.assertEqual(list(self.scratch.iterdir()), [])
