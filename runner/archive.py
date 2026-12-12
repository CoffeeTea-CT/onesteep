"""同步小文件归并：保留原加密包，不裁剪历史或重新签发执行权。"""
import io
import json
from pathlib import Path
import re
import zipfile

from .util import RunnerError, atomic, canonical, digest, read_ready, tree_size

NAME = re.compile(r'^[0-9a-f]{32}\.bundle$')
MAX_ARCHIVE = 256 * 1024 * 1024


def read_archive(path):
    raw = read_ready(path, MAX_ARCHIVE)
    if len(raw) > MAX_ARCHIVE or digest(raw) != Path(path).stem:
        raise RunnerError('同步归档大小或文件名hash错误')
    result = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = z.infolist()
        if len(infos) > 10001 or len({i.filename for i in infos}) != len(infos):
            raise RunnerError('同步归档条目数量或名称异常')
        if sum(i.file_size for i in infos) > MAX_ARCHIVE:
            raise RunnerError('同步归档解压大小超限')
        manifest = json.loads(z.read('manifest.json'))
        if set(i.filename for i in infos) != set(manifest) | {'manifest.json'}:
            raise RunnerError('同步归档清单不一致')
        for name, expected in manifest.items():
            if not NAME.fullmatch(name):
                raise RunnerError('归档包含非法文件名')
            content = z.read(name)
            if digest(content) != expected:
                raise RunnerError('归档内容hash不一致')
            result[name] = content
    return result


def compact(sync, keep_recent=30, minimum=100):
    with sync.s.lock:
        sync.s.guard()
        if sync.s.meta('pending_package') or sync.s.meta('sync', {}).get('errors'):
            raise RunnerError('存在待发布包或同步异常，暂不归并')
        paths = sorted((sync.shared / 'bundles').glob('*.bundle'), key=lambda p: p.stat().st_mtime_ns)
        # 时间仅用于挑选保留的近期文件，不用于决定任务先后或执行权。
        if len(paths) < minimum or len(paths) <= keep_recent:
            return {'archived_files': 0, 'message': '小文件数量未达到归并阈值'}
        selected = paths[:-keep_recent] if keep_recent else paths
        selected = selected[:10000]
        contents = {}
        total = 0
        for path in selected:
            if path.is_symlink() or not NAME.fullmatch(path.name):
                raise RunnerError('存在异常同步路径')
            raw = read_ready(path)
            sync.decode(raw)  # 归并前核验加密与签名。
            total += len(raw)
            if total > MAX_ARCHIVE // 2:
                break
            contents[path.name] = raw
        if not contents:
            return {'archived_files': 0, 'message': '没有适合归并的文件'}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_STORED) as z:
            z.writestr('manifest.json', canonical({name: digest(raw) for name, raw in contents.items()}))
            for name, raw in contents.items():
                z.writestr(name, raw)
        raw = buffer.getvalue()
        if tree_size(sync.shared) + len(raw) > sync.quota:
            raise RunnerError('归并临时空间不足，保留原文件，未清理')
        archive = sync.shared / 'archives' / (digest(raw) + '.pack')
        if not archive.exists():
            atomic(archive, raw, exclusive=True)
        verified = read_archive(archive)
        if verified != contents:
            raise RunnerError('归档读回不一致，保留原文件')
        removed = 0
        for name, original in contents.items():
            path = sync.shared / 'bundles' / name
            if path.is_file() and not path.is_symlink() and read_ready(path) == original:
                path.unlink()
                removed += 1
        return {'archived_files': removed, 'archive_bytes': len(raw),
                'message': '已归并小文件，原始加密历史完整保留；iCloud传递期间其他机器可能暂等缺件'}
