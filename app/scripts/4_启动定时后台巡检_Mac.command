#!/bin/bash
cd "$(dirname "$0")/.."
if [ -f ".venv/bin/activate" ]; then
    source .venv/bin/activate
    PY_BIN="python"
else
    PY_BIN="python3"
fi
$PY_BIN main.py --daemon
