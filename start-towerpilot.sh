#!/bin/sh
# Start Tower Pilot on Linux or macOS. Creates .venv and installs the dependencies on the first run, and again whenever
# requirements.txt changes or an earlier install did not finish.
set -e
cd "$(dirname "$0")"
python=.venv/bin/python
stamp=.venv/requirements.installed
if ! cmp -s requirements.txt "$stamp"; then
    [ -x "$python" ] && "$python" -m pip --version >/dev/null 2>&1 || python3 -m venv --clear .venv
    "$python" -m pip install -r requirements.txt
    cp requirements.txt "$stamp"
fi
exec "$python" -u -m towerpilot.tray "$@"
