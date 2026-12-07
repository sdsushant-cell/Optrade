#!/bin/sh
# The data volume is mounted owned by root; hand it to the app user, then drop privileges.
set -e
mkdir -p "${DATA_DIR:-/data}"
chown -R app "${DATA_DIR:-/data}"
exec runuser -u app -- python /app/live/server.py
