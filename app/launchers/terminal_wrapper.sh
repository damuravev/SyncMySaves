#!/usr/bin/env bash

# ВНУТРЕННИЙ СКРИПТ. Не запускайте напрямую.
# Его используют Linux/SteamOS-запуски: после успеха окно закрывается автоматически,
# а после ошибки остаётся открытым до нажатия Enter.

set +e

target="$1"
shift
# Only sync has notifications; install/manage keep their completion prompts.
sync_arguments=()
if [[ "$target" == */launch.sh && "${1:-}" == sync ]]; then
    sync_arguments=("${@:2}")
    sync_root="$(cd -- "$(dirname -- "$target")/../.." && pwd)"
fi
bash "$target" "$@"
exit_code=$?

if [[ -n "${sync_root:-}" && -x "$sync_root/app/.venv/bin/python" ]]; then
    "$sync_root/app/.venv/bin/python" "$sync_root/app/console_settings.py" "${sync_arguments[@]}" >/dev/null 2>&1
    if [[ "$?" -eq 10 ]]; then
        exit "$exit_code"
    fi
fi

echo
if [ "$exit_code" -eq 0 ]; then
    echo "[SyncMySaves] Готово. Окно закроется автоматически через 5 секунд."
    started=$SECONDS
    read -r -t 5 -p "Нажмите Enter, чтобы закрыть сейчас... " || true
    # EOF (e.g. a desktop launcher with closed stdin) must not skip the wait.
    if [[ ! -t 0 ]]; then
        remaining=$((5 - (SECONDS - started)))
        if [[ "$remaining" -gt 0 ]]; then
            sleep "$remaining"
        fi
    fi
else
    echo "[SyncMySaves] Операция завершилась с ошибкой (код $exit_code)."
    echo "Исправьте указанную выше ошибку и повторите запуск."
    read -r -p "Нажмите Enter, чтобы закрыть окно... "
fi

exit "$exit_code"
