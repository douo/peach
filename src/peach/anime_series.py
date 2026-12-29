"""轻量化多季番剧解析、独立扩展表与选集连播查询（不侵入上游 SQL 迁移链）。

同时支持：
1. 标准 Kodi/Jellyfin/TMM 布局（父目录 `tvshow.nfo` + `season.nfo` + 集级 `<episodedetails>` NFO）；
2. 常见字幕组/BDMV 多季目录命名（如 `Season 1..N`、`1..N`、`2nd Season` 等）及 `SPs/Extra/OVA/NCOP/Menu` 归入第 0 季；
3. 支持通过环境变量 `PEACH_ANIME_ROOT_MARKERS`、`PEACH_ANIME_EXCLUDED_DIRS`、`PEACH_ANIME_SUBSEASONS_FILE` 与 `PEACH_ANIME_ALIASES_FILE` 自定义目录锚点、排除目录、子季规则与番剧别名。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import library_nfo
from .platform import translate_ledger_path

LOGGER = logging.getLogger(__name__)
_SYNC_TOKEN_LOCK = threading.Lock()
# 仅缓存 (db_change_token, persisted_state_fingerprint)，任意进程/线程写库均通过 PRAGMA data_version 立即失效。
_SYNC_TOKEN_CACHE: dict[str, tuple[tuple | None, tuple]] = {}
_INIT_SYNC_LOCK = threading.Lock()
_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_lower(text: str) -> str:
    """仅折叠 ASCII 大小写，与 SQLite `COLLATE NOCASE` 行为严格对齐。"""
    return text.translate(_ASCII_LOWER_TABLE)


def _has_anime_table(connection: sqlite3.Connection) -> bool:
    try:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anime_episode_meta'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _has_state_table(connection: sqlite3.Connection) -> bool:
    try:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anime_series_state'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _bump_db_sync_revision(connection: sqlite3.Connection) -> None:
    """在账本内持久化同步代次，确保多进程或离线 CLI 重建后缓存立刻感知并失效。"""
    if not _has_state_table(connection):
        connection.execute(
            "CREATE TABLE IF NOT EXISTS anime_series_state ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
    row = connection.execute(
        "SELECT value FROM anime_series_state WHERE key='sync_revision'"
    ).fetchone()
    try:
        prev = int(row[0]) if row else 0
    except (TypeError, ValueError):
        prev = 0
    next_rev = max(prev + 1, time.time_ns())
    connection.execute(
        "INSERT INTO anime_series_state(key, value) VALUES('sync_revision', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(next_rev),),
    )


def persisted_sync_token(contract) -> tuple:
    """返回持久化的多季番剧同步指纹（含数据库 sync_revision 与 meta 统计），跨进程写库即刻失效。"""
    from .web_state import db_change_token

    db_path = getattr(contract, "db_path", None)
    if db_path is None:
        return ()
    resolved = str(Path(db_path).resolve())
    db_tok = db_change_token(Path(db_path), contract=contract)
    with _SYNC_TOKEN_LOCK:
        hit = _SYNC_TOKEN_CACHE.get(resolved)
        if hit is not None and db_tok is not None and hit[0] == db_tok:
            return hit[1]
    token: tuple = ()
    try:
        with contract.read_connection() as connection:
            if _has_anime_table(connection):
                state_rev = ""
                if _has_state_table(connection):
                    srow = connection.execute(
                        "SELECT value FROM anime_series_state WHERE key='sync_revision'"
                    ).fetchone()
                    state_rev = str(srow[0]) if srow else ""
                mrow = connection.execute(
                    "SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(MAX(asset_id), 0) "
                    "FROM anime_episode_meta"
                ).fetchone()
                token = (state_rev, int(mrow[0]), str(mrow[1]), int(mrow[2])) if mrow else (state_rev, 0, "", 0)
    except sqlite3.Error:
        token = ()
    with _SYNC_TOKEN_LOCK:
        if len(_SYNC_TOKEN_CACHE) > 32:
            _SYNC_TOKEN_CACHE.clear()
        _SYNC_TOKEN_CACHE[resolved] = (db_tok, token)
    return token


def schedule_initial_sync_if_empty(contract) -> threading.Thread | None:
    """启动期非阻塞后台初始同步：仅写者调用，当 anime_episode_meta 为空且存在视频资产时重建一次。"""
    try:
        with contract.read_connection() as connection:
            if not _has_anime_table(connection):
                return None
            if connection.execute("SELECT 1 FROM anime_episode_meta LIMIT 1").fetchone() is not None:
                return None
            if connection.execute(
                "SELECT 1 FROM asset WHERE medium='video' AND disposal IS NULL LIMIT 1"
            ).fetchone() is None:
                return None
    except sqlite3.Error:
        return None

    with _INIT_SYNC_LOCK:
        existing = getattr(contract, "_anime_init_thread", None)
        if existing is not None and existing.is_alive():
            return existing

        def _run() -> None:
            try:
                with contract.database.write_transaction(notify=False) as conn:
                    if conn.execute("SELECT 1 FROM anime_episode_meta LIMIT 1").fetchone() is not None:
                        return
                    summary = sync_anime_episodes(conn)
                if summary.get("episodes", 0) > 0:
                    contract.cache_bust()
            except Exception:
                LOGGER.debug("Background initial anime_episode_meta sync failed", exc_info=True)

        thread = threading.Thread(target=_run, name="PeachAnimeInitialSync", daemon=True)
        contract._anime_init_thread = thread
        thread.start()
        return thread

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS anime_episode_meta (
    asset_id INTEGER PRIMARY KEY,
    series_key TEXT NOT NULL,
    series_title TEXT NOT NULL,
    original_title TEXT NOT NULL DEFAULT '',
    season_number INTEGER NOT NULL DEFAULT 1,
    season_title TEXT NOT NULL DEFAULT '',
    episode_number REAL,
    episode_label TEXT NOT NULL DEFAULT '',
    episode_title TEXT NOT NULL DEFAULT '',
    episode_kind TEXT NOT NULL DEFAULT 'episode',
    sort_key TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'parsed',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_anime_episode_series
    ON anime_episode_meta(series_key, season_number, episode_number, sort_key);
CREATE TABLE IF NOT EXISTS anime_series_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_DEFAULT_EXCLUDED_PATH_PARTS = frozenset({"jav", "fc2", "clips", "western"})
_DEFAULT_SERIES_MARKERS = ("anime", "episode", "episodes", "series", "tv", "bangumi")


def _excluded_path_parts() -> frozenset[str]:
    extra = os.environ.get("PEACH_ANIME_EXCLUDED_DIRS", "")
    parts = {item.strip().casefold() for item in extra.split(",") if item.strip()}
    return _DEFAULT_EXCLUDED_PATH_PARTS | parts if parts else _DEFAULT_EXCLUDED_PATH_PARTS


def _series_markers() -> tuple[str, ...]:
    extra = os.environ.get("PEACH_ANIME_ROOT_MARKERS", "")
    custom = tuple(item.strip().casefold() for item in extra.split(",") if item.strip())
    return (*custom, *(m for m in _DEFAULT_SERIES_MARKERS if m not in custom))
_COMPILATION_DIR_RE = re.compile(r"(?:合集|精华|片段|剪辑|收藏版|collection)", re.I)

_SEASON_DIR_RE = re.compile(r"^(?:season\s*0*(\d+)|s0*(\d+)|第\s*0*(\d+)\s*季|(\d{1,2}))$", re.I)
_SPECIAL_DIR_RE = re.compile(
    r"^(?:sp|sps|special|specials|extra|extras|ova|ovas|oad|oads|bonus|menu|bd\s*menu|"
    r"creditless|ncop|nced|pv|cm|op|ed|特典|花絮|番外|season\s*0+|s00)$",
    re.I,
)
_SPECIAL_FILE_RE = re.compile(
    r"(?:^|[\s._\-\[\(【（])("
    r"ova|oad|sp|special|ncop|nced|op|ed|pv|cm|menu|bd\s*menu|creditless|logo|teaser|trailer|preview|iv|tokuten|特典|番外"
    r")(?:\s*0*(\d{1,3}))?(?:v\d)?(?:$|[\s._\-\]\)】）])",
    re.I,
)
_SE_PATTERN = re.compile(r"(?:^|[^a-z0-9])s(\d{1,2})\s*e(\d{1,3})(?:\.(\d))?(?:v\d)?(?:$|[^a-z0-9])", re.I)
_EP_PREFIX_PATTERN = re.compile(
    r"(?:第\s*(\d{1,3}(?:\.\d)?)\s*[话話集回]|(?:^|[\s._\-\[\(])(?:ep|e)\.?\s*(\d{1,3}(?:\.\d)?)(?:v\d)?(?:$|[\s._\-\]\)]))",
    re.I,
)
_BRACKET_EP_PATTERN = re.compile(r"[\[\(【（]\s*(\d{1,3}(?:\.\d)?)(?:v\d)?\s*[\]\)】）]")
_DASH_EP_PATTERN = re.compile(r"(?:\s-\s|[_ ])0*(\d{1,3}(?:\.\d)?)(?:v\d)?(?:\s*[\[\(]|\s*-\s|\s*$)")
_NOISE_TAG_RE = re.compile(
    r"\[(?:[^\[\]]*(?:1080p|720p|480p|2160p|ma10p|hi10p|10bit|8bit|x26[45]|hevc|avc|flac|aac|bdrip|bdremux|webrip|remux|"
    r"chs|cht|jpn|eng|gb|big5|tc|sc|sub|raw|rip|mkv|mp4|fin|\+sp|@)[^\[\]]*|jp|cn|en|(?:19|20)\d{2})\]"
    r"|\((?:[^\(\)]*(?:1080p|720p|2160p|1920x1080|1280x720|x26[45]|hevc|avc|flac|aac|bdrip|bdremux|10bit|8bit)[^\(\)]*)\)",
    re.I,
)
_LEADING_GROUP_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_YEAR_SUFFIX_RE = re.compile(r"\s*[\(\[（](?:19|20)\d{2}[\)\]）]\s*$")
_NOISE_NUMBERS = frozenset({480, 576, 720, 1080, 2160, 264, 265, 1920, 1280})

#: 常见多季目录名称规则（按包含关键词匹配，顺序优先匹配长词）
_NAMED_SUBSEASON_RULES: tuple[tuple[str, int, str], ...] = (
    ("2nd season", 2, "第 2 季"),
    ("3rd season", 3, "第 3 季"),
    ("4th season", 4, "第 4 季"),
    ("5th season", 5, "第 5 季"),
    ("second season", 2, "第 2 季"),
    ("third season", 3, "第 3 季"),
    ("final season", 4, "最终季"),
    ("season 2", 2, "第 2 季"),
    ("season 3", 3, "第 3 季"),
    ("season 4", 4, "第 4 季"),
    ("season 1", 1, "第 1 季"),
)

_SPECIAL_KIND_ORDER = {
    "ova": 10,
    "oad": 15,
    "sp": 20,
    "special": 20,
    "ncop": 30,
    "op": 31,
    "nced": 35,
    "ed": 36,
    "pv": 40,
    "cm": 45,
    "teaser": 46,
    "trailer": 47,
    "preview": 48,
    "menu": 60,
    "bd menu": 60,
    "creditless": 32,
    "logo": 70,
    "extra": 80,
}


@dataclass(frozen=True)
class ParsedEpisode:
    series_key: str
    series_title: str
    original_title: str
    season_number: int
    season_title: str
    episode_number: float | None
    episode_label: str
    episode_title: str
    episode_kind: str
    sort_key: str
    source: str


def ensure_schema(connection: sqlite3.Connection) -> None:
    if _has_anime_table(connection) and _has_state_table(connection):
        return
    for stmt in SCHEMA_SQL.split(";"):
        sql = stmt.strip()
        if sql:
            connection.execute(sql)


def _clean_title(raw: str) -> str:
    text = _NOISE_TAG_RE.sub(" ", raw or "")
    stripped = text.strip()
    # 形如 `[2024][Sample Show][BDRIP][1080P]` 经噪声剥离后只剩 `[片名]`，直接解包
    if stripped.startswith("[") and stripped.endswith("]") and stripped.count("[") == 1:
        text = stripped[1:-1]
    else:
        text = _LEADING_GROUP_RE.sub("", text)
    text = _YEAR_SUFFIX_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -_.")
    return text or (raw or "").strip()


def _path_parts(path_str: str) -> tuple[str, ...]:
    if "\\" in path_str or (len(path_str) >= 2 and path_str[1] == ":"):
        return tuple(part for part in PureWindowsPath(path_str).parts if part not in ("\\", "/"))
    return tuple(part for part in PurePosixPath(path_str).parts if part not in ("/", ""))


def _is_excluded(parts: tuple[str, ...]) -> bool:
    lowered = [part.casefold() for part in parts[:-1]]
    excluded = _excluded_path_parts()
    if any(part in excluded for part in lowered):
        return True
    if any("emby movie library" in part for part in lowered):
        return True
    # 剪辑合集目录不归入番剧季集
    for part in lowered:
        if "合集" in part and _COMPILATION_DIR_RE.search(part):
            return True
    return False


def _detect_special_kind(text: str) -> tuple[str, int | None] | None:
    match = _SPECIAL_FILE_RE.search(text or "")
    if not match:
        return None
    raw_kind = re.sub(r"\s+", " ", match.group(1).strip().lower())
    if raw_kind in {"bd menu"}:
        kind = "menu"
    elif raw_kind in {"特典", "番外", "special", "tokuten"}:
        kind = "sp"
    else:
        kind = raw_kind
    num = int(match.group(2)) if match.group(2) else None
    return kind, num


def _extract_episode_from_name(stem: str) -> tuple[int | None, float | None, str]:
    """从文件名主干提取 (season_hint, episode_number, cleaned_episode_title)。"""
    match = _SE_PATTERN.search(stem)
    if match:
        season = int(match.group(1))
        ep = float(f"{int(match.group(2))}.{match.group(3)}") if match.group(3) else float(int(match.group(2)))
        after = stem[match.end():].strip(" -_.")
        after = _NOISE_TAG_RE.sub(" ", after).strip(" -_.")
        return season, ep, after

    cleaned = _NOISE_TAG_RE.sub(" ", stem)
    cleaned = re.sub(r"\b(?:19\d{2}|20\d{2}|1080p?|720p?|480p?|2160p?|x26[45]|h\.?26[45])\b", " ", cleaned, flags=re.I)

    for pattern in (_EP_PREFIX_PATTERN, _BRACKET_EP_PATTERN, _DASH_EP_PATTERN):
        for candidate in pattern.finditer(cleaned):
            raw_num = next((g for g in candidate.groups() if g), "")
            if not raw_num:
                continue
            val = float(raw_num)
            if 0 <= val <= 400 and int(val) not in _NOISE_NUMBERS:
                after = cleaned[candidate.end():].strip(" -_.")
                return None, val, after
    return None, None, ""


def _load_named_subseason_rules() -> tuple[tuple[str, int, str], ...]:
    """合并内置通用季名规则与可选 `PEACH_ANIME_SUBSEASONS_FILE` JSON 规则（`[[needle, season_num, label], ...]`）。"""
    raw_path = os.environ.get("PEACH_ANIME_SUBSEASONS_FILE", "").strip()
    custom: list[tuple[str, int, str]] = []
    if raw_path:
        try:
            data = json.loads(Path(raw_path).read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, (list, tuple)) and len(item) == 3:
                        needle, num, label = item
                        if isinstance(needle, str) and needle.strip() and isinstance(num, int) and isinstance(label, str):
                            custom.append((needle.strip().casefold(), num, label.strip()))
        except (OSError, ValueError):
            pass
    return (*custom, *_NAMED_SUBSEASON_RULES) if custom else _NAMED_SUBSEASON_RULES


def _season_from_dir(dirname: str) -> tuple[int | None, str]:
    text = (dirname or "").strip()
    if not text:
        return None, ""
    if _SPECIAL_DIR_RE.fullmatch(text):
        return 0, "SP / 特典"
    match = _SEASON_DIR_RE.fullmatch(text)
    if match:
        num = int(next(g for g in match.groups() if g))
        return (0, "SP / 特典") if num == 0 else (num, f"第 {num} 季")
    low = _clean_title(text).casefold()
    for needle, num, label in _load_named_subseason_rules():
        if needle in low:
            return num, label
    return None, ""


def _load_series_aliases() -> dict[str, tuple[str, ...]]:
    """从可选环境变量 `PEACH_ANIME_ALIASES_FILE` 读取番剧别名 JSON 映射（`{canonical: [alias1, ...]}`）。"""
    raw_path = os.environ.get("PEACH_ANIME_ALIASES_FILE", "").strip()
    if not raw_path:
        return {}
    try:
        data = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for key, vals in data.items():
        if isinstance(key, str) and isinstance(vals, list):
            cleaned = tuple(str(v).strip() for v in vals if isinstance(v, str) and str(v).strip())
            if cleaned:
                out[key.strip().casefold()] = cleaned
    return out


def _format_episode_label(
    season_number: int,
    episode_number: float | None,
    kind: str,
    *,
    parent_season: int | None = None,
) -> str:
    if episode_number is not None:
        ep_str = f"{int(episode_number):02d}" if episode_number == int(episode_number) else f"{episode_number:g}"
    else:
        ep_str = ""
    if season_number == 0:
        tag = kind.upper() if kind and kind != "episode" else "SP"
        base = f"{tag}{ep_str}" if ep_str else tag
        return f"S{parent_season}·{base}" if parent_season and parent_season > 0 else base
    if ep_str:
        return f"E{ep_str}"
    return "EP"


def _make_sort_key(season_number: int, episode_number: float | None, kind: str, name: str) -> str:
    # 正片季排前面（1..N），SP/特典（0）排最后，便于连续播放
    season_rank = 999 if season_number == 0 else season_number
    kind_rank = 0 if season_number > 0 and kind == "episode" else _SPECIAL_KIND_ORDER.get(kind, 50)
    ep_rank = episode_number if episode_number is not None else 9999.0
    return f"{season_rank:03d}:{kind_rank:03d}:{ep_rank:08.2f}:{name.casefold()}"


def _series_anchor(parts: tuple[str, ...]) -> tuple[int, str] | None:
    """找到番剧根目录在路径段中的下标。

    支持：
    - `.../anime/<series_dir>/...`
    - `.../series/<series_dir>/...`、`.../episode/<series_dir>/...`、`.../tv/<series_dir>/...`、`.../bangumi/<series_dir>/...`
    - 或通过环境变量 `PEACH_ANIME_ROOT_MARKERS` 指定的自定义父目录名
    """
    lowered = [part.casefold() for part in parts]
    for marker in _series_markers():
        if marker in lowered:
            idx = lowered.index(marker)
            if idx + 1 < len(parts) - 1:
                return idx + 1, parts[idx + 1]
    return None


def parse_anime_episode(
    ledger_path: str,
    native_path: Path | None = None,
    *,
    tvshow_cache: dict[Path, dict | None] | None = None,
    season_cache: dict[Path, dict | None] | None = None,
) -> ParsedEpisode | None:
    """解析单个视频是否属于多季番剧/剧集；不属于返回 None。"""
    parts = _path_parts(ledger_path)
    if len(parts) < 2 or _is_excluded(parts):
        return None

    filename = parts[-1]
    stem = Path(filename).stem

    # 优先检查 NFO：先看上级是否存在 tvshow.nfo
    tvshow_dir: Path | None = None
    tvshow_info: dict | None = None
    ep_nfo: dict | None = None

    if native_path is not None:
        cache = tvshow_cache if tvshow_cache is not None else {}
        cur = native_path.parent
        for _ in range(4):
            if cur in cache:
                found = cache[cur]
            else:
                nfo_file = cur / "tvshow.nfo"
                found = library_nfo.read_tvshow_nfo(nfo_file) if nfo_file.is_file() else None
                cache[cur] = found
            if found is not None:
                tvshow_dir = cur
                tvshow_info = found
                break
            if cur.parent == cur:
                break
            cur = cur.parent

        sibling_nfo = native_path.with_suffix(".nfo")
        if sibling_nfo.is_file():
            try:
                parsed, _raw = library_nfo.read_nfo(sibling_nfo)
                if parsed.get("nfo_kind") == "episodedetails":
                    ep_nfo = parsed
            except (OSError, ValueError):
                ep_nfo = None

    anchor = _series_anchor(parts)
    if tvshow_info is None and anchor is None:
        return None

    if tvshow_info is not None and tvshow_dir is not None:
        series_title = tvshow_info.get("title") or _clean_title(tvshow_dir.name)
        original_title = tvshow_info.get("original_title") or ""
        try:
            rel_parts = native_path.relative_to(tvshow_dir).parts if native_path is not None else (filename,)
        except ValueError:
            rel_parts = (filename,)
        # 当番剧根目录下按季拆分了多个同名子 `tvshow.nfo` 时，
        # 锚定到外层番剧根目录，把 1..N 季与 OAD/SP 统一归入同一部番组
        if anchor is not None and len(parts) - 1 - anchor[0] > len(rel_parts):
            anchor_idx, _anchor_name = anchor
            series_root_str = "/".join(parts[: anchor_idx + 1]).casefold()
            series_key = "dir:" + hashlib.sha256(series_root_str.encode("utf-8")).hexdigest()[:16]
            inner_dirs = parts[anchor_idx + 1 : -1]
        else:
            series_key = "tvshow:" + hashlib.sha256(str(tvshow_dir).casefold().encode("utf-8")).hexdigest()[:16]
            inner_dirs = rel_parts[:-1]
        source = "nfo"
    else:
        assert anchor is not None
        anchor_idx, anchor_name = anchor
        series_title = _clean_title(anchor_name)
        original_title = ""
        # 使用到番剧根的完整逻辑路径作为 series_key，避免同名跨目录冲突
        series_root_str = "/".join(parts[: anchor_idx + 1]).casefold()
        series_key = "dir:" + hashlib.sha256(series_root_str.encode("utf-8")).hexdigest()[:16]
        inner_dirs = parts[anchor_idx + 1 : -1]
        source = "parsed"

    # 判季号与特典类型
    season_number: int | None = None
    parent_season_hint: int | None = None
    season_title = ""
    episode_kind = "episode"
    in_special_dir = False

    # 从外层到内层检查目录结构：记录外层季号（如 `1/Extra/PV` -> parent_season_hint=1）并在遇到 Extra/SP 时归入 Season 0
    for folder in inner_dirs:
        if _SPECIAL_DIR_RE.fullmatch(folder.strip()):
            in_special_dir = True
            sp_hint = _detect_special_kind(folder)
            if sp_hint is not None:
                episode_kind = sp_hint[0]
            else:
                episode_kind = "sp"
            break
        s_num, s_label = _season_from_dir(folder)
        if s_num is not None:
            if s_num == 0:
                in_special_dir = True
                episode_kind = "sp"
                break
            season_number = s_num
            parent_season_hint = s_num
            if s_label:
                season_title = s_label

    # 读取目录中的 season.nfo（如有）
    if native_path is not None and not in_special_dir:
        scache = season_cache if season_cache is not None else {}
        s_dir = native_path.parent
        if s_dir in scache:
            s_info = scache[s_dir]
        else:
            s_nfo = s_dir / "season.nfo"
            s_info = library_nfo.read_season_nfo(s_nfo) if s_nfo.is_file() else None
            scache[s_dir] = s_info
        if s_info is not None:
            if s_info.get("season") is not None:
                season_number = s_info["season"]
            if s_info.get("title"):
                season_title = s_info["title"]

    # 从文件名解析季/集与特典特征
    file_season, file_ep, file_title = _extract_episode_from_name(stem)
    file_special = _detect_special_kind(stem)

    if in_special_dir:
        season_number = 0
        if file_special is not None:
            episode_kind = file_special[0]
            if file_ep is None and file_special[1] is not None:
                file_ep = float(file_special[1])
    elif file_season == 0:
        season_number = 0
        episode_kind = file_special[0] if file_special else "sp"
    elif file_special is not None and file_ep is None:
        season_number = 0
        episode_kind = file_special[0]
        if file_special[1] is not None:
            file_ep = float(file_special[1])

    # 集级 NFO 具有最高权威（覆盖纯正则解析）
    episode_number = file_ep
    episode_title = file_title
    if ep_nfo is not None:
        if ep_nfo.get("season") is not None:
            season_number = ep_nfo["season"]
        if ep_nfo.get("episode") is not None:
            episode_number = ep_nfo["episode"]
        if ep_nfo.get("title"):
            episode_title = ep_nfo["title"]
        if ep_nfo.get("showtitle") and not tvshow_info:
            series_title = ep_nfo["showtitle"]
        source = "nfo"
    elif file_season is not None and season_number is None:
        season_number = file_season

    if season_number is None:
        season_number = 1

    if season_number == 0:
        season_title = "SP / 特典"
        if episode_kind == "episode":
            episode_kind = "sp"
    else:
        named = (tvshow_info or {}).get("named_seasons") or {}
        if season_number in named:
            season_title = named[season_number]
        elif not season_title:
            season_title = f"第 {season_number} 季"

    episode_label = _format_episode_label(
        season_number, episode_number, episode_kind,
        parent_season=parent_season_hint if season_number == 0 else None,
    )
    if not episode_title:
        if season_number == 0:
            # 特典保留可读标题（去掉压制组标签与重复片名）
            cleaned = _clean_title(stem)
            if cleaned.casefold().startswith(series_title.casefold()):
                cleaned = cleaned[len(series_title):].strip(" -_.")
            episode_title = cleaned or episode_label
        else:
            episode_title = f"第 {int(episode_number) if episode_number == int(episode_number) else episode_number} 集" if episode_number is not None else _clean_title(stem)

    sort_name = f"s{parent_season_hint:02d}:{filename}" if (season_number == 0 and parent_season_hint) else filename
    sort_key = _make_sort_key(season_number, episode_number, episode_kind, sort_name)
    return ParsedEpisode(
        series_key=series_key,
        series_title=series_title,
        original_title=original_title,
        season_number=season_number,
        season_title=season_title,
        episode_number=episode_number,
        episode_label=episode_label,
        episode_title=episode_title,
        episode_kind=episode_kind,
        sort_key=sort_key,
        source=source,
    )


def sync_anime_episodes(connection: sqlite3.Connection, *, asset_ids: list[int] | None = None) -> dict[str, int]:
    """扫描账本中的视频资产并更新 `anime_episode_meta`（仅针对识别为多季/多集番剧的条目）。"""
    ensure_schema(connection)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if asset_ids:
        marks = ",".join("?" * len(asset_ids))
        rows = connection.execute(
            f"SELECT id, path FROM asset WHERE medium='video' AND disposal IS NULL AND path IS NOT NULL AND id IN ({marks})",
            asset_ids,
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT id, path FROM asset WHERE medium='video' AND disposal IS NULL AND path IS NOT NULL"
        ).fetchall()

    tvshow_cache: dict[Path, dict | None] = {}
    season_cache: dict[Path, dict | None] = {}
    parsed_rows: list[tuple] = []
    series_counts: dict[str, int] = {}
    matched_ids: set[int] = set()

    for asset_id, path_str in rows:
        try:
            native = translate_ledger_path(path_str)
            if not native.exists():
                native = None
        except OSError:
            native = None
        parsed = parse_anime_episode(
            path_str, native, tvshow_cache=tvshow_cache, season_cache=season_cache,
        )
        if parsed is None:
            continue
        series_counts[parsed.series_key] = series_counts.get(parsed.series_key, 0) + 1
        parsed_rows.append((
            asset_id, parsed.series_key, parsed.series_title, parsed.original_title,
            parsed.season_number, parsed.season_title, parsed.episode_number,
            parsed.episode_label, parsed.episode_title, parsed.episode_kind,
            parsed.sort_key, parsed.source, now,
        ))
        matched_ids.add(asset_id)

    # 增量同步（指定 asset_ids）时，先累加库中同 series_key 已有剧集数（O(1)）；
    # 若某新剧集尚无已有元数据且当前批次仅 1 集，仅按其系列根目录前缀查一次索引（O(log N)）
    # 捞出同系列兄弟集一起归组，避免单文件入库退化为全库 O(N²) 扫描。
    if asset_ids and series_counts:
        skeys = list(series_counts.keys())
        s_marks = ",".join("?" * len(skeys))
        a_marks = ",".join("?" * len(asset_ids))
        for skey, cnt in connection.execute(
            f"SELECT series_key, COUNT(*) FROM anime_episode_meta "
            f"WHERE series_key IN ({s_marks}) AND asset_id NOT IN ({a_marks}) "
            f"GROUP BY series_key",
            [*skeys, *asset_ids],
        ):
            series_counts[str(skey)] = series_counts.get(str(skey), 0) + int(cnt)

        singleton_keys = {k for k, v in series_counts.items() if v < 2}
        if singleton_keys:
            from .media_folders import path_predicate

            path_by_id = {int(aid): str(pstr) for aid, pstr in rows}
            seen_ids = set(matched_ids)
            sibling_rows: list[tuple[int, str]] = []
            probed_prefixes: set[str] = set()
            for row in parsed_rows:
                if row[1] not in singleton_keys or row[11] == "nfo":
                    continue
                pstr = path_by_id.get(int(row[0]), "")
                parts = _path_parts(pstr)
                if len(parts) < 3:
                    continue
                # 向上取到番剧根目录（季子目录再退一层，否则取父目录）
                parent_idx = len(parts) - 2
                if parent_idx >= 2 and (
                    _season_from_dir(parts[parent_idx]) is not None
                    or _is_special_dir(parts[parent_idx])
                ):
                    root_parts = parts[:parent_idx]
                else:
                    root_parts = parts[: parent_idx + 1]
                sep = "\\" if ("\\" in pstr or (len(pstr) >= 2 and pstr[1] == ":")) else "/"
                if sep == "/" and root_parts[0] == "/":
                    prefix_root = "/" + "/".join(root_parts[1:])
                else:
                    prefix_root = sep.join(root_parts)
                if not prefix_root or prefix_root in probed_prefixes:
                    continue
                probed_prefixes.add(prefix_root)
                loc_row = connection.execute(
                    "SELECT location FROM asset WHERE id=?", (int(row[0]),)
                ).fetchone()
                loc = str(loc_row[0]) if loc_row else "local"
                clause, params = path_predicate(loc, prefix_root)
                for sib_id, sib_path in connection.execute(
                    f"SELECT a.id, a.path FROM asset a "
                    f"WHERE a.medium='video' AND a.disposal IS NULL AND a.path IS NOT NULL "
                    f"AND {clause} LIMIT 500",
                    params,
                ):
                    if int(sib_id) not in seen_ids:
                        seen_ids.add(int(sib_id))
                        sibling_rows.append((int(sib_id), str(sib_path)))
            for sib_id, sib_path in sibling_rows:
                try:
                    native = translate_ledger_path(sib_path)
                    if not native.exists():
                        native = None
                except OSError:
                    native = None
                sib_parsed = parse_anime_episode(
                    sib_path, native, tvshow_cache=tvshow_cache, season_cache=season_cache,
                )
                if sib_parsed is None or sib_parsed.series_key not in singleton_keys:
                    continue
                series_counts[sib_parsed.series_key] = series_counts.get(sib_parsed.series_key, 0) + 1
                parsed_rows.append((
                    sib_id, sib_parsed.series_key, sib_parsed.series_title, sib_parsed.original_title,
                    sib_parsed.season_number, sib_parsed.season_title, sib_parsed.episode_number,
                    sib_parsed.episode_label, sib_parsed.episode_title, sib_parsed.episode_kind,
                    sib_parsed.sort_key, sib_parsed.source, now,
                ))
                matched_ids.add(sib_id)

    # 过滤掉仅有 1 条视频且非 NFO 明确声明的孤立目录，避免单部影片误判为番剧
    final_rows = [
        row for row in parsed_rows
        if series_counts.get(row[1], 0) >= 2 or row[11] == "nfo"
    ]
    kept_ids = {row[0] for row in final_rows}

    if asset_ids is None:
        existing_ids = {row[0] for row in connection.execute("SELECT asset_id FROM anime_episode_meta")}
        stale = existing_ids - kept_ids
        if stale:
            connection.executemany("DELETE FROM anime_episode_meta WHERE asset_id=?", [(i,) for i in stale])
    else:
        stale = set(asset_ids) - kept_ids
        if stale:
            connection.executemany("DELETE FROM anime_episode_meta WHERE asset_id=?", [(i,) for i in stale])

    if final_rows:
        connection.executemany(
            """INSERT INTO anime_episode_meta(
                   asset_id, series_key, series_title, original_title,
                   season_number, season_title, episode_number, episode_label,
                   episode_title, episode_kind, sort_key, source, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(asset_id) DO UPDATE SET
                   series_key=excluded.series_key,
                   series_title=excluded.series_title,
                   original_title=excluded.original_title,
                   season_number=excluded.season_number,
                   season_title=excluded.season_title,
                   episode_number=excluded.episode_number,
                   episode_label=excluded.episode_label,
                   episode_title=excluded.episode_title,
                   episode_kind=excluded.episode_kind,
                   sort_key=excluded.sort_key,
                   source=excluded.source,
                   updated_at=excluded.updated_at""",
            final_rows,
        )
        _sync_series_entities_for_search(connection, final_rows, now)
    _bump_db_sync_revision(connection)
    connection.commit()
    series_total = len({row[1] for row in final_rows})
    return {"episodes": len(final_rows), "series": series_total}


def _sync_series_entities_for_search(connection: sqlite3.Connection, rows: list[tuple], now: str) -> None:
    """将番组名称及多语言别名同步至 `entity(kind='series')` + `entity_alias` + `asset_entity`。

    依赖 SQLite 0004 触发器：先写完别名再写 `asset_entity`，自动刷新 FTS5 `asset_search`，
    确保通过原名或自定义别名均可命中全部正片与特典。
    """
    from .entities import normalize_entity_name

    # 检查账本是否具备 entity / entity_alias / asset_entity 表（精简测试库容错）
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"entity", "entity_alias", "asset_entity"} <= tables:
        return

    series_aliases = _load_series_aliases()

    series_meta: dict[str, tuple[str, str, list[int]]] = {}
    for row in rows:
        aid, skey, stitle, orig = int(row[0]), str(row[1]), str(row[2]), str(row[3] or "")
        entry = series_meta.get(skey)
        if entry is None:
            series_meta[skey] = (stitle, orig, [aid])
        else:
            if orig and not entry[1]:
                series_meta[skey] = (entry[0], orig, entry[2])
            entry[2].append(aid)

    for _skey, (stitle, orig, asset_ids) in series_meta.items():
        canonical = stitle.strip()
        if not canonical:
            continue
        norm = normalize_entity_name(canonical)
        existing = connection.execute(
            "SELECT id FROM entity WHERE kind='series' AND normalized_name=?",
            (norm,),
        ).fetchone()
        if existing is not None:
            eid = int(existing[0])
        else:
            cur = connection.execute(
                "INSERT INTO entity(kind, canonical_name, normalized_name, metadata_json, created_at, updated_at) "
                "VALUES('series', ?, ?, '{\"source\":\"anime_series\"}', ?, ?)",
                (canonical, norm, now, now),
            )
            eid = int(cur.lastrowid)

        aliases: list[str] = []
        if orig and normalize_entity_name(orig) != norm:
            aliases.append(orig)
        for alias in series_aliases.get(canonical.casefold(), ()):
            if normalize_entity_name(alias) != norm:
                aliases.append(alias)
        for alias in aliases:
            anorm = normalize_entity_name(alias)
            if anorm:
                connection.execute(
                    "INSERT OR IGNORE INTO entity_alias(entity_id, alias, normalized_alias, source, confidence) "
                    "VALUES(?, ?, ?, 'anime_series', 1.0)",
                    (eid, alias, anorm),
                )

        # 写入 asset_entity；若已存在则重插一次确保触发器把新增别名刷新进 asset_search
        for aid in asset_ids:
            already = connection.execute(
                "SELECT 1 FROM asset_entity WHERE asset_id=? AND entity_id=?",
                (aid, eid),
            ).fetchone()
            if already is None:
                connection.execute(
                    "INSERT OR IGNORE INTO asset_entity("
                    "asset_id, entity_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at"
                    ") VALUES(?, ?, 'series', 'anime_series', 1.0, '{}', ?, ?)",
                    (aid, eid, now, now),
                )
            elif "asset_search" in tables:
                connection.execute("DELETE FROM asset_search WHERE asset_id=?", (aid,))
                connection.execute(
                    "INSERT INTO asset_search(asset_id, name, code, entities, search_terms) "
                    "SELECT asset_id, name, code, entities, search_terms FROM asset_search_source WHERE asset_id=?",
                    (aid,),
                )


def _is_watched(row: sqlite3.Row) -> bool:
    if (row["feedback"] or "") == "seen":
        return True
    play_count = int(row["play_count"] or 0)
    duration = float(row["duration"] or 0)
    leave_ratio = float(row["leave_ratio"] or 0)
    play_seconds = float(row["play_seconds"] or 0)
    if play_count <= 0:
        return False
    if leave_ratio >= 0.85:
        return True
    if duration > 0 and play_seconds >= duration * 0.8:
        return True
    return False


def _progress_ratio(row: sqlite3.Row) -> float:
    leave = row["leave_ratio"]
    if leave is not None:
        return max(0.0, min(1.0, float(leave)))
    duration = float(row["duration"] or 0)
    play_seconds = float(row["play_seconds"] or 0)
    if duration > 0 and play_seconds > 0:
        return max(0.0, min(1.0, play_seconds / duration))
    return 0.0


def episodes_for_asset(
    connection: sqlite3.Connection,
    asset_id: int,
    *,
    allow_lazy_sync: bool = True,
) -> dict:
    """返回指定资产所属番剧的完整季/集列表、观看进度、下一集与续播推荐。"""
    if allow_lazy_sync:
        ensure_schema(connection)
    elif not _has_anime_table(connection):
        return {"is_series": False, "asset_id": asset_id}
    row = connection.execute(
        "SELECT series_key, series_title, original_title, season_number FROM anime_episode_meta WHERE asset_id=?",
        (asset_id,),
    ).fetchone()
    if row is None and allow_lazy_sync:
        # 懒同步检查：仅当表为空且资产路径像番剧时触发一次同步
        count = connection.execute("SELECT COUNT(*) FROM anime_episode_meta").fetchone()[0]
        if count == 0:
            asset_row = connection.execute("SELECT path FROM asset WHERE id=?", (asset_id,)).fetchone()
            if asset_row and asset_row[0]:
                parts = _path_parts(asset_row[0])
                if not _is_excluded(parts):
                    sync_anime_episodes(connection)
                    row = connection.execute(
                        "SELECT series_key, series_title, original_title, season_number FROM anime_episode_meta WHERE asset_id=?",
                        (asset_id,),
                    ).fetchone()
    if row is None:
        return {"is_series": False, "asset_id": asset_id}

    series_key, series_title, original_title, current_season = row[0], row[1], row[2], int(row[3])
    old_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        items = connection.execute(
            """SELECT m.*, a.name, a.duration, a.width, a.height, a.size,
                      a.play_count, a.play_seconds, a.leave_ratio, a.last_played,
                      a.feedback, a.snapshot_path
               FROM anime_episode_meta m
               CROSS JOIN asset a ON a.id = m.asset_id
               WHERE m.series_key = ? AND a.disposal IS NULL
               ORDER BY m.sort_key, m.asset_id""",
            (series_key,),
        ).fetchall()
    finally:
        connection.row_factory = old_factory

    if len(items) < 2:
        return {"is_series": False, "asset_id": asset_id}

    seasons_map: dict[int, dict] = {}
    main_ordered: list[dict] = []
    sp_ordered: list[dict] = []
    watched_main = 0
    total_main = 0

    for item in items:
        s_num = int(item["season_number"])
        watched = _is_watched(item)
        progress = round(_progress_ratio(item), 3)
        ep_payload = {
            "asset_id": int(item["asset_id"]),
            "season_number": s_num,
            "episode_number": item["episode_number"],
            "label": item["episode_label"],
            "title": item["episode_title"],
            "kind": item["episode_kind"],
            "filename": item["name"],
            "duration": item["duration"],
            "width": item["width"],
            "height": item["height"],
            "size": item["size"],
            "play_count": int(item["play_count"] or 0),
            "watched": watched,
            "progress": progress,
            "current": int(item["asset_id"]) == asset_id,
        }
        group = seasons_map.get(s_num)
        if group is None:
            group = {
                "season_number": s_num,
                "title": item["season_title"] or ("SP / 特典" if s_num == 0 else f"第 {s_num} 季"),
                "episodes": [],
            }
            seasons_map[s_num] = group
        if s_num > 0 and (not ep_payload["label"] or ep_payload["label"] == "EP"):
            ep_payload["label"] = f"E{len(group['episodes']) + 1:02d}"
        group["episodes"].append(ep_payload)
        if s_num > 0:
            main_ordered.append(ep_payload)
            total_main += 1
            if watched:
                watched_main += 1
        else:
            sp_ordered.append(ep_payload)

    # 季顺序：第 1..N 季在前，Season 0（SP/特典）在最后
    seasons = [seasons_map[num] for num in sorted(seasons_map, key=lambda n: (n == 0, n))]

    # 计算紧邻下一集：正片季沿正片序列连播，不误跳进 BD Menu；SP 沿 SP 序列连播
    active_list = main_ordered if current_season > 0 else sp_ordered
    next_episode = None
    prev_episode = None
    for idx, ep in enumerate(active_list):
        if ep["asset_id"] == asset_id:
            if idx > 0:
                prev_episode = active_list[idx - 1]
            if idx + 1 < len(active_list):
                next_episode = active_list[idx + 1]
            break

    # Next Up：第一集未看正片（若全看则回第一集）
    next_up = next((ep for ep in main_ordered if not ep["watched"]), main_ordered[0] if main_ordered else None)

    return {
        "is_series": True,
        "series_key": series_key,
        "series_title": series_title,
        "original_title": original_title,
        "current_asset_id": asset_id,
        "current_season": current_season,
        "total_episodes": len(items),
        "main_episodes": total_main,
        "watched_count": watched_main,
        "prev_episode": prev_episode,
        "next_episode": next_episode,
        "next_up": next_up,
        "seasons": seasons,
    }


def _scan_poster_cell4_ids(poster_root: Path | None) -> frozenset[int]:
    """一次目录枚举收集所有已落盘的 `*_4.jpg` 资产 ID，替代逐集 `Path.is_file()`。"""
    if poster_root is None:
        return frozenset()
    ids: set[int] = set()
    try:
        with os.scandir(poster_root) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith("_4.jpg"):
                    stem = name[:-6]
                    if stem.isdigit():
                        ids.add(int(stem))
    except OSError:
        return frozenset()
    return frozenset(ids)


def _library_root_matchers(libraries: list[dict] | None) -> list[tuple[str, str, str, str]]:
    """展开媒体库根目录为 `(location, normalized_prefix_ascii_lower, library_id, library_name)`，按前缀长度降序匹配。"""
    if not libraries:
        return []
    matchers: list[tuple[str, str, str, str]] = []
    for lib in libraries:
        lib_id = str(lib.get("id") or "")
        lib_name = str(lib.get("name") or "")
        for root in lib.get("roots") or ():
            loc = str(root.get("location") or "")
            raw_root = str(root.get("root") or "")
            if not loc or not raw_root:
                continue
            prefix = _ascii_lower(str(PureWindowsPath(raw_root)).rstrip("\\") + "\\")
            matchers.append((loc, prefix, lib_id, lib_name))
    matchers.sort(key=lambda item: len(item[1]), reverse=True)
    return matchers


def _match_library(
    matchers: list[tuple[str, str, str, str]],
    location: str | None,
    path: str | None,
) -> tuple[str, str]:
    if not matchers or not location or not path:
        return "", ""
    norm = _ascii_lower(path.replace("/", "\\"))
    for loc, prefix, lib_id, lib_name in matchers:
        if location == loc and norm.startswith(prefix):
            return lib_id, lib_name
    return "", ""


def _libraries_signature(libs: list[dict]) -> tuple:
    return tuple(
        (
            str(lib.get("id") or ""),
            str(lib.get("name") or ""),
            tuple((str(r.get("location") or ""), str(r.get("root") or "")) for r in (lib.get("roots") or ())),
        )
        for lib in libs
    )


def _build_series_skeleton(
    connection: sqlite3.Connection,
    *,
    library: str = "",
    poster_versions: dict[int, str] | None = None,
    poster_root: Path | None = None,
    libraries: list[dict] | None = None,
) -> list[dict]:
    """构建不含实时观看进度的多季番剧稳定骨架（结构、封面与有序正片 ID 列表），供长期缓存。"""
    if not _has_anime_table(connection):
        return []
    scope = "a.disposal IS NULL"
    params: list[object] = []
    if library or libraries is None:
        from . import media_libraries, settings_file
        config = settings_file.active()
        if libraries is None:
            libraries = media_libraries.libraries(config)
        if library:
            clause, lib_params = media_libraries.predicate(config, library)
            scope += f" AND ({clause})"
            params.extend(lib_params)

    if poster_versions is None:
        poster_versions = {aid: "" for aid in _scan_poster_cell4_ids(poster_root)}
    matchers = _library_root_matchers(libraries)

    old_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            f"""SELECT m.series_key, m.series_title, m.original_title,
                       m.asset_id, m.season_number, m.episode_label, m.sort_key,
                       a.snapshot_path, a.location, a.path
                FROM anime_episode_meta m
                CROSS JOIN asset a ON a.id = m.asset_id
                WHERE {scope}
                ORDER BY m.series_title COLLATE NOCASE, m.sort_key, m.asset_id""",
            params,
        ).fetchall()
    finally:
        connection.row_factory = old_factory

    grouped: dict[str, dict] = {}
    for row in rows:
        skey = str(row["series_key"])
        aid = int(row["asset_id"])
        snum = int(row["season_number"])
        has_poster = (aid in poster_versions) or bool(row["snapshot_path"])
        entry = grouped.get(skey)
        if entry is None:
            lib_id, lib_name = _match_library(matchers, row["location"], row["path"])
            entry = {
                "series_key": skey,
                "series_title": str(row["series_title"]),
                "original_title": str(row["original_title"] or ""),
                "library_id": lib_id,
                "library_name": lib_name,
                "total_episodes": 0,
                "main_episodes": 0,
                "_seasons": set(),
                "_season_counts": {},
                "_main_eps": [],
                "first_asset_id": aid,
                "poster_asset_id": aid if has_poster else None,
            }
            grouped[skey] = entry
        elif not entry["library_id"] and matchers:
            lib_id, lib_name = _match_library(matchers, row["location"], row["path"])
            if lib_id:
                entry["library_id"] = lib_id
                entry["library_name"] = lib_name
        entry["total_episodes"] += 1
        if snum > 0:
            entry["main_episodes"] += 1
            entry["_seasons"].add(snum)
            ep_idx = entry["_season_counts"].get(snum, 0) + 1
            entry["_season_counts"][snum] = ep_idx
            raw_label = str(row["episode_label"] or "").strip()
            disp_label = f"E{ep_idx:02d}" if (not raw_label or raw_label == "EP") else raw_label
            entry["_main_eps"].append((aid, f"S{snum:02d}{disp_label}"))
        if entry["poster_asset_id"] is None and has_poster:
            entry["poster_asset_id"] = aid

    result: list[dict] = []
    for entry in grouped.values():
        if entry["total_episodes"] < 2:
            continue
        seasons = entry.pop("_seasons")
        entry.pop("_season_counts", None)
        entry["season_count"] = len(seasons)
        if entry["poster_asset_id"] is None:
            entry["poster_asset_id"] = entry["first_asset_id"]
        entry["poster_version"] = poster_versions.get(int(entry["poster_asset_id"]), "")
        entry["_main_eps"] = tuple(entry["_main_eps"])
        result.append(entry)
    result.sort(key=lambda item: (-item["season_count"], -item["main_episodes"], item["series_title"].casefold()))
    return result


def _overlay_watch_progress(connection: sqlite3.Connection, skeleton: list[dict]) -> list[dict]:
    """实时按主键批量查询剧集观看进度（解决 migration 0054 播放心跳不推 asset revision 导致的进度过期）。"""
    if not skeleton:
        return []
    all_ids: list[int] = []
    seen: set[int] = set()
    for entry in skeleton:
        for aid, _label in entry.get("_main_eps", ()):
            if aid not in seen:
                seen.add(aid)
                all_ids.append(aid)

    watched_ids: set[int] = set()
    old_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        for offset in range(0, len(all_ids), 900):
            batch = all_ids[offset:offset + 900]
            marks = ",".join("?" * len(batch))
            for row in connection.execute(
                f"SELECT id, duration, play_count, play_seconds, leave_ratio, feedback "
                f"FROM asset WHERE id IN ({marks})",
                batch,
            ):
                if _is_watched(row):
                    watched_ids.add(int(row["id"]))
    finally:
        connection.row_factory = old_factory

    output: list[dict] = []
    for entry in skeleton:
        watched_count = 0
        next_up_asset_id = None
        next_up_label = ""
        for aid, label in entry.get("_main_eps", ()):
            if aid in watched_ids:
                watched_count += 1
            elif next_up_asset_id is None:
                next_up_asset_id = aid
                next_up_label = label
        item = {k: v for k, v in entry.items() if k != "_main_eps"}
        item["watched_count"] = watched_count
        item["next_up_asset_id"] = next_up_asset_id if next_up_asset_id is not None else item["first_asset_id"]
        item["next_up_label"] = next_up_label
        output.append(item)
    return output


def list_anime_series(
    connection: sqlite3.Connection,
    *,
    library: str = "",
    poster_root: Path | None = None,
    poster_ids: frozenset[int] | set[int] | None = None,
    poster_versions: dict[int, str] | None = None,
    libraries: list[dict] | None = None,
) -> list[dict]:
    """列出全部已分组的多季番剧摘要（含封面资产 ID、所属媒体库、已看进度与续播入口），只读查询。"""
    if poster_versions is None and poster_ids is not None:
        poster_versions = {int(aid): "" for aid in poster_ids}
    skeleton = _build_series_skeleton(
        connection,
        library=library,
        poster_versions=poster_versions,
        poster_root=poster_root,
        libraries=libraries,
    )
    return _overlay_watch_progress(connection, skeleton)


def cached_list_anime_series(contract, config, *, library: str = "") -> list[dict]:
    """结构骨架走账本/持久化同步代次缓存，观看进度与续看入口实时主键叠加（全程只读连接）。"""
    from . import media_libraries
    from .web_state import path_version

    libs = media_libraries.libraries(config)
    sig = _libraries_signature(libs)
    poster_ver = path_version(contract.poster_root)
    sync_tok = persisted_sync_token(contract)

    def compute() -> list[dict]:
        poster_vers = contract.poster_cell4_versions()
        with contract.read_connection() as connection:
            return _build_series_skeleton(
                connection,
                library=library,
                poster_versions=poster_vers,
                libraries=libs,
            )

    key = repr(("anime-series-skeleton", library))
    skeleton = contract.cached_until_changed(
        key, compute, sync_tok, poster_ver, sig, tables=("asset",), allow_stale=False,
    )
    if not skeleton:
        return []
    with contract.read_connection() as connection:
        rows = _overlay_watch_progress(connection, skeleton)
        poster_ids = [int(item["poster_asset_id"]) for item in rows if item.get("poster_asset_id")]
        snap_map: dict[int, str | None] = {}
        if poster_ids:
            marks = ",".join("?" * len(poster_ids))
            for aid, sp in connection.execute(
                f"SELECT id, snapshot_path FROM asset WHERE id IN ({marks})",
                poster_ids,
            ):
                snap_map[int(aid)] = sp
    for item in rows:
        pid = int(item.get("poster_asset_id") or 0)
        if pid:
            item["poster_version"] = contract.poster_cell4_version(pid, snap_map.get(pid))
    return rows


def series_counts_by_library(contract, config, libs: list[dict] | None = None) -> dict[str, int]:
    """按媒体库统计有效多季/多集剧集数（至少 2 集），接入持久化同步代次与账本版本缓存。"""
    from . import media_libraries

    if libs is None:
        libs = media_libraries.libraries(config)
    if not libs or not getattr(contract, "db_path", None) or not Path(contract.db_path).is_file():
        return {}
    sig = _libraries_signature(libs)
    sync_tok = persisted_sync_token(contract)

    def compute() -> dict[str, int]:
        matchers = _library_root_matchers(libs)
        if not matchers:
            return {}
        try:
            with contract.read_connection() as connection:
                if not _has_anime_table(connection):
                    return {}
                rows = connection.execute(
                    """SELECT m.series_key, a.location, a.path
                       FROM anime_episode_meta m
                       CROSS JOIN asset a ON a.id = m.asset_id
                       WHERE a.disposal IS NULL"""
                ).fetchall()
        except sqlite3.Error:
            return {}
        per_lib_series: dict[str, dict[str, int]] = {}
        for row in rows:
            lib_id, _ = _match_library(matchers, row[1], row[2])
            if not lib_id:
                continue
            bucket = per_lib_series.setdefault(lib_id, {})
            skey = str(row[0])
            bucket[skey] = bucket.get(skey, 0) + 1
        return {
            lib_id: sum(1 for cnt in bucket.values() if cnt >= 2)
            for lib_id, bucket in per_lib_series.items()
        }

    return contract.cached_until_changed(
        "anime-series-counts-by-library", compute, sync_tok, sig, tables=("asset",), allow_stale=False,
    )
