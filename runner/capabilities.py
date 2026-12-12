"""只探测已安装工具，不安装软件、不复制账号凭据。"""
import os
from pathlib import Path
import shutil
import subprocess


def find_codex():
    configured = os.environ.get('STEEP_RUNNER_CODEX')
    candidates = [configured]
    for app in ('ChatGPT.app', 'Codex.app'):
        root = Path('/Applications') / app / 'Contents/Resources'
        candidates.extend([str(root / 'codex-cli/CodexCLI.app/Contents/MacOS/codex'),
                           str(root / 'codex-cli/bin/codex')])
    candidates.append(shutil.which('codex'))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def probe_codex():
    executable = find_codex()
    result = {'installed': bool(executable), 'executable': executable, 'supported_flags': False,
              'model_access_verified': False, 'account_copied': False}
    if not executable:
        return result
    try:
        version = subprocess.run([executable, '--version'], capture_output=True, timeout=10, text=True)
        help_result = subprocess.run([executable, 'exec', '--help'], capture_output=True, timeout=10, text=True)
        required = ['--ignore-user-config', '--ignore-rules', '--output-schema', '--output-last-message', '--ephemeral']
        result.update(version=version.stdout.strip()[:200], supported_flags=help_result.returncode == 0 and all(f in help_result.stdout for f in required))
    except (OSError, subprocess.TimeoutExpired):
        result['error'] = '工具探测失败或超时；未尝试安装或重新登录'
    return result
