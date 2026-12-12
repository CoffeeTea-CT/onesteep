"""Runtime limits and local Codex discovery shared by the service."""
import os
from pathlib import Path

from .capabilities import find_codex
from .util import RunnerError


class Engine:
    def __init__(self, store, sync, workspace, executable=None, log_limit=64 * 1024 * 1024,
                 local_quota=2 * 1024 * 1024 * 1024):
        self.workspace = Path(workspace).resolve()
        self.executable = executable or find_codex()
        if self.executable and not os.access(self.executable, os.X_OK):
            self.executable = None
        if log_limit <= 0 or local_quota <= 0:
            raise RunnerError('容量限制必须为正数')
        self.log_limit = log_limit
        self.local_quota = local_quota
