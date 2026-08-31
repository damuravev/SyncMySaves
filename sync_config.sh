#!/usr/bin/env bash

# Пользовательский launcher SteamOS: синхронизирует только общий config.yaml,
# не запуская синхронизацию сохранений игр.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
    exec konsole -e env SAVESYNC_TERMINAL=1 bash "$script_dir/terminal_wrapper.sh" "$script_dir/sync_config.sh" "$@"
fi

cd -- "$script_dir"
if [ ! -x ".venv/bin/python" ]; then
    echo "[ERROR] Virtual environment was not found. Run ./install.sh first." >&2
    exit 1
fi

exec .venv/bin/python save_sync.py --config config.yaml --config-sync-only "$@"
