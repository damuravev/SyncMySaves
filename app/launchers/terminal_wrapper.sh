#!/usr/bin/env bash

# ВНУТРЕННИЙ СКРИПТ. Не запускайте напрямую.
# Его используют SteamOS-launcher-ы: после успеха окно закрывается автоматически,
# а после ошибки остаётся открытым до нажатия Enter.

set +e

target="$1"
shift
bash "$target" "$@"
exit_code=$?

echo
if [ "$exit_code" -eq 0 ]; then
    echo "[SaveSync] Готово. Окно закроется автоматически через 5 секунд."
    read -r -t 5 -p "Нажмите Enter, чтобы закрыть сейчас... " || true
else
    echo "[SaveSync] Операция завершилась с ошибкой (код $exit_code)."
    echo "Исправьте указанную выше ошибку и повторите запуск."
    read -r -p "Нажмите Enter, чтобы закрыть окно... "
fi

exit "$exit_code"
