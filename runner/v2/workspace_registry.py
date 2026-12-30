"""本机目录登记。绑定已有项目只更新 App 的本地登记文件。"""
from hashlib import sha256
import json
import os
from os.path import normpath
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from ..util import RunnerError, atomic, process_lock
from .legacy_workspaces import migrate_registration
from .workspace_files import protected
from .workspace_volume import volume_uuid


def _directory(path):
    """Take the directory number and volume identity from one non-symlink handle."""
    try:
        if not hasattr(os, 'O_NOFOLLOW_ANY') and path.resolve(strict=True) != path:
            return None
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW_ANY', os.O_NOFOLLOW)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            return info.st_dev, info.st_ino, volume_uuid(fd)
        finally:
            os.close(fd)
    except (OSError, RuntimeError, ValueError):
        return None


def _matches(row, identity):
    if identity is None or identity[1] != row['inode']:
        return False
    # 注册过卷 UUID 后，读不到或不匹配时不能退回可能被复用的设备号。
    if 'volume_uuid' in row:
        return bool(identity[2]) and identity[2] == row['volume_uuid']
    return 'binding' not in row and identity[0] == row['device']


def _binding(row):
    # 旧版草稿、置顶、回复标记和工作流书签已使用此值，升级后保持不变。
    return row.get('binding') or f"{row['device']}:{row['inode']}"


def _legacy_identity(path):
    identity = _directory(path)
    return identity[:2] if identity else None


