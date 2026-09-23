#!/usr/bin/env bash
# Добавить игру или заполнить путь для второго устройства.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$root/app/launchers/launch.sh" add "$@"
