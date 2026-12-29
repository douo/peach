# syntax=docker/dockerfile:1
# Peach NAS J1900 专用镜像：
# - 彻底剥离 --extra vision (OpenCV)、ocr-runtime (ONNX Runtime) 及 8 个 ONNX 模型（无 AVX/AVX2 零 SIGILL 风险，镜像大幅瘦身）
# - 注入 Debian Trixie 官方 i965-va-driver（适配 Intel Gen7 Bay Trail J1900）并默认 LIBVA_DRIVER_NAME=i965
# - 跳过 10-bit 及非 H.264 的无效 VA-API 硬解试错，启用转码/换封装/字幕缓存容量上限保护 /var SSD
FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM python:3.15.2-slim-trixie AS python-base

FROM python-base AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md LICENSE setup.py MANIFEST.in ./
COPY src ./src
COPY migrations ./migrations
COPY web ./web
COPY resources ./resources
COPY tools/amane-bridge ./tools/amane-bridge
COPY scripts/write_reporting_config.py ./scripts/
COPY scripts/locales ./scripts/locales
# 不安装 --extra vision（不装 opencv / numpy）、不装 ocr-runtime / onnxruntime
RUN uv sync --locked --no-dev --no-editable
ARG PEACH_SENTRY_DSN="" PEACH_LIBRARY_SENTRY_DSN="" PEACH_REQUIRE_REPORTING=""
ARG POSTHOG_PROJECT_TOKEN="" POSTHOG_HOST=""
RUN target="$(.venv/bin/python -c 'import pathlib, peach; print(pathlib.Path(peach.__file__).parent / "_resources" / "sentry.json")')" \
    && .venv/bin/python scripts/write_reporting_config.py --output "$target" ${PEACH_REQUIRE_REPORTING:+--require}

FROM python-base
LABEL org.opencontainers.image.title="Peach NAS J1900" \
      org.opencontainers.image.source="https://github.com/peach-mitao/peach" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"
# Intel Gen7 (Bay Trail J1900) 仅支持 i965 VA-API 驱动；不拉取 intel-media-va-driver (iHD) 与 ONNX 模型
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg openssl ca-certificates i965-va-driver mesa-va-drivers vainfo \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 peach && useradd --uid 1000 --gid 1000 --create-home peach \
    && mkdir -p /data /update /views && chown peach:peach /data /update
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/tools/amane-bridge /app/tools/amane-bridge

ENV PATH="/app/.venv/bin:$PATH" \
    PEACH_DATA_ROOT=/data \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONUTF8=1 \
    PEACH_DISTRIBUTION=docker \
    PEACH_UPDATE_DIR=/update \
    LIBVA_DRIVER_NAME=i965 \
    PEACH_VAAPI_DECODE_CODECS=h264 \
    PEACH_VAAPI_NO_10BIT=1 \
    PEACH_SW_DECODE_MAX_HEIGHT=720 \
    PEACH_OCR_DISABLED=1 \
    PEACH_LOCAL_ONLY_UI=1 \
    PEACH_ALLOW_DIRECT_NO_CTTS=1 \
    PEACH_DISABLE_UPGRADE_REPAIRS=1 \
    PEACH_REMUX_MAX_MB=1024 \
    PEACH_TRANSCODE_CACHE_MAX_MB=2048 \
    PEACH_HLS_CACHE_MAX_MB=1024 \
    PEACH_SUBTITLE_CACHE_MAX_MB=256 \
    PEACH_SYMLINK_ALLOWED_ROOTS=""

WORKDIR /data
USER root
EXPOSE 8900
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8900/healthz?ready=1', timeout=3).read()"]
ENTRYPOINT ["python", "-m", "peach.docker_entrypoint"]
CMD ["python", "-m", "peach.server"]