class WorkspaceRegistry:
    def __init__(self, root, data_dir, *, legacy_root=None):
        self.root = Path(root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.file = self.data_dir / 'registered-workspaces.json'
        self.write_lock = self.data_dir / 'registered-workspaces.lock'
        self.sync_directory = None
        if (self.data_dir / 'sync-settings.json').is_file():
            from ..sync import get_sync_directory

            if sync_path := get_sync_directory(self.data_dir):
                self.sync_directory = Path(sync_path)
        self.lock = RLock()
        self._registered = None
        self._registered_at = None
        self._aliases = {}
        source = Path(legacy_root).resolve() if legacy_root else self.root
        self._migrate(source if source != self.data_dir / 'workspace' else None)
        self._upgrade_volumes()

    @property
    def legacy_ids(self):
        with self.lock:
            self._read()
            return dict(self._aliases)

    def canonical_id(self, value):
        return self.legacy_ids.get(value, value) if isinstance(value, str) else value

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not value.startswith('ws-'):
            return False
        try:
            return value == f'ws-{UUID(value[3:])}'
        except ValueError:
            return False

    def _in_sync_directory(self, path):
        return self.sync_directory is not None and path.is_relative_to(self.sync_directory)

    def _allowed(self, path):
        return self._valid_path(path) and not self._in_sync_directory(path)

    def _valid_path(self, path):
        return (path.is_absolute() and not protected(path) and not path.is_relative_to(self.data_dir)
                and not self.data_dir.is_relative_to(path) and path != Path.home().resolve())

    @staticmethod
    def _public(row):
        return {key: row[key] for key in ('id', 'name', 'path')}

    def _migrate(self, legacy_root):
        current, _ = self._load()
        if isinstance(current, dict) and current.get('version') == 3:
            return
        try:
            self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise RunnerError('无法创建本机工作区登记目录') from exc
        with process_lock(self.write_lock):
            current, _ = self._load()
            if isinstance(current, dict) and current.get('version') == 3:
                return
            entries, aliases = migrate_registration(
                current, legacy_root, allowed=self._allowed, identity=_legacy_identity, valid_id=self._id)
            self._save(entries, aliases=aliases)

    def _upgrade_volumes(self):
        # 旧登记没有卷标识。只有原设备号和 inode 均能核实时才补录，不凭路径猜测。
        upgrades = {}
        for row in self._read().values():
            if 'volume_uuid' in row or not row['active'] or self._in_sync_directory(Path(row['path'])):
                continue
            identity = _directory(Path(row['path']))
            if _matches(row, identity) and identity[2]:
                upgrades[row['id'], row['path']] = dict(volume_uuid=identity[2], binding=_binding(row))
        if not upgrades:
            return
        try:
            with process_lock(self.write_lock):
                current, stamp = self._load()
                if stamp != self._registered_at:
                    return
                for row in current['workspaces']:
                    if update := upgrades.pop((row['id'], row['path']), None):
                        row.update(update)
                self._write(current)
        except (OSError, RunnerError):
            # 并发登记或磁盘不可写时沿用原校验，下次初始化再试。
            return

    def _available(self, row):
        if row.get('active') is False or self._in_sync_directory(Path(row['path'])):
            return False
        return _matches(row, _directory(Path(row['path'])))

    def _stamp(self):
        try:
            info = self.file.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RunnerError('无法读取本机工作区登记') from exc

    def _load(self):
        stamp = self._stamp()
        try:
            value = json.loads(self.file.read_text(encoding='utf-8')) if stamp else []
        except (OSError, ValueError) as exc:
            raise RunnerError('无法读取本机工作区登记') from exc
        return value, stamp

    def _decode(self, value):
        if not isinstance(value, list):
            raise RunnerError('本机工作区登记格式无效')
        entries = {}
        paths = set()
        for row in value:
            if not isinstance(row, dict) or not isinstance(row.get('path'), str) or not isinstance(row.get('id'), str):
                raise RunnerError('本机工作区登记格式无效')
            path, workspace = Path(row['path']), row['id']
            if not self._id(workspace):
                raise RunnerError('本机工作区登记格式无效')
            if not self._valid_path(path) or '..' in path.parts or str(path) in paths or workspace in entries:
                continue
            entries[workspace] = dict(id=workspace, name=path.name, path=str(path),
                                      device=row.get('device'), inode=row.get('inode'),
                                      active=row.get('active') is not False)
            for field in ('volume_uuid', 'binding'):
                if field in row:
                    entries[workspace][field] = row[field]
            paths.add(str(path))
        return entries

    def _read(self):
        stamp = self._stamp()
        if self._registered is not None and stamp == self._registered_at:
            return self._registered
        value, stamp = self._load()
        if not isinstance(value, dict) or value.get('version') != 3:
            raise RunnerError('本机工作区登记格式无效')
        entries = self._decode(value.get('workspaces'))
        aliases = value.get('legacy_ids')
        if not isinstance(aliases, dict) or not all(self._id(workspace) for workspace in aliases.values()):
            raise RunnerError('本机工作区映射格式无效')
        self._aliases = aliases
        self._registered, self._registered_at = entries, stamp
        return entries

    def list(self, *, include_binding=False):
        with self.lock:
            return [dict(self._public(row), binding=_binding(row)) if include_binding else
                    self._public(row) for row in self._read().values() if self._available(row)]

    def binding(self, workspace):
        with self.lock:
            row = self._read().get(workspace)
            if not row or not self._available(row):
                raise RunnerError('工作区已解绑或不可用，请重新选择')
            return _binding(row)

    def get(self, workspace):
        if not isinstance(workspace, str):
            return None
        with self.lock:
            match = self._read().get(workspace)
            return self._public(match) if match and self._available(match) else None

    def find_by_label(self, value):
        """Resolve an explicitly addressed workspace, including known unavailable names."""
        if not isinstance(value, str) or not (value := value.strip()):
            return None
        with self.lock:
            rows = self._read()
            if value in rows:
                matches = [rows[value]]
            else:
                matches = [row for row in rows.values() if row['name'].casefold() == value.casefold()]
            if not matches:
                return None
            if len(matches) > 1:
                raise RunnerError('工作区名称重复，请使用工作区 ID')
            if not self._available(matches[0]):
                raise RunnerError('指定工作区已解绑或不可用，请重新选择工作区')
            return self._public(matches[0])

    def descendant_boundaries(self, cwd):
        directory = Path(cwd)
        with self.lock:
            return [path for row in self._read().values() if (path := Path(row['path'])) != directory
                    and path.is_relative_to(directory)]

    def for_path(self, cwd):
        try:
            original = Path(cwd)
            if not original.is_absolute() or protected(original):
                return None
            path = original.resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        lexical = Path(normpath(original))
        if (protected(path) or path.is_relative_to(self.data_dir) or lexical.is_relative_to(self.data_dir)
                or self._in_sync_directory(path) or self._in_sync_directory(lexical)):
            return None
        with self.lock:
            entries = [(Path(row['path']), row) for row in self._read().values()]

            def closest(candidate):
                return max(((directory, row) for directory, row in entries if candidate.is_relative_to(directory)),
                           key=lambda entry: len(entry[0].parts), default=(None, None))[1]

            # 先认定最具体登记再验可用性。未绑定的子区是边界，显式绑定的更深目录可用。
            if lexical != path and (alias := closest(lexical)) and not self._available(alias):
                return None
            match = closest(path)
            return self._public(match) if match and self._available(match) else None

    def _save(self, entries, *, aliases=None):
        self._write({'version': 3, 'workspaces': list(entries.values()),
                     'legacy_ids': self._aliases if aliases is None else aliases})

    def _write(self, data):
        try:
            atomic(self.file, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode())
        except OSError as exc:
            raise RunnerError('无法保存本机工作区登记') from exc
        self._registered = None

    def unbind(self, workspace):
        if not isinstance(workspace, str):
            raise RunnerError('找不到已绑定工作区')
        with self.lock, process_lock(self.write_lock):
            entries = dict(self._read())
            row = entries.get(workspace)
            if row is None:
                raise RunnerError('找不到已绑定工作区')
            if row.get('active') is not False:
                entries[workspace] = dict(row, active=False)
                self._save(entries)
            return self._public(row)

    def bind(self, raw, *, create=False):
        if not isinstance(raw, str) or not raw or len(raw) > 8192 or '\x00' in raw or type(create) is not bool:
            raise RunnerError('请选择有效的本机目录')
        selected = Path(raw)
        if not self._allowed(selected):
            raise RunnerError('此目录属于受保护的本机位置')
        try:
            path = selected.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise RunnerError('无法访问所选目录') from exc
        if not self._allowed(path):
            raise RunnerError('此目录属于受保护的本机位置')
        with self.lock, process_lock(self.write_lock):
            entries = dict(self._read())
            prior = next((row for row in entries.values() if row['path'] == str(path)), None)
            if prior and self._available(prior):
                return self._public(prior)
            created = False
            try:
                if create:
                    path.mkdir()
                    created = True
                identity = _directory(path)
                if identity is None:
                    raise RunnerError('请选择已存在的本机目录')
                device, inode, volume = identity
                if prior and 'volume_uuid' in prior and not volume:
                    raise RunnerError('暂时无法核验工作区所在磁盘，请确认磁盘可访问后重试')
                record = dict(id=prior['id'] if prior else f'ws-{uuid4()}', name=path.name, path=str(path),
                              device=device, inode=inode, active=True)
                if volume:
                    record['volume_uuid'] = volume
                    record['binding'] = (_binding(prior) if prior and _matches(prior, identity) else
                                         sha256(f'{volume}:{inode}'.encode()).hexdigest())
                entries[record['id']] = record
                self._save(entries)
                return self._public(record)
            except FileExistsError as exc:
                raise RunnerError('所选位置已存在，请绑定现有目录') from exc
            except (OSError, RunnerError) as exc:
                if created:
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                if isinstance(exc, RunnerError):
                    raise
                raise RunnerError('无法创建所选目录') from exc
