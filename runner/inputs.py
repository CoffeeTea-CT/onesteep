"""Decode original bytes saved with historical task evidence."""
import base64
import json

from .util import RunnerError, digest


def archive_source_content(store, item):
    body = store.artifact_content(item)
    role = item['role']
    if role == 'inbox_manifest':
        return body.encode(), 'application/json; charset=utf-8'
    try:
        raw = base64.b64decode(json.loads(body)['data'], validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise RunnerError('归档附件内容无法读取') from exc
    if (digest(raw) != item.get('raw_sha256')
            or (role == 'input_baseline' and len(raw) != item.get('size'))):
        raise RunnerError('归档附件正文校验失败')
    return raw, 'application/octet-stream'
