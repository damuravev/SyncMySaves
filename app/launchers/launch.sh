#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
mode="$1"
shift
cd -- "$root"
python="$root/app/.venv/bin/python"
[[ -x "$python" ]] || python="$root/.venv/bin/python"
if [[ "$mode" != ui || ! -x "$python" ]]; then
    if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
        exec konsole -e env SAVESYNC_TERMINAL=1 bash "$root/app/launchers/terminal_wrapper.sh" "$root/app/launchers/launch.sh" "$mode" "$@"
    fi
fi
if [[ ! -x "$python" ]]; then
    echo "[SaveSync] Сначала запустите install.sh в основной папке." >&2
    exit 1
fi
case "$mode" in
    sync) exec "$python" "$root/app/save_sync.py" "$@" ;;
    ui) exec "$python" "$root/app/gamemode_ui.py" "$@" ;;
    add) exec "$python" "$root/app/add_game.py" "$@" ;;
    config) exec "$python" "$root/app/save_sync.py" --config-sync-only "$@" ;;
    console) exec "$python" "$root/app/save_sync.py" "$@" ;;
    *) echo "Неизвестная команда: $mode" >&2; exit 1 ;;
esac
