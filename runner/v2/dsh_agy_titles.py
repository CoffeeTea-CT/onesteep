"""通过已安装客户端的原生存储协议同步会话标题。"""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from ..util import RunnerError
from .dsh_runtime import dsh_executable
from .dsh_sessions import _session_files, dsh_home, dsh_session_id, dsh_session_summary


_DSH_TITLE_LIMIT = 80  # 官方默认全标题上限以 UTF-8 字节计。
_DSH_TITLE_CONTROLS = re.compile(r'[\x00-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e'
                                 r'\u2060-\u2064\u2066-\u206f\ufeff]')
_DSH_DISABLED = ('session-title-llm', 'goal-round-driver', 'schedule', 'mcp-manager', 'remote-access',
                 'session-telemetry-otel', 'otel')
_RENAME_ERRORS = {
    'in_use': '此会话正在 DeepSeek Harness 中打开，请关闭原会话后重试',
    'identity': 'DeepSeek Harness 会话身份或工作目录已变更',
    'unsupported': '当前 DeepSeek Harness SDK 未开放原生标题投影',
    'conflict': '原会话标题已变化，请重新打开重命名查看最新标题',
    'incomplete': '会话记录尚未完整保存，请在 DeepSeek Harness 中核对并关闭会话后重试',
    'projection': '标题已写入原会话，但原生列表尚未更新，请用相同标题重试',
}


def dsh_rename_unavailable(thread, *, home=None):
    if not thread.get('path'):
        return '此 DeepSeek Harness 会话缺少可同步的本机记录'
    if not dsh_executable(home):
        return '本机未找到 DeepSeek Harness CLI'
    return None


def _run_dsh_title(executable, root, cwd, thread_id, title, *, history=None):
    with TemporaryDirectory(prefix='steep-dsh-title-') as temporary:
        scratch = Path(temporary)
        home = scratch / 'home'
        for name in ('home', 'tmp', 'codex', 'storage'):
            (scratch / name).mkdir()
        projections = root / 'storages/session_projcache'
        if projections.resolve() != projections:
            raise RunnerError('DeepSeek Harness 投影目录已变更，无法同步会话标题')
        projections.mkdir(parents=True, exist_ok=True)
        (scratch / 'storage/session_projcache').symlink_to(projections, target_is_directory=True)
        # 仅将隔离的官方 SDK 连接至已核验的会话及其投影区域。
        plugin = scratch / 'rename.mjs'
        shutil.copyfile(Path(__file__).with_name('dsh_rename_plugin.mjs'), plugin)
        receipt = scratch / 'receipt.json'
        patch = scratch / 'profile.json'
        config = dict(id=thread_id, cwd=str(cwd), title=title, receipt=str(receipt))
        if history is not None:
            config['expected'] = history['title'] if history.get('explicit_title') else None
        patches = [dict(id=name, disabled=True) for name in _DSH_DISABLED]
        patches += [
            dict(id='session-persistence-jsonl', config=dict(root=str(root / 'sessions'))),
            dict(id='storage-json', config=dict(root=str(scratch / 'storage'))),
            dict(insert=[dict(id='steep-native-title', name=str(plugin),
                              inject=['sessionPersistence', 'sessionTitle', 'sessionProjectionCache'],
                              config=config)]),
        ]
        patch.write_text(json.dumps(patches, ensure_ascii=False), encoding='utf-8')
        env = dict(HOME=str(home), TMPDIR=str(scratch / 'tmp'), CODEX_HOME=str(scratch / 'codex'),
                   DSH_HOME=str(home / '.dsh'), DSH_TELEMETRY_DISABLED='1', PATH=os.defpath)
        with subprocess.Popen([executable, '--profile', 'sdk', '--patch', str(patch)], cwd=cwd, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True) as process:
            try:
                deadline = monotonic() + 15
                while not receipt.is_file() and process.poll() is None and monotonic() < deadline:
                    sleep(0.025)
                process.stdin.close()
                process.wait(timeout=4)
                if not receipt.is_file():
                    raise RunnerError('当前 DeepSeek Harness SDK 无法执行原生改名')
                if receipt.stat().st_size > 4096:
                    raise RunnerError('DeepSeek Harness 返回了无效的改名回执')
                return json.loads(receipt.read_text(encoding='utf-8'))
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


def rename_dsh(thread_id, title, thread, *, home=None):
    if (not dsh_session_id(thread_id) or thread.get('id') != thread_id or thread.get('agent') != 'dsh'):
        raise RunnerError('DeepSeek Harness 会话身份不匹配')
    if reason := dsh_rename_unavailable(thread, home=home):
        raise RunnerError(reason)
    if not isinstance(title, str) or _DSH_TITLE_CONTROLS.search(title):
        raise RunnerError('DeepSeek Harness 标题只能使用可见的单行文字')
    if title != ' '.join(title.split()):
        raise RunnerError('DeepSeek Harness 标题的词间请使用一个普通空格')
    try:
        if not title or len(title.encode('utf-8')) > _DSH_TITLE_LIMIT:
            raise RunnerError('DeepSeek Harness 标题需填写可见文字且最多 80 个 UTF-8 字节')
        root = dsh_home(home)
        path, cwd = Path(thread['path']), Path(thread['cwd'])
        if (cwd.resolve(strict=True) != cwd or not cwd.is_dir() or path.resolve(strict=True) != path or
                path.stat().st_nlink != 1 or not path.is_relative_to(root / 'sessions')):
            raise RunnerError('DeepSeek Harness 会话目录已变更')
        sources = list(_session_files(root, thread_id))
        if len(sources) != 1 or sources[0][1] != path:
            raise RunnerError('DeepSeek Harness 会话来源已变更或存在重复身份')
        result = _run_dsh_title(dsh_executable(home), root, cwd, thread_id, title, history=thread.get('_history'))
        error = result.get('error') if isinstance(result, dict) else None
        if isinstance(error, str) and error in _RENAME_ERRORS:
            raise RunnerError(_RENAME_ERRORS[error])
        if not isinstance(result, dict) or result != {'id': thread_id, 'title': title}:
            raise RunnerError('DeepSeek Harness 未返回有效的原生改名回执')
        summary = dsh_session_summary(thread_id, home)
        if (not summary or summary['title'] != title or Path(summary['cwd']).resolve() != cwd or
                Path(summary['transcript_path']) != path):
            raise RunnerError('DeepSeek Harness 原生标题投影尚未更新，请重新打开会话核对')
        return title
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise RunnerError('无法同步 DeepSeek Harness 标题，请核对本机会话状态后重试') from error


def agy_rename_unavailable(thread):
    if thread.get('native_cli'):
        return '此版本无法从 OneSteep 同步 Antigravity CLI 标题，请在原会话使用 /rename'
    return '此版本无法从 OneSteep 同步 Antigravity IDE 标题，请在原会话菜单重命名'


def rename_agy(thread_id, title, thread, *, home=None):
    raise RunnerError(agy_rename_unavailable(thread))
