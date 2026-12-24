#!/bin/sh
# Runs the unit tests (fake gh, stub docker; no network, no real Docker).
cd "$(dirname "$0")" && exec python3 -m unittest discover -s tests -t . -v "$@"
