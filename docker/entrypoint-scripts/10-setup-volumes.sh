#!/bin/sh
# Prepare /config and /downloads for the unprivileged user before dl-ui starts.
# Run as root by the alpine-base entrypoint, after it has created the user.
set -eu

mkdir -p /config /downloads

if [ -n "${ENTRYPOINT_RUN_AS_ROOT:-}" ]; then
    exit 0
fi

# /config is small and private to dl-ui (database, logs, cookies, caches).
chown -R "$DOCKER_USER:$DOCKER_GROUP" /config
chmod 700 /config

# /downloads may be a large shared folder: never recurse into it, and only take
# over its top level when the user cannot write there yet.
if ! su-exec "$DOCKER_USER" test -w /downloads; then
    chown "$DOCKER_USER:$DOCKER_GROUP" /downloads \
        || echo "warning: user $DOCKER_UID cannot write to /downloads; check its permissions on the host" >&2
fi
