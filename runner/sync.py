"""不可变加密包；明确目标交接，不以云盘mtime/心跳超时选主。"""
import base64
import json
import os
import zlib
from tempfile import TemporaryDirectory
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives import serialization

from .util import RunnerError, atomic, canonical, digest, now, process_lock, read_ready, tree_size, uid
from .archive import read_archive
from .ownership import OwnershipProtocol

MAX_PACKAGE = 32 * 1024 * 1024
PROTOCOL = 16
SUPPORTED_PROTOCOLS = set(range(1, PROTOCOL + 1))


def _sync_settings(data_dir):
    try:
        value = json.loads((Path(data_dir) / 'sync-settings.json').read_text())
    except FileNotFoundError:
        return {'directory': None}
    if not isinstance(value, dict) or 'directory' not in value:
        raise RunnerError('同步目录设置损坏')
    for field in ('directory', 'previous'):
        if field in value:
            value[field] = _directory_value(value[field])
    return value


def get_sync_directory(data_dir):
    return _sync_settings(data_dir)['directory']


def _directory_value(value):
    if value is None:
        return None
    if not isinstance(value, str) or '\x00' in value or not Path(value).is_absolute():
        raise RunnerError('同步目录必须是绝对路径')
    return str(Path(value).resolve())


def sync_directory(data_dir):
    return Path(get_sync_directory(data_dir) or Path(data_dir) / 'local-sync')


def _match_channel(source, target):
    for name in ('channel.json', 'channel.key'):
        if read_ready(source / name, 65536) != read_ready(target / name, 65536):
            raise RunnerError('同步目录属于另一套设备身份')


def _has_channel_files(directory):
    return directory.exists() and any(item.name != '.DS_Store' for item in directory.iterdir())


def set_sync_directory(data_dir, value):
    value = _directory_value(value)
    data_dir = Path(data_dir).resolve()
    local = data_dir / 'local-sync'
    target = Path(value) if value is not None else local
    with process_lock(data_dir / 'sync-settings.lock'):
        settings = _sync_settings(data_dir)
        current = Path(settings.get('previous') or settings['directory'] or local)
        if (target != current and (target.is_relative_to(current) or current.is_relative_to(target))
                or data_dir.is_relative_to(target) or (target != local and target.is_relative_to(data_dir))):
            raise RunnerError('同步目录不能包含运行数据或与当前同步目录相互包含')
        if target.exists() and not target.is_dir():
            raise RunnerError('同步路径必须是目录')
        update = {'directory': value}
        if target != current:
            if _has_channel_files(target):
                _match_channel(current, target)
            update['previous'] = str(current)
        atomic(data_dir / 'sync-settings.json', canonical(update).encode())
    return value


def _copy_sync_records(source, target):
    for name in ('devices', 'bundles', 'objects', 'archives', 'authority', 'inbox', 'responses'):
        source_dir, target_dir = source / name, target / name
        if source_dir.is_symlink() or target_dir.is_symlink():
            raise RunnerError('同步记录目录不能是软链接')
        for record in source_dir.glob('*'):
            destination = target_dir / record.name
            if record.name.startswith('.') or not record.is_file() or destination.exists():
                continue
            try:
                atomic(destination, read_ready(record), exclusive=True)
            except FileExistsError:
                continue


def prepare_sync_directory(data_dir):
    """Carry the existing channel into a new destination under the service lock."""
    data_dir = Path(data_dir)
    with process_lock(data_dir / 'sync-settings.lock'):
        settings = _sync_settings(data_dir)
        target = Path(settings['directory'] or data_dir / 'local-sync')
        if not settings.get('previous'):
            return target
        source = Path(settings['previous'])
        if _has_channel_files(target):
            _match_channel(source, target)
            _copy_sync_records(source, target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix='.sync-migration-', dir=target.parent) as temporary:
                stage = Path(temporary) / 'sync'
                stage.mkdir(mode=0o700)
                _copy_sync_records(source, stage)
                for name in ('channel.json', 'channel.key'):
                    atomic(stage / name, read_ready(source / name, 65536))
                if target.exists() and (target / '.DS_Store').is_file():
                    # Keep Finder metadata and only create the known protocol files.
                    _copy_sync_records(stage, target)
                    for name in ('channel.json', 'channel.key'):
                        atomic(target / name, read_ready(stage / name, 65536), exclusive=True)
                else:
                    stage.rename(target)
        atomic(data_dir / 'sync-settings.json', canonical({'directory': settings['directory']}).encode())
        return target


def initialize_local(data_dir, name):
    """Initialize a private channel in a fresh standalone data directory."""
    from .store import Store

    data_dir = Path(data_dir)
    if (data_dir / 'device.json').is_file():
        return
    data_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with process_lock(data_dir.parent / '.initialize-runner.lock'):
        if (data_dir / 'device.json').is_file():
            return
        if data_dir.exists() and any(data_dir.iterdir()):
            raise RunnerError('本机已有运行数据，请先恢复设备身份')
        with TemporaryDirectory(prefix='.new-runner-', dir=data_dir.parent) as temporary:
            stage = Path(temporary) / 'Runner'
            (stage / 'workspace').mkdir(parents=True, mode=0o700)
            device = device_identity(stage, name)
            store = Store(stage, device, workspace=stage / 'workspace')
            try:
                Sync(store, stage / 'local-sync').initialize()
            finally:
                store.db.close()
            stage.rename(data_dir)


def b64(data):
    return base64.b64encode(data).decode()


def un64(data):
    return base64.b64decode(data, validate=True)


def device_identity(directory, name):
    directory = Path(directory)
    path = directory / 'device.json'
    if path.exists():
        data = json.loads(path.read_text())
        return data
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    data = {'id': uid(), 'name': name, 'public': b64(public), 'private': b64(private)}
    atomic(path, canonical(data).encode(), exclusive=True)
    return data


