"""构建 App 专用的飞书事件 SDK。保留官方连接、分发器、处理器及其模型。"""
import ast
from importlib.util import resolve_name
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile


def compact_event_sdk(path):
    # 只有事件监听使用 Python SDK。REST 请求由 Runner 的 HTTPS 客户端负责。
    dispatcher = 'lark_oapi.event.dispatcher_handler'
    temporary = path.with_suffix('.tmp')
    with ZipFile(path) as source, ZipFile(temporary, 'w', ZIP_DEFLATED, compresslevel=9) as output:
        pending = [dispatcher]
        models = set()
        while pending:
            module = pending.pop()
            filename = module.replace('.', '/') + '.py'
            if filename in models:
                continue
            models.add(filename)
            for node in ast.walk(ast.parse(source.read(filename))):
                if not isinstance(node, ast.ImportFrom):
                    continue
                target = resolve_name('.' * node.level + (node.module or ''), module.rpartition('.')[0])
                if target.startswith('lark_oapi.api.'):
                    pending.append(target)

        if 'lark_oapi/api/im/v1/model/p2_im_message_receive_v1.py' not in models:
            raise ValueError('SDK 的消息事件模型已变更，请重新核对依赖')
        # 原包各级 __init__ 会导入所有业务 API。事件类之间直接按模块引用。
        packages = {parent for name in models if name.startswith('lark_oapi/api/')
                    for parent in PurePosixPath(name).parents if parent.parts[:2] == ('lark_oapi', 'api')}
        for directory in sorted(packages):
            output.writestr(str(directory / '__init__.py'), '')
        output.writestr('lark_oapi/__init__.py',
                        'from . import ws\nfrom .core import JSON, LogLevel\n'
                        'from .event.dispatcher_handler import EventDispatcherHandler\n')
        for name in source.namelist():
            if name in models or name.startswith(('lark_oapi/core/', 'lark_oapi/event/', 'lark_oapi/ws/')):
                output.writestr(name, source.read(name))
    temporary.replace(path)
