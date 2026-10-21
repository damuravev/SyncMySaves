#!/usr/bin/env bash

# ВНУТРЕННИЙ СКРИПТ. Не запускайте напрямую.
# Его используют Linux/SteamOS-запуски: после успеха окно закрывается автоматически,
# а после ошибки остаётся открытым до нажатия Enter.

set +e

target="$1"
shift
bash "$target" "$@"
exit_code=$?

echo
if [ "$exit_code" -eq 0 ]; then
    echo "[SaveSync] Готово. Окно закроется автоматически через 5 секунд."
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
    echo "[SaveSync] Операция завершилась с ошибкой (код $exit_code)."
    echo "Исправьте указанную выше ошибку и повторите запуск."
    read -r -p "Нажмите Enter, чтобы закрыть окно... "
fi

exit "$exit_code"
