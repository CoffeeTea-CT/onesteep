"""可交错运行安装版和候选版的隔离本地会话性能测量。"""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
import re
import select
import shutil
import sqlite3
from statistics import median
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, sleep, time
from types import SimpleNamespace
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID
import zlib

from wk_chat_ux_batch1 import APP, FIRST_ID, SECOND_ID, turn


IMAGE_SIZE = (640, 360)
REGULAR_TURNS = 48
SLOW_TURNS = 180
OTHER_SESSIONS = 72
CLAUDE_ID = '33333333-3333-4333-8333-333333333333'


def png(seed):
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))

    width, height = IMAGE_SIZE
    random = Random(seed)
    pixels = b''.join(b'\x00' + random.randbytes(width * 3) for _ in range(height))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', width, height, 8, 2, 0, 0, 0)) + \
        chunk(b'IDAT', zlib.compress(pixels, 3)) + chunk(b'IEND', b'')


def write_history(path, count, title, marker, images=()):
    with path.open('w', encoding='utf-8') as log:
        for number in range(count):
            query = f'{title}，第 {number + 1} 轮典型问题。'
            answer = f'第 {number + 1} 轮历史答复。\n\n'
            repeats = 5 if count == REGULAR_TURNS else 15
            answer += '> 历史引用用于核对来源。\n\n' + ('库存同步按仓区和货主检查，同步后再复核可用量。' * repeats + '\n\n') * 6
            answer += '```sql\nSELECT sku, stock FROM inventory;\n```'
            if images and number == 12:
                query = '旧轮 · 图片与长文'
                answer = '旧轮正文校验标记\n\n' + answer + '\n\n' + ('补充的旧轮正文仍需能顺畅阅读。' * 32 + '\n\n') * 7
            if number == count - 1:
                answer = f'{marker}。最新正文必须真正进入滚动区。'
            result = turn(query, answer)
            if images and number == 12:
                result[1]['payload']['content'].extend(dict(type='localImage', path=str(path)) for path in images)
            log.writelines(json.dumps(row, ensure_ascii=False) + '\n' for row in result)


def seed(sandbox, slow_index=False):
    from workspace_fixtures import write_legacy_routing

    workspace = sandbox / 'workspace'
    projects = [workspace / name for name in ('Primary-Project', 'Secondary-Project', 'Creative-Project')]
    for project in projects:
        project.mkdir(parents=True)
    write_legacy_routing(workspace)
    codex = Path(os.environ['CODEX_HOME'])
    logs = codex / 'sessions'
    logs.mkdir()
    pictures = [projects[1] / f'图片夹具 {index + 1}.png' for index in range(2)]
    for index, picture in enumerate(pictures):
        picture.write_bytes(png(index))
    regular = logs / f'{FIRST_ID}.jsonl'
    slow = logs / f'{SECOND_ID}.jsonl'
    write_history(regular, REGULAR_TURNS, '常规会话', '常规会话最新可见答复')
    write_history(slow, SLOW_TURNS, '重型会话', '重型会话最新可见答复', pictures)
    now = int(time() * 1000)
    with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db, db:
        db.execute('CREATE TABLE threads(id,cwd,archived,source,title,updated_at_ms,rollout_path)')
        db.executemany('INSERT INTO threads VALUES(?,?,?,?,?,?,?)', [
            (FIRST_ID, str(projects[0]), 0, 'vscode', '常规会话 48 轮', now + 1, str(regular)),
            (SECOND_ID, str(projects[1]), 0, 'vscode', '重型会话 180 轮，两张旧图', now, str(slow)),
        ])
        for index in range(OTHER_SESSIONS):
            sid = str(UUID(int=0x91000000000040008000000000000000 + index))
            path = logs / f'{sid}.jsonl'
            path.write_text(''.join(json.dumps(event) + '\n' for event in turn('示例问题', '示例回复')), encoding='utf-8')
            db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?)',
                       (sid, str(projects[index % len(projects)]), 0, 'vscode', f'会话摘要 {index:02}', now - index - 1, str(path)))
    if slow_index:
        folder = Path(os.environ['HOME']) / '.claude' / 'projects' / re.sub(r'[^A-Za-z0-9-]', '-', str(projects[0]))
        folder.mkdir(parents=True)
        late = folder / f'{CLAUDE_ID}.jsonl'
        late.write_text('\n'.join(json.dumps(row) for row in [
            {'type': 'user', 'cwd': str(projects[0]), 'customTitle': '较慢来源的更新会话', 'message': {'content': '慢来源测试问题'}},
            {'type': 'assistant', 'message': {'model': 'fixture-model', 'content': '慢来源测试答复'}},
        ]) + '\n', encoding='utf-8')
        os.utime(late, ((now + 100) / 1000,) * 2)
    return workspace, dict(sessions=OTHER_SESSIONS+2+int(slow_index), workspaces=len(projects), regular_turns=REGULAR_TURNS,
                           regular_native_bytes=regular.stat().st_size, slow_turns=SLOW_TURNS,
                           slow_native_bytes=slow.stat().st_size, old_fixture_image_bytes=sum(path.stat().st_size for path in pictures),
                           image_size=list(IMAGE_SIZE))


