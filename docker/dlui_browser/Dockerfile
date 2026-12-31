# syntax=docker/dockerfile:1

# dl-ui's browser container (docs/BROWSER.md): Mozilla's Firefox as it comes, with what it
# needs of Ubuntu 24.04, picked file by file, and the driver that has it do dl-ui's links.
#
#   docker build -f docker/dlui_browser/Dockerfile -t dl-ui-browser .     (from the repository's root)
#
# CI passes FIREFOX_VERSION, Mozilla's newest release. For Intel and AMD alone: on ARM, a page can
# tell the processor by its arithmetic, and hardly anyone browses with Firefox there.

ARG FIREFOX_VERSION=162.0.2


# ---- Firefox, its signature checked ------------------------------------------------------
FROM ubuntu:24.04 AS firefox

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg xz-utils

COPY docker/dlui_browser/firefox.sh /
ARG FIREFOX_VERSION
ARG FIREFOX_SITE=""
RUN sh /firefox.sh "$FIREFOX_VERSION" /opt


# ---- The desktops' fonts -------------------------------------------------------------------
FROM ubuntu:24.04 AS fonts

RUN apt-get update \
 && apt-get install -y --no-install-recommends fontconfig python3

COPY docker/dlui_browser/fonts.py /
RUN python3 /fonts.py /opt/fonts


# ---- A whole system, and what's picked of it (keep.txt) ----------------------------------
FROM ubuntu:24.04 AS whole

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      dash \
      libavcodec60 \
      libegl-mesa0 \
      libegl1 \
      libgbm1 \
      libgl1 \
      libgl1-mesa-dri \
      libglx-mesa0 \
      libgtk-3-0t64 \
      libpci3 \
      libspeechd2 \
      libva-drm2 \
      libva-x11-2 \
      libva2 \
      libxss1 \
      libxtst6 \
      pulseaudio \
      python3 \
      python3-xlib \
      speech-dispatcher \
      speech-dispatcher-espeak-ng \
      tini \
      tzdata \
      x11-xkb-utils \
      xvfb

COPY --from=firefox /opt/firefox /opt/firefox
COPY --from=fonts /opt/fonts /opt/fonts
COPY docker/dlui_browser/policies.json /etc/firefox/policies/policies.json
COPY src/dlui/jail/__init__.py src/dlui/jail/jailer.py src/dlui/jail/sandbox.py /opt/dl-ui/dlui/jail/
COPY src/dlui/safefs.py src/dlui/machine.py /opt/dl-ui/dlui/
COPY src/dlui_browser /opt/dl-ui/dlui_browser
COPY docker/dlui_browser/pick.py docker/dlui_browser/keep.txt /

# (dl-ui's own __init__ says its version, which this isn't. And only the driver starts the voices:
# Firefox would by itself, for a desktop without any.)
RUN touch /opt/dl-ui/dlui/__init__.py \
 && echo DisableAutoSpawn >> /etc/speech-dispatcher/speechd.conf \
 && python3 /pick.py /keep.txt /image \
 && diff -r /opt/firefox /image/opt/firefox


# ---- The image -----------------------------------------------------------------------------
# What changes together is a layer of its own, so that an update brings only what's new: Ubuntu's,
# the fonts, Firefox, and dl-ui's own.
FROM scratch

COPY --link --from=whole --exclude=opt /image /
COPY --link --from=whole /image/opt/fonts /opt/fonts
COPY --link --from=whole /image/opt/firefox /opt/firefox
COPY --link --from=whole /image/opt/dl-ui /opt/dl-ui

ENV PATH=/usr/bin \
    LANG=C.UTF-8 \
    PYTHONPATH=/opt/dl-ui \
    PYTHONDONTWRITEBYTECODE=1

ARG FIREFOX_VERSION
LABEL org.opencontainers.image.title="dl-ui-browser" \
      org.opencontainers.image.description="The browser that dl-ui opens file hosts' pages in, sealed off from the network" \
      org.opencontainers.image.source="https://github.com/SaswatPadhi/dl-ui" \
      io.github.dl-ui.firefox="${FIREFOX_VERSION}"

USER 1000:1000

# (as dl-ui's own is: healthy while it's connected to dl-ui, on a host that lets it isolate Firefox)
HEALTHCHECK --start-period=20s --interval=30s --timeout=5s --retries=3 \
        CMD [ "python3", "-m", "dlui_browser.health" ]
ENTRYPOINT [ "tini", "--" ]
CMD [ "python3", "-m", "dlui_browser" ]
