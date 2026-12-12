"""同步目录中用于划分便携工作区的标记。"""

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import stat

from .legacy_workspaces import LEGACY_COLLABORATION_DIR


CONFIG_DIR = '.steep'
CONFIG_FILE = 'collaboration.json'
RULE_PATH = '.agent/rules/model-collaboration.md'
_MARKERS = ((CONFIG_DIR, 'roles.json'), (CONFIG_DIR, CONFIG_FILE),
            (LEGACY_COLLABORATION_DIR, CONFIG_FILE), Path(RULE_PATH).parts)
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def has_workspace_marker(root_fd):
    """只验证路径和标记类型。可疑组件向调用方报错，由其拒绝访问。"""
    for parts in _MARKERS:
        try:
            with ExitStack() as stack:
                parent = root_fd
                for component in parts[:-1]:
                    parent = os.open(component, _DIRECTORY, dir_fd=parent)
                    stack.callback(os.close, parent)
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, '工作区边界标记须为普通文件', '/'.join(parts))
        return True
    return False
