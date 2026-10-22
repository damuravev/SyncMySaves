#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
platform=""
case "$(uname -s)" in
    Linux)
        platform=linux
        if [[ -f /etc/os-release ]]; then
            os_id="$(. /etc/os-release; printf '%s' "${ID:-} ${VARIANT_ID:-}")"
            case "$os_id" in
                *steamos*|*steamdeck*) platform=steamos ;;
            esac
        fi
        ;;
esac
while [[ $# -gt 0 ]]; do
    case "$1" in
        --platform)
            if [[ $# -lt 2 ]]; then
                echo "[Ошибка] Для --platform укажите linux или steamos." >&2
                exit 2
            fi
            platform="$2"
            shift 2
            ;;
        --platform=*) platform="${1#*=}"; shift ;;
        -h|--help)
            echo "Запуск: bash install.sh [--platform linux|steamos]"
            echo "Операционная система определяется автоматически."
            exit 0
            ;;
        *) echo "[Ошибка] Неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done
case "$platform" in
    linux|steamos) ;;
    *) echo "[Ошибка] Установщик поддерживает Linux и SteamOS." >&2; exit 2 ;;
esac

cd -- "$root"

echo "[SyncMySaves] Установка для $platform..."

# Bootstrap uses only the standard library, even if the default Python is too new.
for bootstrap in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python; do
    if command -v "$bootstrap" >/dev/null 2>&1; then
        exec "$bootstrap" app/install_runtime.py --platform "$platform"
    fi
done
echo "[Ошибка] Python не найден. Установите Python 3.10-3.14 и его модуль venv." >&2
exit 1