def serve(sandbox, runtime, slow_index=False):
    # 子进程先从本次快照查找生产模块。夹具不从当前源码替换任何被测路径。
    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity
    from runner.util import RunnerError

    workspace, fixture = seed(sandbox, slow_index)
    data = sandbox / 'service'
    store = Store(data, device_identity(data, '隔离性能验收'), workspace)
    app = App(store, None, SimpleNamespace(executable=None, stop=lambda: None), runtime / 'ui')
    app.background = lambda _: None
    app.execution_loop = lambda: None
    app.start_feishu_v2 = lambda: None
    if slow_index:
        claude_rows = app.direct._claude_rows

        def delayed_claude(thread_id=None, **options):
            if thread_id is None:
                sleep(1)
            yield from claude_rows(thread_id, **options)

        app.direct._claude_rows = delayed_claude
    get = app.v2_get

    def read(url, scope):
        if url.path == '/api/v2/models':
            return {'codex': {'available': True, 'default_model': 'fixture-model', 'default_effort': 'medium',
                              'models': [{'id': 'fixture-model', 'label': '隔离模型', 'efforts': ['medium']}]}}
        return get(url, scope)

    def reject(*_):
        raise RunnerError('性能验收只允许读取数据')

    app.v2_get = read
    app.v2_post = reject
    try:
        print(json.dumps(dict(ticket=app.auth.ticket(), fixture=fixture)), flush=True)
        app.serve(port=0, execute=False)
    finally:
        store.db.close()


@contextmanager
def runner(sandbox, runtime, *, slow_index=False):
    paths = {key: sandbox / key for key in ('home', 'tmp', 'codex', 'dsh')}
    for path in paths.values():
        path.mkdir(parents=True)
    env = dict(HOME=str(paths['home']), CFFIXED_USER_HOME=str(paths['home']), TMPDIR=str(paths['tmp']),
               CODEX_HOME=str(paths['codex']), DSH_HOME=str(paths['dsh']), PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join(filter(None, (str(runtime), os.environ.get('PYTHONPATH')))),
               PATH='/usr/bin:/bin:/usr/sbin:/sbin', LANG='en_US.UTF-8')
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--serve', str(sandbox), '--baseline', str(runtime)]
    if slow_index:
        command.append('--slow-index')
    with subprocess.Popen(command, cwd=sandbox, env=env, stdout=subprocess.PIPE, bufsize=0) as handle:
        try:
            fixture = {}
            for _ in range(2):
                if not select.select([handle.stdout], [], [], 15)[0]:
                    raise RuntimeError('隔离性能 Runner 启动超时')
                line = handle.stdout.readline()
                if not line:
                    raise RuntimeError('隔离 Runner 未启动，请查看前述错误')
                fixture.update(json.loads(line))
            yield env, fixture
        finally:
            if handle.poll() is None:
                handle.terminate()
                try:
                    handle.wait(6)
                except subprocess.TimeoutExpired:
                    handle.kill()
                    handle.wait()


