"""NAS 低功耗转码 / MKV 内嵌 ASS 字幕 / 多季番剧解析 / Stash 迁移 / 反代鉴权单元测试。"""
from __future__ import annotations

import builtins
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from peach import (
    anime_series,
    avatar_watermark,
    embedded_subtitles,
    face_detect,
    face_match,
    field_owners,
    hardware_transcode,
    media,
    ocr_runtime,
    subtitle_memory,
    subtitles,
    transcodes,
)
from peach.ffmpeg import FFmpegResolver

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_peach_db(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    for sql_file in sorted((REPO_ROOT / "migrations").glob("*.sql")):
        con.executescript(sql_file.read_text(encoding="utf-8"))
    con.commit()
    return con


# ── M1 Tests ───────────────────────────────────────────────────────────────

def test_m1_vaapi_j1900_codec_and_10bit_skip(monkeypatch):
    monkeypatch.setenv("PEACH_VAAPI_DECODE_CODECS", "h264")
    enc = hardware_transcode.HardwareEncoder("vaapi", "/dev/dri/renderD128")

    # 8-bit H.264 保留全硬链 + vaapi-encode 回退
    h264_8bit = enc.attempts("h264", pix_fmt="yuv420p")
    assert [a.name for a in h264_8bit] == ["vaapi", "vaapi-encode"]

    # HEVC 跳过无效 vaapi 硬解，直接 vaapi-encode
    hevc = enc.attempts("hevc", pix_fmt="yuv420p")
    assert [a.name for a in hevc] == ["vaapi-encode"]

    # 10-bit H.264 (Hi10P) 跳过无效 vaapi 硬解，直接 vaapi-encode
    h264_10bit = enc.attempts("h264", pix_fmt="yuv420p10le")
    assert [a.name for a in h264_10bit] == ["vaapi-encode"]

    # frame decode options 同样只放行 8-bit h264
    assert hardware_transcode.vaapi_decode_options("h264", "/dev/dri/renderD128", pix_fmt="yuv420p")
    assert hardware_transcode.vaapi_decode_options("hevc", "/dev/dri/renderD128") == ()
    assert hardware_transcode.vaapi_decode_options("h264", "/dev/dri/renderD128", pix_fmt="yuv420p10le") == ()


def test_m1_ocr_disabled_guard(monkeypatch, tmp_path):
    monkeypatch.setenv("PEACH_OCR_DISABLED", "1")
    with pytest.raises(RuntimeError, match="PEACH_OCR_DISABLED"):
        ocr_runtime.python(tmp_path)


def test_m1_vision_import_error_degradation(monkeypatch, tmp_path):
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name in {"cv2", "numpy"}:
            raise ImportError(f"blocked {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert face_detect.decode(b"\xff\xd8\xff\xe0dummy") is None
    sentinel = object()
    assert face_detect._upscale(sentinel) is sentinel
    with pytest.raises(face_detect.FaceModelUnavailable):
        face_detect.FaceDetector(allow_download=False)

    assert face_match.cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert face_match.cosine([0.0, 0.0], [1.0, 0.0]) == 0.0
    with pytest.raises(face_detect.FaceModelUnavailable):
        face_match.FaceEmbedder(allow_download=False)

    with pytest.raises(avatar_watermark.WatermarkModelUnavailable):
        avatar_watermark.read_onnx_network(tmp_path / "dummy.onnx")
    with pytest.raises(avatar_watermark.WatermarkModelUnavailable):
        avatar_watermark.MarkDetector(allow_download=False)
    img_out, rep = avatar_watermark.scrub(sentinel, [])
    assert img_out is sentinel and rep["inpainted"] == 0


def test_m1_transcode_cache_lru_and_remux_cap(monkeypatch, tmp_path):
    cache_root = tmp_path / "transcodes"
    cache_root.mkdir()
    svc = transcodes.TranscodeService(FFmpegResolver(tmp_path), cache_root)

    # 写 3 个各 1MB 缓存文件，按 mtime 区分新旧
    f1 = cache_root / "1-a.mp4"
    f2 = cache_root / "2-b.mp4"
    f3 = cache_root / "3-c.mp4"
    for idx, f in enumerate((f1, f2, f3)):
        f.write_bytes(b"0" * (1024 * 1024))
        os.utime(f, (1000 + idx * 100, 1000 + idx * 100))

    monkeypatch.setenv("PEACH_TRANSCODE_CACHE_MAX_MB", "2")
    svc._evict_cache(keep=f3)
    assert not f1.exists()
    assert not f2.exists()
    assert f3.exists()


def test_m1_symlink_allowed_roots(monkeypatch, tmp_path):
    real_root = tmp_path / "media_source"
    views_root = tmp_path / "views" / "lib_a"
    outside = tmp_path / "secret.mp4"
    real_root.mkdir(parents=True)
    views_root.mkdir(parents=True)
    video = real_root / "demo.mp4"
    video.write_bytes(b"mp4")
    outside.write_bytes(b"secret")

    good_link = views_root / "demo.mp4"
    good_link.symlink_to(video)
    bad_link = views_root / "escape.mp4"
    bad_link.symlink_to(outside)

    monkeypatch.setenv("PEACH_SYMLINK_ALLOWED_ROOTS", str(real_root))
    allowed = (views_root.resolve(),)
    assert media.within_allowed_roots(good_link, good_link.resolve(), allowed) == views_root.resolve()
    assert media.within_allowed_roots(bad_link, bad_link.resolve(), allowed) is None


def test_field_owners_stash_import_protection(tmp_path):
    con = _init_peach_db(tmp_path / "ledger.db")
    con.execute("INSERT INTO asset(id,location,path,name,medium) VALUES(1,'local','R:\\a.mp4','a.mp4','video')")
    # 1. stash_import 写入标题
    res = field_owners.write_owned_fields(con, [1], {"catalog_title": "精修标题", "code": "DEMO-001"}, "script:stash_import")
    assert set(res.written) == {"catalog_title", "code"}

    # 2. scan:filename 与 auto:javdb 不能覆盖 script:stash_import
    res_scan = field_owners.write_owned_fields(con, [1], {"catalog_title": "扫描覆盖"}, "scan:filename")
    assert "catalog_title" in res_scan.refused
    assert con.execute("SELECT catalog_title FROM asset WHERE id=1").fetchone()[0] == "精修标题"

    res_auto = field_owners.write_owned_fields(con, [1], {"catalog_title": "自动覆盖"}, "auto:javdb")
    assert "catalog_title" in res_auto.refused

    # 3. user:manual 可以覆盖 script:stash_import，且之后 stash_import 不能再覆盖 user:manual
    res_user = field_owners.write_owned_fields(con, [1], {"catalog_title": "用户手改"}, "user:manual")
    assert "catalog_title" in res_user.written
    res_reimport = field_owners.write_owned_fields(con, [1], {"catalog_title": "再次导入"}, "script:stash_import")
    assert "catalog_title" in res_reimport.refused
    assert con.execute("SELECT catalog_title FROM asset WHERE id=1").fetchone()[0] == "用户手改"
    con.close()


# ── M3 Tests ───────────────────────────────────────────────────────────────

def test_m3_episode_number_sidecar_pairing():
    videos = [
        "[2024][Starlight Quest][01][1080p][CHS&JPN].mkv",
        "[2024][Starlight Quest][02][1080p][CHS&JPN].mkv",
    ]
    matched, pairing = subtitles.pair("星光冒险01-字幕版.zh-tw.ass", videos)
    assert matched == videos[0]
    assert pairing == subtitles.CODE


def test_m3_subtitle_memory_accepts_embedded(tmp_path):
    mem = subtitle_memory.SubtitleMemory(tmp_path, "item:42")
    saved = mem.patch({"selected": "embedded:2", "subtitle_offsets": {"embedded:2": -500}})
    assert saved["selected"] == "embedded:2"
    assert saved["subtitle_offsets"]["embedded:2"] == -500


def test_m3_mkv_embedded_ass_and_font_extraction(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe not installed")

    ass_file = tmp_path / "sample.ass"
    ass_file.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Noto Sans,48,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,20,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.10,0:00:01.90,Default,,0,0,0,,{\\fad(100,100)}你好特效字幕\n",
        encoding="utf-8",
    )
    srt_file = tmp_path / "sample.srt"
    srt_file.write_text("1\n00:00:00,200 --> 00:00:01,800\nEnglish Line\n", encoding="utf-8")
    font_file = tmp_path / "TestFont.ttf"
    # 写入真实 TTF 头字节（SFNT signature），供 ffmpeg 封装成附件流
    font_file.write_bytes(b"\x00\x01\x00\x00" + b"FAKEFONT" * 64)

    mkv_path = tmp_path / "anime_ep01.mkv"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:d=2",
        "-i", str(ass_file),
        "-i", str(srt_file),
        "-map", "0:v:0", "-map", "1:s:0", "-map", "2:s:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:s:0", "ass", "-metadata:s:s:0", "language=chi", "-metadata:s:s:0", "title=简体中文特效",
        "-c:s:1", "srt", "-metadata:s:s:1", "language=eng", "-metadata:s:s:1", "title=English",
        "-attach", str(font_file), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
        "-metadata:s:t:0", "filename=TestFont.ttf",
        str(mkv_path),
    ]
    subprocess.run(cmd, check=True, timeout=30)

    st = mkv_path.stat()
    info = embedded_subtitles.probe_embedded(Path(ffprobe), mkv_path, st)
    assert len(info.subtitles) == 2
    assert info.subtitles[0].fmt == "ass"
    assert info.subtitles[0].language == "zh-Hans"
    assert info.subtitles[1].fmt == "srt"
    assert info.subtitles[1].language == "en"
    assert len(info.fonts) == 1
    assert info.fonts[0].filename == "TestFont.ttf"

    cache_root = tmp_path / "cache"
    raw_bytes, fmt = embedded_subtitles.read_embedded_subtitle(
        Path(ffmpeg), cache_root, mkv_path, st, info, info.subtitles[0].stream_index,
    )
    assert fmt == "ass" and raw_bytes is not None
    decoded = subtitles.decode(raw_bytes)
    assert "{\\fad(100,100)}你好特效字幕" in decoded

    extracted_font, mime = embedded_subtitles.embedded_font_file(
        Path(ffmpeg), cache_root, mkv_path, st, info, info.fonts[0].safe_name,
    )
    assert extracted_font is not None and extracted_font.is_file()
    assert mime == "font/ttf"
    assert extracted_font.read_bytes() == font_file.read_bytes()

    # 路径穿越必须拒绝
    bad_font, _ = embedded_subtitles.embedded_font_file(
        Path(ffmpeg), cache_root, mkv_path, st, info, "../sample.ass",
    )
    assert bad_font is None


# ── M4A Tests ──────────────────────────────────────────────────────────────

def test_m4a_fansub_parser_and_exclusions(monkeypatch, tmp_path):
    monkeypatch.setenv("PEACH_ANIME_EXCLUDED_DIRS", "ova_singles,shorts_pack")

    # 1. 多季命名目录 + SPs
    s1 = anime_series.parse_anime_episode(r"R:\views\series\[SubGroup] Star Saga\Season 1\[SubGroup] Star Saga [01][Ma10p_1080p][x265_flac].mkv")
    s2 = anime_series.parse_anime_episode(r"R:\views\series\[SubGroup] Star Saga\2nd Season\[SubGroup] Star Saga [03][Ma10p_1080p].mkv")
    s3 = anime_series.parse_anime_episode(r"R:\views\series\[SubGroup] Star Saga\3rd Season\[SubGroup] Star Saga [05][Ma10p_1080p].mkv")
    s4 = anime_series.parse_anime_episode(r"R:\views\series\[SubGroup] Star Saga\Final Season\[SubGroup] Star Saga [02][Ma10p_1080p].mkv")
    sp = anime_series.parse_anime_episode(r"R:\views\series\[SubGroup] Star Saga\Season 2\SPs\[SubGroup] Star Saga [NCOP01].mkv")
    assert s1 and s2 and s3 and s4 and sp
    assert {s1.series_key, s2.series_key, s3.series_key, s4.series_key, sp.series_key} == {s1.series_key}
    assert (s1.season_number, s1.episode_number) == (1, 1.0)
    assert (s2.season_number, s2.episode_number) == (2, 3.0)
    assert (s3.season_number, s3.episode_number) == (3, 5.0)
    assert (s4.season_number, s4.episode_number) == (4, 2.0)
    assert sp.season_number == 0 and sp.episode_kind == "ncop"

    # 2. 数字季目录 + Extra/BD Menu
    d1 = anime_series.parse_anime_episode(r"R:\views\series\[GroupB] Sky Chronicle\1\[GroupB] Sky Chronicle - 01 (BDRip 1920x1080 x264 FLAC).mkv")
    d3 = anime_series.parse_anime_episode(r"R:\views\series\[GroupB] Sky Chronicle\3\[GroupB] Sky Chronicle - 12 (BDRip).mkv")
    d_menu = anime_series.parse_anime_episode(r"R:\views\series\[GroupB] Sky Chronicle\1\Extra\BD Menu\[GroupB] Sky Chronicle - BD Menu 01.mkv")
    assert d1 and d3 and d_menu
    assert d1.series_key == d3.series_key == d_menu.series_key
    assert (d1.season_number, d1.episode_number) == (1, 1.0)
    assert (d3.season_number, d3.episode_number) == (3, 12.0)
    assert d_menu.season_number == 0

    # 3. BDRemux S01E01 + SP/S00E01
    hx1 = anime_series.parse_anime_episode(r"R:\views\series\[BDRemux] Orbit Runner\Orbit Runner S01E01.mkv")
    hx_sp = anime_series.parse_anime_episode(r"R:\views\series\[BDRemux] Orbit Runner\SP\Orbit Runner S00E01.mkv")
    assert hx1 and hx_sp and hx1.series_key == hx_sp.series_key
    assert (hx1.season_number, hx1.episode_number) == (1, 1.0)
    assert (hx_sp.season_number, hx_sp.episode_number) == (0, 1.0)

    # 4. tvshow.nfo + episodedetails NFO 权威解析
    show_dir = tmp_path / "晨跑俱乐部 (2024)"
    s1_dir = show_dir / "Season 1"
    s1_dir.mkdir(parents=True)
    (show_dir / "tvshow.nfo").write_text(
        "<tvshow><title>晨跑俱乐部</title><originaltitle>Morning Run Club</originaltitle>"
        "<namedseason number='1'>第一季</namedseason></tvshow>",
        encoding="utf-8",
    )
    ep_mkv = s1_dir / "晨跑俱乐部 - S01E01.mkv"
    ep_mkv.write_bytes(b"mkv")
    ep_mkv.with_suffix(".nfo").write_text(
        "<episodedetails><title>第一天的起跑线</title><season>1</season><episode>1</episode></episodedetails>",
        encoding="utf-8",
    )
    parsed_nfo = anime_series.parse_anime_episode(str(ep_mkv), ep_mkv)
    assert parsed_nfo is not None
    assert parsed_nfo.source == "nfo"
    assert parsed_nfo.series_title == "晨跑俱乐部"
    assert parsed_nfo.season_title == "第一季"
    assert parsed_nfo.episode_title == "第一天的起跑线"

    # 5. 同番剧根下各季独立 tvshow.nfo 合并为同一部多季番组
    root = tmp_path / "views" / "series" / "[SubGroup] Star Saga"
    dir_s1 = root / "Season 1 [Ma10p_1080p]"
    dir_s2 = root / "Season 2 [Ma10p_1080p]"
    dir_oad = root / "OADs"
    for d in (dir_s1, dir_s2, dir_oad):
        d.mkdir(parents=True)
        (d / "tvshow.nfo").write_text("<tvshow><title>星辰物语</title></tvshow>", encoding="utf-8")
    f_s1 = dir_s1 / "[SubGroup] Star Saga [01].mkv"
    f_s2 = dir_s2 / "[SubGroup] Star Saga [01].mkv"
    f_oad = dir_oad / "[SubGroup] Star Saga [OAD01].mkv"
    for f in (f_s1, f_s2, f_oad):
        f.write_bytes(b"mkv")
    p_s1 = anime_series.parse_anime_episode(str(f_s1), f_s1)
    p_s2 = anime_series.parse_anime_episode(str(f_s2), f_s2)
    p_oad = anime_series.parse_anime_episode(str(f_oad), f_oad)
    assert p_s1 and p_s2 and p_oad
    assert p_s1.series_key == p_s2.series_key == p_oad.series_key
    assert p_s1.series_title == "星辰物语"
    assert (p_s1.season_number, p_s2.season_number, p_oad.season_number) == (1, 2, 0)

    # 6. 压制组中括号标题清洗
    kf = anime_series.parse_anime_episode(
        r"R:\views\series\[2024][Starlight Quest][BDRIP][1080P][1-12Fin+SP]\[Starlight][01].mkv"
    )
    hx_clean = anime_series.parse_anime_episode(
        r"R:\views\series\[BDRemux] Orbit Runner [JP][Group@Site]\Orbit Runner S01E01.mkv"
    )
    assert kf and kf.series_title == "Starlight Quest"
    assert hx_clean and hx_clean.series_title == "Orbit Runner"

    # 7. 排除项：自定义排除目录与剪辑合集
    assert anime_series.parse_anime_episode(r"R:\views\anime\ova_singles\2024\SingleA\SingleA.mkv") is None
    assert anime_series.parse_anime_episode(r"R:\views\anime\shorts_pack\creatorA\pack_01.mp4") is None
    assert anime_series.parse_anime_episode(r"R:\views\series\【合集】精选片段剪辑收藏版\001.mp4") is None

    # 8. 自定义子季命名规则文件（PEACH_ANIME_SUBSEASONS_FILE）
    subseasons_file = tmp_path / "subseasons.json"
    subseasons_file.write_text(
        json.dumps([
            ["star saga chapter ii", 2, "第 2 季 · Chapter II"],
            ["star saga", 1, "第 1 季 · Chapter I"],
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("PEACH_ANIME_SUBSEASONS_FILE", str(subseasons_file))
    c1 = anime_series.parse_anime_episode(r"R:\views\series\Star Saga\Star Saga [1080p]\Star Saga [01].mkv")
    c2 = anime_series.parse_anime_episode(r"R:\views\series\Star Saga\Star Saga Chapter II [1080p]\Star Saga Chapter II [01].mkv")
    assert c1 and c2 and c1.series_key == c2.series_key
    assert (c1.season_number, c1.season_title) == (1, "第 1 季 · Chapter I")
    assert (c2.season_number, c2.season_title) == (2, "第 2 季 · Chapter II")


def test_m4a_sync_and_next_episode_skips_sp(monkeypatch, tmp_path):
    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(
        json.dumps({"Sky Chronicle": ["天空编年史", "SkyChronicle"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("PEACH_ANIME_ALIASES_FILE", str(aliases_file))

    con = _init_peach_db(tmp_path / "ledger.db")
    paths = [
        (10, r"R:\views\series\[GroupB] Sky Chronicle\1\Sky - 01.mkv", 1440.0, 1, 1400.0, 0.97),
        (11, r"R:\views\series\[GroupB] Sky Chronicle\1\Sky - 02.mkv", 1440.0, 0, 0.0, None),
        (12, r"R:\views\series\[GroupB] Sky Chronicle\2\Sky S2 - 01.mkv", 1440.0, 0, 0.0, None),
        (13, r"R:\views\series\[GroupB] Sky Chronicle\1\Extra\BD Menu\Menu 01.mkv", 30.0, 0, 0.0, None),
    ]
    for aid, path, dur, pc, ps, lr in paths:
        con.execute(
            "INSERT INTO asset(id,location,path,name,medium,duration,play_count,play_seconds,leave_ratio) "
            "VALUES(?, 'local', ?, ?, 'video', ?, ?, ?, ?)",
            (aid, path, Path(path.replace("\\", "/")).name, dur, pc, ps, lr),
        )
    con.commit()

    summary = anime_series.sync_anime_episodes(con)
    assert summary == {"episodes": 4, "series": 1}

    # 看完 S1E02 后下一集应自动跨入 S2E01，而不是跳进 30 秒 BD Menu
    ep11 = anime_series.episodes_for_asset(con, 11)
    assert ep11["is_series"] is True
    assert ep11["watched_count"] == 1
    assert ep11["main_episodes"] == 3
    assert [s["season_number"] for s in ep11["seasons"]] == [1, 2, 0]
    assert ep11["next_episode"]["asset_id"] == 12
    assert ep11["next_up"]["asset_id"] == 11

    # S2E01 是正片最后一集，不再自动跳进 Season 0
    ep12 = anime_series.episodes_for_asset(con, 12)
    assert ep12["next_episode"] is None

    # 嵌套在 S1 下的特典带 S1 前缀区分，不重名
    sp_group = [s for s in ep11["seasons"] if s["season_number"] == 0][0]
    assert sp_group["episodes"][0]["label"].startswith("S1·")

    # 番剧实体与自定义别名已写入 entity_alias + asset_entity（自动进入 FTS5 asset_search）
    aliases = {
        r[0] for r in con.execute(
            "SELECT ea.alias FROM entity e JOIN entity_alias ea ON ea.entity_id=e.id WHERE e.kind='series'"
        )
    }
    assert "天空编年史" in aliases
    fts_hits = {
        r[0] for r in con.execute(
            "SELECT asset_id FROM asset_search WHERE asset_search MATCH '\"天空编年史\"'"
        )
    }
    assert {10, 11, 12, 13} <= fts_hits

    # list_anime_series 返回封面资产 ID 与续播进度
    series_list = anime_series.list_anime_series(con)
    assert len(series_list) == 1
    assert series_list[0]["watched_count"] == 1
    assert series_list[0]["next_up_asset_id"] == 11
    assert series_list[0]["poster_asset_id"] == 10
    con.close()


def test_iter2_sw_decode_720p_cap_and_nas_mode(monkeypatch, tmp_path):
    from peach import nas_mode, segments

    monkeypatch.setenv("PEACH_VAAPI_DECODE_CODECS", "h264")
    monkeypatch.setenv("PEACH_VAAPI_NO_10BIT", "1")
    monkeypatch.setenv("PEACH_SW_DECODE_MAX_HEIGHT", "720")
    monkeypatch.setenv("PEACH_VAAPI_FAST_SW_DECODE", "1")
    monkeypatch.setenv("PEACH_LOCAL_ONLY_UI", "1")

    assert nas_mode.local_only_ui() is True
    assert nas_mode.upgrade_repairs_disabled() is True
    assert nas_mode.sw_decode_max_height() == 720

    svc = segments.HlsSegmentService(FFmpegResolver(tmp_path), tmp_path / "hls", prefer_hardware=True)
    # 10-bit HEVC 软解自动收敛 720p；8-bit H.264 保留原画 (0)
    assert svc._effective_max_height(True, "hevc", "yuv420p10le") == 720
    assert svc._effective_max_height(True, "h264", "yuv420p10le") == 720
    assert svc._effective_max_height(True, "h264", "yuv420p") == 0

    enc = hardware_transcode.HardwareEncoder("vaapi", "/dev/dri/renderD128")
    att = enc.attempts("hevc", max_height=720, pix_fmt="yuv420p10le")[0]
    assert att.name == "vaapi-encode"
    assert "-threads" in att.before_input and "0" in att.before_input
    assert "fast_bilinear" in " ".join(att.output)


def test_iter2_subtitle_ass_priority_and_distinct_labels():
    from peach import web_subtitle_tracks

    assert web_subtitle_tracks._with_format_badge("简体中文", "ass") == "简体中文 (ASS)"
    assert web_subtitle_tracks._with_format_badge("简体中文 · SC (ASS)", "ass") == "简体中文 · SC (ASS)"
    assert web_subtitle_tracks._track_lang_rank("zh-Hans") < web_subtitle_tracks._track_lang_rank("zh-Hant")


# ── Stash Import Tests ─────────────────────────────────────────────────────

def test_m2_stash_import_idempotent_and_lossless(tmp_path):
    mod = _load_script("import_from_stash.py")
    src_root = tmp_path / "media_source"
    vid = src_root / "library/PerformerA/DEMO-001.mp4"
    vid.parent.mkdir(parents=True)
    vid.write_bytes(b"0" * 1024)

    # 构造 Stash SQLite + blob
    stash_db = tmp_path / "stash.sqlite"
    blobs = tmp_path / "blobs"
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
    md5 = hashlib.md5(jpeg_bytes).hexdigest()
    blob_file = blobs / md5[:2] / md5[2:4] / md5
    blob_file.parent.mkdir(parents=True)
    blob_file.write_bytes(jpeg_bytes)

    scon = sqlite3.connect(stash_db)
    scon.executescript(f"""
        CREATE TABLE performers(id INTEGER PRIMARY KEY, name TEXT, gender TEXT, country TEXT, image_blob TEXT);
        CREATE TABLE performer_aliases(performer_id INTEGER, alias TEXT);
        CREATE TABLE studios(id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER);
        CREATE TABLE studio_aliases(studio_id INTEGER, alias TEXT);
        CREATE TABLE tags(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE tag_aliases(tag_id INTEGER, alias TEXT);
        CREATE TABLE folders(id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE files(id INTEGER PRIMARY KEY, parent_folder_id INTEGER, basename TEXT, size INTEGER);
        CREATE TABLE video_files(file_id INTEGER PRIMARY KEY, duration REAL, width INTEGER, height INTEGER,
                                 video_codec TEXT, audio_codec TEXT, frame_rate REAL);
        CREATE TABLE scenes(id INTEGER PRIMARY KEY, title TEXT, code TEXT, date TEXT, studio_id INTEGER,
                            rating INTEGER, o_counter INTEGER, play_count INTEGER, play_duration REAL, resume_time REAL, cover_blob TEXT);
        CREATE TABLE scenes_files(scene_id INTEGER, file_id INTEGER, "primary" INTEGER);
        CREATE TABLE performers_scenes(performer_id INTEGER, scene_id INTEGER);
        CREATE TABLE scenes_tags(scene_id INTEGER, tag_id INTEGER);
        CREATE TABLE scenes_view_dates(scene_id INTEGER, view_date TEXT);

        INSERT INTO performers VALUES(1, 'Performer Alpha', 'FEMALE', 'JP', '{md5}');
        INSERT INTO performer_aliases VALUES(1, 'Performer Alpha Alt');
        INSERT INTO studios VALUES(10, 'Example Studio', NULL);
        INSERT INTO studios VALUES(11, 'Example SubLabel', 10);
        INSERT INTO studio_aliases VALUES(10, 'ExampleStudioJP');
        INSERT INTO tags VALUES(100, '中文字幕');
        INSERT INTO tag_aliases VALUES(100, 'CHS');
        INSERT INTO folders VALUES(1, '/data/library/PerformerA');
        INSERT INTO files VALUES(1, 1, 'DEMO-001.mp4', 1024);
        INSERT INTO video_files VALUES(1, 7200.5, 1920, 1080, 'h264', 'aac', 29.97);
        INSERT INTO scenes VALUES(50, '精修作品标题', 'DEMO-001', '2024-03-19', 11, 80, 2, 3, 900.0, 300.0, '{md5}');
        INSERT INTO scenes_files VALUES(50, 1, 1);
        INSERT INTO performers_scenes VALUES(1, 50);
        INSERT INTO scenes_tags VALUES(50, 100);
        INSERT INTO scenes_view_dates VALUES(50, '2026-10-01T12:00:00Z');
    """)
    scon.commit()
    scon.close()

    # 构造 Peach DB
    peach_db = tmp_path / "ledger.db"
    avatars = tmp_path / "avatars"
    pcon = _init_peach_db(peach_db)
    pcon.execute(
        "INSERT INTO asset(id,location,path,name,medium,size) VALUES(1,'local',?,'DEMO-001.mp4','video',1024)",
        (str(vid),),
    )
    pcon.commit()
    pcon.close()

    r1 = mod.import_from_stash(stash_db, blobs, peach_db, avatars, src_root)
    assert r1["scenes_matched"] == 1
    assert r1["avatars_imported"] == 1
    assert r1["posters_imported"] == 1
    assert r1["covers_imported"] == 1
    assert r1["studio_parents_linked"] == 1
    assert r1["tech_specs_backfilled"] == 1

    from peach import artifact_rules, upgrade_rules
    poster_file = tmp_path / "posters" / "1_4.jpg"
    assert poster_file.read_bytes() == jpeg_bytes
    assert artifact_rules.current(poster_file, upgrade_rules.LOCAL_POSTERS, source_required=True)
    assert (tmp_path / "covers" / "DEMO-001.jpg").read_bytes() == jpeg_bytes

    pcon = sqlite3.connect(peach_db)
    row = pcon.execute(
        "SELECT catalog_title,code,studio,rating,o_count,play_count,stash_scene_id,field_owners,duration,width,height,vcodec "
        "FROM asset WHERE id=1"
    ).fetchone()
    assert row[:7] == ("精修作品标题", "DEMO-001", "Example SubLabel", 80, 2, 3, 50)
    assert json.loads(row[7])["catalog_title"] == "script:stash_import"
    assert row[8:12] == (7200.5, 1920, 1080, "h264")
    perf_id = pcon.execute("SELECT id FROM entity WHERE kind='performer' AND canonical_name='Performer Alpha'").fetchone()[0]
    assert (avatars / f"performer-{perf_id}.img").read_bytes() == jpeg_bytes
    assert (avatars / f"performer-{perf_id}.img.ct").read_text(encoding="utf-8").strip() == "image/jpeg"
    assert pcon.execute("SELECT COUNT(*) FROM asset_tag WHERE asset_id=1 AND tag='中文字幕'").fetchone()[0] == 1
    tag_eid = pcon.execute("SELECT id FROM entity WHERE kind='tag' AND canonical_name='中文字幕'").fetchone()[0]
    assert pcon.execute("SELECT COUNT(*) FROM asset_entity WHERE asset_id=1 AND entity_id=? AND role='tag'", (tag_eid,)).fetchone()[0] == 1
    pcon.close()

    # 第二次执行幂等，不重复建实体/不重写头像与海报
    r2 = mod.import_from_stash(stash_db, blobs, peach_db, avatars, src_root)
    assert r2["performers_created"] == 0
    assert r2["avatars_imported"] == 0
    assert r2["avatars_skipped_existing"] == 1
    assert r2["posters_imported"] == 0
    assert r2["posters_skipped_existing"] == 1

    # 模拟规范名变更后重跑导入，严禁产生重复实体
    pcon = sqlite3.connect(peach_db)
    pcon.execute(
        "UPDATE entity SET canonical_name='Performer Alpha Alt', normalized_name='performer alpha alt' WHERE kind='performer' AND id=?",
        (perf_id,),
    )
    pcon.commit()
    pcon.close()
    r3 = mod.import_from_stash(stash_db, blobs, peach_db, avatars, src_root)
    assert r3["performers_created"] == 0
    pcon = sqlite3.connect(peach_db)
    assert pcon.execute("SELECT COUNT(*) FROM entity WHERE kind='performer'").fetchone()[0] == 1

    # 验证 dedupe_stash_entities 安全合并去重 + 清理孤立头像
    cur = pcon.execute(
        "INSERT INTO entity(kind, canonical_name, normalized_name, metadata_json, created_at, updated_at) "
        "VALUES('performer','Performer Alpha','performer alpha',?, '2026-12-28T19:22:15Z', '2026-12-28T19:22:15Z')",
        (json.dumps({"stash_performer_id": 1}),),
    )
    dup_id = int(cur.lastrowid)
    pcon.execute(
        "INSERT OR IGNORE INTO asset_entity(asset_id, entity_id, role, source, confidence) VALUES(1, ?, 'performer', 'script:stash_import', 1.0)",
        (dup_id,),
    )
    pcon.commit()
    pcon.close()
    (avatars / f"performer-{dup_id}.img").write_bytes(jpeg_bytes)
    (avatars / f"performer-{dup_id}.img.ct").write_text("image/jpeg", encoding="utf-8")

    dedupe_rep = mod.dedupe_stash_entities(peach_db, avatars)
    assert dedupe_rep["duplicate_groups"] == 1
    assert dedupe_rep["entities_removed"] == 1
    assert dedupe_rep["avatars_removed"] == 1
    assert not (avatars / f"performer-{dup_id}.img").exists()
    assert (avatars / f"performer-{perf_id}.img").is_file()
    pcon = sqlite3.connect(peach_db)
    assert pcon.execute("SELECT COUNT(*) FROM entity WHERE kind='performer'").fetchone()[0] == 1
    assert pcon.execute("SELECT COUNT(*) FROM asset_entity WHERE asset_id=1 AND role='performer'").fetchone()[0] == 1
    pcon.close()


def test_anime_series_unnumbered_episodes_get_sequential_labels(tmp_path):
    con = _init_peach_db(tmp_path / "ledger_unnum.db")
    for aid, name in ((1, "示例剧集 第一话.mp4"), (2, "示例剧集 第二话.mp4")):
        con.execute(
            "INSERT INTO asset(id,location,path,name,medium,duration) VALUES(?, 'local', ?, ?, 'video', 1800.0)",
            (aid, rf"R:\views\series\示例剧集\{name}", name),
        )
    con.commit()
    anime_series.sync_anime_episodes(con)
    eps = anime_series.episodes_for_asset(con, 1)
    assert eps["is_series"] is True
    labels = [e["label"] for e in eps["seasons"][0]["episodes"]]
    assert labels == ["E01", "E02"]
    series = anime_series.list_anime_series(con)
    assert series[0]["next_up_label"] == "S01E01"


def test_j1900_fast_sw_decode_and_hls_concurrency(monkeypatch, tmp_path):
    from peach import hardware_transcode, segments
    from peach.ffmpeg import FFmpegResolver

    monkeypatch.setenv("PEACH_VAAPI_DECODE_CODECS", "h264")
    monkeypatch.setenv("PEACH_VAAPI_FAST_SW_DECODE", "1")
    monkeypatch.setenv("PEACH_HLS_MAX_CONCURRENT", "1")

    encoder = hardware_transcode.HardwareEncoder("vaapi", "/dev/dri/renderD128")
    # 探测帧 codec="" 不加 -skip_loop_filter，避免 lavfi 合成输入失败
    probe_attempts = encoder.attempts("")
    assert "-skip_loop_filter" not in probe_attempts[-1].before_input

    # 真实 10-bit HEVC 走 fast_sw_decode：启用 -skip_loop_filter all -flags2 fast + -qp 26 -bf 0
    hevc_attempts = encoder.attempts("hevc", 720, pix_fmt="yuv420p10le")
    assert len(hevc_attempts) == 1
    assert hevc_attempts[0].name == "vaapi-encode"
    assert "-skip_loop_filter" in hevc_attempts[0].before_input
    assert "all" in hevc_attempts[0].before_input
    assert "-flags2" in hevc_attempts[0].before_input
    assert "-qp" in hevc_attempts[0].output and "26" in hevc_attempts[0].output
    assert "-bf" in hevc_attempts[0].output and "0" in hevc_attempts[0].output
    assert "flags=fast_bilinear" in hevc_attempts[0].output[1]

    svc = segments.HlsSegmentService(FFmpegResolver(tmp_path), tmp_path)
    assert svc._limit == 1


def test_proxy_https_cookie_and_logout_revocation(tmp_path: Path, monkeypatch) -> None:
    """PEACH_TRUST_PROXY_PROTO=1 下反代 HTTPS 签发 Secure Cookie 且 /logout 立即撤销旧会话。"""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from peach import access, routes_auth

    secrets_dir = tmp_path / "secrets"
    access_path = secrets_dir / "access.json"
    access.save(access_path, "StrongPass#2026!")

    class _Settings:
        token = "internal-api-token-for-test"
        access_path = secrets_dir / "access.json"

    app = FastAPI()
    app.state.settings = _Settings()
    app.include_router(routes_auth.router)

    @app.get("/api/ping")
    def _ping(args=Depends(routes_auth.require_auth)):
        return {"ok": True}

    monkeypatch.setenv("PEACH_TRUST_PROXY_PROTO", "1")
    client = TestClient(app, base_url="http://peach.example.com")

    # 1. 未登录直接 401
    assert client.get("/api/ping").status_code == 401

    # 2. 经反代 HTTPS Origin 登录应通过 CSRF 校验并签发 Secure + HttpOnly Cookie
    r_login = client.post(
        "/login",
        data={"token": "StrongPass#2026!", "next": "/", "days": "30"},
        headers={
            "Origin": "https://peach.example.com",
            "X-Forwarded-Proto": "https",
            "Accept": "text/html",
        },
        follow_redirects=False,
    )
    assert r_login.status_code == 303
    set_cookie = r_login.headers.get("set-cookie", "")
    assert "peach_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Secure" in set_cookie

    session_val = client.cookies.get(access.COOKIE)
    assert session_val
    # Secure Cookie 在 httpx http:// 客户端不会自动附带（RFC 6265 预期行为），模拟反代转发该 Cookie
    assert client.get("/api/ping", cookies={access.COOKIE: session_val}).status_code == 200

    # 3. /logout 撤销当前会话并清除 Cookie；重放旧 Cookie 必须被拒绝
    r_out = client.post(
        "/logout",
        cookies={access.COOKIE: session_val},
        headers={"Origin": "https://peach.example.com", "X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    assert r_out.status_code == 204
    assert client.get("/api/ping", cookies={access.COOKIE: session_val}).status_code == 401


def test_allow_direct_no_ctts_and_fast_mp4_profile_and_profile_cache(tmp_path: Path, monkeypatch) -> None:
    """PEACH_ALLOW_DIRECT_NO_CTTS=1 放行缺 ctts 的 H.264 MP4；fast_mp4_profile 免起 ffprobe 并落盘 SQLite 缓存。"""
    from peach import mp4index, nas_mode

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")

    mp4_path = tmp_path / "sample_h264_aac.mp4"
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=160x120:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(mp4_path),
    ], check=True, timeout=30)

    monkeypatch.setenv("PEACH_ALLOW_DIRECT_NO_CTTS", "1")
    assert nas_mode.allow_direct_no_ctts() is True

    fast = mp4index.fast_mp4_profile(mp4_path, need_ctts_check=False)
    assert fast is not None
    vcodec, pix_fmt, acodec, dur, dot, tag = fast
    assert vcodec == "h264"
    assert pix_fmt == "yuv420p"
    assert acodec == "aac"
    assert dur > 0
    assert dot is False
    assert tag in ("avc1", "avc3")

    # TranscodeService 走 fast_mp4_profile 不触发 ffprobe，且写入持久化 SQLite 缓存
    svc = transcodes.TranscodeService(FFmpegResolver(tmp_path), tmp_path / "cache", prefer_hardware=False)
    called_ffprobe = {"n": 0}
    orig_exec = svc._execute

    def spy_exec(cmd, **kw):
        if "ffprobe" in str(cmd[0]):
            called_ffprobe["n"] += 1
        return orig_exec(cmd, **kw)

    monkeypatch.setattr(svc, "_execute", spy_exec)
    assert svc.requires_conversion(mp4_path) is False
    assert called_ffprobe["n"] == 0
    assert svc._profile_db_path.is_file()

    # 新实例重启后可直接命中磁盘缓存
    svc2 = transcodes.TranscodeService(FFmpegResolver(tmp_path), tmp_path / "cache", prefer_hardware=False)
    st = mp4_path.stat()
    disk_prof = svc2._load_disk_profile((str(mp4_path), st.st_size, st.st_mtime_ns))
    assert disk_prof is not None and disk_prof.video_codec == "h264" and disk_prof.audio_codec == "aac"


def test_unseekable_audio_sequential_hls_and_far_seek_commands(tmp_path: Path, monkeypatch) -> None:
    """RealAudio cook 等交织音轨路由到 v4-seq 缓存、连续顺序 HLS 命令及双输入 atrim 远跳兜底。"""
    from peach import segments

    monkeypatch.setenv("PEACH_VAAPI_FAST_SW_DECODE", "1")
    src = tmp_path / "retro_anime.mkv"
    src.write_bytes(b"fake-mkv")
    svc = segments.HlsSegmentService(FFmpegResolver(tmp_path), tmp_path / "hls", prefer_hardware=False)

    assert svc._needs_sequential_audio(src, "cook") is True
    assert svc._needs_sequential_audio(src, "aac") is False
    assert svc._needs_sequential_audio(tmp_path / "old.rmvb", "") is True

    p_seq = svc.cached_path(src, 42, 12, transcode=True, max_height=720, sequential_audio=True)
    assert "-h264-v4-seq-720p" in str(p_seq)

    cmd = svc._sequential_hls_command(Path("ffmpeg"), src, p_seq.parent, "rv40", 720, "yuv420p")
    assert "-ss" not in cmd
    assert "-f" in cmd and "hls" in cmd
    assert "temp_file" in cmd
    assert "-aac_coder" in cmd and "fast" in cmd
    assert "-skip_loop_filter" not in cmd and "-flags2" not in cmd

    far_attempts = svc._accurate_audio_attempts(Path("ffmpeg"), src, 72.0, 6.0, "rv40", 720, "yuv420p")
    far_cmd = far_attempts[0][1](tmp_path / "out.ts")
    assert far_cmd.count("-i") == 2
    assert any("atrim=start=72.000:duration=6.000" in tok for tok in far_cmd)
    assert "-aac_coder" in far_cmd and "fast" in far_cmd
    assert "-skip_loop_filter" not in far_cmd and "-flags2" not in far_cmd
