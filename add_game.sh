#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
    exec konsole -e env SAVESYNC_TERMINAL=1 bash "$script_dir/terminal_wrapper.sh" "$script_dir/add_game.sh" "$@"
fi

cd -- "$script_dir"

if [ ! -x ".venv/bin/python" ]; then
    echo "[ERROR] Virtual environment was not found. Run ./install.sh first." >&2
    exit 1
fi

if [ ! -f "config.yaml" ]; then
    echo "[ERROR] config.yaml was not found. Run ./install.sh first." >&2
    exit 1
fi

exec .venv/bin/python add_game.py --config config.yaml "$@"
