#!/bin/sh
# Start dl-ui. UMASK sets the permissions of new files (default 022).
umask "${UMASK:-022}"
exec dlui "$@"
