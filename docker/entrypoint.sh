#!/bin/sh
# Run dl-ui as PUID:PGID (default 1000:1000) so downloaded files get the right
# owner on the host. If the container is started with `user:`, run as that.
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
umask "${UMASK:-022}"

if [ "$(id -u)" = "0" ]; then
  if [ "$(id -g dlui)" != "$PGID" ]; then
    groupmod --non-unique --gid "$PGID" dlui
  fi
  if [ "$(id -u dlui)" != "$PUID" ]; then
    usermod --non-unique --uid "$PUID" dlui
  fi
  # /config is small and private to dl-ui: make it ours, recursively.
  mkdir -p /config
  chown -R dlui:dlui /config
  chmod 700 /config
  # /downloads may be a big shared folder: only adjust its top level, and only
  # if it isn't writable for the app user yet. Never recurse into it.
  if ! setpriv --reuid="$PUID" --regid="$PGID" --init-groups test -w /downloads 2>/dev/null; then
    chown dlui:dlui /downloads 2>/dev/null \
      || echo "warning: /downloads isn't writable for ${PUID}:${PGID}; check the host folder's permissions" >&2
  fi
  exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups "$@"
fi

exec "$@"
