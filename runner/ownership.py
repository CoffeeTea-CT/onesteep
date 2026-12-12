"""Runner 多 Mac 执行权控制记录与冲突保护。"""
import re
from pathlib import Path

from .util import RunnerError, atomic, now, read_ready, tree_size, uid


PROTOCOL = 16
_CONTROL_ID = re.compile(r'^[a-f0-9]{32}$')
_TOKEN = re.compile(r'^[a-f0-9]{64}$')
_TERMINAL_TASKS = {'succeeded', 'cancelled', 'failed'}


class OwnershipProtocol:
    """校验并读写独立于进度包的 authority DAG。"""

    def __init__(self, sync):
        self.sync = sync
        self.shared = sync.shared
        self.records = {}
        self.leaves = []

    def read(self):
        """读取并严格验证所有可见控制记录，不跳过损坏项或缺失父项。"""
        folder = self.shared / 'authority'
        records = {}
        devices = self.sync.devices()
        if folder.exists():
            if not folder.is_dir() or folder.is_symlink():
                raise RunnerError('authority路径不是安全目录')
            for path in folder.glob('*.authority'):
                data, public = self.sync.decode(read_ready(path))
                self._validate_record(path, data, public, devices)
                if data['id'] in records:
                    raise RunnerError('authority控制ID重复')
                records[data['id']] = data

        children = set()
        for record in records.values():
            for parent in record['parents']:
                if parent not in records:
                    raise RunnerError('authority控制缺少父记录：' + parent)
                children.add(parent)

        state = {}
        for start in records:
            if state.get(start) == 2:
                continue
            state[start] = 1
            stack = [(start, iter(records[start]['parents']))]
            while stack:
                record_id, parents = stack[-1]
                try:
                    parent = next(parents)
                except StopIteration:
                    state[record_id] = 2
                    stack.pop()
                    continue
                parent_state = state.get(parent, 0)
                if parent_state == 1:
                    raise RunnerError('authority控制DAG存在环')
                if parent_state == 0:
                    state[parent] = 1
                    stack.append((parent, iter(records[parent]['parents'])))

        leaves = sorted(set(records) - children)
        request_keys = set()
        for record in records.values():
            key = (record['author'], record['request_id'])
            if key in request_keys:
                raise RunnerError('authority中同一设备的request_id重复')
            request_keys.add(key)

        self.records = records
        self.leaves = leaves
        return records, leaves

    def _validate_record(self, path, data, public, devices):
        if not isinstance(data, dict):
            raise RunnerError('authority记录格式错误')
        record_id = data.get('id')
        if not isinstance(record_id, str) or not _CONTROL_ID.fullmatch(record_id) or path.stem != record_id:
            raise RunnerError('authority记录ID与文件名不一致')
        if data.get('protocol') != PROTOCOL or data.get('kind') != 'user_takeover':
            raise RunnerError('authority记录协议或类型不支持')
        author = data.get('author')
        target = data.get('target')
        if not isinstance(author, str) or not author or target != author:
            raise RunnerError('authority记录目标与作者不一致')
        device = devices.get(author)
        if (not device or device.get('id') != author or device.get('public') != public
                or type(device.get('protocol', 1)) is not int or device.get('protocol', 1) < PROTOCOL):
            raise RunnerError('authority作者未注册、版本不支持或签名公钥不匹配')
        ownership = data.get('ownership')
        if (not isinstance(ownership, dict) or ownership.get('owner') != target
                or type(ownership.get('epoch')) is not int or ownership['epoch'] < 1):
            raise RunnerError('authority执行权数据无效')
        parents = data.get('parents')
        if (not isinstance(parents, list) or any(not isinstance(item, str) or not item for item in parents)
                or len(set(parents)) != len(parents) or record_id in parents):
            raise RunnerError('authority父记录列表无效')
        if not isinstance(data.get('base_head'), str) or not data['base_head']:
            raise RunnerError('authority缺少已验证的base_head')
        if not isinstance(data.get('at'), str) or not data['at']:
            raise RunnerError('authority缺少时间记录')
        request_id = data.get('request_id')
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise RunnerError('authority request_id无效')
        token = data.get('expected_token')
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise RunnerError('authority expected_token无效')
        snapshot = data.get('snapshot')
        if (not isinstance(snapshot, dict)
                or not isinstance(snapshot.get('tasks'), list)
                or not isinstance(snapshot.get('actions'), list)
                or not isinstance(snapshot.get('requests'), list)
                or type(snapshot.get('paused')) is not bool):
            raise RunnerError('authority快照结构不完整')

    def create(self, request_id, expected_token, target, known_epoch, leaves,
               base_head, snapshot):
        """写入由本机签名的用户裁决；同一 request_id 在调用端先做幂等查找。"""
        record = {
            'protocol': PROTOCOL,
            'id': uid(),
            'author': target,
            'target': target,
            'parents': sorted(leaves),
            'kind': 'user_takeover',
            'request_id': request_id,
            'expected_token': expected_token,
            'ownership': {'owner': target, 'epoch': known_epoch + 1},
            'base_head': base_head,
            'at': now(),
            'snapshot': snapshot,
        }
        path = self.shared / 'authority' / (record['id'] + '.authority')
        raw = self.sync.encode(record)
        if tree_size(self.shared) + len(raw) > self.sync.quota:
            raise RunnerError('同步目录达到容量限制；未写入authority控制记录')
        atomic(path, raw, exclusive=True)
        return record

    @staticmethod
    def normalize_snapshot(snapshot, authority_id, at):
        """冻结所有未终态记录，保留原状态供人工核查，不自动重放。"""
        result = dict(snapshot)
        result['tasks'] = []
        for original in snapshot.get('tasks', []):
            task = dict(original)
            if task.get('status') not in _TERMINAL_TASKS and task.get('takeover_authority_id') != authority_id:
                previous = {
                    'status': task.get('status'),
                    'question': task.get('question'),
                    'error': task.get('error'),
                    'current_step': task.get('current_step'),
                }
                if task.get('takeover_previous') is not None:
                    previous['prior_takeover_previous'] = task['takeover_previous']
                task['takeover_previous'] = previous
                task['status'] = 'needs_reconcile'
                task['question'] = None
                task['error'] = '执行权切换后需核查旧任务现场；未自动重放'
                task['current_step'] = '接管后待核查旧任务现场'
                if type(task.get('version')) is not int:
                    raise RunnerError('authority任务缺少有效版本号')
                task['version'] += 1
                task['updated_at'] = at
                task['takeover_authority_id'] = authority_id
                task.setdefault('events', []).append({
                    'at': at,
                    'type': 'takeover',
                    'text': '执行权已切换，旧任务现场待核查，未自动重放',
                })
            result['tasks'].append(task)

        result['actions'] = []
        for original in snapshot.get('actions', []):
            action = dict(original)
            if action.get('state') not in {'verified', 'abandoned'} and action.get('takeover_authority_id') != authority_id:
                previous = {'state': action.get('state')}
                if action.get('error') is not None:
                    previous['error'] = action.get('error')
                if action.get('takeover_previous') is not None:
                    previous['prior_takeover_previous'] = action['takeover_previous']
                action['takeover_previous'] = previous
                action['state'] = 'needs_reconcile'
                action['takeover_authority_id'] = authority_id
            result['actions'].append(action)

        result['paused'] = False
        return result
