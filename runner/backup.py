"""加密状态备份；恢复为新设备，只读加入，绝不克隆旧执行权。"""
import json
import os
from pathlib import Path
import tempfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .store import Store
from .sync import device_identity
from .util import RunnerError, atomic, canonical, now, read_ready

MAGIC = b'CTRUNNER-BACKUP-1\n'
LIMIT = 256 * 1024 * 1024


def key_for(password, salt):
    if len(password) < 12:
        raise RunnerError('备份口令至少12个字符')
    return Scrypt(salt=salt, length=32, n=32768, r=8, p=1).derive(password.encode())


def create_backup(store, destination, password):
    # 单事务取一致业务状态；不包含设备私钥、账号Token或运行PID。
    with store.tx():
        payload = {'schema': 1, 'created_at': now(), 'source_device': store.device['id'],
                   'snapshot': store.snapshot(),
                   'objects': [list(r) for r in store.db.execute('SELECT hash,content FROM artifact_objects')],
                   'ownership': store.meta('ownership') or {'owner': None, 'epoch': 0}, 'head': store.meta('head'),
                   'received': [list(r) for r in store.db.execute('SELECT id,digest FROM received')],
                   'channel_fingerprint': store.meta('channel_fingerprint'),
                   'authority_id': store.meta('authority_id'),
                   'authority_snapshot_id': store.meta('authority_snapshot_id'),
                   'owner_history': store.meta('owner_history', {})}
    raw = canonical(payload).encode()
    if len(raw) > LIMIT - 100:
        raise RunnerError('备份超过当前容量上限，不截断')
    salt, nonce = os.urandom(16), os.urandom(12)
    encrypted = AESGCM(key_for(password, salt)).encrypt(nonce, raw, MAGIC)
    atomic(destination, MAGIC + salt + nonce + encrypted, exclusive=True)
    return {'backup': str(destination), 'tasks': len(payload['snapshot']['tasks']),
            'device_private_key_included': False, 'channel_key_included': False}


def restore_backup(source, destination, password, name):
    destination = Path(destination)
    if destination.exists():
        raise RunnerError('恢复目标必须是不存在的新目录，不覆盖现有设备')
    raw = read_ready(source, LIMIT)
    if not raw.startswith(MAGIC):
        raise RunnerError('请选择有效的 OneSteep 备份文件')
    body = raw[len(MAGIC):]
    try:
        payload = json.loads(AESGCM(key_for(password, body[:16])).decrypt(body[16:28], body[28:], MAGIC))
    except Exception as e:
        raise RunnerError('口令错误或备份损坏；未创建恢复设备') from e
    if payload.get('schema') != 1:
        raise RunnerError('备份版本不支持')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.runner-restore-', dir=destination.parent) as staging:
        device = device_identity(staging, name)
        store = Store(staging, device)
        try:
            with store.tx():
                from .util import digest
                for checksum, content in payload['objects']:
                    if digest(content.encode()) != checksum:
                        raise RunnerError('备份产物hash不一致')
                    store.db.execute('INSERT INTO artifact_objects VALUES (?,?)', (checksum, content))
                store.load_snapshot(payload['snapshot'])
                for row in payload['received']:
                    store.db.execute('INSERT INTO received VALUES (?,?)', row)
                for key in ('ownership', 'head', 'channel_fingerprint', 'owner_history', 'authority_id', 'authority_snapshot_id'):
                    store.setmeta(key, payload.get(key))
                store.setmeta('paused', True)
                store.setmeta('relinquished', True)
                store.setmeta('dirty', False)
                store.setmeta('recovery_source', {'device': payload['source_device'], 'at': payload['created_at']})
                for task in store.tasks():
                    if task['status'] == 'running':
                        task.update(status='needs_reconcile', current_step='恢复记录：旧设备执行结果尚需核查')
                        store.db.execute('UPDATE tasks SET body=? WHERE id=?', (canonical(task), task['id']))
            store.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            store.db.close()
        os.rename(staging, destination)
    return {'restored': True, 'device_id': device['id'], 'can_execute': False,
            'next': '以新设备身份加入原iCloud通道，收齐记录后可在App切换为本机执行；旧未完成任务先核查'}
