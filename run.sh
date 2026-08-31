#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$script_dir"

game_mode=false
if [[ "${XDG_CURRENT_DESKTOP:-}" == *gamescope* ]] || [[ "${XDG_SESSION_DESKTOP:-}" == *gamescope* ]] || [[ -n "${SteamGameId:-}" ]]; then
    game_mode=true
fi

# В Game Mode ошибки конфигурации показывает графическая оболочка.
if [[ "$game_mode" == true && -x ".venv/bin/python" ]]; then
    exec .venv/bin/python gamemode_ui.py
fi

# При запуске из Dolphin открываем терминал с дружелюбным завершением:
# успешный запуск закрывается сам, ошибка ждёт Enter.
if [[ -z "${SAVESYNC_TERMINAL:-}" && ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
    exec konsole -e env SAVESYNC_TERMINAL=1 bash "$script_dir/terminal_wrapper.sh" "$script_dir/run.sh" "$@"
fi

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

exec .venv/bin/python save_sync.py --config config.yaml "$@"