def manifest(runtime):
    digest = sha256()
    for name in ('runner', 'ui'):
        for path in sorted((runtime / name).rglob('*')):
            if path.is_file():
                digest.update(path.relative_to(runtime).as_posix().encode() + b'\0')
                digest.update(sha256(path.read_bytes()).digest())
    return dict(version=(runtime / 'VERSION').read_text().strip(), tree_sha256=digest.hexdigest(),
                app_js=sha256((runtime / 'ui/app.js').read_bytes()).hexdigest(),
                runner_server=sha256((runtime / 'runner/server.py').read_bytes()).hexdigest())


def api_sample(runtime, sandbox, lazy):
    with runner(sandbox, runtime) as (_, service):
        address = service['url']
        ticket = json.dumps({'ticket': service['ticket']}).encode()
        with urlopen(Request(address + '/api/auth/exchange', data=ticket,
                             headers={'Content-Type': 'application/json'}), timeout=12) as reply:
            token = json.load(reply)['token']
        headers = {'Authorization': f'Bearer {token}', 'X-Runner-Window': '11111111-1111-4111-8111-111111111110'}
        stats = {}

        def read(name, path):
            started = perf_counter()
            with urlopen(Request(address + path, headers=headers), timeout=25) as response:
                data = response.read()
            stats[name] = {'ms': (perf_counter() - started) * 1000, 'body_bytes': len(data)}
            return json.loads(data)

        if len(read('list', '/api/v2/direct/threads?workspace=all&limit=60')) != 60:
            raise RuntimeError('独立 API 样本未收到 60 条会话摘要')
        for name, sid, count in [('regular', FIRST_ID, REGULAR_TURNS), ('slow', SECOND_ID, SLOW_TURNS)]:
            path = f'/api/v2/direct/threads/codex/{sid}'
            query = {'media': 'lazy', 'fork': 'deferred'} if lazy else {}
            url = path + ('?' + urlencode(query) if query else '')
            initial = read(name, url)
            if len(initial['turns']) != count:
                raise RuntimeError(f'独立 API 样本 {name} 历史轮次不完整')
            if lazy:
                query['known_revision'] = initial['history_revision']
            following = read(name + '_return', path + ('?' + urlencode(query) if query else ''))
            if lazy and not following.get('unchanged'):
                raise RuntimeError(f'独立 API 样本 {name} 同版本请求未返回不变回执')
        return service['fixture'], stats


