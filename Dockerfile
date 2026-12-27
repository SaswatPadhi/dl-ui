# syntax=docker/dockerfile:1

# dl-ui on padhihomelab/alpine-base (tini, su-exec and a modular entrypoint).
#
# CI passes YTDLP_VERSION and GALLERYDL_VERSION (the newest releases on PyPI);
# when they are empty, the versions pinned in uv.lock are used. And CYBERDROP_DL,
# as pip takes it: up to 10.18.0 it's called cyberdrop-dl-patched, cyberdrop-dl
# from then on. And FIREFOX_VERSION, whom dl-ui's requests look like (dlui/look.py;
# empty: the one it was written with). Base images are written out in full, so that
# Dependabot can update them.
ARG CYBERDROP_DL=cyberdrop-dl-patched==10.18.0

FROM ghcr.io/astral-sh/uv:0.14.0 AS uv


# ---- Build: dl-ui and its Python dependencies in /opt/dl-ui ----------------------
FROM padhihomelab/alpine-base:3.25.0_0.19.0_0.3 AS build

RUN apk add --no-cache --update python3

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/dl-ui

WORKDIR /src

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

ARG YTDLP_VERSION=""
ARG GALLERYDL_VERSION=""
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; \
    if [ -n "$YTDLP_VERSION" ]; then \
      uv pip install --python /opt/dl-ui/bin/python "yt-dlp[default,curl-cffi]==${YTDLP_VERSION}"; \
    fi; \
    if [ -n "$GALLERYDL_VERSION" ]; then \
      uv pip install --python /opt/dl-ui/bin/python "gallery-dl==${GALLERYDL_VERSION}"; \
    fi; \
    /opt/dl-ui/bin/yt-dlp --version; \
    /opt/dl-ui/bin/gallery-dl --version


# ---- curl with Firefox's ways, and what gives them to curl_cffi (dlui/look.py) ------------
FROM build AS firefox

RUN apk add --no-cache --update build-base

COPY scripts/firefox/ /tmp/firefox/
RUN sh /tmp/firefox/build.sh /opt/dl-ui/bin/python /usr/local /out


# ---- cyberdrop-dl, in an environment of its own: it needs other versions than dl-ui -------
FROM padhihomelab/alpine-base:3.25.0_0.19.0_0.3 AS cyberdrop-dl

RUN apk add --no-cache --update python3

COPY --from=uv /uv /usr/local/bin/uv

ARG CYBERDROP_DL
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; \
    export UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never; \
    uv venv --python /usr/bin/python3 /opt/cyberdrop-dl; \
    uv pip install --python /opt/cyberdrop-dl/bin/python "$CYBERDROP_DL"; \
    /opt/cyberdrop-dl/bin/cyberdrop-dl --version


# ---- megatools (MEGA), built from its source, signed by its author ------------------
FROM padhihomelab/alpine-base:3.25.0_0.19.0_0.3 AS megatools

RUN apk add --no-cache --update \
            build-base \
            curl \
            curl-dev \
            glib-dev \
            gnupg \
            meson \
            openssl-dev \
            pkgconf

COPY scripts/megatools/ /tmp/megatools/
RUN sh /tmp/megatools/build.sh /out


# ---- 7-Zip (archives, opened in the Downloads window): its author's build, checked -------
FROM padhihomelab/alpine-base:3.25.0_0.19.0_0.3 AS sevenzip

RUN apk add --no-cache --update \
            curl \
            tar \
            xz

COPY scripts/7zip/ /tmp/7zip/
RUN sh /tmp/7zip/install.sh /out


# ---- Runtime -------------------------------------------------------------------------
FROM padhihomelab/alpine-base:3.25.0_0.19.0_0.3 AS runtime

ARG YTDLP_VERSION=""
ARG GALLERYDL_VERSION=""
ARG CYBERDROP_DL
ARG FIREFOX_VERSION=""

# deno: the JavaScript runtime yt-dlp needs for YouTube; glib: megatools' (with curl's).
RUN apk add --no-cache --update \
            ca-certificates \
            curl \
            deno \
            ffmpeg \
            glib \
            python3 \
            tzdata

