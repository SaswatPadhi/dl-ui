# syntax=docker/dockerfile:1
# dl-ui: web UI for yt-dlp, gallery-dl and curl.
# CI passes YTDLP_VERSION / GALLERYDL_VERSION (newest on PyPI); empty = uv.lock's.

ARG PYTHON_VERSION=3.14
ARG DENO_VERSION=2.9.8
ARG UV_VERSION=0.13.10

FROM denoland/deno:bin-${DENO_VERSION} AS deno
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ---- build: the app and its Python dependencies in /app/.venv ----------------
FROM python:${PYTHON_VERSION}-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable
# The downloaders release often; install the versions CI resolved from PyPI.
ARG YTDLP_VERSION=""
ARG GALLERYDL_VERSION=""
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; \
    if [ -n "$YTDLP_VERSION" ]; then \
      uv pip install --python /app/.venv/bin/python "yt-dlp[default,curl-cffi]==${YTDLP_VERSION}"; \
    fi; \
    if [ -n "$GALLERYDL_VERSION" ]; then \
      uv pip install --python /app/.venv/bin/python "gallery-dl==${GALLERYDL_VERSION}"; \
    fi; \
    /app/.venv/bin/yt-dlp --version; \
    /app/.venv/bin/gallery-dl --version

# ---- runtime ----------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim
ARG YTDLP_VERSION=""
ARG GALLERYDL_VERSION=""

RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg curl ca-certificates tini tzdata; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --uid 1000 --user-group --no-create-home --home-dir /config \
      --shell /usr/sbin/nologin dlui; \
    mkdir -p /config /downloads; \
    chown dlui:dlui /config /downloads

COPY --from=deno /deno /usr/local/bin/deno
COPY --from=build /app/.venv /app/.venv
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/config \
    XDG_CACHE_HOME=/config/cache \
    DENO_DIR=/config/cache/deno \
    DLUI_CONFIG_DIR=/config \
    DLUI_DOWNLOAD_DIR=/downloads \
    DLUI_PORT=8080

LABEL org.opencontainers.image.title="dl-ui" \
      org.opencontainers.image.description="Web UI that queues downloads for yt-dlp, gallery-dl and curl, with proxy profiles" \
      org.opencontainers.image.source="https://github.com/SaswatPadhi/dl-ui" \
      org.opencontainers.image.licenses="MIT" \
      io.github.dl-ui.yt-dlp="${YTDLP_VERSION}" \
      io.github.dl-ui.gallery-dl="${GALLERYDL_VERSION}"

VOLUME ["/config", "/downloads"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS --noproxy '*' "http://127.0.0.1:${DLUI_PORT}/api/health" || exit 1

ENTRYPOINT ["tini", "--", "entrypoint.sh"]
CMD ["dlui"]
