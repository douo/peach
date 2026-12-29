#!/usr/bin/env python3
"""M2：零损耗 Stash → Peach 精修资产一次性迁移脚本（幂等、只读 Stash、带 script:stash_import 归属保护）。

导入范围：
- 演员实体（含性别/国籍/生日等元数据）、全部演员别名、全部演员头像（从 Stash blobs 无损落盘至 Peach avatars/performer-<id>.img）
- 厂牌实体、厂牌别名与父子层级（label_maker）
- 中文标签实体、标签别名与作品-标签关联（asset_tag）
- 场景元数据（catalog_title / code / release_date / studio，写入受 script:stash_import 归属保护，不被本地扫描覆盖）
- 场景观看历史与评分（play_count / play_seconds / last_played / leave_ratio / o_count / rating / stash_scene_id）

用法示例（可在容器内执行或在本机测试）：
  python scripts/import_from_stash.py \\
    --stash-db /path/to/stash-go.sqlite \\
    --stash-blobs /path/to/blobs \\
    --peach-db /data/database/ledger.db \\
    --peach-avatars /data/generated/avatars \\
    --source-root /path/to/media-root \\
    --apply
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from peach import artifact_rules, media_probe, upgrade_rules
from peach.catalog_rules import normalise_code_key
from peach.catalog_vocabulary import PERFORMER_TAG_PREFIX
from peach.entities import normalize_entity_name
from peach.field_owners import write_owned_fields
from peach.platform import translate_ledger_path

OWNER = "script:stash_import"
IMAGE_MAGICS = (
    b"\xff\xd8\xff",       # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF87a", b"GIF89a",  # GIF
    b"RIFF",               # WebP (RIFF....WEBP)
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _detect_image_mime(data: bytes) -> str | None:
    if len(data) < 16:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "image/avif"
    return None


def _looks_like_image(data: bytes) -> bool:
    return _detect_image_mime(data) is not None


def _ensure_jpeg_bytes(data: bytes) -> bytes | None:
    mime = _detect_image_mime(data)
    if mime is None:
        return None
    if mime == "image/jpeg":
        return data
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=90)
            return buf.getvalue()
    except Exception:
        return None


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _blob_path(blobs_root: Path, md5_hex: str) -> Path | None:
    digest = (md5_hex or "").strip().lower()
    if len(digest) != 32:
        return None
    candidate = blobs_root / digest[:2] / digest[2:4] / digest
    return candidate if candidate.is_file() else None


def _parse_iso_epoch(raw: str | None) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _normalize_rel_key(path_str: str, prefixes: tuple[str, ...]) -> str | None:
    norm = path_str.replace("\\", "/")
    for prefix in prefixes:
        pref = prefix.rstrip("/") + "/"
        if norm.startswith(pref):
            return norm[len(pref):].lstrip("/").casefold()
    return None


def _build_peach_asset_index(
    peach_con: sqlite3.Connection,
    source_root: Path,
) -> tuple[dict[str, int], dict[tuple[str, int], list[int]]]:
    """构建 `源目录相对路径 -> peach asset_id` 的精确映射，外加 `(basename, size)` 兜底索引。"""
    source_prefixes = tuple(dict.fromkeys([
        str(source_root),
        str(source_root.resolve()) if source_root.exists() else str(source_root),
    ]))
    by_rel: dict[str, int] = {}
    by_name_size: dict[tuple[str, int], list[int]] = defaultdict(list)

    for asset_id, ledger_path, name, size in peach_con.execute(
        "SELECT id, path, name, size FROM asset WHERE medium='video' AND disposal IS NULL AND path IS NOT NULL"
    ):
        try:
            native = translate_ledger_path(ledger_path)
            resolved = native.resolve() if native.exists() or native.is_symlink() else native
            rel = _normalize_rel_key(str(resolved), source_prefixes)
            if rel:
                by_rel[rel] = int(asset_id)
        except OSError:
            pass
        if name and size is not None:
            by_name_size[(str(name).casefold(), int(size))].append(int(asset_id))
    return by_rel, by_name_size


_STASH_ID_KEYS = {
    "performer": "stash_performer_id",
    "studio": "stash_studio_id",
    "tag": "stash_tag_id",
}


def _ensure_entity(
    peach_con: sqlite3.Connection,
    kind: str,
    name: str,
    metadata: dict,
    now: str,
) -> tuple[int, bool]:
    canonical = (name or "").strip()
    normalized = normalize_entity_name(canonical)
    row = None

    # 1. 优先按 Stash 外部主键（stash_performer_id / stash_studio_id / stash_tag_id）幂等匹配，
    #    防止 Peach 规范化改名（如日文名→中文名）后二次重跑产生双实体重复。
    id_key = _STASH_ID_KEYS.get(kind)
    if id_key and metadata.get(id_key) is not None:
        row = peach_con.execute(
            f"SELECT id, canonical_name, metadata_json FROM entity "
            f"WHERE kind=? AND json_extract(metadata_json, '$.{id_key}')=? ORDER BY id ASC LIMIT 1",
            (kind, metadata[id_key]),
        ).fetchone()

    # 2. 按规范化名称匹配
    if row is None:
        row = peach_con.execute(
            "SELECT id, canonical_name, metadata_json FROM entity WHERE kind=? AND normalized_name=? ORDER BY id ASC LIMIT 1",
            (kind, normalized),
        ).fetchone()

    # 3. 兜底按已存别名匹配（如 Peach 改名后原名仍在 entity_alias 中）
    if row is None and normalized:
        row = peach_con.execute(
            """SELECT e.id, e.canonical_name, e.metadata_json
               FROM entity_alias al
               JOIN entity e ON e.id = al.entity_id
               WHERE e.kind=? AND al.normalized_alias=?
               ORDER BY e.id ASC LIMIT 1""",
            (kind, normalized),
        ).fetchone()

    if row is not None:
        eid = int(row[0])
        existing_canonical = str(row[1] or "")
        try:
            existing_meta = json.loads(row[2] or "{}")
            if not isinstance(existing_meta, dict):
                existing_meta = {}
        except ValueError:
            existing_meta = {}
        merged = dict(existing_meta)
        changed = False
        for k, v in metadata.items():
            if v not in (None, "", [], {}) and not merged.get(k):
                merged[k] = v
                changed = True
        if changed:
            peach_con.execute(
                "UPDATE entity SET metadata_json=?, updated_at=? WHERE id=?",
                (json.dumps(merged, ensure_ascii=False), now, eid),
            )
        if canonical and normalize_entity_name(existing_canonical) != normalized:
            _add_alias(peach_con, eid, canonical)
        return eid, False

    cur = peach_con.execute(
        """INSERT INTO entity(kind, canonical_name, normalized_name, metadata_json, created_at, updated_at)
           VALUES(?,?,?,?,?,?)""",
        (kind, canonical, normalized, json.dumps(metadata, ensure_ascii=False), now, now),
    )
    return int(cur.lastrowid), True


def dedupe_stash_entities(
    peach_db: Path,
    peach_avatars: Path | None = None,
    *,
    dry_run: bool = False,
) -> dict:
    """按 (kind, stash_*_id) 安全合并重复实体（保留最早创建的 id），迁移全部外键/别名/头像并刷新 FTS5。"""
    con = sqlite3.connect(peach_db)
    stats = {
        "duplicate_groups": 0,
        "entities_removed": 0,
        "asset_links_repointed": 0,
        "aliases_merged": 0,
        "avatars_removed": 0,
        "avatars_rescued": 0,
        "fts_refreshed": 0,
    }
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        affected_assets: set[int] = set()

        for kind, id_key in _STASH_ID_KEYS.items():
            groups = con.execute(
                f"""SELECT json_extract(metadata_json, '$.{id_key}') AS sid
                    FROM entity
                    WHERE kind=? AND json_extract(metadata_json, '$.{id_key}') IS NOT NULL
                    GROUP BY sid
                    HAVING COUNT(*) > 1""",
                (kind,),
            ).fetchall()
            for (sid,) in groups:
                rows = con.execute(
                    f"""SELECT id, canonical_name, metadata_json
                        FROM entity
                        WHERE kind=? AND json_extract(metadata_json, '$.{id_key}')=?
                        ORDER BY id ASC""",
                    (kind, sid),
                ).fetchall()
                if len(rows) < 2:
                    continue
                stats["duplicate_groups"] += 1
                keep_id = int(rows[0][0])
                keep_name = str(rows[0][1] or "")
                try:
                    keep_meta = json.loads(rows[0][2] or "{}")
                    if not isinstance(keep_meta, dict):
                        keep_meta = {}
                except ValueError:
                    keep_meta = {}

                for dup_row in rows[1:]:
                    dup_id = int(dup_row[0])
                    dup_name = str(dup_row[1] or "")
                    try:
                        dup_meta = json.loads(dup_row[2] or "{}")
                        if not isinstance(dup_meta, dict):
                            dup_meta = {}
                    except ValueError:
                        dup_meta = {}

                    # 合并缺失元数据到保留实体
                    meta_changed = False
                    for mk, mv in dup_meta.items():
                        if mv not in (None, "", [], {}) and not keep_meta.get(mk):
                            keep_meta[mk] = mv
                            meta_changed = True
                    if meta_changed and not dry_run:
                        con.execute(
                            "UPDATE entity SET metadata_json=?, updated_at=? WHERE id=?",
                            (json.dumps(keep_meta, ensure_ascii=False), _utc_now(), keep_id),
                        )

                    # 1. asset_entity 迁移 + 记录受影响 asset_id
                    dup_links = con.execute(
                        "SELECT asset_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at "
                        "FROM asset_entity WHERE entity_id=?",
                        (dup_id,),
                    ).fetchall()
                    for aid, role, src, conf, mjson, fseen, lseen in dup_links:
                        affected_assets.add(int(aid))
                        if not dry_run:
                            cur = con.execute(
                                """INSERT OR IGNORE INTO asset_entity
                                   (asset_id, entity_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                (aid, keep_id, role, src, conf, mjson, fseen, lseen),
                            )
                            if cur.rowcount > 0:
                                stats["asset_links_repointed"] += 1
                    if not dry_run:
                        con.execute("DELETE FROM asset_entity WHERE entity_id=?", (dup_id,))

                    # 2. entity_alias 迁移（含把重复实体的 canonical_name 补为保留实体的别名）
                    if "entity_alias" in tables:
                        dup_aliases = con.execute(
                            "SELECT alias, normalized_alias, source, confidence FROM entity_alias WHERE entity_id=?",
                            (dup_id,),
                        ).fetchall()
                        if not dry_run:
                            for al, nal, src, conf in dup_aliases:
                                cur = con.execute(
                                    "INSERT OR IGNORE INTO entity_alias(entity_id, alias, normalized_alias, source, confidence) VALUES(?,?,?,?,?)",
                                    (keep_id, al, nal, src, conf),
                                )
                                if cur.rowcount > 0:
                                    stats["aliases_merged"] += 1
                            if dup_name and normalize_entity_name(dup_name) != normalize_entity_name(keep_name):
                                if _add_alias(con, keep_id, dup_name):
                                    stats["aliases_merged"] += 1
                            con.execute("DELETE FROM entity_alias WHERE entity_id=?", (dup_id,))

                    # 3. 其余引用 entity.id 的附属表安全清理/重指
                    if not dry_run:
                        for tbl, col in (
                            ("entity_link", "entity_id"),
                            ("entity_search_term", "entity_id"),
                            ("entity_external_ref", "entity_id"),
                            ("entity_classification", "entity_id"),
                            ("performer_profile", "entity_id"),
                            ("feed_discovery_entity", "entity_id"),
                        ):
                            if tbl in tables:
                                con.execute(f"DELETE FROM {tbl} WHERE {col}=?", (dup_id,))
                        if "entity_membership" in tables:
                            con.execute("DELETE FROM entity_membership WHERE member_id=? OR agency_id=?", (dup_id, dup_id))
                        if "label_maker" in tables:
                            con.execute("DELETE FROM label_maker WHERE label_id=? OR maker_id=?", (dup_id, dup_id))
                        if "entity_identity_link" in tables:
                            con.execute("DELETE FROM entity_identity_link WHERE left_id=? OR right_id=?", (dup_id, dup_id))
                        if "entity_redirect" in tables:
                            con.execute("UPDATE entity_redirect SET target_id=? WHERE target_id=?", (keep_id, dup_id))
                            con.execute("DELETE FROM entity_redirect WHERE old_id=?", (dup_id,))
                        for tbl in ("follow_source", "feed_source"):
                            if tbl in tables:
                                con.execute(f"UPDATE {tbl} SET entity_id=? WHERE entity_id=?", (keep_id, dup_id))

                        con.execute("DELETE FROM entity WHERE id=?", (dup_id,))

                    # 4. 清理孤立头像文件（如保留实体缺图则先抢救迁移）
                    if peach_avatars is not None and kind == "performer":
                        keep_img = peach_avatars / f"performer-{keep_id}.img"
                        dup_img = peach_avatars / f"performer-{dup_id}.img"
                        if not keep_img.is_file() and dup_img.is_file():
                            stats["avatars_rescued"] += 1
                            if not dry_run:
                                for suffix in ("", ".ct", ".source.json", ".face.json"):
                                    src_p = peach_avatars / f"performer-{dup_id}.img{suffix}"
                                    dst_p = peach_avatars / f"performer-{keep_id}.img{suffix}"
                                    if src_p.is_file() and not dst_p.is_file():
                                        src_p.replace(dst_p)
                        for suffix in ("", ".ct", ".source.json", ".face.json"):
                            p = peach_avatars / f"performer-{dup_id}.img{suffix}"
                            if p.is_file():
                                if suffix == "":
                                    stats["avatars_removed"] += 1
                                if not dry_run:
                                    p.unlink(missing_ok=True)

                    stats["entities_removed"] += 1

        # 刷新受影响资产的 FTS5 索引
        if affected_assets and "asset_search" in tables and not dry_run:
            has_source_view = bool(con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='asset_search_source'"
            ).fetchone())
            if has_source_view:
                for aid in sorted(affected_assets):
                    con.execute("DELETE FROM asset_search WHERE asset_id=?", (aid,))
                    con.execute(
                        "INSERT INTO asset_search(asset_id, name, code, entities, search_terms) "
                        "SELECT asset_id, name, code, entities, search_terms FROM asset_search_source WHERE asset_id=?",
                        (aid,),
                    )
                    stats["fts_refreshed"] += 1

        if not dry_run:
            con.commit()
    finally:
        con.close()
    return stats


