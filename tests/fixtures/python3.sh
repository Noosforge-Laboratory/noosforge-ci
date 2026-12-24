#!/bin/sh
# Mounted at /usr/bin/python3 in the runner job: some runner tests start scripts with PATH=/usr/bin:/bin,
# and the python slim image keeps python in /usr/local/bin.
exec /usr/local/bin/python3 "$@"
