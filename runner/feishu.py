"""Shared Feishu timestamp parsing."""
from datetime import datetime, timezone

from .util import RunnerError


def stamp(value):
    text = str(value)
    if text.isdigit():
        number = int(text)
        return datetime.fromtimestamp(number / (1000 if number > 10**11 else 1), timezone.utc)
    result = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise RunnerError('飞书时间缺少时区')
    return result.astimezone(timezone.utc)
