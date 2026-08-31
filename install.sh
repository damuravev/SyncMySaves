#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
    exec konsole -e env SAVESYNC_TERMINAL=1 bash "$script_dir/terminal_wrapper.sh" "$script_dir/install.sh" "$@"
fi

cd -- "$script_dir"

echo "[SaveSync] Installing for SteamOS..."
chmod +x run.sh add_game.sh sync_config.sh terminal_wrapper.sh

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 was not found." >&2
    exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
    echo "[SaveSync] Creating .venv..."
    if ! python3 -m venv .venv; then
        echo "[ERROR] Failed to create .venv." >&2
        echo "On SteamOS, ensure the Python venv module is available." >&2
        exit 1
    fi
else
    echo "[SaveSync] Existing .venv found."
fi

echo "[SaveSync] Updating pip..."
.venv/bin/python -m pip install --upgrade pip

if .venv/bin/python -m pip show pygame >/dev/null 2>&1; then
    echo "[SaveSync] Replacing legacy pygame with pygame-ce..."
    .venv/bin/python -m pip uninstall -y pygame
fi

echo "[SaveSync] Installing dependencies..."
.venv/bin/python -m pip install -r requirements.txt

if [ ! -f "config.yaml" ]; then
    cp config.example.yaml config.yaml
    echo "[SaveSync] Created config.yaml from config.example.yaml."
    echo "[SaveSync] Edit config.yaml before the first run."
fi
if [ ! -f "device.yaml" ]; then
    cp device.steamos.example.yaml device.yaml
    echo "[SaveSync] Created local device.yaml for SteamOS."
fi

echo
echo "[SaveSync] Installation completed successfully."