def measured_api(output, baseline, candidate, runs):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='steep-api-performance-', dir='/private/tmp') as folder:
        sandbox = Path(folder)
        variants = {name: snapshot_runtime(source, sandbox / name) for name, source in
                    {'baseline': baseline, 'candidate': candidate}.items()}
        results = {name: {'build': manifest(runtime), 'runs': []} for name, runtime in variants.items()}
        for index in range(runs):
            order = list(variants) if index % 2 == 0 else list(reversed(variants))
            for name in order:
                fixture, sample = api_sample(variants[name], sample_directory(sandbox, name, index), name == 'candidate')
                results[name]['fixture'] = fixture
                results[name]['runs'].append(sample)
        for result in results.values():
            result['medians'] = {key: {field: median(run[key][field] for run in result['runs'])
                                        for field in ('ms', 'body_bytes')} for key in result['runs'][0]}
        (output / 'api-metrics.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({name: result['medians'] for name, result in results.items()}, ensure_ascii=False), flush=True)


def snapshot_runtime(original, target):
    target.mkdir()
    for name in ('runner', 'ui'):
        shutil.copytree(original / name, target / name, ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(original / 'VERSION', target / 'VERSION')
    return target


def sample_directory(sandbox, variant, index):
    # 原生日志携带图片绝对路径。两版路径等长，响应的纯字节对账不会被夹具路径影响。
    return sandbox / f"sample-{'a' if variant == 'baseline' else 'b'}-{index:02}"


def benchmark(output, baseline, candidate=None, runs=5, *, slow_index=False):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='steep-perf-', dir='/private/tmp') as folder:
        sandbox = Path(folder)
        captured = dict(baseline=baseline, **({'candidate': candidate} if candidate else {}))
        runtimes = {variant: snapshot_runtime(original, sandbox / variant) for variant, original in captured.items()}

        executable = sandbox / 'wk-perf'
        source = sandbox / 'wk-perf.swift'
        shutil.copyfile(APP / 'tests/wk_chat_ux_batch1.swift', source)
        subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(sandbox / 'swift-cache'), str(source), '-o', str(executable)],
                       check=True)
        script = sandbox / ('wk_direct_performance_slow_index.js' if slow_index else 'wk_direct_performance.js')
        prelude = sandbox / 'wk_direct_performance_start.js'
        for fixture_script in (script, prelude):
            shutil.copyfile(APP / 'tests' / fixture_script.name, fixture_script)
        artifacts = {key: dict(build=manifest(runtime), runs=[]) for key, runtime in runtimes.items()}
        for index in range(runs):
            order = list(runtimes) if index % 2 == 0 else list(reversed(runtimes))
            for variant in order:
                with runner(sample_directory(sandbox, variant, index), runtimes[variant], slow_index=slow_index) as (env, service):
                    pictures = output / variant
                    pictures.mkdir(exist_ok=True)
                    config = dict(url=service['url'], tickets=[service['ticket']], cwd='/fixture', firstID=FIRST_ID, secondID=SECOND_ID,
                                  output=str(pictures), script=str(script), prelude=str(prelude), cases=['screenshot'] if index == 0 else [],
                                  nativeIDs={'slowAgentID': CLAUDE_ID},
                                  phase=0, home=env['HOME'])
                    completed = subprocess.run([str(executable)], env=env, cwd=sandbox, input=json.dumps(config),
                                               capture_output=True, text=True, timeout=130)
                    measurement = next((line.partition(' · ')[2] for line in completed.stdout.splitlines() if line.startswith('PERF 通过')), None)
                    if completed.returncode or not measurement:
                        raise RuntimeError(f'{variant} 第 {index+1} 次测量失败 · {completed.stdout} {completed.stderr}')
                    data = json.loads(measurement)
                    artifacts[variant]['fixture'] = service['fixture']
                    artifacts[variant]['runs'].append(data)
                    print(variant, index+1, json.dumps(data, ensure_ascii=False), flush=True)
            (output / 'metrics.json').write_text(json.dumps(artifacts, ensure_ascii=False, indent=2), encoding='utf-8')
        for value in artifacts.values():
            medians, ranges = {}, {}
            for key in value['runs'][0]:
                samples = [sample[key] for sample in value['runs'] if sample[key] is not None]
                medians[key] = median(samples) if samples else None
                ranges[key] = [min(samples), max(samples)] if samples else None
            value['medians'] = medians
            value['ranges'] = ranges
        (output / 'metrics.json').write_text(json.dumps(artifacts, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--runs', type=int, default=5)
    parser.add_argument('--api-only', action='store_true')
    parser.add_argument('--slow-index', action='store_true')
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, args.baseline, args.slow_index)
    elif args.output and 1 <= args.runs <= 12:
        candidate = args.candidate.resolve() if args.candidate else None
        if args.api_only:
            if candidate is None:
                parser.error('--api-only 必须同时指定候选版本')
            measured_api(args.output.resolve(), args.baseline.resolve(), candidate, args.runs)
        else:
            benchmark(args.output.resolve(), args.baseline.resolve(), candidate, args.runs, slow_index=args.slow_index)
    else:
        parser.error('请指定 --output，重复次数须在 1–12 次之间')
