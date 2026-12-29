"""性能缓存优化、SQL 索引与多季番组/剧集接口的后端回归测试。"""
from __future__ import annotations

import inspect
import os
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from peach import (
    anime_series,
    api,
    artifact_rules,
    library_new_assets,
    media_folders,
    nas_mode,
    scan,
    settings_file,
    web_catalog,
    web_library_processing,
    web_state,
)
from peach.config import MIGRATIONS_DIR, PeachSettings
from peach.migrations import upgrade
from peach.upgrade_repairs import UpgradeRepairs
from peach.web_state import WebContract


def _make_migrated_db(root: Path) -> Path:
    db_path = root / "ledger.db"
    upgrade(db_path, MIGRATIONS_DIR)
    with sqlite3.connect(db_path) as conn:
        nas_mode.ensure_perf_indexes(conn)
        anime_series.ensure_schema(conn)
    return db_path


def _demo_config(root: Path, *, anime_root: str = "/media/anime", drama_root: str = "/media/tv",
                 clips_root: str = "/media/misc"):
    return replace(
        settings_file.active(),
        present=True,
        data_root=root,
        directories={"database": "."},
        locations={"local": (anime_root, drama_root, clips_root)},
        library_names={
            anime_root: "二次元动画",
            drama_root: "常规剧集",
            clips_root: "短视频库",
        },
    )


class PerfAndShowsBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = _make_migrated_db(self.root)
        self.config = _demo_config(self.root)
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                """INSERT INTO asset(id, location, path, name, medium, size, duration, first_seen, ctx_orient, play_count, leave_ratio)
                   VALUES (?, 'local', ?, ?, 'video', 1000, 1440, '2026-08-01', 'landscape', ?, ?)""",
                [
                    (1, "/media/anime/SampleShowA/Season 1/S01E01.mp4", "S01E01.mp4", 1, 0.95),
                    (2, "/media/anime/SampleShowA/Season 1/S01E02.mp4", "S01E02.mp4", 1, 0.10),
                    (3, "/media/anime/SampleShowA/Season 2/S02E01.mp4", "S02E01.mp4", 0, 0.0),
                    (4, "/media/tv/SampleDramaB/Season 1/S01E01.mp4", "S01E01.mp4", 1, 0.95),
                    (5, "/media/tv/SampleDramaB/Season 1/S01E02.mp4", "S01E02.mp4", 1, 0.95),
                    (7, "/media/tv/SampleDramaB/Season 2/S02E01.mp4", "S02E01.mp4", 1, 0.95),
                    (6, "/media/misc/Clip01.mp4", "Clip01.mp4", 0, 0.0),
                ],
            )
            conn.executemany(
                "INSERT INTO entity(id, kind, canonical_name, normalized_name, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, '2026-08-01', '2026-08-01')",
                [
                    (10, "performer", "Actor Alpha", "actor alpha"),
                    (11, "performer", "Actor Beta", "actor beta"),
                    (20, "studio", "Studio North", "studio north"),
                ],
            )
            conn.executemany(
                "INSERT INTO asset_entity(asset_id, entity_id, role, source) VALUES (?, ?, ?, 'test')",
                [
                    (1, 10, "performer"),
                    (2, 10, "performer"),
                    (3, 11, "performer"),
                    (1, 20, "studio"),
                    (4, 20, "studio"),
                ],
            )
            conn.commit()
            anime_series.sync_anime_episodes(conn)

        self.contract = WebContract(
            self.db_path,
            cover_root=self.root / "covers",
            poster_root=self.root / "posters",
            avatar_root=self.root / "avatars",
            logo_root=self.root / "logos",
            snapshot_root=self.root / "snapshots",
            follow_state_root=self.root / "state",
        )
        for directory in (
            self.contract.cover_root,
            self.contract.poster_root,
            self.contract.avatar_root,
            self.contract.logo_root,
            self.contract.snapshot_root,
            self.contract.follow_state_root,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.snap1 = self.contract.snapshot_root / "1.jpg"
        Image.new("RGB", (90, 90), color=(20, 40, 60)).save(self.snap1)
        self.poster1 = self.contract.poster_root / "1_4.jpg"
        Image.new("RGB", (30, 30), color=(20, 40, 60)).save(self.poster1)
        artifact_rules.remember(self.poster1, source=self.snap1)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE asset SET snapshot_path=? WHERE id=1", (str(self.snap1),))
            conn.commit()
        (self.contract.cover_root / "DEMO-001.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (self.contract.avatar_root / "performer-10.img").write_bytes(b"\xff\xd8\xff\xd9")
        (self.contract.avatar_root / "performer-10.img.ct").write_text("image/jpeg", encoding="utf-8")
        (self.contract.logo_root / "Studio_North.img").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.contract.logo_root / "Studio_North.img.ct").write_text("image/png", encoding="utf-8")

    def tearDown(self):
        self.contract.stop_background_jobs()
        self._tmp.cleanup()

    def test_db_change_token_avoids_raw_file_open_and_detects_writes_and_replacement(self):
        source = inspect.getsource(web_state)
        self.assertFalse(hasattr(web_state, "db_file_version"))
        self.assertNotIn("with open(db_path", source)
        self.assertNotIn("with open(wal_path", source)
        self.assertNotIn("with open(shm_path", source)

        t1 = web_state.db_change_token(self.db_path, contract=self.contract)
        self.assertIsNotNone(t1)
        self.assertEqual(web_state.db_change_token(self.db_path, contract=self.contract), t1)

        # 独立连接提交写入（含 WAL 模式）必须立即反映在 PRAGMA data_version 中
        with sqlite3.connect(self.db_path) as ext:
            ext.execute("PRAGMA journal_mode=WAL")
            ext.execute("INSERT INTO scan_pending_asset(asset_id) VALUES (6)")
            ext.commit()
        t2 = web_state.db_change_token(self.db_path, contract=self.contract)
        self.assertNotEqual(t2, t1)

        # 文件替换（inode 改变）必须重开 observer 并更换 epoch
        replacement = self.root / "ledger.new.db"
        with sqlite3.connect(self.db_path) as src, sqlite3.connect(replacement) as dst:
            src.backup(dst)
        os.replace(replacement, self.db_path)
        t3 = web_state.db_change_token(self.db_path, contract=self.contract)
        self.assertIsNotNone(t3)
        self.assertNotEqual(t3[0], t2[0])

    def test_anime_series_cross_join_readonly_cache_and_library_counts(self):
        with self.contract.read_connection() as conn:
            plan = [
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT m.asset_id FROM anime_episode_meta m "
                    "CROSS JOIN asset a ON a.id = m.asset_id "
                    "WHERE a.medium = 'video'"
                ).fetchall()
            ]
        self.assertTrue(plan and "SCAN m" in plan[0], plan)
        self.assertTrue(any("INTEGER PRIMARY KEY" in step for step in plan), plan)

        writes = []
        original_connect = self.contract.database.connect

        def spy_connect(*, write=False, timeout=30):
            if write:
                writes.append(1)
            return original_connect(write=write, timeout=timeout)

        with patch.object(self.contract.database, "connect", side_effect=spy_connect):
            first = anime_series.cached_list_anime_series(self.contract, self.config, library="")
            self.assertEqual(len(first), 2)
            self.assertEqual(writes, [])
            self.assertTrue(all(row.get("library_id") and row.get("library_name") for row in first))
            self.assertEqual({row["library_name"] for row in first}, {"二次元动画", "常规剧集"})
            show_a = next(row for row in first if row["library_name"] == "二次元动画")
            self.assertTrue(show_a.get("poster_version"))

            # 二次读取复用结构骨架（不重跑 _build_series_skeleton）
            with patch.object(anime_series, "_build_series_skeleton", side_effect=AssertionError("should hit skeleton cache")):
                second = anime_series.cached_list_anime_series(self.contract, self.config, library="")
            self.assertEqual(second, first)
            self.assertEqual(writes, [])

            counts = anime_series.series_counts_by_library(self.contract, self.config)
            libs = {row["name"]: row["id"] for row in __import__("peach.media_libraries", fromlist=["libraries"]).libraries(self.config)}
            self.assertEqual(counts.get(libs["二次元动画"], 0), 1)
            self.assertEqual(counts.get(libs["常规剧集"], 0), 1)
            self.assertEqual(counts.get(libs["短视频库"], 0), 0)

    def test_watch_progress_overlay_reflects_playback_heartbeat_without_asset_revision_bump(self):
        first = anime_series.cached_list_anime_series(self.contract, self.config, library="")
        show_a = next(row for row in first if row["library_name"] == "二次元动画")
        self.assertEqual(show_a["watched_count"], 1)
        self.assertEqual(show_a["next_up_asset_id"], 2)
        self.assertEqual(show_a["next_up_label"], "S01E02")

        rev_before = self.contract.ledger_revision(("asset",))
        # 模拟 migration 0054 播放心跳：只更新 play_seconds / leave_ratio（跨过完播阈值，不推 asset ledger_revision）
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE asset SET play_seconds=1350, leave_ratio=0.94 WHERE id=2")
            conn.commit()
        rev_after = self.contract.ledger_revision(("asset",))
        self.assertEqual(rev_after, rev_before)

        # 结构骨架继续命中缓存，但进度与下一集立即更新
        with patch.object(anime_series, "_build_series_skeleton", side_effect=AssertionError("skeleton should remain cached")):
            updated = anime_series.cached_list_anime_series(self.contract, self.config, library="")
        show_a2 = next(row for row in updated if row["library_name"] == "二次元动画")
        self.assertEqual(show_a2["watched_count"], 2)
        self.assertEqual(show_a2["next_up_asset_id"], 3)
        self.assertEqual(show_a2["next_up_label"], "S02E01")

    def test_cross_process_anime_sync_invalidates_series_and_library_counts(self):
        before = anime_series.cached_list_anime_series(self.contract, self.config, library="")
        self.assertEqual(len(before), 2)
        counts_before = anime_series.series_counts_by_library(self.contract, self.config)
        libs = {row["name"]: row["id"] for row in __import__("peach.media_libraries", fromlist=["libraries"]).libraries(self.config)}
        self.assertEqual(counts_before.get(libs["短视频库"], 0), 0)

        # 模拟另一个进程或离线脚本往账本新增多季番剧并调用 sync_anime_episodes（不调本进程 cache_bust）
        with sqlite3.connect(self.db_path) as ext:
            ext.executemany(
                """INSERT INTO asset(id, location, path, name, medium, size, duration, first_seen)
                   VALUES (?, 'local', ?, ?, 'video', 1000, 1440, '2026-08-05')""",
                [
                    (80, "/media/misc/anime/SampleExternal/Season 1/S01E01.mp4", "S01E01.mp4"),
                    (81, "/media/misc/anime/SampleExternal/Season 2/S02E01.mp4", "S02E01.mp4"),
                ],
            )
            anime_series.sync_anime_episodes(ext)

        after = anime_series.cached_list_anime_series(self.contract, self.config, library="")
        self.assertEqual(len(after), 3)
        counts_after = anime_series.series_counts_by_library(self.contract, self.config)
        self.assertEqual(counts_after.get(libs["短视频库"], 0), 1)

    def test_upgrade_initial_sync_when_anime_meta_empty_and_post_scan_refresh(self):
        # 1) 模拟升级后已有视频资产但 anime_episode_meta 为空：后台初始同步自动补齐
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM anime_episode_meta")
            conn.commit()
        self.assertEqual(anime_series.cached_list_anime_series(self.contract, self.config), [])
        thread = anime_series.schedule_initial_sync_if_empty(self.contract)
        self.assertIsNotNone(thread)
        thread.join(timeout=5.0)
        restored = anime_series.cached_list_anime_series(self.contract, self.config)
        self.assertEqual(len(restored), 2)

        # 2) 本地扫描入库后同步更新 anime_episode_meta
        media_root = self.root / "media" / "anime"
        media_dir1 = media_root / "NewShowX" / "Season 1"
        media_dir2 = media_root / "NewShowX" / "Season 2"
        media_dir1.mkdir(parents=True, exist_ok=True)
        media_dir2.mkdir(parents=True, exist_ok=True)
        (media_dir1 / "S01E01.mp4").write_bytes(b"demo-video-bytes")
        (media_dir2 / "S02E01.mp4").write_bytes(b"demo-video-bytes")
        scan.ingest_path(
            self.db_path,
            "local",
            r"D:\media\anime\NewShowX\Season 1\S01E01.mp4",
            declared_roots={"local": (r"D:\media\anime",)},
            mounts={"local": (media_root,)},
            windows=False,
        )
        res = scan.ingest_path(
            self.db_path,
            "local",
            r"D:\media\anime\NewShowX\Season 2\S02E01.mp4",
            declared_roots={"local": (r"D:\media\anime",)},
            mounts={"local": (media_root,)},
            windows=False,
        )
        self.assertTrue(res.new)
        with self.contract.read_connection() as conn:
            ep_row = conn.execute(
                "SELECT series_key, season_number FROM anime_episode_meta WHERE asset_id=?",
                (res.asset_id,),
            ).fetchone()
        self.assertIsNotNone(ep_row)
        self.assertEqual(int(ep_row[1]), 2)

    def test_perf_index_range_scan_and_ascii_library_matching(self):
        clause, params = media_folders.path_predicate("local", "/media/anime")
        with self.contract.read_connection() as conn:
            plan = [
                row[3]
                for row in conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT a.id FROM asset a WHERE a.medium='video' AND {clause}",
                    params,
                ).fetchall()
            ]
            ids = [
                row[0]
                for row in conn.execute(
                    f"SELECT a.id FROM asset a WHERE a.medium='video' AND {clause} ORDER BY a.id",
                    params,
                ).fetchall()
            ]
        self.assertEqual(ids, [1, 2, 3])
        idx_steps = [step for step in plan if "idx_asset_video_normpath" in step]
        self.assertTrue(idx_steps, plan)
        # 同时断言上下界范围约束（>? 与 <?）均下推至表达式索引，而非匹配 <expr> 自身字符
        self.assertTrue(any((">?" in step) and ("<?" in step) for step in idx_steps), plan)

        # 验证 ASCII-only 大小写折叠（与 SQLite COLLATE NOCASE 对齐，不把非 ASCII ß/İ 做 Unicode 展开）
        self.assertEqual(anime_series._ascii_lower("AbC/ß/İ"), "abc/ß/İ")
        matchers = anime_series._library_root_matchers([
            {"id": "lib-ss", "name": "Demo", "roots": [{"location": "local", "root": "/media/straße"}]},
        ])
        self.assertEqual(anime_series._match_library(matchers, "local", "/MEDIA/straße/ep1.mp4"), ("lib-ss", "Demo"))
        self.assertEqual(anime_series._match_library(matchers, "local", "/MEDIA/strasse/ep1.mp4"), ("", ""))

    def test_cached_lru_without_revision_table_respects_inputs_and_cache_bust(self):
        bare_db = self.root / "bare.db"
        with sqlite3.connect(bare_db) as conn:
            conn.execute("CREATE TABLE asset(id INTEGER PRIMARY KEY)")
            conn.commit()
        bare = WebContract(bare_db)
        try:
            calls = []

            def compute(val):
                calls.append(val)
                return {"val": val}

            r1 = bare.cached_lru("k", lambda: compute("a"), tables=None, inputs=("scope-a",))
            r2 = bare.cached_lru("k", lambda: compute("a2"), tables=None, inputs=("scope-a",))
            self.assertEqual(r1, r2)
            self.assertEqual(calls, ["a"])

            # 换 inputs 立即失效
            r3 = bare.cached_lru("k", lambda: compute("b"), tables=None, inputs=("scope-b",))
            self.assertEqual(r3, {"val": "b"})
            self.assertEqual(calls, ["a", "b"])

            # cache_bust 立即淘汰未接入版本追踪的条目
            bare.cache_bust()
            r4 = bare.cached_lru("k", lambda: compute("b2"), tables=None, inputs=("scope-b",))
            self.assertEqual(r4, {"val": "b2"})
            self.assertEqual(calls, ["a", "b", "b2"])

            # 在途计算期间触发 cache_bust 时，旧结果不许写回缓存
            def inflight():
                bare.cache_bust()
                return compute("stale")

            bare.cache_bust()
            res = bare.cached_lru("k", inflight, tables=None, inputs=("scope-b",))
            self.assertEqual(res, {"val": "stale"})
            r5 = bare.cached_lru("k", lambda: compute("fresh"), tables=None, inputs=("scope-b",))
            self.assertEqual(r5, {"val": "fresh"})
        finally:
            bare.stop_background_jobs()

    def test_tops_pool_caches_across_seeds_without_recomputing_sqlite(self):
        first = web_catalog.q_tops(self.contract, n=10, seed="seed-alpha")
        self.assertTrue(first["performers"])
        self.assertTrue(first["studios"])
        with (
            patch.object(
                web_catalog,
                "attach_avatar_availability",
                side_effect=AssertionError("avatar availability should be cached inside tops-pool"),
            ),
            patch.object(
                self.contract,
                "has_logo",
                side_effect=AssertionError("has_logo should be cached inside tops-pool"),
            ),
            patch.object(
                self.contract,
                "has_entity_image",
                side_effect=AssertionError("has_entity_image should be cached inside tops-pool"),
            ),
        ):
            second = web_catalog.q_tops(self.contract, n=10, seed="seed-beta")
        self.assertEqual(len(second["performers"]), len(first["performers"]))
        self.assertEqual(len(second["studios"]), len(first["studios"]))

    def test_facets_effective_region_runs_single_correlated_subquery(self):
        with self.contract.read_connection() as conn:
            plan = [
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT k, count(*) AS n FROM ("
                    f"SELECT {web_catalog.EFFECTIVE_REGION_SQL} AS k FROM asset a WHERE a.medium='video'"
                    ") GROUP BY k ORDER BY n DESC"
                ).fetchall()
            ]
        correlated_count = sum("CORRELATED SCALAR SUBQUERY" in step for step in plan)
        self.assertEqual(correlated_count, 1, plan)
        facets = web_catalog.q_facets(self.contract)
        self.assertIn("regions", facets)

    def test_library_processing_and_upgrade_repairs_snapshot_caches_and_invalidation(self):
        c1 = library_new_assets.pending_count(self.contract.db_path, contract=self.contract)
        self.assertEqual(c1, 0)
        with patch("sqlite3.connect", side_effect=AssertionError("pending_count should hit cache without opening new sqlite")):
            self.assertEqual(library_new_assets.pending_count(self.contract.db_path, contract=self.contract), 0)
        with self.contract.write_transaction() as conn:
            conn.execute("INSERT INTO scan_pending_asset(asset_id) VALUES (6)")
        self.assertEqual(library_new_assets.pending_count(self.contract.db_path, contract=self.contract), 1)

        snap1 = web_library_processing.q_library_processing(self.contract, {})
        self.assertEqual(snap1["new_asset_count"], 1)
        with patch.object(
            web_library_processing,
            "_current",
            side_effect=AssertionError("idle q_library_processing should hit snapshot cache"),
        ):
            snap2 = web_library_processing.q_library_processing(self.contract, {})
        self.assertEqual(snap2["new_asset_count"], 1)

        repairs = UpgradeRepairs(self.contract, available=True, config=self.config)
        r1 = repairs.snapshot()
        with patch.object(
            repairs,
            "_item_counts",
            side_effect=AssertionError("UpgradeRepairs.snapshot should hit cache"),
        ):
            r2 = repairs.snapshot()
        self.assertEqual(r2, r1)
        with self.contract.write_transaction() as conn:
            conn.execute(
                "INSERT INTO ledger_upgrade_item(rule, asset_id, state, updated_at) "
                "VALUES ('demo-rule', 1, 'pending', '2026-08-02')"
            )
        called = []
        orig_counts = repairs._item_counts

        def spy_counts():
            called.append(True)
            return orig_counts()

        with patch.object(repairs, "_item_counts", side_effect=spy_counts):
            repairs.snapshot()
        self.assertEqual(called, [True])

    def test_http_endpoints_libraries_series_shows_and_safe_image_caching(self):
        settings = PeachSettings(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            cover_root=self.contract.cover_root,
            poster_root=self.contract.poster_root,
            avatar_root=self.contract.avatar_root,
            logo_root=self.contract.logo_root,
            snapshot_root=self.contract.snapshot_root,
            follow_state_root=self.contract.follow_state_root,
            secrets_root=self.root / "secrets",
            candidate_root=self.root / "candidates",
            token="secret",
            configured=True,
        )
        with patch.object(settings_file, "active", return_value=self.config):
            app = api.create_app(settings)
            with TestClient(app) as client:
                shows_html = client.get("/shows?t=secret")
                self.assertEqual(shows_html.status_code, 200)
                self.assertIn("text/html", shows_html.headers.get("content-type", ""))

                libs_resp = client.get("/api/libraries?t=secret")
                self.assertEqual(libs_resp.status_code, 200)
                libs_by_name = {row["name"]: row for row in libs_resp.json()["libraries"]}
                self.assertEqual(libs_by_name["二次元动画"]["series_count"], 1)
                self.assertEqual(libs_by_name["常规剧集"]["series_count"], 1)
                self.assertEqual(libs_by_name["短视频库"]["series_count"], 0)

                req_writes: list[bool] = []
                orig_connect = app.state.database.connect
                handler_tid: list[int] = []
                orig_cached = anime_series.cached_list_anime_series

                def wrap_cached(*a, **kw):
                    handler_tid.append(threading.get_ident())
                    return orig_cached(*a, **kw)

                def spy_connect(*, write=False, timeout=30):
                    if write and handler_tid and threading.get_ident() == handler_tid[-1]:
                        req_writes.append(True)
                    return orig_connect(write=write, timeout=timeout)

                with patch.object(
                    anime_series,
                    "ensure_schema",
                    side_effect=AssertionError("/api/anime/series must not run DDL"),
                ), patch.object(
                    anime_series,
                    "cached_list_anime_series",
                    side_effect=wrap_cached,
                ), patch.object(
                    app.state.database,
                    "connect",
                    side_effect=spy_connect,
                ):
                    series_resp = client.get("/api/anime/series?t=secret")
                self.assertEqual(series_resp.status_code, 200)
                self.assertEqual(req_writes, [])
                series_rows = series_resp.json()["series"]
                self.assertEqual(len(series_rows), 2)
                self.assertTrue(all("library_id" in r and "library_name" in r for r in series_rows))

                with patch.object(
                    anime_series,
                    "ensure_schema",
                    side_effect=AssertionError("/api/assets/{id}/anime-episodes must not run DDL"),
                ):
                    ep_resp = client.get("/api/assets/1/anime-episodes?t=secret")
                self.assertEqual(ep_resp.status_code, 200)
                self.assertTrue(ep_resp.json()["is_series"])

                # /cover, /entity-image, /logo, /poster 带 v= 返回 immutable，不带 v= 保留 no-cache
                c_ver = client.get("/cover?code=DEMO-001&v=v1&t=secret")
                self.assertEqual(c_ver.status_code, 200)
                self.assertEqual(c_ver.headers["cache-control"], "private, max-age=31536000, immutable")
                c_raw = client.get("/cover?code=DEMO-001&t=secret")
                self.assertEqual(c_raw.headers["cache-control"], "private, no-cache")

                e_ver = client.get("/entity-image?kind=performer&id=10&v=v1&t=secret")
                self.assertEqual(e_ver.status_code, 200)
                self.assertEqual(e_ver.headers["cache-control"], "private, max-age=31536000, immutable")
                e_raw = client.get("/entity-image?kind=performer&id=10&t=secret")
                self.assertEqual(e_raw.headers["cache-control"], "private, no-cache")

                l_ver = client.get("/logo?studio=Studio%20North&v=v1&t=secret")
                self.assertEqual(l_ver.status_code, 200)
                self.assertEqual(l_ver.headers["cache-control"], "private, max-age=31536000, immutable")
                l_raw = client.get("/logo?studio=Studio%20North&t=secret")
                self.assertEqual(l_raw.headers["cache-control"], "public, no-cache")

                p_ver = client.get("/poster?id=1&c=4&v=v1&t=secret")
                self.assertEqual(p_ver.status_code, 200)
                self.assertEqual(p_ver.headers["cache-control"], "private, max-age=31536000, immutable")

                p_raw = client.get("/poster?id=1&c=4&t=secret")
                self.assertEqual(p_raw.status_code, 200)
                self.assertEqual(p_raw.headers["cache-control"], "private, no-cache")
                etag = p_raw.headers["etag"]

                # /api/items 应返回与目录版本一致的 poster_version，供前端拼接 &v= 命中不可变缓存
                items_resp = client.get("/api/items?limit=10&t=secret")
                self.assertEqual(items_resp.status_code, 200)
                item1 = next(x for x in items_resp.json()["items"] if x["id"] == 1)
                self.assertTrue(item1["has_local_poster"])
                self.assertTrue(item1.get("poster_version"))
                p_item_ver = client.get(f"/poster?id=1&c=4&v={item1['poster_version']}&t=secret")
                self.assertEqual(p_item_ver.status_code, 200)
                self.assertEqual(p_item_ver.headers["cache-control"], "private, max-age=31536000, immutable")

                # 正常未变动时返回 304
                p_304 = client.get("/poster?id=1&c=4&t=secret", headers={"If-None-Match": etag})
                self.assertEqual(p_304.status_code, 304)

                # 1) .rule 失效或源快照被替换后，/api/items 立刻停止通告陈旧 poster_version，且条件 GET 绝不返回陈旧 304
                initial_poster_ver = item1["poster_version"]
                rule_file = Path(str(self.poster1) + ".rule")
                rule_file.write_text('{"rule":"stale-rule"}', encoding="utf-8")
                stale_items = client.get("/api/items?limit=10&t=secret").json()["items"]
                stale_item1 = next(x for x in stale_items if x["id"] == 1)
                self.assertFalse(stale_item1.get("poster_version"))

                new_snap = self.contract.snapshot_root / "1_replaced.jpg"
                Image.new("RGB", (90, 90), color=(200, 10, 10)).save(new_snap)
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("UPDATE asset SET snapshot_path=? WHERE id=1", (str(new_snap),))
                    conn.commit()
                def fake_run(cmd):
                    out_path = Path(cmd[-1])
                    Image.new("RGB", (32, 32), color=(200, 10, 10)).save(out_path)
                    os.utime(out_path, (out_path.stat().st_atime, out_path.stat().st_mtime + 10))

                with patch.object(app.state.preview_service, "_ffmpeg", return_value=Path("/usr/bin/ffmpeg")), \
                     patch.object(app.state.preview_service, "_run", side_effect=fake_run):
                    p_replaced = client.get("/poster?id=1&c=4&t=secret", headers={"If-None-Match": etag})
                self.assertEqual(p_replaced.status_code, 200)
                self.assertNotEqual(p_replaced.headers["etag"], etag)
                refreshed_items = client.get("/api/items?limit=10&t=secret").json()["items"]
                refreshed_item1 = next(x for x in refreshed_items if x["id"] == 1)
                self.assertTrue(refreshed_item1.get("poster_version"))
                self.assertNotEqual(refreshed_item1["poster_version"], initial_poster_ver)

                # 2) 删除资产后，即使磁盘残留旧海报文件且带匹配 ETag，条件 GET 也必须返回 404（禁止 304 泄露）
                latest_etag = p_replaced.headers["etag"]
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("DELETE FROM asset WHERE id=1")
                    conn.commit()
                p_deleted = client.get("/poster?id=1&c=4&t=secret", headers={"If-None-Match": latest_etag})
                self.assertEqual(p_deleted.status_code, 404)


if __name__ == "__main__":
    unittest.main()
