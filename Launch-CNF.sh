#!/bin/sh
# CNF Launcher entry point for Linux (the analogue of Launch-CNF.bat).
# Runs the stdlib server; it opens its own app window in your browser.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/serve.py" "$@"
