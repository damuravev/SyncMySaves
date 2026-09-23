#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
    exec konsole -e env SAVESYNC_TERMINAL=1 bash "$script_dir/app/launchers/terminal_wrapper.sh" "$script_dir/install.sh" "$@"
fi

cd -- "$script_dir"

echo "[SaveSync] Installing for SteamOS..."
chmod +x run.sh add_game.sh app/launchers/*.sh

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 was not found." >&2
    exit 1
fi

if [ ! -x "app/.venv/bin/python" ]; then
    echo "[SaveSync] Creating app/.venv..."
    if ! python3 -m venv app/.venv; then
        echo "[ERROR] Failed to create app/.venv." >&2
        echo "On SteamOS, ensure the Python venv module is available." >&2
        exit 1
    fi
else
    echo "[SaveSync] Existing app/.venv found."
fi

echo "[SaveSync] Updating pip..."
app/.venv/bin/python -m pip install --upgrade pip

if app/.venv/bin/python -m pip show pygame >/dev/null 2>&1; then
    echo "[SaveSync] Replacing legacy pygame with pygame-ce..."
    app/.venv/bin/python -m pip uninstall -y pygame
fi

echo "[SaveSync] Installing dependencies..."
app/.venv/bin/python -m pip install -r app/requirements.txt

app/.venv/bin/python app/setup_layout.py --platform steamos

echo
echo "[SaveSync] Installation completed successfully."
