#!/usr/bin/env bash
# Управление играми и путями сохранений на этом устройстве.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$root/app/launchers/launch.sh" manage "$@"
