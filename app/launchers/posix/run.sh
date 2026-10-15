#!/usr/bin/env bash
# Синхронизация сохранений в консоли.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$root/app/launchers/launch.sh" sync "$@"
