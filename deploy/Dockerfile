# syntax=docker/dockerfile:1
# PixelArchive image. Targets: `dev` (with dev tools, used by docker-compose) and `runtime` (production).

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /usr/local/bin/
# Image stack: libvips (JXL, AVIF, HEIF decode), cjxl/djxl, exiftool. No x265 (GPL): HEIC is
# decoded with libde265; AVIF is encoded with aom. Tesseract (Apache-2.0) with English and
# Malay reads text in photos (the ocr module). DejaVu (free licence) draws share-link watermarks.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libvips42t64 libjxl-tools libimage-exiftool-perl libio-compress-brotli-perl \
      libheif-plugin-libde265 libheif-plugin-aomenc libheif-plugin-dav1d \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-msa \
      fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 1000 pixelarchive \
 && useradd --system --uid 1000 --gid pixelarchive --home-dir /app --shell /usr/sbin/nologin pixelarchive \
 && mkdir -p /app /data \
 && chown pixelarchive:pixelarchive /app /data
WORKDIR /app

# ---- dependencies (cached layer) -------------------------------------------------------------
FROM base AS deps-runtime
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-project --no-dev --all-extras

FROM deps-runtime AS deps-dev
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-project --all-extras
# Headless Chromium for the accessibility tests (tests/a11y), dev image only.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN playwright install --with-deps --only-shell chromium \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /var/lib/apt/lists/*

# ---- dev: source is bind-mounted by compose; installed editable -------------------------------
FROM deps-dev AS dev
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --all-extras
USER pixelarchive
EXPOSE 8070
CMD ["pixelarchive", "serve", "--host", "0.0.0.0"]

# ---- runtime ---------------------------------------------------------------------------------
# Only what the package needs is copied: no tests, docs or local files in the published image.
FROM deps-runtime AS runtime
COPY pyproject.toml uv.lock README.md LICENSE /app/
COPY src /app/src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --all-extras --no-editable
USER pixelarchive
ENV PIXELARCHIVE_LIBRARY_PATH=/data
LABEL org.opencontainers.image.title="PixelArchive" \
      org.opencontainers.image.description="Self-hosted digital image archive" \
      org.opencontainers.image.source="https://github.com/Asyraf-wa/PixelArchive" \
      org.opencontainers.image.licenses="MIT"
VOLUME ["/data"]
EXPOSE 8070
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8070/api/v1/health', timeout=4)" || exit 1
CMD ["pixelarchive", "serve", "--host", "0.0.0.0"]
