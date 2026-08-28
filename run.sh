#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [ ! -x ".venv/bin/python" ]; then
    echo "[ERROR] Virtual environment was not found." >&2
    echo "Run ./install.sh first." >&2
    exit 1
fi

if [ ! -f "config.yaml" ]; then
    echo "[ERROR] config.yaml was not found." >&2
    echo "Run ./install.sh or copy config.example.yaml to config.yaml." >&2
    exit 1
fi

# Steam Game Mode runs inside Gamescope. When detected, show a controller-friendly
# result window instead of relying on KDE desktop notifications.
if [[ "${XDG_CURRENT_DESKTOP:-}" == *gamescope* ]] || [[ "${XDG_SESSION_DESKTOP:-}" == *gamescope* ]] || [[ -n "${SteamGameId:-}" ]]; then
    exec .venv/bin/python gamemode_ui.py
fi

exec .venv/bin/python save_sync.py --config config.yaml "$@"
