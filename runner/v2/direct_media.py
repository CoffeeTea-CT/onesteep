"""限窗口、来源和本机绑定的原生对话图片引用。"""
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .native_history import HistorySource


@dataclass(frozen=True)
class LocalMedia:
    original: str
    path: Path
    mime: str
    stamp: tuple


@dataclass(frozen=True)
class MediaEntry:
    scope: str
    agent: str
    thread: str
    origin: bool
    source: HistorySource
    stamp: tuple
    reference: str | dict | LocalMedia


def assign_message_images(turn, urls):
    """将授权后的图片放回原消息，同一张图可以在两条不同的消息各出现一次。"""
    attachments = [entry for entry in turn.get('timeline', ()) if entry.get('kind') == 'supplement' and entry.get('images')]
    if not attachments:
        turn['images'] = list(dict.fromkeys(url for url in urls if url))
        return
    owners = {index: entry['index'] for entry in attachments for index in entry['images']}
    images, positions, seen = [], {}, {}
    for old, url in enumerate(urls):
        if not url:
            continue
        key = owners.get(old), url
        if key not in seen:
            seen[key] = len(images)
            images.append(url)
        positions[old] = seen[key]
    turn['images'] = images
    for entry in attachments:
        entry['images'] = list(dict.fromkeys(positions[i] for i in entry['images'] if i in positions))


class DirectMedia:
    def __init__(self, max_bytes=96 * 1024 * 1024, max_groups=12):
        self.max_bytes = max_bytes
        self.max_groups = max_groups
        self.groups = OrderedDict()
        self.tokens = {}
        self.total = 0
        self.lock = Lock()
        self.refresh_lock = Lock()

    @staticmethod
    def _key(reference):
        return (reference.get('attachmentId'), reference.get('mediaType'), reference.get('bytes')) if isinstance(reference, dict) else reference

    @staticmethod
    def _weight(reference):
        return len(reference) + 128 if isinstance(reference, str) else 256

    def _remove(self, key):
        _, _, entries, weight = self.groups.pop(key)
        self.total -= weight
        for token in entries.values():
            self.tokens.pop(token, None)

    def register(self, scope, agent, thread, origin, source, stamp, groups):
        indexed = {self._key(reference): reference for turn in groups for reference in turn if reference is not None}
        key = scope, agent, thread, bool(origin)
        weight = sum(map(self._weight, indexed.values()))
        with self.lock:
            previous = {}
            if prior := self.groups.get(key):
                if prior[0] == source and prior[1][:2] == stamp[:2]:
                    previous = prior[2]
                self._remove(key)
            if weight > self.max_bytes or len(indexed) > 1000:
                return None
            current = {}
            for item, reference in indexed.items():
                token = previous.get(item) or uuid4().hex
                self.tokens[token] = key, MediaEntry(*key, source, stamp, reference)
                current[item] = token
            self.groups[key] = source, stamp, current, weight
            self.total += weight
            while self.total > self.max_bytes or len(self.groups) > self.max_groups:
                self._remove(next(iter(self.groups)))
            return [['/v2/direct/media/' + current[self._key(ref)] if ref is not None else None for ref in turn]
                    for turn in groups]

    def current(self, scope, agent, thread, origin, source, stamp, access):
        key = scope, agent, thread, bool(origin)
        with self.lock:
            group = self.groups.get(key)
            if group is None or group[:2] != (source, stamp):
                return False
            references = [self.tokens[token][1].reference for token in group[2].values()]
        if not all(access(reference) for reference in references):
            return False
        with self.lock:
            if self.groups.get(key) is not group:
                return False
            self.groups.move_to_end(key)
            return True

    def get(self, token, scope):
        with self.lock:
            item = self.tokens.get(token)
            if item is None or item[1].scope != scope:
                return None
            self.groups.move_to_end(item[0])
            return item[1]
