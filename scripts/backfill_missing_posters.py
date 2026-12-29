#!/usr/bin/env python3
"""P1-4：限流低占用补齐缺失封面的视频单帧海报（LOCAL_POSTERS），不生成重型九宫格/时间轴雪碧图。

仅针对尚无 `<poster_root>/<asset_id>_4.jpg` 且无 `snapshot_path` 的活跃本地视频：
1. 若同目录或番剧父目录已有本地图片（`*-poster.jpg` / `poster.jpg` / `fanart.jpg`），优先直接转存 JPEG；
2. 否则用 `ffmpeg -ss <10%或25s> -i <src> -frames:v 1 -vf scale='min(640,iw)':-2 -q:v 4` 快速抽取单帧；
   短片或抽帧失败时自动回退 `-ss 2` 与 `-ss 0`；
3. 落盘 `<asset_id>_4.jpg` 并写入 `artifact_rules.remember(..., upgrade_rules.LOCAL_POSTERS, source=target)`，
   使 Peach 原生 `/poster?id=<id>&c=4` 与 `has_local_poster` 立即生效，零后台常驻开销。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from peach import artifact_rules, library_nfo, upgrade_rules
from peach.platform import translate_ledger_path


def _atomic_write(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _image_to_jpeg(path: Path) -> bytes | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return data
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=88)
            return buf.getvalue()
    except Exception:
        return None


def _extract_frame(ffmpeg: str, source: Path, duration: float, target: Path, timeout: int = 18) -> bool:
    seek_points: list[float] = []
    if duration and duration > 15:
        seek_points.append(min(max(duration * 0.12, 8.0), 90.0))
        seek_points.append(min(duration * 0.03, 3.0))
    else:
        seek_points.extend([2.0, 0.5])
    seek_points.append(0.0)

    target.parent.mkdir(parents=True, exist_ok=True)
    for sec in seek_points:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".jpg")
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            cmd = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-threads", "1",
                *(["-ss", f"{sec:.2f}"] if sec > 0 else []),
                "-i", str(source),
                "-frames:v", "1",
                "-vf", "scale='min(640,iw)':-2",
                "-q:v", "4",
                str(tmp_path),
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
            if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 1024:
                os.replace(tmp_path, target)
                artifact_rules.remember(target, upgrade_rules.LOCAL_POSTERS, source=target)
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            tmp_path.unlink(missing_ok=True)
    return False


def _process_one(ffmpeg: str, poster_root: Path, asset_id: int, ledger_path: str, duration: float, timeout: int) -> str:
    target = poster_root / f"{asset_id}_4.jpg"
    if target.is_file() and artifact_rules.current(target, upgrade_rules.LOCAL_POSTERS, source_required=True):
        return "skipped"
    try:
        native = translate_ledger_path(ledger_path)
        source = native.resolve() if native.is_symlink() else native
    except OSError:
        return "missing"
    if not source.is_file():
        return "missing"

    # 1. 优先复用同目录本地海报（若有）
    art = library_nfo.local_art(native, {}) or library_nfo.local_art(source, {})
    if art and art.is_file():
        jpg = _image_to_jpeg(art)
        if jpg:
            _atomic_write(target, jpg)
            artifact_rules.remember(target, upgrade_rules.LOCAL_POSTERS, source=target)
            return "local_art"

    # 2. 快速单帧抽帧
    if _extract_frame(ffmpeg, source, duration, target, timeout=timeout):
        return "extracted"
    return "failed"


def backfill_posters(peach_db: Path, poster_root: Path, *, workers: int = 2, timeout: int = 18, limit: int = 0) -> dict:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")

    con = sqlite3.connect(f"file:{peach_db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, path, COALESCE(duration, 0) FROM asset "
            "WHERE medium='video' AND disposal IS NULL AND path IS NOT NULL AND snapshot_path IS NULL "
            "ORDER BY id"
        ).fetchall()
    finally:
        con.close()

    todo = []
    for asset_id, ledger_path, duration in rows:
        target = poster_root / f"{asset_id}_4.jpg"
        if not target.is_file():
            todo.append((int(asset_id), str(ledger_path), float(duration or 0.0)))
    if limit > 0:
        todo = todo[:limit]

    stats = {"candidates": len(todo), "local_art": 0, "extracted": 0, "skipped": 0, "missing": 0, "failed": 0}
    if not todo:
        return stats

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as pool:
        futs = [pool.submit(_process_one, ffmpeg, poster_root, aid, path, dur, timeout) for aid, path, dur in todo]
        for fut in as_completed(futs):
            outcome = fut.result()
            stats[outcome] = stats.get(outcome, 0) + 1
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peach-db", type=Path, default=Path("/data/database/ledger.db"))
    parser.add_argument("--poster-root", type=Path, default=Path("/data/generated/posters"))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=18)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)
    report = backfill_posters(args.peach_db, args.poster_root, workers=args.workers, timeout=args.timeout, limit=args.limit)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
