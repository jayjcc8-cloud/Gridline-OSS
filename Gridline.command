#!/bin/sh
set -eu
unset CDPATH
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ ! -x .venv/bin/gridline ] || [ ! -f web/dist/index.html ] || ! .venv/bin/python -IB -c 'import fastapi, uvicorn' 2>/dev/null; then
    make web-build
fi
exec .venv/bin/gridline web
