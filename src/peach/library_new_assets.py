"""保存扫描已登记、尚未交给资料处理的新影片范围。"""
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time

from filelock import FileLock
from .fsutil import atomic_write_text
from .migrations import readonly_uri
from .update_tasks import state_for

LOGGER = logging.getLogger(__name__)
_PENDING_LOCK = threading.Lock()
_PENDING_GEN = 0
_COUNT_CACHE: dict[str, tuple[float, tuple, int]] = {}
_COUNT_CACHE_TTL = 5.0


def _bump_pending_gen() -> None:
    global _PENDING_GEN
    with _PENDING_LOCK:
        _PENDING_GEN += 1


def _path(db):
    return state_for(Path(db)).parent/'library-new-assets.json'


def _valid(ids):
    return isinstance(ids,list) and all(type(value) is int and value>0 for value in ids)


def _set_aside(path):
    """损坏或无效的范围文件改名留证，之后按没有待处理的新影片继续；下次扫描重新登记。"""
    target = path.with_name(path.name+'.invalid')
    try:
        os.replace(path, target)
    except OSError as error:
        LOGGER.warning('Invalid new-asset scope file, and renaming it for inspection failed: %s', error)
        return
    LOGGER.warning('Invalid new-asset scope file, renamed to %s; rescanning the library registers new videos again', target.name)


def _legacy(path):
    """旧版处理状态里的扫描检查点；读不出或结构不对就当没有。"""
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(state, dict) or (state.get('status') == 'complete'
                                           and state.get('requested_stage') != 'scan'):
            return set()
        ids = [value for checkpoint in state.get('scan_checkpoints', {}).values()
               for value in checkpoint.get('result', {}).get('new_ids', [])]
        completed = {int(key.split(':',1)[0]) for key in state.get('completed_metadata', [])}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()
    ids = [value for value in ids if value not in completed]
    return set(ids) if _valid(ids) else set()


def _read(db):
    path = _path(db)
    try:
        ids = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _legacy(path.with_name('library-processing.json'))
    except ValueError:
        ids = None
    if not _valid(ids):
        _set_aside(path)
        return set()
    return set(ids)


def _lock(path):
    return FileLock(str(path)+'.lock')


def pending(db):
    # `remember` 持锁原子替换；Windows 上替换瞬间的读取会撞上共享冲突，读也等同一把锁。
    path = _path(db)
    if not Path(db).is_file():
        return []
    legacy = set()
    if path.parent.is_dir():
        with _lock(path):
            legacy = _read(db)
    queued = set()
    with closing(sqlite3.connect(readonly_uri(Path(db).resolve()), uri=True)) as connection:
        # 尚未升级的只读副本仍能显示旧版检查点。
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='scan_pending_asset'").fetchone():
            queued = {row[0] for row in connection.execute(
                "SELECT a.id FROM scan_pending_asset p JOIN asset a ON a.id=p.asset_id "
                "WHERE a.medium='video' AND a.disposal IS NULL"
            )}
    return sorted(queued | set(_active_videos(db, sorted(legacy - queued))))


def pending_count(db, *, contract=None) -> int:
    """只读返回待处理新影片条数，按 SQLite data_version 与状态文件 mtime 缓存 5 秒，避免每次轮询全扫 scan_pending_asset。"""
    db_path = Path(db)
    if not db_path.is_file():
        return 0
    from .web_state import db_change_token, file_stamp

    path = _path(db_path)
    legacy_path = path.with_name('library-processing.json')
    cache_gen = getattr(contract, 'cache_generation', 0) if contract is not None else 0
    with _PENDING_LOCK:
        pending_gen = _PENDING_GEN
    version = (
        db_change_token(db_path, contract=contract),
        file_stamp(path),
        file_stamp(legacy_path),
        pending_gen,
        cache_gen,
    )
    key = str(db_path.resolve())
    now = time.monotonic()
    with _PENDING_LOCK:
        hit = _COUNT_CACHE.get(key)
        if hit is not None and hit[1] == version and now - hit[0] < _COUNT_CACHE_TTL:
            return hit[2]

    legacy = set()
    if path.parent.is_dir():
        with _lock(path):
            legacy = _read(db_path)
    if legacy:
        # 仅当仍有旧版 JSON 待处理集合时走去重并集路径。
        count = len(pending(db_path))
    else:
        count = 0
        with closing(sqlite3.connect(readonly_uri(db_path.resolve()), uri=True)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='scan_pending_asset'").fetchone():
                row = connection.execute(
                    "SELECT COUNT(*) FROM scan_pending_asset p JOIN asset a ON a.id=p.asset_id "
                    "WHERE a.medium='video' AND a.disposal IS NULL"
                ).fetchone()
                count = int(row[0]) if row else 0
    with _PENDING_LOCK:
        if len(_COUNT_CACHE) > 32:
            _COUNT_CACHE.clear()
        _COUNT_CACHE[key] = (now, version, count)
    return count


def _active_videos(db, wanted):
    result = []
    if wanted:
        with closing(sqlite3.connect(readonly_uri(Path(db).resolve()), uri=True)) as connection:
            for offset in range(0,len(wanted),900):
                batch = wanted[offset:offset+900]
                result.extend(row[0] for row in connection.execute(
                    "SELECT id FROM asset WHERE medium='video' AND disposal IS NULL AND id IN ("
                    +','.join('?'*len(batch))+') ORDER BY id',batch))
    return result


def enqueue(connection, ids):
    if not ids:
        return
    connection.executemany(
        "INSERT OR IGNORE INTO scan_pending_asset(asset_id) "
        "SELECT id FROM asset WHERE id=? AND medium='video' AND disposal IS NULL",
        ((asset_id,) for asset_id in ids),
    )
    _bump_pending_gen()


def remember(db, ids=(), *, completed=()):
    ids, completed = set(ids), set(completed)
    if not ids and not completed:
        return
    path = _path(db)
    path.parent.mkdir(parents=True,exist_ok=True)
    with _lock(path):
        previous = _read(db)
        updated = previous - completed
        if updated != previous:
            atomic_write_text(path,json.dumps(sorted(updated)))
        with closing(sqlite3.connect(db, timeout=30)) as connection, connection:
            enqueue(connection, ids - completed)
            connection.executemany("DELETE FROM scan_pending_asset WHERE asset_id=?",
                                   ((asset_id,) for asset_id in completed))
    _bump_pending_gen()
