"""Steep 本地自动化执行器。"""
from pathlib import Path

__version__ = (Path(__file__).resolve().parents[1] / 'VERSION').read_text().strip()


class RunnerError(Exception):
    pass


from .legacy_install import normalize_environment

normalize_environment()
