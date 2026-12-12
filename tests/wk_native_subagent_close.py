"""使用生产窗口命中逻辑、原生鼠标事件和隔离 WKWebView 验收右侧面板。"""

import argparse
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


APP = Path(__file__).resolve().parents[1]
TESTS = APP / 'tests'


def compile_window(source, sandbox, cache, env):
    text = source.read_text(encoding='utf-8')
    start = text.index('private final class WindowDragRegions')
    end = text.index('final class FinderDropWebView')
    production = text[start:end]
    drag = 'performDrag(with: event)'
    front = 'makeKeyAndOrderFront(nil)'
    forward = 'super.sendEvent(event)'
    if any(production.count(marker) != 1 for marker in (drag, front, forward)):
        raise RuntimeError('原生拖动入口已变更，请更新验收探针')
    # 记录拖动分支的真实调用，避免前置窗口或进入系统拖动事件循环。
    production = production.replace(drag, 'nativeCloseDrags += 1').replace(front, 'nativeCloseFronts += 1')
    production = production.replace(forward, 'if event.type == .leftMouseDown { nativeCloseForwards += 1 }\n        ' + forward)
    driver = (TESTS / 'wk_native_subagent_close.swift').read_text(encoding='utf-8')
    combined = sandbox / 'NativeSubagentClose.swift'
    combined.write_text('import AppKit\nimport WebKit\n' + production + '\n' + driver, encoding='utf-8')
    executable = sandbox / 'native-subagent-close'
    subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(cache), str(combined), '-o', str(executable)],
                   env=env, cwd=sandbox, check=True)
    return executable


def run(output, work, source, expect_drag):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='native-subagent-close-', dir=work or '/private/tmp') as temporary:
        sandbox = Path(temporary).resolve()
        for folder in ('home', 'tmp', 'codex', 'dsh'):
            (sandbox / folder).mkdir()
        env = dict(HOME=str(sandbox / 'home'), CFFIXED_USER_HOME=str(sandbox / 'home'),
                   TMPDIR=str(sandbox / 'tmp'), CODEX_HOME=str(sandbox / 'codex'), DSH_HOME=str(sandbox / 'dsh'),
                   PYTHONPATH=str(APP), PYTHONDONTWRITEBYTECODE='1', LANG='en_US.UTF-8', PATH='/usr/bin:/bin:/usr/sbin:/sbin')
        shutil.copytree(APP / 'ui', sandbox / 'ui')
        executable = compile_window(source, sandbox, (work or sandbox) / 'swift-cache', env)
        with subprocess.Popen([sys.executable, '-B', str(TESTS / 'wk_direct_subagents.py'), '--serve', str(sandbox)],
                              cwd=sandbox, env=env, stdout=subprocess.PIPE, bufsize=0) as runner:
            try:
                fixtures = {}
                for _ in range(2):
                    if not select.select([runner.stdout], [], [], 15)[0]:
                        raise RuntimeError('隔离 Runner 启动超时')
                    fixtures.update(json.loads(runner.stdout.readline()))
                fixtures.update(output=str(output), script=str(TESTS / 'wk_native_subagent_close.js'), expectDrag=expect_drag)
                subprocess.run([str(executable)], cwd=sandbox, env=env, input=json.dumps(fixtures),
                               text=True, timeout=65, check=True)
            finally:
                if runner.poll() is None:
                    runner.terminate()
                    try:
                        runner.wait(7)
                    except subprocess.TimeoutExpired:
                        runner.kill()
                        runner.wait()


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--output', required=True, type=Path)
    cli.add_argument('--work', type=Path)
    cli.add_argument('--source', default=APP / 'macos/RunnerApp.swift', type=Path)
    cli.add_argument('--expect-drag', action='store_true')
    args = cli.parse_args()
    run(args.output.resolve(), args.work.resolve() if args.work else None, args.source.resolve(), args.expect_drag)
