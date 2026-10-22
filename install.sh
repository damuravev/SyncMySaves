#!/usr/bin/env bash
# Установить SyncMySaves.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$root/app/launchers/launch.sh" install "$@"