COPY --from=build /opt/dl-ui /opt/dl-ui
COPY --from=firefox /out/usr/local /usr/local
COPY --from=cyberdrop-dl /opt/cyberdrop-dl /opt/cyberdrop-dl
COPY --from=megatools /out/usr/bin/megatools /usr/local/bin/megatools
COPY --from=sevenzip /out/usr /usr
COPY docker/dlui/dl-ui.sh \
     /usr/local/bin/dl-ui
COPY docker/dlui/entrypoint-scripts \
     /etc/docker-entrypoint.d/99-dl-ui

RUN chmod +x /usr/local/bin/dl-ui \
             /etc/docker-entrypoint.d/99-dl-ui/*.sh \
 && ln -s /opt/cyberdrop-dl/bin/cyberdrop-dl /usr/local/bin/cyberdrop-dl \
 && megatools dl --version \
 && 7zz i | grep -m1 7-Zip \
 && curl-firefox --version | grep -m1 IMPERSONATE

ENV PATH=/opt/dl-ui/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    XDG_CACHE_HOME=/config/cache \
    DENO_DIR=/config/cache/deno \
    DENO_NO_UPDATE_CHECK=1 \
    DLUI_FIREFOX=${FIREFOX_VERSION} \
    DLUI_CONFIG_DIR=/config \
    DLUI_DOWNLOAD_DIR=/downloads \
    DLUI_PORT=8080

LABEL org.opencontainers.image.title="dl-ui" \
      org.opencontainers.image.description="A web UI that queues downloads for yt-dlp, gallery-dl, cyberdrop-dl, megatools and curl, with proxy profiles" \
      org.opencontainers.image.source="https://github.com/SaswatPadhi/dl-ui" \
      org.opencontainers.image.licenses="MIT" \
      io.github.dl-ui.yt-dlp="${YTDLP_VERSION}" \
      io.github.dl-ui.gallery-dl="${GALLERYDL_VERSION}" \
      io.github.dl-ui.cyberdrop-dl="${CYBERDROP_DL}" \
      io.github.dl-ui.firefox="${FIREFOX_VERSION}"


EXPOSE 8080
# Both are folders of yours to mount. Without one, Docker makes an anonymous volume there,
# which dl-ui warns about (it's easily lost).
VOLUME [ "/config", "/downloads" ]


CMD [ "dl-ui" ]


HEALTHCHECK --start-period=20s --interval=30s --timeout=5s --retries=3 \
        CMD wget -qO /dev/null "http://127.0.0.1:${DLUI_PORT}/api/health" || exit 1


# ---- Tests: the runtime, with pytest and the tests ------------------------------------
# CI builds it (--target test) to run the whole suite in the image as it's published: its
# musl, its tools' builds, Docker's seccomp and AppArmor. Never published; the image is the
# stage after it, the runtime as it is.
FROM runtime AS test

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /src
COPY pyproject.toml uv.lock ./
# pytest and its plugins, at the lock's versions, beside the image's packages, which stay
# as they are (yt-dlp and gallery-dl may be newer than the lock's).
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; \
    uv export --frozen --only-group dev --no-hashes --no-annotate --no-emit-project \
      | grep -E '^(pytest|pytest-asyncio|pytest-xdist|execnet|httpx2|h2|hpack|hyperframe)==' > /tmp/tests.txt; \
    uv pip install --python /opt/dl-ui/bin/python -r /tmp/tests.txt
COPY tests ./tests

# As a user of its own, as dl-ui runs (root could write anywhere), and without the base
# image's entrypoint, which sets up dl-ui's user.
RUN adduser -D -u 4242 tester \
 && chown -R tester /src
USER tester
ENV PYTHONDONTWRITEBYTECODE=1 \
    CI=1
ENTRYPOINT []
CMD [ "python", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-n", "auto" ]


# ---- The image ----------------------------------------------------------------------------
FROM runtime
