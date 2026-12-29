"""播放器的字幕轨：账本登记、同目录发现的外挂字幕、容器内封字幕（含字体列表）与默认中文轨。

媒体路由（列字幕、取 WebVTT、取原始 ASS、取嵌入字体）与字幕记忆路由（自动中文字幕）共用这份清单。
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from . import embedded_subtitles, interface_text, media_io, subtitles
from .media import absolute_path, bounded_normalized_path, normalized_path, within_allowed_roots
from .scan import VIDEO


#: 单份字幕的读取上限。两小时的片子字幕撑死几百 KB；比这更大的多半不是字幕，
#: 整份读进内存的代价不该由播放器那一次请求承担。
SUBTITLE_BYTE_LIMIT = 4 * 1024 * 1024


def _authorized_video(state, asset) -> tuple[Path, Path] | None:
    """返回授权通过的 (logical_video, resolved_video)；不在授权根内返回 None。"""
    if not asset.path:
        return None
    logical = absolute_path(asset.path)
    resolved = bounded_normalized_path(asset.path)
    if within_allowed_roots(logical, resolved, state.media_engine.filesystem.allowed_roots) is None:
        return None
    return logical, resolved


def _subtitle_rows(state, asset_id: int):
    """资产本身加它的外挂字幕行。资产不存在时抛 `MediaNotFound`，由 `api.py` 收口。"""
    asset = state.media_engine.asset(asset_id)
    with state.database.read_connection() as connection:
        rows = [dict(row) for row in subtitles.subtitles_for(connection, asset_id)]
    if asset.path:
        try:
            rows.extend(_sidecar_rows(state, asset, rows))
        except TimeoutError:
            pass
    return asset, rows


def _sidecar_rows(state, asset, rows) -> list[dict]:
    authorized = _authorized_video(state, asset)
    if authorized is None:
        return []
    logical, _resolved = authorized
    known = media_io.bounded(media_io.mount_key(logical), lambda: {
        str(absolute_path(row["path"])).casefold() for row in rows} | {
        str(normalized_path(row["path"])).casefold() for row in rows})
    listings = getattr(state, "sidecar_listings", None)
    found = (listings.discover(logical, VIDEO) if listings is not None
             else subtitles.discover_sidecars(logical, VIDEO))
    result = []
    for row in found:
        cand_abs = str(Path(os.path.abspath(row["path"]))).casefold()
        if cand_abs in known:
            continue
        try:
            cand_res = str(Path(row["path"]).resolve()).casefold()
        except OSError:
            cand_res = cand_abs
        if cand_res in known:
            continue
        result.append(row)
    return result


def _subtitle_path(state, asset, row) -> Path | None:
    """字幕文件在本机的位置；逃出正片所在目录或授权根一律拒绝。"""
    authorized = _authorized_video(state, asset)
    if authorized is None:
        return None
    logical_video, resolved_video = authorized
    logical_sub = absolute_path(row["path"])
    resolved_sub = bounded_normalized_path(row["path"])
    same_dir = (
        str(logical_sub.parent).casefold() == str(logical_video.parent).casefold()
        or str(resolved_sub.parent).casefold() == str(resolved_video.parent).casefold()
    )
    if not same_dir:
        return None
    if within_allowed_roots(logical_sub, resolved_sub, state.media_engine.filesystem.allowed_roots) is None:
        return None
    return resolved_sub


def _subtitle_bytes(state, asset, row) -> tuple[bytes | None, str]:
    """字幕文件的内容，以及取不到时的原因 id（`labels.routesMedia.subtitle.<id>`）。原因进列表给人看。"""
    try:
        path = _subtitle_path(state, asset, row)
    except OSError:
        return None, "notFound"
    if path is None:
        return None, "outsideFolder"

    def read() -> bytes | None:
        if path.stat().st_size > SUBTITLE_BYTE_LIMIT:
            return None
        return path.read_bytes()

    try:
        data = media_io.bounded(media_io.mount_key(path), read)
    except OSError:
        return None, "notFound"
    return (None, "tooLarge") if data is None else (data, "")


def _subtitle_note(state, asset, row) -> str:
    """这一条为什么不能播的原因 id；能播返回空串。"""
    if not subtitles.is_playable_format(row["format"]):
        return "imageBased"
    data, note = _subtitle_bytes(state, asset, row)
    if data is None:
        return note
    try:
        subtitles.decode(data)
    except subtitles.SubtitleUndecodable:
        return "encodingUnknown"
    return ""


def _ffprobe_and_ffmpeg(state) -> tuple[Path | None, Path | None]:
    transcode = getattr(state, "transcode_service", None)
    resolver = getattr(transcode, "resolver", None)
    if resolver is None:
        return None, None
    probe_choice = resolver.ffprobe()
    ffmpeg_choice = resolver.ffmpeg()
    return (probe_choice.path if probe_choice else None), (ffmpeg_choice.path if ffmpeg_choice else None)


def embedded_cache_root(state) -> Path:
    settings = getattr(state, "settings", None)
    if settings is not None and getattr(settings, "transcode_root", None) is not None:
        return Path(settings.transcode_root).parent / "cache"
    return Path("/data/cache")


def embedded_info_for(state, asset) -> tuple[Path | None, os.stat_result | None, embedded_subtitles.EmbeddedMediaInfo]:
    """返回资产解析后的视频路径、stat 与内封字幕/字体探测信息。"""
    try:
        authorized = _authorized_video(state, asset)
    except (OSError, TimeoutError):
        return None, None, embedded_subtitles.EmbeddedMediaInfo()
    if authorized is None:
        return None, None, embedded_subtitles.EmbeddedMediaInfo()
    _logical, resolved = authorized
    ffprobe, _ffmpeg = _ffprobe_and_ffmpeg(state)
    if ffprobe is None:
        return resolved, None, embedded_subtitles.EmbeddedMediaInfo()
    try:
        st = media_io.bounded(media_io.mount_key(resolved), resolved.stat)
    except (OSError, TimeoutError):
        return resolved, None, embedded_subtitles.EmbeddedMediaInfo()
    info = embedded_subtitles.probe_embedded(ffprobe, resolved, st)
    return resolved, st, info


def _track_lang_rank(language: str) -> int:
    lang = (language or "").lower()
    if lang in {"zh-hans", "zh-cn", "zh-sg"}:
        return 0
    if lang == "zh":
        return 1
    if lang.startswith("zh"):
        return 2
    return 3


def _with_format_badge(label: str, fmt: str) -> str:
    tag = (fmt or "").upper()
    if not tag:
        return label
    if f"({tag})" in label.upper():
        return label
    return f"{label} ({tag})"


def subtitle_tracks(state, asset_id: int) -> list[dict]:
    """播放器可用的字幕轨：外挂字幕 + 容器内封字幕（ASS 优先排序并显式标注格式，带 raw_src 与嵌入字体）。"""
    asset, rows = _subtitle_rows(state, asset_id)
    tracks: list[dict] = []
    for row_index, row in enumerate(rows):
        note = _subtitle_note(state, asset, row)
        language = row["language"]
        named = subtitles.language_of(row["name"])
        if not language or (language == "zh" and named.startswith("zh-")):
            language = named or language
        file_id = subtitles.file_key(row["name"])
        track_id = f"sidecar:{file_id}"
        fmt = (row["format"] or "").lower()
        playable = not note
        base_label = subtitles.track_label(row["name"], language, asset.name)
        label = _with_format_badge(base_label, fmt) if fmt in {"ass", "ssa"} else base_label
        entry: dict = {
            "id": track_id,
            "legacy_id": f"sidecar:{row['id']}" if isinstance(row["id"], int) else None,
            "index": row_index,
            "name": row["name"],
            "source": "sidecar",
            "format": fmt,
            "language": language,
            "label": label,
            "_base_label": base_label,
            "pairing": row["pairing"],
            "note": interface_text.text(f"server:labels.routesMedia.subtitle.{note}") if note else "",
            "note_code": f"labels.routesMedia.subtitle.{note}" if note else "",
            "playable": playable,
            "src": f"/api/assets/{asset_id}/subtitles/{row_index}?track={file_id}",
        }
        if playable and fmt in {"ass", "ssa"}:
            entry["raw_src"] = f"/api/assets/{asset_id}/subtitles/raw?track={quote(track_id, safe=':')}"
            entry["fonts"] = []
        tracks.append(entry)

    _resolved, _st, embedded = embedded_info_for(state, asset)
    font_urls = [f"/api/assets/{asset_id}/fonts/{quote(font.safe_name, safe='')}" for font in embedded.fonts]
    for sub in embedded.subtitles:
        track_id = f"embedded:{sub.stream_index}"
        note = "" if sub.playable else "imageBased"
        emb_label = embedded_subtitles.track_label(sub)
        entry = {
            "id": track_id,
            "legacy_id": None,
            "index": len(tracks),
            "stream_index": sub.stream_index,
            "name": sub.title or f"stream_{sub.stream_index}.{sub.fmt}",
            "source": "embedded",
            "format": sub.fmt,
            "language": sub.language,
            "label": emb_label,
            "_base_label": emb_label.rsplit(" (", 1)[0],
            "pairing": "embedded",
            "default": sub.default,
            "forced": sub.forced,
            "note": interface_text.text(f"server:labels.routesMedia.subtitle.{note}") if note else "",
            "note_code": f"labels.routesMedia.subtitle.{note}" if note else "",
            "playable": sub.playable,
            "src": f"/api/assets/{asset_id}/subtitles/embedded/{sub.stream_index}",
        }
        if sub.playable and sub.fmt in {"ass", "ssa"}:
            entry["raw_src"] = f"/api/assets/{asset_id}/subtitles/raw?track={quote(track_id, safe=':')}"
            entry["fonts"] = font_urls
        tracks.append(entry)

    # 若同一基础名称存在多种格式（如外挂 .vtt 与 .ass 同为「简体中文」），给非 ASS 轨也显式标出格式避免菜单重名
    base_counts: dict[str, int] = {}
    for track in tracks:
        key = str(track.get("_base_label") or track["label"]).casefold()
        base_counts[key] = base_counts.get(key, 0) + 1
    for track in tracks:
        key = str(track.pop("_base_label", track["label"])).casefold()
        if base_counts.get(key, 0) > 1:
            track["label"] = _with_format_badge(track["label"], track.get("format") or "")

    # 排序：可播轨优先 -> ASS/SSA 特效轨优先于同语言 VTT/SRT -> 中文简体优先 -> 保持原始相对顺序
    tracks.sort(key=lambda tr: (
        0 if tr["playable"] else 1,
        0 if tr.get("format") in {"ass", "ssa"} else 1,
        _track_lang_rank(tr.get("language") or ""),
        0 if tr.get("source") == "sidecar" else 1,
    ))
    for position, track in enumerate(tracks):
        track["index"] = position
    return tracks


def preferred_chinese(state, asset_id: int) -> str | None:
    """还没选过字幕时默认打开哪一条：可播放的中文轨，按简体、通用中文、繁体排序，同档优先 ASS。"""
    candidates = [track for track in subtitle_tracks(state, asset_id)
                  if track["playable"] and (track["language"] or "").lower().split("-")[0] == "zh"]
    order = {"zh-hans": 0, "zh-cn": 0, "zh-sg": 0, "zh": 1}
    chosen = min(
        candidates,
        key=lambda track: (
            order.get((track["language"] or "").lower(), 2),
            0 if track.get("format") in {"ass", "ssa"} else 1,
            0 if track.get("source") == "sidecar" else 1,
        ),
        default=None,
    )
    return chosen["id"] if chosen else None
