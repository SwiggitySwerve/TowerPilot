#!/bin/sh
# Start Tower Pilot on Linux or macOS. The first run creates .venv and installs the dependencies.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt
fi
exec .venv/bin/python -u -m towerpilot.tray "$@"