class Sync:
    def __init__(self, store, shared, workspace_id=None, quota=1024 * 1024 * 1024):
        self.s = store
        self.shared = Path(shared)
        self.quota = quota
        self.channel = self.shared / 'channel.json'
        self.keypath = self.shared / 'channel.key'
        self.private = Ed25519PrivateKey.from_private_bytes(un64(store.device['private']))
        self.workspace_id = workspace_id
        self._file_cache = {}
        self._object_cache = {}
        self.ownership_protocol = OwnershipProtocol(self)

    @staticmethod
    def fingerprint(path):
        st = path.stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def initialize(self):
        if self.shared.exists() and any(p.name != '.DS_Store' for p in self.shared.iterdir()):
            raise RunnerError('同步目录已有身份或未完成初始化，禁止新建覆盖；请加入或恢复')
        self.shared.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = os.urandom(32)
        config = {'protocol': PROTOCOL, 'workspace_id': self.workspace_id or uid(),
                  'root_device': self.public_device(), 'created_at': now(), 'key_id': digest(key)}
        atomic(self.keypath, key, exclusive=True)
        atomic(self.channel, canonical(config).encode(), exclusive=True)
        with self.s.tx():
            self.s.setmeta('ownership', {'owner': self.s.device['id'], 'epoch': 0})
            self.s.setmeta('owner_history', {'0': self.s.device['id']})
            self.s.setmeta('head', None)
            self.s.setmeta('dirty', True)
            self.s.setmeta('authority_id', None)
            self.s.setmeta('authority_leaves', [])
            self.s.setmeta('authority_known_ids', [])
            self.s.setmeta('authority_conflict', False)
            self.s.setmeta('authority_blocked', False)
            self.s.setmeta('authority_error', None)
            self.s.setmeta('authority_pending_error', None)
            self.s.setmeta('authority_wait_error', None)
            self.s.setmeta('authority_snapshot_id', None)
            self.s.setmeta('previous_owner_unconfirmed', False)
        self.register()
        self.publish()

    def config(self):
        if not self.channel.is_file() or not self.keypath.is_file():
            missing=', '.join(p.name for p in (self.channel,self.keypath) if not p.is_file())
            raise RunnerError('本机尚未收到同步身份文件：'+missing+'；核对同一工作区的iCloud同步状态，不重复初始化')
        c = json.loads(read_ready(self.channel, 64 * 1024))
        key = read_ready(self.keypath, 64)
        if c['protocol'] not in SUPPORTED_PROTOCOLS or len(key) != 32:
            raise RunnerError('同步协议或密钥不兼容')
        if c.get('key_id') and c['key_id'] != digest(key):
            raise RunnerError('通道与密钥尚未同步为同一版本，等待同步，不新建身份')
        identity = digest(canonical({'workspace_id': c['workspace_id'], 'key_hash': digest(key),
                                      'root_id': c['root_device']['id'], 'root_public': c['root_device']['public']}).encode())
        known = self.s.meta('channel_fingerprint')
        if known and known != identity:
            raise RunnerError('同步身份或密钥发生变化，需核实迁移，不能自动接入另一套系统')
        if not known:
            self.s.setmeta('channel_fingerprint', identity)
        return c

    def public_device(self):
        return {**{k: self.s.device[k] for k in ('id', 'name', 'public')}, 'protocol':PROTOCOL}

    def encode(self, data):
        raw = canonical(data).encode()
        if len(raw) > MAX_PACKAGE - 1024:
            raise RunnerError('单个同步状态超过当前格式上限，停止发布，不截断任务记录')
        envelope = {'data': data, 'signature': b64(self.private.sign(raw)), 'public': self.s.device['public']}
        nonce = os.urandom(12)
        aad = self.config()['workspace_id'].encode()
        body = zlib.compress(canonical(envelope).encode(), level=6)
        return nonce + AESGCM(read_ready(self.keypath, 64)).encrypt(nonce, body, aad)

    def decode(self, raw):
        if len(raw) > MAX_PACKAGE or len(raw) < 28:
            raise RunnerError('同步包大小异常')
        aad = self.config()['workspace_id'].encode()
        plaintext = AESGCM(read_ready(self.keypath, 64)).decrypt(raw[:12], raw[12:], aad)
        if plaintext.startswith(b'{'):
            body = plaintext  # 兼容本轮早期验收包。
        else:
            inflater = zlib.decompressobj()
            body = inflater.decompress(plaintext, MAX_PACKAGE + 1)
            if len(body) > MAX_PACKAGE or inflater.unconsumed_tail or not inflater.eof or inflater.unused_data:
                raise RunnerError('解压数据不完整或超过限制')
        envelope = json.loads(body)
        Ed25519PublicKey.from_public_bytes(un64(envelope['public'])).verify(un64(envelope['signature']), canonical(envelope['data']).encode())
        return envelope['data'], envelope['public']

    def register(self):
        self.config()
        path = self.shared / 'devices' / (self.s.device['id'] + '.device')
        data = self.public_device()
        if path.exists():
            previous, public = self.decode(read_ready(path))
            if previous.get('id') != data['id'] or previous.get('public') != data['public'] or public != data['public']:
                raise RunnerError('设备身份冲突，不能覆盖')
            if previous != data:
                atomic(path, self.encode(data))
        else:
            atomic(path, self.encode(data), exclusive=True)
        self.sync()

    def devices(self):
        result = {}
        for p in (self.shared / 'devices').glob('*.device'):
            try:
                d, public = self.decode(read_ready(p))
                if d['public'] != public or p.stem != d['id']:
                    continue
                result[d['id']] = d
            except Exception:
                continue
        root = self.config()['root_device']
        if root['id'] in result and result[root['id']]['public'] != root['public']:
            raise RunnerError('根设备公钥与初始身份不一致')
        result.setdefault(root['id'], root)
        return result

    def _authority_token(self, leaves=None, ownership=None):
        leaves = self.s.meta('authority_leaves', []) if leaves is None else leaves
        if not isinstance(leaves, list):
            leaves = []
        ownership = self.s.meta('ownership', {'owner': self.config()['root_device']['id'], 'epoch': 0}) if ownership is None else ownership
        if not isinstance(ownership, dict):
            ownership = {}
        basis = {'leaves': sorted(leaves), 'owner': ownership.get('owner'), 'epoch': ownership.get('epoch', 0)}
        return digest(canonical(basis).encode())

    def _verified_head_exists(self, head=None):
        head = self.s.meta('head') if head is None else head
        if not isinstance(head, str) or not head:
            return False
        if head.startswith('authority:'):
            authority_id = head.removeprefix('authority:')
            known = set(self.s.meta('authority_known_ids', []) or [])
            return (bool(authority_id) and authority_id in known
                    and authority_id == self.s.meta('authority_snapshot_id'))
        return self.s.db.execute('SELECT 1 FROM received WHERE id=?', (head,)).fetchone() is not None

    def _refresh_authority(self):
        """先核验控制DAG，再应用唯一新authority；异常时立即阻断本机执行。"""
        try:
            records, leaves = self.ownership_protocol.read()
            known_before = set(self.s.meta('authority_known_ids', []) or [])
            known_before.update(value for value in (
                self.s.meta('authority_id'), self.s.meta('authority_snapshot_id')
            ) if value)
            missing = known_before - set(records)
            if missing:
                raise RunnerError('本机已知authority记录暂未收齐，不能回退：' + ', '.join(sorted(missing)))
            if not records and known_before:
                raise RunnerError('本机已知authority记录暂不可见，不能回退')
        except Exception as error:
            message = str(error) or 'authority控制记录校验失败'
            with self.s.tx():
                self.s.setmeta('authority_error', message)
                self.s.setmeta('authority_pending_error', None)
                self.s.setmeta('authority_blocked', True)
                self.s.setmeta('paused', True)
                self.s.setmeta('relinquished', True)
            raise RunnerError('authority控制不可用：' + message) from error

        known_ids = sorted(set(self.s.meta('authority_known_ids', []) or []) | set(records))
        if len(leaves) > 1:
            with self.s.tx():
                self.s.setmeta('authority_known_ids', known_ids)
                self.s.setmeta('authority_leaves', leaves)
                self.s.setmeta('authority_id', None)
                self.s.setmeta('authority_conflict', True)
                self.s.setmeta('authority_error', None)
                self.s.setmeta('authority_pending_error', None)
                self.s.setmeta('authority_blocked', True)
                self.s.setmeta('paused', True)
                self.s.setmeta('relinquished', True)
            return {'records': records, 'leaves': leaves, 'authority_id': None, 'conflict': True}

        if len(leaves) == 1:
            authority_id = leaves[0]
            record = records[authority_id]
            with self.s.tx():
                self.s.setmeta('authority_known_ids', known_ids)
                self.s.setmeta('authority_leaves', leaves)
                self.s.setmeta('authority_conflict', False)
                self.s.setmeta('authority_error', None)
            if self.s.meta('authority_snapshot_id') != authority_id:
                try:
                    self._apply_authority(record)
                except Exception as error:
                    message = str(error) or 'authority快照暂未完整'
                    with self.s.tx():
                        self.s.setmeta('authority_pending_error', message)
                        self.s.setmeta('authority_blocked', True)
                        self.s.setmeta('paused', True)
                        self.s.setmeta('relinquished', True)
                    raise RunnerError('authority已收到但快照尚未应用：' + message) from error
            else:
                with self.s.tx():
                    self.s.setmeta('authority_id', authority_id)
                    self.s.setmeta('authority_pending_error', None)
                    self.s.setmeta('authority_blocked', False)
                    self.s.setmeta('relinquished', self.s.meta('ownership', {}).get('owner') != self.s.device['id'])
            return {'records': records, 'leaves': leaves, 'authority_id': authority_id, 'conflict': False}

        with self.s.tx():
            self.s.setmeta('authority_known_ids', known_ids)
            self.s.setmeta('authority_leaves', [])
            self.s.setmeta('authority_id', None)
            self.s.setmeta('authority_conflict', False)
            self.s.setmeta('authority_error', None)
            self.s.setmeta('authority_pending_error', None)
            self.s.setmeta('authority_blocked', False)
            self.s.setmeta('relinquished', self.s.meta('ownership', {}).get('owner') != self.s.device['id'])
        return {'records': records, 'leaves': [], 'authority_id': None, 'conflict': False}

    def _apply_authority(self, record):
        authority_id = record['id']
        backup_path = self.s.directory / 'takeover-backups' / (authority_id + '.json')
        backup_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        old_owner = None
        if not backup_path.exists():
            with self.s.tx():
                old_ownership = self.s.meta('ownership') or {}
                old_owner = old_ownership.get('owner')
                payload = {
                    'authority_id': authority_id,
                    'created_at': now(),
                    'device_id': self.s.device['id'],
                    'snapshot': self.s.snapshot(),
                    'head': self.s.meta('head'),
                    'ownership': old_ownership,
                    'pending_package': self.s.meta('pending_package'),
                    'authority_id_before': self.s.meta('authority_id'),
                }
                atomic(backup_path, canonical(payload).encode(), exclusive=True)
        if old_owner is None:
            if self.s.meta('authority_transition_id') == authority_id:
                old_owner = self.s.meta('authority_transition_previous_owner')
            else:
                try:
                    backup = json.loads(read_ready(backup_path, 128 * 1024 * 1024))
                    old_owner = (backup.get('ownership') or {}).get('owner')
                except Exception as error:
                    raise RunnerError('本机接管备份不可读，拒绝覆盖旧状态') from error
        # 先落本地备份并阻断旧执行权，再尝试取齐控制快照。
        with self.s.tx():
            self.s.setmeta('authority_transition_id', authority_id)
            self.s.setmeta('authority_transition_previous_owner', old_owner)
            self.s.setmeta('authority_id', authority_id)
            self.s.setmeta('authority_conflict', False)
            self.s.setmeta('authority_error', None)
            self.s.setmeta('authority_blocked', True)
            self.s.setmeta('ownership', record['ownership'])
            history = self.s.meta('owner_history', {}) or {}
            history[str(record['ownership']['epoch'])] = record['ownership']['owner']
            self.s.setmeta('owner_history', history)
            self.s.setmeta('relinquished', True)
            self.s.setmeta('paused', True)
            self.s.setmeta('dirty', False)
            self.s.setmeta('pending_package', None)
            self.s.setmeta('authority_pending_error', 'authority快照正在应用')

        hydrated = self.hydrate_snapshot(json.loads(canonical(record['snapshot'])))
        hydrated = OwnershipProtocol.normalize_snapshot(hydrated, authority_id, record['at'])
        with self.s.tx():
            self.s.load_snapshot(hydrated)
            self.s.setmeta('ownership', record['ownership'])
            history = self.s.meta('owner_history', {}) or {}
            history[str(record['ownership']['epoch'])] = record['ownership']['owner']
            self.s.setmeta('owner_history', history)
            self.s.setmeta('authority_id', authority_id)
            self.s.setmeta('authority_snapshot_id', authority_id)
            self.s.setmeta('authority_conflict', False)
            self.s.setmeta('authority_error', None)
            self.s.setmeta('authority_pending_error', None)
            self.s.setmeta('authority_blocked', False)
            self.s.setmeta('head', 'authority:' + authority_id)
            self.s.setmeta('pending_package', None)
            self.s.setmeta('relinquished', record['ownership']['owner'] != self.s.device['id'])
            self.s.setmeta('paused', False)
            self.s.setmeta('dirty', record['ownership']['owner'] == self.s.device['id'])
            self.s.setmeta('previous_owner_unconfirmed', True)
            self.s.setmeta('takeover_warning', {
                'authority_id': authority_id,
                'previous_owner': old_owner,
                'previous_owner_unconfirmed': True,
                'message': '旧执行机未确认停止；离线设备仍可能继续运行',
                'backup': str(backup_path),
            })
            self.s.setmeta('takeover_backup', str(backup_path))
            self.s.setmeta('sync', {'last_at': now(), 'errors': [], 'published_at': self.s.meta('published_at')})

    def takeover_state(self):
        """只从当前meta构造界面状态；权限DAG在sync中维护。"""
        ownership = self.s.meta('ownership', {'owner': None, 'epoch': 0}) or {}
        if not isinstance(ownership, dict):
            ownership = {}
        leaves = self.s.meta('authority_leaves', []) or []
        authority_id = self.s.meta('authority_id')
        conflict = bool(self.s.meta('authority_conflict', False))
        token = self._authority_token(leaves, ownership)
        authority_error = self.s.meta('authority_error')
        pending_error = self.s.meta('authority_pending_error')
        wait_error = self.s.meta('authority_wait_error')
        ownership_valid = (isinstance(ownership.get('owner'), str) and bool(ownership.get('owner'))
                           and type(ownership.get('epoch')) is int and ownership['epoch'] >= 0)
        registered = False
        local_protocol = 0
        devices = {}
        try:
            devices = self.devices()
            registration = self.shared / 'devices' / (self.s.device['id'] + '.device')
            registered = registration.is_file() and self.s.device['id'] in devices
            local_protocol = devices.get(self.s.device['id'], {}).get('protocol', 1)
        except Exception:
            registered = False

        reason = None
        if authority_error:
            reason = '执行电脑切换记录损坏或尚未收齐：' + str(authority_error)
        elif pending_error:
            reason = '任务状态尚未完整收齐：' + str(pending_error)
        elif wait_error:
            reason = '对应authority控制尚未收齐：' + str(wait_error)
        elif not registered:
            reason = '本机尚未完成设备注册'
        elif type(local_protocol) is not int or local_protocol < PROTOCOL:
            reason = '本机注册协议低于16，需先更新设备注册信息'
        elif not ownership_valid:
            reason = '当前执行电脑信息尚未完整同步'
        elif not self._verified_head_exists():
            reason = '本机任务记录尚未完整同步，请等待下载后再切换'
        elif self.s.meta('authority_blocked', False) and not conflict:
            reason = '切换记录尚未验证完成'
        elif ownership.get('owner') == self.s.device['id'] and not conflict:
            reason = '本机已是当前执行机'
        elif conflict:
            reason = '收到多台电脑同时切换的记录；可点击选择本机'

        can_switch = (reason is None or conflict and registered and self._verified_head_exists()
                      and type(local_protocol) is int and local_protocol >= PROTOCOL
                      and ownership_valid
                      and not authority_error and not pending_error and not wait_error)
        previous_unconfirmed = bool(
            self.s.meta('previous_owner_unconfirmed', False) or conflict or authority_id is not None
        )
        if can_switch:
            older_devices = [d for d in devices.values()
                             if d.get('id') != self.s.device['id'] and d.get('protocol', 1) < PROTOCOL]
            if older_devices:
                reason = '可立即切换；存在低于16版的旧设备，不支持撤权且不保证其停止'
            elif previous_unconfirmed:
                reason = '可立即切换；旧执行机尚未确认停止，离线设备仍可能继续运行'
            else:
                reason = '可立即切换；旧机收到同步后才会停止派发'
        elif authority_id is not None and ownership.get('owner') == self.s.device['id']:
            older_devices = [d for d in devices.values()
                             if d.get('id') != self.s.device['id'] and d.get('protocol', 1) < PROTOCOL]
            if older_devices:
                reason = '本机已是当前执行机；存在低于16版的旧设备，不支持撤权且不保证其停止'
            elif previous_unconfirmed:
                reason = '本机已是当前执行机；旧执行机尚未确认停止，离线设备仍可能继续运行'
        return {
            'token': token,
            'can_switch': bool(can_switch),
            'authority_id': authority_id,
            'conflict': conflict,
            'reason': reason,
            'previous_owner_unconfirmed': previous_unconfirmed,
        }

    def takeover(self, request_id, expected_token):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise RunnerError('需要有效request_id')
        if not isinstance(expected_token, str):
            raise RunnerError('需要当前authority token')
        with self.s.lock:
            # 先接收任何本机可见的新控制；进度包异常可留在最后完整head上裁决。
            self.sync()
            if self.s.meta('authority_error'):
                raise RunnerError('authority控制不可验证，不能切换：' + str(self.s.meta('authority_error')))
            if self.s.meta('authority_pending_error'):
                raise RunnerError('authority快照尚未收齐，不能切换：' + str(self.s.meta('authority_pending_error')))
            if self.s.meta('authority_wait_error'):
                raise RunnerError('对应authority控制尚未收齐，不能切换：' + str(self.s.meta('authority_wait_error')))

            existing = [record for record in self.ownership_protocol.records.values()
                        if record.get('author') == self.s.device['id'] and record.get('request_id') == request_id]
            if existing:
                record = existing[0]
                if record.get('expected_token') != expected_token:
                    raise RunnerError('相同request_id的expected_token不一致')
                return {'owner': self.s.owner(), 'state': self.takeover_state(), 'authority_id': record['id']}

            state = self.takeover_state()
            if expected_token != state['token']:
                raise RunnerError('authority状态已变化，请刷新后再次点击切换')
            if not state['can_switch']:
                raise RunnerError(state['reason'] or '当前不能切换执行权')
            head = self.s.meta('head')
            if not self._verified_head_exists(head):
                raise RunnerError('本机任务记录尚未完整同步，请等待下载后再切换')
            devices = self.devices()
            registration = self.shared / 'devices' / (self.s.device['id'] + '.device')
            if not registration.is_file() or self.s.device['id'] not in devices:
                raise RunnerError('本机尚未注册，不能切换执行权')
            ownership = self.s.meta('ownership', {'owner': self.config()['root_device']['id'], 'epoch': 0})
            epoch = ownership.get('epoch')
            if type(epoch) is not int or epoch < 0:
                raise RunnerError('本机ownership代次无效')
            snapshot = self.portable_snapshot()
            record = self.ownership_protocol.create(
                request_id=request_id,
                expected_token=expected_token,
                target=self.s.device['id'],
                known_epoch=epoch,
                leaves=self.s.meta('authority_leaves', []),
                base_head=head,
                snapshot=snapshot,
            )
            self._refresh_authority()
            return {'owner': self.s.owner(), 'state': self.takeover_state(), 'authority_id': record['id']}

    def rename_device(self, name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64:
            raise RunnerError('设备名称需为1到64个字符')
        with self.s.lock:
            self.s.device['name'] = name.strip()
            atomic(self.s.directory / 'device.json', canonical(self.s.device).encode())
            path = self.shared / 'devices' / (self.s.device['id'] + '.device')
            atomic(path, self.encode(self.public_device()))
            return self.public_device()

    def _archive_stale_pending(self, pending, reason):
        archive_dir = self.s.directory / 'takeover-backups'
        archive_path = archive_dir / ('orphaned-pending-' + pending['id'] + '.json')
        payload = {'archived_at': now(), 'reason': reason, 'pending_package': pending}
        if not archive_path.exists():
            atomic(archive_path, canonical(payload).encode(), exclusive=True)
        with self.s.tx():
            self.s.setmeta('pending_package', None)
            self.s.setmeta('dirty', False)
            self.s.setmeta('orphaned_pending', {
                **self.s.meta('orphaned_pending', {}),
                pending['id']: {'path': str(archive_path), 'reason': reason},
            })

    def publish_pending(self):
        # 所有发布入口先扫描已到达的进度包，避免新控制缺件时补发旧执行权的数据。
        with self.s.lock:
            state = self.sync()
            if state.get('errors') or self.s.meta('authority_blocked', False):
                raise RunnerError('执行权或同步记录尚未完整验证，暂不发布')

    def _publish_pending_after_scan(self):
        self._refresh_authority()
        if self.s.meta('authority_conflict', False) or self.s.meta('authority_blocked', False):
            raise RunnerError('authority尚未唯一且完整验证，暂不发布待处理包')
        pending = self.s.meta('pending_package')
        if not pending:
            return
        current_authority = self.s.meta('authority_id')
        pending_authority = pending.get('authority_id')
        known_authorities = set(self.s.meta('authority_known_ids', []) or [])
        if pending_authority != current_authority:
            if pending_authority is not None and pending_authority not in known_authorities:
                raise RunnerError('待发布包引用的authority控制尚未收齐')
            self._archive_stale_pending(pending, '待发布包属于旧authority分支，已保留但不再发布')
            return
        if pending.get('author') != self.s.device['id']:
            raise RunnerError('本机待发布包作者身份不匹配')
        if pending.get('kind') != 'handoff' and not self.s.owner()['can_execute']:
            self._archive_stale_pending(pending, '本机已失去执行权，遗留进度包仅归档')
            return
        path = self.shared / 'bundles' / (pending['id'] + '.bundle')
        # 保留同一待发布内容，崩溃恢复只补发，不产生第二条分支。
        if path.exists():
            existing, _ = self.decode(read_ready(path))
            if existing != pending:
                raise RunnerError('待发布包同ID内容冲突')
        else:
            raw = self.encode(pending)
            if len(raw) > MAX_PACKAGE or tree_size(self.shared) + len(raw) > self.quota:
                raise RunnerError('同步目录达到容量限制；未删除任何业务资料')
            atomic(path, raw, exclusive=True)
        with self.s.tx():
            self.s.setmeta('head', pending['id'])
            self.s.db.execute('INSERT OR IGNORE INTO received VALUES (?,?)', (pending['id'], digest(canonical(pending).encode())))
            self.s.setmeta('pending_package', None)
            self.s.setmeta('published_at', now())
            self.s.setmeta('progress_at', pending['at'])

    def portable_snapshot(self):
        snapshot = self.s.snapshot()
        for task in snapshot['tasks']:
            for artifact in task.get('artifacts', []) + task.get('source_artifacts', []) + task.get('intermediate_artifacts', []) + task.get('input_artifacts', []):
                key = artifact['sha256']
                path = self.shared / 'objects' / (key + '.object')
                if not path.exists():
                    content = self.s.artifact_content(artifact)
                    raw = self.encode({'kind': 'artifact', 'sha256': key, 'content': content})
                    if tree_size(self.shared) + len(raw) > self.quota:
                        raise RunnerError('产物同步达到容量限制')
                    atomic(path, raw, exclusive=True)
                    self._object_cache[key] = self.fingerprint(path)
                elif self._object_cache.get(key) != self.fingerprint(path):
                    obj, _ = self.decode(read_ready(path))
                    if obj.get('sha256') != key or digest(obj.get('content', '').encode()) != key:
                        raise RunnerError('共享产物被修改，停止发布')
                    self._object_cache[key] = self.fingerprint(path)
                artifact['content_ref'] = key
        return snapshot

    def hydrate_snapshot(self, snapshot):
        for task in snapshot['tasks']:
            for artifact in task.get('artifacts', []) + task.get('source_artifacts', []) + task.get('intermediate_artifacts', []) + task.get('input_artifacts', []):
                if 'content_ref' not in artifact:
                    continue
                key = artifact['content_ref']
                if len(key) != 64 or not all(c in '0123456789abcdef' for c in key):
                    raise RunnerError('产物引用格式错误')
                if artifact.get('sha256') != key:
                    raise RunnerError('产物引用与hash不一致')
                if self.s.db.execute('SELECT 1 FROM artifact_objects WHERE hash=?', (key,)).fetchone():
                    continue  # 本机已有在入库时验证过的不可变对象，不重复读大正文。
                path = self.shared / 'objects' / (key + '.object')
                if not path.is_file():
                    raise RunnerError('产物尚未收齐：' + key[:12])
                obj, _ = self.decode(read_ready(path))
                if obj.get('sha256') != key or artifact['sha256'] != key or digest(obj.get('content', '').encode()) != key:
                    raise RunnerError('产物校验失败')
                artifact['content'] = obj['content']
        return snapshot

    def publish(self, target=None):
        with self.s.lock:
            self._refresh_authority()
            if self.s.meta('authority_conflict', False) or self.s.meta('authority_blocked', False):
                raise RunnerError('authority尚未唯一且完整验证，暂不发布或交接')
            self.publish_pending()
            self.s.guard()
            if self.s.meta('sync', {}).get('errors'):
                raise RunnerError('同步存在未解决异常，先重新同步核查，再发布或交接')
            if not target and not self.s.meta('dirty', False):
                return
            if target:
                if target == self.s.device['id'] or target not in self.devices():
                    raise RunnerError('交接目标未注册或就是本机')
                if self.devices()[target].get('protocol',1) < PROTOCOL:
                    raise RunnerError('请先在目标 Mac 升级并打开 OneSteep。当前设备仍保留执行权')
            with self.s.tx():
                own = self.s.owner()
                new_owner = {'owner': target or own['owner'], 'epoch': own['epoch'] + (1 if target else 0)}
                snapshot = self.portable_snapshot()
                package = {'protocol': PROTOCOL, 'id': uid(), 'parent': self.s.meta('head'), 'author': self.s.device['id'],
                           'authority_id': self.s.meta('authority_id'),
                           'kind': 'handoff' if target else 'progress', 'at': now(), 'ownership': new_owner,
                           'snapshot': snapshot}
                if len(canonical(package).encode()) > MAX_PACKAGE - 1024:
                    raise RunnerError('状态包过大，尚未让出执行权；不能截断或伪造交接')
                self.s.setmeta('pending_package', package)
                self.s.setmeta('dirty', False)
                if target:
                    # 先在本机持久放弃执行，再向目标发布。
                    self.s.setmeta('relinquished', True)
                    self.s.setmeta('ownership', new_owner)
                    history = self.s.meta('owner_history', {})
                    history[str(new_owner['epoch'])] = target
                    self.s.setmeta('owner_history', history)
            self.publish_pending()

    def sync(self):
        with self.s.lock:
            errors = []
            try:
                authority = self._refresh_authority()
            except Exception as error:
                message = str(error)
                with self.s.tx():
                    self.s.setmeta('sync', {'last_at': now(), 'errors': [message], 'published_at': self.s.meta('published_at')})
                    self.s.setmeta('paused', True)
                return self.s.meta('sync')

            devices = self.devices()
            pending = {}
            ignored = {}
            source_files = {}
            candidates = {}
            scan_errors = []
            unknown_authority = None
            archives = list((self.shared / 'archives').glob('*.pack'))
            bundles = list((self.shared / 'bundles').glob('*.bundle'))
            present = {str(p) for p in archives + bundles}
            self._file_cache = {k: v for k, v in self._file_cache.items() if k in present}
            for archive in archives:
                try:
                    fp = self.fingerprint(archive)
                    if self._file_cache.get(str(archive)) == fp:
                        continue
                    entries = read_archive(archive)
                    candidates[str(archive)] = (fp, [name.removesuffix('.bundle') for name in entries])
                    for name, raw in entries.items():
                        if name in source_files and source_files[name] != raw:
                            raise RunnerError('归档中的重复包内容冲突')
                        source_files[name] = raw
                except Exception as e:
                    errors.append(archive.name + ': ' + str(e))
                    scan_errors.append(archive.name + ': ' + str(e))
            for path in bundles:
                try:
                    fp = self.fingerprint(path)
                    if self._file_cache.get(str(path)) == fp:
                        continue
                    raw = read_ready(path)
                    candidates[str(path)] = (fp, [path.stem])
                    if path.name in source_files and source_files[path.name] != raw:
                        raise RunnerError('归档与散包内容冲突')
                    source_files[path.name] = raw
                except Exception as e:
                    errors.append(path.name + ': ' + str(e))
                    scan_errors.append(path.name + ': ' + str(e))
            for name, raw in source_files.items():
                try:
                    data, pub = self.decode(raw)
                    if (not isinstance(data, dict) or data.get('protocol') not in SUPPORTED_PROTOCOLS
                            or type(data.get('protocol')) is not int
                            or data.get('id') != name.removesuffix('.bundle')
                            or devices.get(data.get('author'), {}).get('public') != pub):
                        raise RunnerError('来源或协议不一致')
                    package_authority = data.get('authority_id')
                    known_authorities = set(self.s.meta('authority_known_ids', []) or [])
                    if package_authority is not None and (not isinstance(package_authority, str) or not package_authority):
                        unknown_authority = '同步包' + data['id'] + '的authority_id格式无效'
                        raise RunnerError('同步包authority_id格式错误')
                    if package_authority is not None and package_authority not in known_authorities:
                        unknown_authority = '同步包' + data['id'] + '引用未收到的authority ' + package_authority
                        raise RunnerError('对应的authority控制尚未收齐')
                    if (data.get('kind') not in {'progress', 'handoff'}
                            or ('parent' not in data)
                            or (data.get('parent') is not None and not isinstance(data.get('parent'), str))
                            or not isinstance(data.get('snapshot'), dict)
                            or not isinstance(data.get('ownership'), dict)
                            or type(data['ownership'].get('epoch')) is not int
                            or not isinstance(data.get('at'), str)):
                        raise RunnerError('进度/交接包结构无效')
                    check = digest(canonical(data).encode())
                    seen = self.s.db.execute('SELECT digest FROM received WHERE id=?', (data['id'],)).fetchone()
                    if seen:
                        if seen[0] != check:
                            raise RunnerError('已接收包被修改')
                        continue

                    current_authority = self.s.meta('authority_id')
                    if authority['conflict'] or package_authority != current_authority:
                        # 旧authority及legacy包仍完成解密、签名、设备和ID校验，但不覆盖当前状态。
                        ignored[data['id']] = data
                    else:
                        pending[data['id']] = data
                except Exception as e:
                    errors.append(name + ': ' + str(e))
                    scan_errors.append(name + ': ' + str(e))

            if unknown_authority:
                with self.s.tx():
                    self.s.setmeta('authority_wait_error', unknown_authority)
                    self.s.setmeta('authority_blocked', True)
                    self.s.setmeta('relinquished', True)
                    self.s.setmeta('paused', True)
            elif not scan_errors:
                with self.s.tx():
                    self.s.setmeta('authority_wait_error', None)
            if errors:
                # 发现损坏、未知authority或进度分叉先停止，不边导入边授予执行权。
                with self.s.tx():
                    self.s.setmeta('sync', {'last_at': now(), 'errors': errors, 'published_at': self.s.meta('published_at')})
                    self.s.setmeta('paused', True)
                return self.s.meta('sync')

            if ignored:
                with self.s.tx():
                    for package_id, data in ignored.items():
                        self.s.db.execute('INSERT OR IGNORE INTO received VALUES (?,?)',
                                          (package_id, digest(canonical(data).encode())))

            if authority['conflict']:
                for path, (fp, ids) in candidates.items():
                    if all(self.s.db.execute('SELECT 1 FROM received WHERE id=?', (i,)).fetchone() for i in ids):
                        self._file_cache[path] = fp
                with self.s.tx():
                    self.s.setmeta('sync', {'last_at': now(), 'errors': [], 'published_at': self.s.meta('published_at')})
                    self.s.setmeta('paused', True)
                self.receive_responses()
                return self.s.meta('sync')

            # 先确认共享包没有等待authority控制的记录，再重试本机pending，避免迟到控制前补发旧分支。
            local_pending = self.s.meta('pending_package')
            if local_pending and not self.s.meta('authority_blocked', False):
                try:
                    self._publish_pending_after_scan()
                except Exception as error:
                    message = '待发布包未处理：' + str(error)
                    with self.s.tx():
                        self.s.setmeta('sync', {'last_at': now(), 'errors': [message], 'published_at': self.s.meta('published_at')})
                        self.s.setmeta('paused', True)
                    return self.s.meta('sync')
                if self.s.db.execute('SELECT 1 FROM received WHERE id=?', (local_pending['id'],)).fetchone():
                    pending.pop(local_pending['id'], None)

            # 再检查一次控制图，处理扫描进度包期间刚到达的authority记录。
            try:
                authority = self._refresh_authority()
            except Exception as error:
                message = str(error)
                with self.s.tx():
                    self.s.setmeta('sync', {'last_at': now(), 'errors': [message], 'published_at': self.s.meta('published_at')})
                    self.s.setmeta('paused', True)
                return self.s.meta('sync')
            current_authority = self.s.meta('authority_id')
            known_authorities = set(self.s.meta('authority_known_ids', []) or [])
            if authority['conflict']:
                ignored.update(pending)
                pending.clear()
            else:
                for package_id, package in list(pending.items()):
                    package_authority = package.get('authority_id')
                    if package_authority is not None and package_authority not in known_authorities:
                        message = '同步包对应的authority控制尚未收齐'
                        with self.s.tx():
                            self.s.setmeta('authority_wait_error', message)
                            self.s.setmeta('authority_blocked', True)
                            self.s.setmeta('relinquished', True)
                            self.s.setmeta('paused', True)
                            self.s.setmeta('sync', {'last_at': now(), 'errors': [message], 'published_at': self.s.meta('published_at')})
                        return self.s.meta('sync')
                    if package_authority != current_authority:
                        ignored[package_id] = package
                        del pending[package_id]
            if ignored:
                with self.s.tx():
                    for package_id, data in ignored.items():
                        self.s.db.execute('INSERT OR IGNORE INTO received VALUES (?,?)',
                                          (package_id, digest(canonical(data).encode())))
            if authority['conflict']:
                for path, (fp, ids) in candidates.items():
                    if all(self.s.db.execute('SELECT 1 FROM received WHERE id=?', (i,)).fetchone() for i in ids):
                        self._file_cache[path] = fp
                with self.s.tx():
                    self.s.setmeta('sync', {'last_at': now(), 'errors': [], 'published_at': self.s.meta('published_at')})
                    self.s.setmeta('paused', True)
                self.receive_responses()
                return self.s.meta('sync')

            while pending:
                head = self.s.meta('head')
                next_items = [p for p in pending.values() if p['parent'] == head]
                if not next_items:
                    break
                if len(next_items) != 1:
                    errors.append('检测到同步分叉，已停止导入')
                    break
                p = next_items[0]
                owner = self.s.meta('ownership', {'owner': self.config()['root_device']['id'], 'epoch': 0})
                if not isinstance(p.get('ownership'), dict) or type(p['ownership'].get('epoch')) is not int:
                    errors.append('同步包执行权数据无效')
                    break
                expected_epoch = owner['epoch'] + (1 if p.get('kind') == 'handoff' else 0)
                if p.get('author') != owner['owner'] or p['ownership']['epoch'] != expected_epoch:
                    errors.append('交接父身份或代次不匹配')
                    break
                if p.get('kind') not in {'progress', 'handoff'} or (p['kind'] == 'progress' and p['ownership'].get('owner') != owner['owner']):
                    errors.append('非法执行权变化')
                    break
                if p['ownership'].get('owner') not in devices:
                    errors.append('目标设备注册资料尚未收齐')
                    break
                # 旧副本不得覆盖尚未发布的本地权威变更。
                if self.s.meta('dirty', False) and self.s.owner()['can_execute']:
                    errors.append('本机存在未发布变更，需先发布')
                    break
                try:
                    hydrated = self.hydrate_snapshot(json.loads(canonical(p['snapshot'])))
                except Exception as e:
                    errors.append(str(e))
                    break
                with self.s.tx():
                    self.s.load_snapshot(hydrated)
                    self.s.setmeta('ownership', p['ownership'])
                    history = self.s.meta('owner_history', {'0': self.config()['root_device']['id']})
                    history[str(p['ownership']['epoch'])] = p['ownership']['owner']
                    self.s.setmeta('owner_history', history)
                    self.s.setmeta('head', p['id'])
                    self.s.setmeta('progress_at', p['at'])
                    self.s.setmeta('progress_received_at', now())
                    self.s.setmeta('relinquished', p['ownership']['owner'] != self.s.device['id'])
                    self.s.setmeta('dirty', False)
                    self.s.setmeta('authority_blocked', False)
                    self.s.db.execute('INSERT INTO received VALUES (?,?)', (p['id'], digest(canonical(p).encode())))
                del pending[p['id']]
            if pending:
                errors.append('尚有%d个包等待父版本或冲突处理' % len(pending))
            if not errors:
                for path, (fp, ids) in candidates.items():
                    if all(self.s.db.execute('SELECT 1 FROM received WHERE id=?', (i,)).fetchone() for i in ids):
                        self._file_cache[path] = fp
            with self.s.tx():
                self.s.setmeta('sync', {'last_at': now(), 'errors': errors, 'published_at': self.s.meta('published_at')})
            if errors:
                # 冲突存在时禁止继续调度，即使本机原有所有权。
                with self.s.tx():
                    self.s.setmeta('paused', True)
            self.receive_responses()
            return self.s.meta('sync')

    def receive_responses(self):
        waiting = self.s.meta('pending_requests', {})
        devices = self.devices()
        for key, value in waiting.items():
            path = self.shared / 'responses' / (key + '.response')
            if value['state'] != 'pending' or not path.is_file():
                continue
            try:
                r, pub = self.decode(read_ready(path))
                if devices.get(r['author'], {}).get('public') != pub or r['author'] != self.s.meta('owner_history', {}).get(str(r['epoch'])) or r['id'] != key:
                    continue
                value.update(state='accepted' if r['ok'] else 'rejected', message=r['message'], received_at=now())
            except Exception:
                continue
        with self.s.tx():
            self.s.setmeta('pending_requests', waiting)
