#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
mode="$1"
shift
cd -- "$root"
python="$root/app/.venv/bin/python"
if [[ "$mode" != ui || ! -x "$python" ]]; then
    if [[ -z "${SYNCMYSAVES_TERMINAL:-}" && ( ! -t 0 || ! -t 1 ) ]]; then
        command=(env SYNCMYSAVES_TERMINAL=1 bash "$root/app/launchers/terminal_wrapper.sh" "$root/app/launchers/launch.sh" "$mode" "$@")
        if command -v konsole >/dev/null 2>&1; then
            exec konsole -e "${command[@]}"
        elif command -v gnome-terminal >/dev/null 2>&1; then
            exec gnome-terminal --wait -- "${command[@]}"
        elif command -v xfce4-terminal >/dev/null 2>&1; then
            exec xfce4-terminal --disable-server -x "${command[@]}"
        elif command -v x-terminal-emulator >/dev/null 2>&1; then
            exec x-terminal-emulator -e "${command[@]}"
        elif command -v xterm >/dev/null 2>&1; then
            exec xterm -e "${command[@]}"
        fi
    fi
fi
if [[ "$mode" != ui || ! -x "$python" ]]; then
    if [[ -z "${SYNCMYSAVES_TERMINAL:-}" ]]; then
        export SYNCMYSAVES_TERMINAL=1
        exec bash "$root/app/launchers/terminal_wrapper.sh" "$root/app/launchers/launch.sh" "$mode" "$@"
    fi
fi
if [[ "$mode" == install ]]; then
    exec bash "$root/app/installers/unix.sh" "$@"
fi
if [[ ! -x "$python" ]]; then
    echo "[SyncMySaves] Сначала запустите install.sh в основной папке." >&2
    exit 1
fi
case "$mode" in
    sync) exec "$python" "$root/app/sync_my_saves.py" "$@" ;;
    ui) exec "$python" "$root/app/gamemode_ui.py" "$@" ;;
    manage) exec "$python" "$root/app/manage_games.py" "$@" ;;
    *) echo "Неизвестная команда: $mode" >&2; exit 1 ;;
esac
