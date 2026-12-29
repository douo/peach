"""NAS 单机离线/低功耗（J1900）运行模式与性能辅助开关。"""
from __future__ import annotations

import os
import sqlite3

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def local_only_ui() -> bool:
    """启用离线纯本地精简界面：隐藏 AI 助手/关注/在线 JAV/反馈浮窗/amane 告警，侧栏直出多库与番组。"""
    return _env_flag("PEACH_LOCAL_ONLY_UI", False)


def trust_proxy_proto() -> bool:
    """仅当服务只监听回环（如 127.0.0.1）并位于受信任 nginx TLS 反代之后时开启，读取 X-Forwarded-Proto。"""
    return _env_flag("PEACH_TRUST_PROXY_PROTO", False)


def scope_is_https(scope) -> bool:
    """判断当前请求在客户端视角下是否为 HTTPS（直连 TLS 或受信任反代 X-Forwarded-Proto: https）。"""
    if (scope.get("scheme") or "").lower() == "https":
        return True
    if not trust_proxy_proto():
        return False
    for raw_name, raw_val in scope.get("headers") or ():
        if raw_name.lower() == b"x-forwarded-proto":
            proto = raw_val.decode("latin-1", "ignore").split(",")[0].strip().lower()
            return proto == "https"
    return False


def request_is_https(request) -> bool:
    """FastAPI Request 版 HTTPS 判定。"""
    if getattr(request.url, "scheme", "").lower() == "https":
        return True
    if not trust_proxy_proto():
        return False
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def upgrade_repairs_disabled() -> bool:
    """禁用后台 upgrade-library / UpgradeRepairs 持续扫描循环（在低功耗 J1900 上防 CPU 占满与缓存反复失效）。"""
    raw = os.environ.get("PEACH_DISABLE_UPGRADE_REPAIRS", "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return local_only_ui()


def sw_decode_max_height() -> int:
    """当视频无法走硬件解码（如 J1900 软解 10-bit HEVC / Hi10P）时的自动转码画质上限（0 为不限）。"""
    raw = os.environ.get("PEACH_SW_DECODE_MAX_HEIGHT", "").strip()
    if raw:
        try:
            val = int(raw)
            return val if val in (480, 720, 1080) else 0
        except ValueError:
            return 0
    return 0


def vaapi_fast_sw_decode() -> bool:
    """J1900 等无 AVX 低功耗 CPU 软解高码率/10-bit HEVC 时启用极速解码与无 B 帧 QP 编码，确保实时播放。"""
    return _env_flag("PEACH_VAAPI_FAST_SW_DECODE", False)


def allow_direct_no_ctts() -> bool:
    """允许缺 ctts 表的标准 H.264/HEVC MP4 直接走 HTTP Range 播放，避免低功耗 NAS 被迫整片重编码。"""
    return _env_flag("PEACH_ALLOW_DIRECT_NO_CTTS", False)


def disable_external_timeline() -> bool:
    """跳过视频源目录的外部时间轴边车扫描（.bif/.vtt），减少详情页打开时的冷盘目录读取延迟。"""
    raw = os.environ.get("PEACH_DISABLE_EXTERNAL_TIMELINE", "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return local_only_ui()


def hls_max_concurrent() -> int:
    """HLS 分片最大并发转码进程数；0 表示按 CPU 核数自动决定，低功耗 NAS 可设为 1 避免多路抢核。"""
    raw = os.environ.get("PEACH_HLS_MAX_CONCURRENT", "").strip()
    if raw:
        try:
            val = int(raw)
            return val if val > 0 else 0
        except ValueError:
            return 0
    return 0


_PERF_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_asset_video_active ON asset(medium, disposal, location, id)",
    "CREATE INDEX IF NOT EXISTS idx_asset_video_normpath ON asset(medium, location, replace(path, '/', char(92)) COLLATE NOCASE, disposal)",
    "CREATE INDEX IF NOT EXISTS idx_asset_entity_entity_asset ON asset_entity(entity_id, asset_id)",
    "CREATE INDEX IF NOT EXISTS idx_asset_entity_asset_entity ON asset_entity(asset_id, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_asset_tag_asset_tag ON asset_tag(asset_id, tag)",
    "CREATE INDEX IF NOT EXISTS idx_asset_tag_tag_asset ON asset_tag(tag, asset_id)",
)


def ensure_perf_indexes(connection: sqlite3.Connection) -> None:
    """幂等补充查询热路径复合索引，不侵入上游 schema 迁移链。"""
    try:
        for ddl in _PERF_INDEXES:
            connection.execute(ddl)
        connection.commit()
    except sqlite3.OperationalError:
        pass
