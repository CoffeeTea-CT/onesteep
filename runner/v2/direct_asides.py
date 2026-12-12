"""同一临时对话面板只续接其实际创建的原生子会话。"""

from collections import OrderedDict
import json
import os
from pathlib import Path

from ..util import RunnerError, atomic, canonical
from .agy_partner_access import READER_AGENT, keychain_profile, native_keychain, prepare_profile, reader_server
from .native_history import directory_identity
from .schema import session_uuid


_LIMIT = 256
_IDENTITY_FIELDS = ('scope', 'agent', 'parent', 'workspace', 'binding')
ASIDE_CHANGED = '临时对话关联已失效，请在新临时对话中继续'


class DirectAsides:
    # 读取和更新由 DirectChat 的同一把锁串行化。
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'direct-asides.json'
        self.records = OrderedDict()
        try:
            if self.path.stat().st_size > 512_000:
                return
            rows = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(rows, list):
                return
            for row in rows[-_LIMIT:]:
                if not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in _IDENTITY_FIELDS):
                    continue
                if all(session_uuid(row.get(key)) for key in ('scope', 'parent', 'child')):
                    self.records[row['scope']] = row
        except (OSError, ValueError):
            pass

    @staticmethod
    def identity(scope, agent, parent, workspace, binding):
        if not session_uuid(scope) or not session_uuid(parent) or not binding:
            raise RunnerError(ASIDE_CHANGED)
        return dict(scope=scope, agent=agent, parent=parent, workspace=workspace, binding=binding)

    def validate(self, identity, child=None, *, fresh=False):
        row = self.records.get(identity['scope'])
        if row and any(row.get(key) != value for key, value in identity.items()):
            raise RunnerError(ASIDE_CHANGED)
        if child is not None and (not row or row['child'] != child):
            raise RunnerError(ASIDE_CHANGED)
        if fresh and row and child is None:
            raise RunnerError(ASIDE_CHANGED)

    def bind(self, identity, child):
        if not session_uuid(child) or child == identity['parent']:
            raise RunnerError(ASIDE_CHANGED)
        scope = identity['scope']
        if scope in self.records:
            self.validate(identity, child)
            return
        if any(row['agent'] == identity['agent'] and row['child'] == child for row in self.records.values()):
            raise RunnerError(ASIDE_CHANGED)
        self.records[scope] = dict(identity, child=child)
        while len(self.records) > _LIMIT:
            self.records.popitem(last=False)
        try:
            atomic(self.path, canonical(list(self.records.values())).encode())
        except OSError:
            pass  # 磁盘不可用时，当前服务进程仍能核验；重启后按失效关联处理。

    def agy_launch(self, direct, job):
        """Use the bounded reader and a private native ACP profile for this panel."""
        seatbelt = Path('/usr/bin/sandbox-exec')
        if not seatbelt.is_file():
            raise RunnerError('无法验证本机只读隔离，未运行 Antigravity')
        cwd = job['cwd']
        aside = job['aside']
        if (not direct._steer_workspace_valid(job) or str(cwd) != aside.get('cwd')
                or direct._aside_workspace_binding(aside['workspace']) != aside['binding']
                or list(directory_identity(cwd) or ()) != aside.get('cwd_identity')):
            raise RunnerError(ASIDE_CHANGED)
        root = self.path.parent.resolve() / 'antigravity-asides'
        temp = root / aside['scope']
        run_cwd = temp / 'empty-workspace'
        if temp.resolve() != temp or temp.is_relative_to(job['workspace_root']):
            raise RunnerError('无法创建独立的 Antigravity 临时对话目录')
        server = reader_server(cwd, direct._agy_boundaries(cwd), None)
        if not job['thread_id'] and not run_cwd.exists():
            run_cwd.mkdir(parents=True, mode=0o700)
            temp.chmod(0o700)
            prepare_profile(temp, run_cwd, READER_AGENT, '', server)
        agents = run_cwd / '.agents'
        settings = temp / 'gemini/steep-foreground/settings.json'
        if any(path.resolve() != path or not path.is_file() for path in (settings, agents / 'agents' / (READER_AGENT + '.md'))):
            raise RunnerError(ASIDE_CHANGED)
        profile = direct._foreground_agy_profile(run_cwd, temp, original=cwd, reader=True, private_runtime=True)
        profile += keychain_profile(direct.agy, native_keychain(direct.home), server['command'], restrict_exec=True)
        profile += (f'(deny file-write* (literal {json.dumps(str(settings), ensure_ascii=False)}) '
                    f'(subpath {json.dumps(str(agents), ensure_ascii=False)}))')
        env = {key: os.environ[key] for key in ('LANG', 'LC_ALL', 'LC_CTYPE', 'SHELL', 'TERM') if key in os.environ}
        env.update(HOME=str(direct.home), TMPDIR=str(temp), PATH=os.defpath, STEEP_RUNNER_DIRECT_ACP='1')
        command = [str(seatbelt), '-p', profile, direct.agy, 'acp', '--sandbox', '--disable-telemetry',
                   '--include-default-customizations=false', '--app-data-dir', 'steep-foreground',
                   '--gemini-dir', str(temp / 'gemini'), '--log-file', str(temp / 'acp.log'), '--agent', READER_AGENT]
        return command, run_cwd, env, server