def _add_alias(peach_con: sqlite3.Connection, entity_id: int, alias: str) -> bool:
    clean = (alias or "").strip()
    if not clean:
        return False
    norm = normalize_entity_name(clean)
    if not norm:
        return False
    cur = peach_con.execute(
        """INSERT OR IGNORE INTO entity_alias(entity_id, alias, normalized_alias, source, confidence)
           VALUES(?,?,?,?,1.0)""",
        (entity_id, clean, norm, OWNER),
    )
    return cur.rowcount > 0


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _open_stash_ro(stash_db: Path) -> sqlite3.Connection:
    for query in ("mode=ro", "mode=ro&immutable=1"):
        con = sqlite3.connect(f"file:{stash_db}?{query}", uri=True)
        try:
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return con
        except sqlite3.OperationalError:
            con.close()
    raise sqlite3.OperationalError(f"unable to open stash db read-only: {stash_db}")


def import_from_stash(
    stash_db: Path,
    stash_blobs: Path,
    peach_db: Path,
    peach_avatars: Path,
    source_root: Path,
    *,
    peach_posters: Path | None = None,
    peach_covers: Path | None = None,
    stash_data_prefix: str = "/data",
    dry_run: bool = False,
    overwrite_avatars: bool = False,
) -> dict:
    now = _utc_now()
    if peach_posters is None:
        peach_posters = peach_avatars.parent / "posters"
    if peach_covers is None:
        peach_covers = peach_avatars.parent / "covers"
    stash = _open_stash_ro(stash_db)
    stash.row_factory = sqlite3.Row
    peach = sqlite3.connect(str(peach_db), timeout=60)
    peach.row_factory = sqlite3.Row
    peach.execute("PRAGMA journal_mode=WAL")
    peach.execute("PRAGMA foreign_keys=ON")

    stats = {
        "dry_run": dry_run,
        "performers_total": 0,
        "performers_created": 0,
        "performer_aliases_added": 0,
        "avatars_imported": 0,
        "avatars_skipped_existing": 0,
        "avatars_missing_blob": 0,
        "studios_total": 0,
        "studios_created": 0,
        "studio_aliases_added": 0,
        "studio_parents_linked": 0,
        "tags_total": 0,
        "tags_created": 0,
        "tag_aliases_added": 0,
        "scenes_total": 0,
        "scenes_matched": 0,
        "scenes_matched_by_path": 0,
        "scenes_matched_by_fallback": 0,
        "scenes_unmatched": 0,
        "truth_fields_written": 0,
        "truth_fields_refused": 0,
        "scene_performers_linked": 0,
        "scene_studios_linked": 0,
        "scene_tags_linked": 0,
        "posters_imported": 0,
        "posters_skipped_existing": 0,
        "covers_imported": 0,
        "watch_history_updated": 0,
        "ratings_updated": 0,
        "tech_specs_backfilled": 0,
    }

    try:
        by_rel, by_name_size = _build_peach_asset_index(peach, source_root)

        # 1. Performers + Aliases + Avatars
        perf_cols = _table_columns(stash, "performers")
        stash_perf_to_peach: dict[int, tuple[int, str]] = {}
        for row in stash.execute("SELECT * FROM performers ORDER BY id"):
            name = (row["name"] or "").strip()
            if not name:
                continue
            stats["performers_total"] += 1
            meta: dict[str, object] = {"stash_performer_id": int(row["id"])}
            for col in ("gender", "birthdate", "country", "ethnicity", "height", "measurements", "details", "url"):
                if col in perf_cols and row[col]:
                    meta[col] = row[col]
            if not dry_run:
                eid, created = _ensure_entity(peach, "performer", name, meta, now)
                if created:
                    stats["performers_created"] += 1
            else:
                existing = peach.execute(
                    "SELECT id FROM entity WHERE kind='performer' AND normalized_name=?",
                    (normalize_entity_name(name),),
                ).fetchone()
                eid = int(existing[0]) if existing else -int(row["id"])
                if existing is None:
                    stats["performers_created"] += 1
            stash_perf_to_peach[int(row["id"])] = (eid, name)

            blob_hash = row["image_blob"] if "image_blob" in perf_cols else None
            if blob_hash:
                blob_file = _blob_path(stash_blobs, str(blob_hash))
                if blob_file is None:
                    stats["avatars_missing_blob"] += 1
                else:
                    target = peach_avatars / f"performer-{eid}.img"
                    if eid > 0 and target.is_file() and not overwrite_avatars:
                        stats["avatars_skipped_existing"] += 1
                    else:
                        payload = blob_file.read_bytes()
                        mime = _detect_image_mime(payload)
                        if mime is not None:
                            stats["avatars_imported"] += 1
                            if not dry_run:
                                _atomic_write_bytes(target, payload)
                                _atomic_write_bytes(
                                    target.with_name(target.name + ".ct"),
                                    (mime + "\n").encode("utf-8"),
                                )
                                prov = target.with_name(target.name + ".provenance.json")
                                _atomic_write_bytes(
                                    prov,
                                    json.dumps({
                                        "source": OWNER,
                                        "stash_performer_id": int(row["id"]),
                                        "blob_md5": str(blob_hash).lower(),
                                        "imported_at": now,
                                    }, ensure_ascii=False).encode("utf-8"),
                                )

        if _table_exists(stash, "performer_aliases"):
            for row in stash.execute("SELECT performer_id, alias FROM performer_aliases"):
                mapped = stash_perf_to_peach.get(int(row["performer_id"]))
                if not mapped:
                    continue
                eid, canonical = mapped
                alias = (row["alias"] or "").strip()
                if not alias or normalize_entity_name(alias) == normalize_entity_name(canonical):
                    continue
                if not dry_run:
                    if _add_alias(peach, eid, alias):
                        stats["performer_aliases_added"] += 1
                else:
                    stats["performer_aliases_added"] += 1

        # 2. Studios + Aliases + Parent Hierarchy
        studio_cols = _table_columns(stash, "studios")
        stash_studio_to_peach: dict[int, tuple[int, str, int | None]] = {}
        for row in stash.execute("SELECT * FROM studios ORDER BY id"):
            name = (row["name"] or "").strip()
            if not name:
                continue
            stats["studios_total"] += 1
            meta = {"stash_studio_id": int(row["id"])}
            if "url" in studio_cols and row["url"]:
                meta["url"] = row["url"]
            if "details" in studio_cols and row["details"]:
                meta["details"] = row["details"]
            parent_id = int(row["parent_id"]) if ("parent_id" in studio_cols and row["parent_id"]) else None
            if not dry_run:
                eid, created = _ensure_entity(peach, "studio", name, meta, now)
                if created:
                    stats["studios_created"] += 1
            else:
                existing = peach.execute(
                    "SELECT id FROM entity WHERE kind='studio' AND normalized_name=?",
                    (normalize_entity_name(name),),
                ).fetchone()
                eid = int(existing[0]) if existing else -int(row["id"])
                if existing is None:
                    stats["studios_created"] += 1
            stash_studio_to_peach[int(row["id"])] = (eid, name, parent_id)

        if _table_exists(stash, "studio_aliases"):
            for row in stash.execute("SELECT studio_id, alias FROM studio_aliases"):
                mapped = stash_studio_to_peach.get(int(row["studio_id"]))
                if not mapped:
                    continue
                eid, canonical, _ = mapped
                alias = (row["alias"] or "").strip()
                if not alias or normalize_entity_name(alias) == normalize_entity_name(canonical):
                    continue
                if not dry_run:
                    if _add_alias(peach, eid, alias):
                        stats["studio_aliases_added"] += 1
                else:
                    stats["studio_aliases_added"] += 1

        if _table_exists(peach, "label_maker"):
            for _sid, (child_eid, _name, parent_sid) in stash_studio_to_peach.items():
                if parent_sid and parent_sid in stash_studio_to_peach:
                    parent_eid = stash_studio_to_peach[parent_sid][0]
                    if child_eid != parent_eid:
                        if not dry_run:
                            cur = peach.execute(
                                """INSERT OR IGNORE INTO label_maker(label_id, maker_id, source, confidence, checked_at)
                                   VALUES(?,?,?,1.0,?)""",
                                (child_eid, parent_eid, OWNER, now),
                            )
                            if cur.rowcount > 0:
                                stats["studio_parents_linked"] += 1
                        else:
                            stats["studio_parents_linked"] += 1

        # 3. Tags + Aliases
        stash_tag_to_peach: dict[int, tuple[int, str]] = {}
        for row in stash.execute("SELECT id, name FROM tags ORDER BY id"):
            name = (row["name"] or "").strip()
            if not name:
                continue
            stats["tags_total"] += 1
            meta = {"stash_tag_id": int(row["id"])}
            if not dry_run:
                eid, created = _ensure_entity(peach, "tag", name, meta, now)
                if created:
                    stats["tags_created"] += 1
            else:
                existing = peach.execute(
                    "SELECT id FROM entity WHERE kind='tag' AND normalized_name=?",
                    (normalize_entity_name(name),),
                ).fetchone()
                eid = int(existing[0]) if existing else -int(row["id"])
                if existing is None:
                    stats["tags_created"] += 1
            stash_tag_to_peach[int(row["id"])] = (eid, name)

        if _table_exists(stash, "tag_aliases"):
            for row in stash.execute("SELECT tag_id, alias FROM tag_aliases"):
                mapped = stash_tag_to_peach.get(int(row["tag_id"]))
                if not mapped:
                    continue
                eid, canonical = mapped
                alias = (row["alias"] or "").strip()
                if not alias or normalize_entity_name(alias) == normalize_entity_name(canonical):
                    continue
                if not dry_run:
                    if _add_alias(peach, eid, alias):
                        stats["tag_aliases_added"] += 1
                else:
                    stats["tag_aliases_added"] += 1

        # 4. Preload Scene Relations, Video Tech Specs & View History from Stash
        has_video_files = _table_exists(stash, "video_files")
        sf_cols = _table_columns(stash, "scenes_files")
        if "primary" in sf_cols:
            order_primary = 'sf."primary" DESC, '
        elif "primary_file" in sf_cols:
            order_primary = "sf.primary_file DESC, "
        else:
            order_primary = ""
        scene_files: dict[int, list[tuple[str, str, int, dict | None]]] = defaultdict(list)
        if has_video_files:
            file_sql = f"""SELECT sf.scene_id, fo.path AS folder_path, f.basename, f.size,
                                 vf.duration, vf.width, vf.height, vf.video_codec, vf.audio_codec, vf.frame_rate
                          FROM scenes_files sf
                          JOIN files f ON f.id = sf.file_id
                          JOIN folders fo ON fo.id = f.parent_folder_id
                          LEFT JOIN video_files vf ON vf.file_id = f.id
                          ORDER BY sf.scene_id, {order_primary}sf.file_id ASC"""
        else:
            file_sql = f"""SELECT sf.scene_id, fo.path AS folder_path, f.basename, f.size
                          FROM scenes_files sf
                          JOIN files f ON f.id = sf.file_id
                          JOIN folders fo ON fo.id = f.parent_folder_id
                          ORDER BY sf.scene_id, {order_primary}sf.file_id ASC"""
        for row in stash.execute(file_sql):
            full_path = str(PurePosixPath(row["folder_path"]) / row["basename"])
            vspec = None
            if has_video_files and row["duration"] is not None:
                vspec = {
                    "duration": float(row["duration"] or 0.0),
                    "width": int(row["width"] or 0) or None,
                    "height": int(row["height"] or 0) or None,
                    "vcodec": (row["video_codec"] or "").strip().lower() or None,
                    "fps": float(row["frame_rate"] or 0.0) or None,
                    "has_audio": 1 if (row["audio_codec"] or "").strip() else 0,
                }
            scene_files[int(row["scene_id"])].append((full_path, str(row["basename"]), int(row["size"] or 0), vspec))

        scene_performers: dict[int, list[int]] = defaultdict(list)
        if _table_exists(stash, "performers_scenes"):
            for row in stash.execute("SELECT scene_id, performer_id FROM performers_scenes"):
                scene_performers[int(row["scene_id"])].append(int(row["performer_id"]))

        scene_tags: dict[int, list[int]] = defaultdict(list)
        if _table_exists(stash, "scenes_tags"):
            for row in stash.execute("SELECT scene_id, tag_id FROM scenes_tags"):
                scene_tags[int(row["scene_id"])].append(int(row["tag_id"]))

        scene_views: dict[int, tuple[int, float | None]] = {}
        if _table_exists(stash, "scenes_view_dates"):
            view_buckets: dict[int, list[float]] = defaultdict(list)
            for row in stash.execute("SELECT scene_id, view_date FROM scenes_view_dates"):
                ts = _parse_iso_epoch(row["view_date"])
                if ts is not None:
                    view_buckets[int(row["scene_id"])].append(ts)
            for sid, timestamps in view_buckets.items():
                scene_views[sid] = (len(timestamps), max(timestamps))

        scene_o_counts: dict[int, int] = defaultdict(int)
        if _table_exists(stash, "scenes_o_dates"):
            for row in stash.execute("SELECT scene_id, COUNT(*) AS cnt FROM scenes_o_dates GROUP BY scene_id"):
                scene_o_counts[int(row["scene_id"])] = int(row["cnt"] or 0)

        # 5. Scenes → Peach Assets
        scene_cols = _table_columns(stash, "scenes")
        stash_prefixes = (stash_data_prefix, str(source_root))

        for scene in stash.execute("SELECT * FROM scenes ORDER BY id"):
            sid = int(scene["id"])
            stats["scenes_total"] += 1
            files = scene_files.get(sid, [])
            asset_id: int | None = None
            matched_via = ""

            matched_vspec: dict | None = None
            for full_path, basename, size, vspec in files:
                rel = _normalize_rel_key(full_path, stash_prefixes)
                if rel and rel in by_rel:
                    asset_id = by_rel[rel]
                    matched_via = "path"
                    matched_vspec = vspec
                    break

            if asset_id is None:
                for _full_path, basename, size, vspec in files:
                    candidates = by_name_size.get((basename.casefold(), size), [])
                    if len(candidates) == 1:
                        asset_id = candidates[0]
                        matched_via = "fallback"
                        matched_vspec = vspec
                        break

            if asset_id is None:
                stats["scenes_unmatched"] += 1
                continue

            stats["scenes_matched"] += 1
            if matched_via == "path":
                stats["scenes_matched_by_path"] += 1
            else:
                stats["scenes_matched_by_fallback"] += 1

            # 组装真相字段（受 script:stash_import 保护）
            truth_values: dict[str, object] = {}
            raw_title = (scene["title"] or "").strip() if "title" in scene_cols else ""
            if raw_title:
                # 若 Stash 标题只是未精修的原始文件名，不强覆盖
                basenames = {b.casefold() for _, b, _, _ in files} | {Path(b).stem.casefold() for _, b, _, _ in files}
                if raw_title.casefold() not in basenames:
                    truth_values["catalog_title"] = raw_title
            raw_code = (scene["code"] or "").strip() if "code" in scene_cols else ""
            if raw_code:
                truth_values["code"] = raw_code
            raw_date = (scene["date"] or "").strip() if "date" in scene_cols else ""
            if raw_date:
                truth_values["release_date"] = raw_date
            studio_sid = int(scene["studio_id"]) if ("studio_id" in scene_cols and scene["studio_id"]) else None
            if studio_sid and studio_sid in stash_studio_to_peach:
                truth_values["studio"] = stash_studio_to_peach[studio_sid][1]

            if truth_values and not dry_run:
                result = write_owned_fields(peach, [asset_id], truth_values, OWNER)
                stats["truth_fields_written"] += len(result.written)
                stats["truth_fields_refused"] += len(result.refused)
            elif truth_values:
                stats["truth_fields_written"] += len(truth_values)

            # 关联演员 + 扁平 performer:<name> 标签投影
            for pid in scene_performers.get(sid, []):
                mapped = stash_perf_to_peach.get(pid)
                if not mapped:
                    continue
                peid, pname = mapped
                if not dry_run:
                    cur = peach.execute(
                        """INSERT OR IGNORE INTO asset_entity(
                               asset_id, entity_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at
                           ) VALUES(?,?,'performer',?,1.0,'{}',?,?)""",
                        (asset_id, peid, OWNER, now, now),
                    )
                    if cur.rowcount > 0:
                        stats["scene_performers_linked"] += 1
                    peach.execute(
                        "INSERT OR IGNORE INTO asset_tag(asset_id, tag, confidence, source) VALUES(?,?,1.0,?)",
                        (asset_id, PERFORMER_TAG_PREFIX + pname, OWNER),
                    )
                else:
                    stats["scene_performers_linked"] += 1

            # 关联厂牌
            if studio_sid and studio_sid in stash_studio_to_peach:
                seid = stash_studio_to_peach[studio_sid][0]
                if not dry_run:
                    cur = peach.execute(
                        """INSERT OR IGNORE INTO asset_entity(
                               asset_id, entity_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at
                           ) VALUES(?,?,'studio',?,1.0,'{}',?,?)""",
                        (asset_id, seid, OWNER, now, now),
                    )
                    if cur.rowcount > 0:
                        stats["scene_studios_linked"] += 1
                else:
                    stats["scene_studios_linked"] += 1

            # 关联标签（同时写入 asset_tag 与 asset_entity，保证 /tags 索引页、筛选器和 FTS5 全量可见）
            for tid in scene_tags.get(sid, []):
                mapped = stash_tag_to_peach.get(tid)
                if not mapped:
                    continue
                teid, tname = mapped
                if not dry_run:
                    cur = peach.execute(
                        "INSERT OR IGNORE INTO asset_tag(asset_id, tag, confidence, source) VALUES(?,?,1.0,?)",
                        (asset_id, tname, OWNER),
                    )
                    cur_ent = peach.execute(
                        """INSERT OR IGNORE INTO asset_entity(
                               asset_id, entity_id, role, source, confidence, metadata_json, first_seen_at, last_seen_at
                           ) VALUES(?,?,'tag',?,1.0,'{}',?,?)""",
                        (asset_id, teid, OWNER, now, now),
                    )
                    if cur.rowcount > 0 or cur_ent.rowcount > 0:
                        stats["scene_tags_linked"] += 1
                else:
                    stats["scene_tags_linked"] += 1

            # 导入场景封面（posters/<asset_id>_4.jpg + LOCAL_POSTERS .rule；有番号的同步写入 covers/<code>.jpg）
            cover_hash = scene["cover_blob"] if "cover_blob" in scene_cols else None
            if cover_hash:
                cover_blob_file = _blob_path(stash_blobs, str(cover_hash))
                if cover_blob_file is not None:
                    poster_target = peach_posters / f"{asset_id}_4.jpg"
                    existing_code_row = peach.execute("SELECT code FROM asset WHERE id=?", (asset_id,)).fetchone()
                    effective_code = raw_code or (existing_code_row["code"] if existing_code_row else None)
                    code_key = normalise_code_key(effective_code)
                    cover_target = (peach_covers / f"{code_key}.jpg") if code_key else None
                    need_poster = not poster_target.is_file() or overwrite_avatars
                    need_cover = cover_target is not None and not cover_target.is_file()
                    if not need_poster and not need_cover:
                        stats["posters_skipped_existing"] += 1
                    else:
                        jpeg_bytes = _ensure_jpeg_bytes(cover_blob_file.read_bytes())
                        if jpeg_bytes is not None:
                            if need_poster:
                                stats["posters_imported"] += 1
                                if not dry_run:
                                    _atomic_write_bytes(poster_target, jpeg_bytes)
                                    artifact_rules.remember(
                                        poster_target, upgrade_rules.LOCAL_POSTERS, source=poster_target,
                                    )
                            if need_cover and cover_target is not None:
                                stats["covers_imported"] += 1
                                if not dry_run:
                                    _atomic_write_bytes(cover_target, jpeg_bytes)

            # 合并观看历史 / 评分 / 技术规格（仅补空）/ stash_scene_id
            existing_asset = peach.execute(
                "SELECT duration, width, height, vcodec, fps, has_audio, "
                "play_count, play_seconds, last_played, leave_ratio, max_reached, o_count, rating "
                "FROM asset WHERE id=?",
                (asset_id,),
            ).fetchone()
            if existing_asset is None:
                continue

            new_duration = existing_asset["duration"]
            new_width = existing_asset["width"]
            new_height = existing_asset["height"]
            new_vcodec = existing_asset["vcodec"]
            new_fps = existing_asset["fps"]
            new_has_audio = existing_asset["has_audio"]
            if matched_vspec is not None:
                spec_changed = False
                if not new_duration and matched_vspec["duration"] > 0:
                    new_duration = matched_vspec["duration"]
                    spec_changed = True
                if not new_width and matched_vspec["width"]:
                    new_width = matched_vspec["width"]
                    spec_changed = True
                if not new_height and matched_vspec["height"]:
                    new_height = matched_vspec["height"]
                    spec_changed = True
                if not new_vcodec and matched_vspec["vcodec"]:
                    new_vcodec = matched_vspec["vcodec"]
                    spec_changed = True
                if not new_fps and matched_vspec["fps"]:
                    new_fps = matched_vspec["fps"]
                    spec_changed = True
                if new_has_audio is None:
                    new_has_audio = matched_vspec["has_audio"]
                    spec_changed = True
                if spec_changed:
                    stats["tech_specs_backfilled"] += 1

            stash_rating = int(scene["rating"]) if ("rating" in scene_cols and scene["rating"] is not None) else None
            stash_o = max(
                int(scene["o_counter"] or 0) if "o_counter" in scene_cols else 0,
                scene_o_counts.get(sid, 0),
            )
            stash_play_count = int(scene["play_count"] or 0) if "play_count" in scene_cols else 0
            view_count, latest_view_ts = scene_views.get(sid, (0, None))
            merged_play_count = max(int(existing_asset["play_count"] or 0), stash_play_count, view_count)
            stash_play_sec = float(scene["play_duration"] or 0.0) if "play_duration" in scene_cols else 0.0
            merged_play_sec = max(float(existing_asset["play_seconds"] or 0.0), stash_play_sec)
            merged_o = max(int(existing_asset["o_count"] or 0), stash_o)
            stash_last_ts = latest_view_ts or (_parse_iso_epoch(scene["last_played_at"]) if "last_played_at" in scene_cols else None)
            merged_last_played = existing_asset["last_played"] or (f"{stash_last_ts:.3f}" if stash_last_ts else None)

            resume_time = float(scene["resume_time"] or 0.0) if "resume_time" in scene_cols else 0.0
            duration = float(new_duration or 0.0)
            merged_leave = existing_asset["leave_ratio"]
            merged_max = existing_asset["max_reached"]
            if resume_time > 0 and duration > 0:
                ratio = max(0.0, min(1.0, resume_time / duration))
                if merged_leave is None:
                    merged_leave = ratio
                if merged_max is None or ratio > float(merged_max):
                    merged_max = ratio

            merged_rating = existing_asset["rating"] if existing_asset["rating"] is not None else stash_rating
            history_changed = (
                merged_play_count != int(existing_asset["play_count"] or 0)
                or merged_play_sec != float(existing_asset["play_seconds"] or 0.0)
                or merged_last_played != existing_asset["last_played"]
                or merged_leave != existing_asset["leave_ratio"]
                or merged_o != int(existing_asset["o_count"] or 0)
            )
            rating_changed = merged_rating != existing_asset["rating"]
            if history_changed:
                stats["watch_history_updated"] += 1
            if rating_changed:
                stats["ratings_updated"] += 1

            new_ctx_length, new_ctx_orient, new_ctx_quality = media_probe.context_fields(
                int(new_width or 0), int(new_height or 0), float(new_duration or 0.0),
            )

            if not dry_run:
                peach.execute(
                    """UPDATE asset
                       SET stash_scene_id=?,
                           duration=?,
                           width=?,
                           height=?,
                           vcodec=?,
                           fps=?,
                           has_audio=?,
                           ctx_length=COALESCE(ctx_length, ?),
                           ctx_orient=COALESCE(ctx_orient, ?),
                           ctx_quality=COALESCE(ctx_quality, ?),
                           play_count=?,
                           play_seconds=?,
                           last_played=?,
                           leave_ratio=?,
                           max_reached=?,
                           o_count=?,
                           rating=?
                       WHERE id=?""",
                    (
                        sid, new_duration, new_width, new_height, new_vcodec, new_fps, new_has_audio,
                        new_ctx_length, new_ctx_orient, new_ctx_quality,
                        merged_play_count, merged_play_sec, merged_last_played,
                        merged_leave, merged_max, merged_o, merged_rating, asset_id,
                    ),
                )

        if not dry_run:
            peach.commit()
    finally:
        stash.close()
        peach.close()

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stash-db", type=Path, default=None, help="Path to Stash SQLite database")
    parser.add_argument("--stash-blobs", type=Path, default=None, help="Path to Stash blobs directory")
    parser.add_argument("--peach-db", type=Path, default=Path("/data/database/ledger.db"))
    parser.add_argument("--peach-avatars", type=Path, default=Path("/data/generated/avatars"))
    parser.add_argument("--peach-posters", type=Path, default=None)
    parser.add_argument("--peach-covers", type=Path, default=None)
    parser.add_argument("--source-root", type=Path, default=None, help="Root directory of source media files")
    parser.add_argument("--stash-data-prefix", default="/data")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true", help="显式执行写入（不加 --dry-run 时同样执行）")
    parser.add_argument("--dedupe-only", action="store_true", help="仅按 stash_*_id 合并去重重复实体并清理孤立头像")
    parser.add_argument("--overwrite-avatars", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if not args.peach_db.is_file():
        print(f"ERROR: peach db not found: {args.peach_db}", file=sys.stderr)
        return 2

    dry_run = bool(args.dry_run and not args.apply)
    if args.dedupe_only:
        report = dedupe_stash_entities(args.peach_db, args.peach_avatars, dry_run=dry_run)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.stash_db is None or not args.stash_db.is_file():
        print(f"ERROR: stash db not found: {args.stash_db}", file=sys.stderr)
        return 2
    if args.stash_blobs is None or args.source_root is None:
        print("ERROR: --stash-blobs and --source-root are required unless --dedupe-only is set", file=sys.stderr)
        return 2

    report = import_from_stash(
        args.stash_db,
        args.stash_blobs,
        args.peach_db,
        args.peach_avatars,
        args.source_root,
        peach_posters=args.peach_posters,
        peach_covers=args.peach_covers,
        stash_data_prefix=args.stash_data_prefix,
        dry_run=dry_run,
        overwrite_avatars=args.overwrite_avatars,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
