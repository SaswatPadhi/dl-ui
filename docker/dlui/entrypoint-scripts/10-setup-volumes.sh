#!/bin/sh
# Prepare /config, /cache and /downloads for the unprivileged user before dl-ui starts.
# Run as root by the alpine-base entrypoint, after it has created the user.
set -eu

# /downloads is never made here: where no volume was made for it, a folder made in the
# container would be lost with it. Without one, dl-ui's queue waits for it, saying so.
mkdir -p /config /cache
if [ ! -d /downloads ]; then
    echo "warning: /downloads isn't mounted; mount your downloads folder there" >&2
fi

if [ -n "${ENTRYPOINT_RUN_AS_ROOT:-}" ]; then
    exit 0
fi

# /config is small and private to dl-ui (database, logs, cookies, caches). What's mounted in it
# read-only (plugins, say) stays as it is.
chown -R "$DOCKER_USER:$DOCKER_GROUP" /config 2>/dev/null \
    || echo "note: some of /config keeps its owner (is it mounted read-only?)" >&2
chmod 700 /config

# Where dl-ui meets its browser, if it has one (README: File hosts): its sockets are dl-ui's.
if [ -d /run/dl-ui-browser ]; then
    chown "$DOCKER_USER:$DOCKER_GROUP" /run/dl-ui-browser
fi

# /downloads may be a large shared folder, and /cache holds many files: never recurse into
# them, and only take over their top level when the user cannot write there yet.
for dir in /cache /downloads; do
    if [ -d "$dir" ] && ! su-exec "$DOCKER_USER" test -w "$dir"; then
        chown "$DOCKER_USER:$DOCKER_GROUP" "$dir" \
            || echo "warning: user $DOCKER_UID cannot write to $dir; check its permissions on the host" >&2
    fi
done
