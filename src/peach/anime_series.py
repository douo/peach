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
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import library_nfo
from .platform import translate_ledger_path

LOGGER = logging.getLogger(__name__)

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
    connection.executescript(SCHEMA_SQL)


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


def episodes_for_asset(connection: sqlite3.Connection, asset_id: int) -> dict:
    """返回指定资产所属番剧的完整季/集列表、观看进度、下一集与续播推荐。"""
    ensure_schema(connection)
    row = connection.execute(
        "SELECT series_key, series_title, original_title, season_number FROM anime_episode_meta WHERE asset_id=?",
        (asset_id,),
    ).fetchone()
    if row is None:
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
               JOIN asset a ON a.id = m.asset_id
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


def list_anime_series(
    connection: sqlite3.Connection,
    *,
    library: str = "",
    poster_root: Path | None = None,
) -> list[dict]:
    """列出全部已分组的多季番剧摘要（含封面资产 ID、已看进度与续播入口），支持按媒体库筛选。"""
    ensure_schema(connection)
    scope = "a.disposal IS NULL"
    params: list[object] = []
    if library:
        from . import media_libraries, settings_file
        clause, lib_params = media_libraries.predicate(settings_file.active(), library)
        scope += f" AND ({clause})"
        params.extend(lib_params)

    old_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            f"""SELECT m.series_key, m.series_title, m.original_title,
                       m.asset_id, m.season_number, m.episode_label, m.sort_key,
                       a.duration, a.play_count, a.play_seconds, a.leave_ratio, a.feedback,
                       a.snapshot_path
                FROM anime_episode_meta m
                JOIN asset a ON a.id = m.asset_id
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
        watched = _is_watched(row)
        has_poster = (
            (poster_root is not None and (poster_root / f"{aid}_4.jpg").is_file())
            or bool(row["snapshot_path"])
        )
        entry = grouped.get(skey)
        if entry is None:
            entry = {
                "series_key": skey,
                "series_title": str(row["series_title"]),
                "original_title": str(row["original_title"] or ""),
                "total_episodes": 0,
                "main_episodes": 0,
                "watched_count": 0,
                "_seasons": set(),
                "_season_counts": {},
                "first_asset_id": aid,
                "poster_asset_id": aid if has_poster else None,
                "next_up_asset_id": None,
                "next_up_label": "",
            }
            grouped[skey] = entry
        entry["total_episodes"] += 1
        if snum > 0:
            entry["main_episodes"] += 1
            entry["_seasons"].add(snum)
            ep_idx = entry["_season_counts"].get(snum, 0) + 1
            entry["_season_counts"][snum] = ep_idx
            raw_label = str(row["episode_label"] or "").strip()
            disp_label = f"E{ep_idx:02d}" if (not raw_label or raw_label == "EP") else raw_label
            if watched:
                entry["watched_count"] += 1
            elif entry["next_up_asset_id"] is None:
                entry["next_up_asset_id"] = aid
                entry["next_up_label"] = f"S{snum:02d}{disp_label}"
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
        if entry["next_up_asset_id"] is None:
            entry["next_up_asset_id"] = entry["first_asset_id"]
        result.append(entry)
    result.sort(key=lambda item: (-item["season_count"], -item["main_episodes"], item["series_title"].casefold()))
    return result
