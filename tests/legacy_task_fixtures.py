"""Historical rows for archive, backup and device-handoff tests."""
from runner.util import canonical, digest, now, uid


def historical_task(store, title, *, status='queued', content=None):
    task = dict(id=uid(), title=title, goal=title, status=status, version=1, events=[],
                question=None, updated_at=now(), created_at=now(), artifacts=[])
    with store.tx():
        if content:
            task['artifacts'].append(store.artifact_meta(dict(
                id=uid(), name='result.md', sha256=digest(content.encode()), content=content)))
        store.db.execute('INSERT INTO tasks VALUES (?,?)', (task['id'], canonical(task)))
        store.db.execute('INSERT INTO requests VALUES (?,?,?)', (task['id'], '{}', canonical(task)))
        store.setmeta('dirty', True)
    return task
