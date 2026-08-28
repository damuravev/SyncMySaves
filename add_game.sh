#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [ ! -x ".venv/bin/python" ]; then
    echo "[ERROR] Virtual environment was not found. Run ./install.sh first." >&2
    exit 1
fi

if [ ! -f "config.yaml" ]; then
    echo "[ERROR] config.yaml was not found. Run ./install.sh first." >&2
    exit 1
fi

exec .venv/bin/python add_game.py --config config.yaml "$@"
