"""MKV / 视频容器内封字幕流与嵌入字体的按需探测、单次抽轨缓存（带 LRU 上限）与只读安全读取。

严格不向源视频目录写任何文件（始终兼容 `:ro` 挂载）；所有抽轨产物均写入可写缓存目录
`<cache_root>/embedded_subs/<fingerprint>/`。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .smb_media import input_url

LOGGER = logging.getLogger(__name__)

CONTAINER_SUFFIXES = frozenset({".mkv", ".mp4", ".m4v", ".webm", ".mov", ".ts", ".m2ts", ".avi"})
TEXT_CODEC_FORMATS: dict[str, str] = {
    "ass": "ass",
    "ssa": "ssa",
    "subrip": "srt",
    "srt": "srt",
    "webvtt": "vtt",
    "mov_text": "srt",
}
GRAPHIC_CODEC_FORMATS: dict[str, str] = {
    "hdmv_pgs_subtitle": "pgs",
    "dvd_subtitle": "vobsub",
    "dvb_subtitle": "dvb",
}
FONT_EXTENSIONS = frozenset({".ttf", ".otf", ".ttc", ".woff", ".woff2"})
FONT_MIME_PREFIXES = (
    "font/",
    "application/x-truetype-font",
    "application/vnd.ms-opentype",
    "application/font-sfnt",
    "application/font-woff",
    "application/x-font-",
)
FONT_MEDIA_TYPES = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ttc": "font/collection",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}

PROBE_CACHE_LIMIT = 256
PROBE_TIMEOUT_SECONDS = 20
EXTRACT_TIMEOUT_SECONDS = 90
DEFAULT_CACHE_MAX_MB = 256
CACHE_SUBDIR = "embedded_subs"
_SAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")

_ISO_LANG_MAP = {
    "chi": "zh", "zho": "zh", "zh": "zh", "cmn": "zh",
    "chs": "zh-Hans", "sc": "zh-Hans", "zh-cn": "zh-Hans", "zh-hans": "zh-Hans", "zh-sg": "zh-Hans",
    "cht": "zh-Hant", "tc": "zh-Hant", "zh-tw": "zh-Hant", "zh-hant": "zh-Hant", "zh-hk": "zh-Hant",
    "jpn": "ja", "ja": "ja", "jp": "ja",
    "eng": "en", "en": "en",
    "kor": "ko", "ko": "ko",
}
_HANS_HINTS = re.compile(r"(?:简体|簡體|简中|简日|简繁|chs|zh[-_]?cn|zh[-_]?hans|\bsc\b|\bgb\b)", re.I)
_HANT_HINTS = re.compile(r"(?:繁体|繁體|繁中|繁日|cht|zh[-_]?tw|zh[-_]?hk|zh[-_]?hant|\btc\b|\bbig5\b)", re.I)
_ZH_HINTS = re.compile(r"(?:中文|汉语|漢語|国语|國語|chinese)", re.I)
_JA_HINTS = re.compile(r"(?:日语|日語|日文|日本語|japanese|\bjpn?\b)", re.I)
_EN_HINTS = re.compile(r"(?:英语|英語|英文|english|\beng\b)", re.I)


@dataclass(frozen=True)
class EmbeddedSubtitle:
    stream_index: int
    sub_order: int
    codec: str
    fmt: str
    language: str
    title: str
    default: bool
    forced: bool
    playable: bool


@dataclass(frozen=True)
class EmbeddedFont:
    stream_index: int
    filename: str
    safe_name: str
    mimetype: str


@dataclass(frozen=True)
class EmbeddedMediaInfo:
    subtitles: tuple[EmbeddedSubtitle, ...] = ()
    fonts: tuple[EmbeddedFont, ...] = ()


_probe_cache: OrderedDict[tuple[str, int, int], EmbeddedMediaInfo] = OrderedDict()
_probe_lock = threading.Lock()
_extract_locks: dict[str, threading.Lock] = {}
_extract_locks_guard = threading.Lock()


def _cache_max_bytes() -> int:
    raw = os.environ.get("PEACH_SUBTITLE_CACHE_MAX_MB", "").strip()
    mb = DEFAULT_CACHE_MAX_MB
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                mb = parsed
        except ValueError:
            pass
    return mb * 1024 * 1024


def _normalize_language(raw_lang: str, title: str) -> str:
    tag = (raw_lang or "").strip().lower().replace("_", "-")
    base = _ISO_LANG_MAP.get(tag, "")
    title_text = (title or "").strip()
    if title_text:
        if _HANS_HINTS.search(title_text):
            return "zh-Hans"
        if _HANT_HINTS.search(title_text):
            return "zh-Hant"
        if not base or tag in {"und", "unk", ""}:
            if _ZH_HINTS.search(title_text):
                return "zh"
            if _JA_HINTS.search(title_text):
                return "ja"
            if _EN_HINTS.search(title_text):
                return "en"
    if base:
        return base
    if tag and tag not in {"und", "unk", "mul"} and re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", tag):
        return tag
    return ""


def _safe_font_name(stream_index: int, raw_filename: str, mimetype: str) -> str:
    name = Path(raw_filename or f"font_{stream_index}").name
    suffix = Path(name).suffix.lower()
    if suffix not in FONT_EXTENSIONS:
        if "otf" in mimetype or "opentype" in mimetype:
            suffix = ".otf"
        elif "woff2" in mimetype:
            suffix = ".woff2"
        elif "woff" in mimetype:
            suffix = ".woff"
        else:
            suffix = ".ttf"
    stem = _SAFE_FILENAME_CHARS.sub("_", Path(name).stem).strip("._") or f"font_{stream_index}"
    return f"{stream_index}_{stem[:64]}{suffix}"


def _is_font_attachment(filename: str, mimetype: str) -> bool:
    suffix = Path(filename or "").suffix.lower()
    if suffix in FONT_EXTENSIONS:
        return True
    mime = (mimetype or "").strip().lower()
    return any(mime.startswith(prefix) for prefix in FONT_MIME_PREFIXES)


def _stat_key(source: Path, stat=None) -> tuple[str, int, int] | None:
    try:
        st = stat if stat is not None else source.stat()
    except OSError:
        return None
    return str(source), int(st.st_size), int(st.st_mtime_ns)


def probe_embedded(ffprobe: Path | None, source: Path, stat=None) -> EmbeddedMediaInfo:
    """探测容器内的字幕流与字体附件；按 (path, size, mtime_ns) 内存缓存。"""
    if ffprobe is None or source.suffix.lower() not in CONTAINER_SUFFIXES:
        return EmbeddedMediaInfo()
    key = _stat_key(source, stat)
    if key is None:
        return EmbeddedMediaInfo()
    with _probe_lock:
        cached = _probe_cache.get(key)
        if cached is not None:
            _probe_cache.move_to_end(key)
            return cached
    info = _run_probe(ffprobe, source)
    with _probe_lock:
        _probe_cache[key] = info
        _probe_cache.move_to_end(key)
        while len(_probe_cache) > PROBE_CACHE_LIMIT:
            _probe_cache.popitem(last=False)
    return info


def _run_probe(ffprobe: Path, source: Path) -> EmbeddedMediaInfo:
    command = (
        str(ffprobe), "-v", "error",
        "-show_entries", "stream=index,codec_type,codec_name:stream_tags=language,title,filename,mimetype:stream_disposition=default,forced",
        "-of", "json", input_url(source),
    )
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=PROBE_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError) as error:
        LOGGER.debug("ffprobe embedded subtitle scan failed for %s: %s", source, error)
        return EmbeddedMediaInfo()
    if result.returncode != 0:
        return EmbeddedMediaInfo()
    try:
        payload = json.loads(result.stdout.decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return EmbeddedMediaInfo()
    subs: list[EmbeddedSubtitle] = []
    fonts: list[EmbeddedFont] = []
    sub_order = 0
    for stream in payload.get("streams") or ():
        if not isinstance(stream, dict):
            continue
        codec_type = str(stream.get("codec_type") or "").lower()
        codec_name = str(stream.get("codec_name") or "").lower()
        try:
            stream_index = int(stream.get("index"))
        except (TypeError, ValueError):
            continue
        tags = {str(k).lower(): str(v) for k, v in (stream.get("tags") or {}).items() if v is not None}
        disposition = stream.get("disposition") or {}
        if codec_type == "subtitle":
            fmt = TEXT_CODEC_FORMATS.get(codec_name) or GRAPHIC_CODEC_FORMATS.get(codec_name) or ""
            if not fmt:
                continue
            title = tags.get("title", "").strip()
            language = _normalize_language(tags.get("language", ""), title)
            subs.append(EmbeddedSubtitle(
                stream_index=stream_index,
                sub_order=sub_order,
                codec=codec_name,
                fmt=fmt,
                language=language,
                title=title,
                default=bool(disposition.get("default")),
                forced=bool(disposition.get("forced")),
                playable=codec_name in TEXT_CODEC_FORMATS,
            ))
            sub_order += 1
        elif codec_type == "attachment":
            filename = tags.get("filename", "").strip()
            mimetype = tags.get("mimetype", "").strip().lower()
            if _is_font_attachment(filename, mimetype):
                fonts.append(EmbeddedFont(
                    stream_index=stream_index,
                    filename=filename or f"font_{stream_index}",
                    safe_name=_safe_font_name(stream_index, filename, mimetype),
                    mimetype=mimetype,
                ))
    return EmbeddedMediaInfo(tuple(subs), tuple(fonts))


def fingerprint_for(source: Path, stat=None) -> str:
    key = _stat_key(source, stat) or (str(source), 0, 0)
    raw = f"{key[0]}\0{key[1]}\0{key[2]}".encode("utf-8", "surrogateescape")
    return hashlib.sha256(raw).hexdigest()[:20]


def cache_dir_for(cache_root: Path, source: Path, stat=None) -> Path:
    return cache_root / CACHE_SUBDIR / fingerprint_for(source, stat)


def _lock_for(key: str) -> threading.Lock:
    with _extract_locks_guard:
        lock = _extract_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _extract_locks[key] = lock
        return lock


def _evict_lru(base_root: Path, *, keep: Path | None = None) -> None:
    limit = _cache_max_bytes()
    if limit <= 0 or not base_root.is_dir():
        return
    entries: list[tuple[float, int, Path]] = []
    total = 0
    for child in base_root.iterdir():
        if not child.is_dir():
            continue
        size = 0
        mtime = 0.0
        marker = child / ".done.json"
        if marker.is_file():
            try:
                mtime = marker.stat().st_mtime
            except OSError:
                mtime = 0.0
        for item in child.rglob("*"):
            if item.is_file():
                try:
                    st = item.stat()
                except OSError:
                    continue
                size += st.st_size
                if not mtime:
                    mtime = max(mtime, st.st_mtime)
        total += size
        entries.append((mtime, size, child))
    if total <= limit:
        return
    target = int(limit * 0.8)
    for _mtime, size, child in sorted(entries):
        if keep is not None and child == keep:
            continue
        shutil.rmtree(child, ignore_errors=True)
        total -= size
        if total <= target:
            break


def ensure_extracted(
    ffmpeg: Path | None,
    cache_root: Path,
    source: Path,
    stat,
    info: EmbeddedMediaInfo,
) -> Path | None:
    """按需单次调用 ffmpeg 抽取当前容器的所有可播文本字幕与字体附件至可写缓存。"""
    if ffmpeg is None or (not any(s.playable for s in info.subtitles) and not info.fonts):
        return None
    fp = fingerprint_for(source, stat)
    target = cache_root / CACHE_SUBDIR / fp
    marker = target / ".done.json"
    if marker.is_file():
        try:
            os.utime(marker, None)
        except OSError:
            pass
        return target
    with _lock_for(fp):
        if marker.is_file():
            try:
                os.utime(marker, None)
            except OSError:
                pass
            return target
        subs_dir = target / "subs"
        fonts_dir = target / "fonts"
        subs_dir.mkdir(parents=True, exist_ok=True)
        fonts_dir.mkdir(parents=True, exist_ok=True)

        playable_subs = [sub for sub in info.subtitles if sub.playable]
        cmd: list[str] = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        for font in info.fonts:
            cmd.extend(["-dump_attachment:" + str(font.stream_index), str(fonts_dir / font.safe_name)])
        cmd.extend(["-i", input_url(source)])
        if playable_subs:
            for sub in playable_subs:
                out_path = subs_dir / f"{sub.stream_index}.{sub.fmt}"
                codec_arg = "srt" if sub.codec == "mov_text" else "copy"
                cmd.extend(["-map", f"0:{sub.stream_index}", "-c:s", codec_arg, str(out_path)])
        else:
            cmd.extend(["-t", "0", "-f", "null", "-"])
        try:
            result = subprocess.run(
                cmd, capture_output=True, timeout=EXTRACT_TIMEOUT_SECONDS,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if result.returncode != 0:
                LOGGER.warning(
                    "Embedded subtitle extraction exited %s for %s: %s",
                    result.returncode, source.name, result.stderr.decode("utf-8", "replace")[-400:],
                )
        except (OSError, subprocess.SubprocessError) as error:
            LOGGER.warning("Embedded subtitle extraction failed for %s: %s", source.name, error)
            return None

        # 若某些字幕流 codec copy 失败但容器本身合法，单条降级用解码转写重试一次
        for sub in playable_subs:
            out_path = subs_dir / f"{sub.stream_index}.{sub.fmt}"
            if out_path.is_file() and out_path.stat().st_size > 0:
                continue
            fallback_codec = "ass" if sub.fmt in {"ass", "ssa"} else ("webvtt" if sub.fmt == "vtt" else "srt")
            retry_cmd = [
                str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", input_url(source), "-map", f"0:{sub.stream_index}", "-c:s", fallback_codec, str(out_path),
            ]
            try:
                subprocess.run(
                    retry_cmd, capture_output=True, timeout=EXTRACT_TIMEOUT_SECONDS,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except (OSError, subprocess.SubprocessError):
                pass

        meta = {
            "source": str(source),
            "subtitles": [sub.stream_index for sub in playable_subs],
            "fonts": [font.safe_name for font in info.fonts if (fonts_dir / font.safe_name).is_file()],
        }
        try:
            marker.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        _evict_lru(cache_root / CACHE_SUBDIR, keep=target)
        return target


def read_embedded_subtitle(
    ffmpeg: Path | None,
    cache_root: Path,
    source: Path,
    stat,
    info: EmbeddedMediaInfo,
    stream_index: int,
) -> tuple[bytes | None, str]:
    """返回指定内封字幕流的原始字节与格式名（ass/ssa/srt/vtt）。"""
    sub = next((item for item in info.subtitles if item.stream_index == stream_index and item.playable), None)
    if sub is None:
        return None, ""
    extracted = ensure_extracted(ffmpeg, cache_root, source, stat, info)
    if extracted is None:
        return None, ""
    sub_file = extracted / "subs" / f"{sub.stream_index}.{sub.fmt}"
    if not sub_file.is_file():
        return None, ""
    try:
        return sub_file.read_bytes(), sub.fmt
    except OSError:
        return None, ""


def embedded_font_file(
    ffmpeg: Path | None,
    cache_root: Path,
    source: Path,
    stat,
    info: EmbeddedMediaInfo,
    safe_name: str,
) -> tuple[Path | None, str]:
    """安全定位已抽出的嵌入字体文件与 MIME 类型；不在白名单直接拒绝。"""
    if "/" in safe_name or "\\" in safe_name or ".." in safe_name:
        return None, ""
    font = next((item for item in info.fonts if item.safe_name == safe_name), None)
    if font is None:
        return None, ""
    extracted = ensure_extracted(ffmpeg, cache_root, source, stat, info)
    if extracted is None:
        return None, ""
    fonts_dir = (extracted / "fonts").resolve()
    candidate = (fonts_dir / font.safe_name).resolve()
    if candidate.parent != fonts_dir or not candidate.is_file():
        return None, ""
    media_type = FONT_MEDIA_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
    return candidate, media_type


def track_label(sub: EmbeddedSubtitle) -> str:
    """为内封字幕生成清晰易读的菜单名称。"""
    from .subtitles import language_label
    lang = language_label(sub.language) if sub.language else ""
    title = sub.title.strip()
    fmt_tag = sub.fmt.upper()
    if lang and title and lang.casefold() not in title.casefold():
        base = f"{lang} · {title}"
    else:
        base = title or lang or f"内封 #{sub.sub_order + 1}"
    return f"{base} ({fmt_tag})"
