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
                echo "[ERROR] --platform requires linux or steamos." >&2
                exit 2
            fi
            platform="$2"
            shift 2
            ;;
        --platform=*) platform="${1#*=}"; shift ;;
        -h|--help)
            echo "Usage: bash install.sh [--platform linux|steamos]"
            echo "The operating system is detected automatically."
            exit 0
            ;;
        *) echo "[ERROR] Unknown argument: $1" >&2; exit 2 ;;
    esac
done
case "$platform" in
    linux|steamos) ;;
    *) echo "[ERROR] This installer supports Linux and SteamOS." >&2; exit 2 ;;
esac

cd -- "$root"

echo "[SaveSync] Installing for $platform..."

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 was not found." >&2
    exit 1
fi

if [ ! -x "app/.venv/bin/python" ]; then
    echo "[SaveSync] Creating app/.venv..."
    if ! python3 -m venv app/.venv; then
        echo "[ERROR] Failed to create app/.venv." >&2
        echo "Install Python 3.10 or newer with its venv module." >&2
        echo "On Ubuntu/Debian: sudo apt install python3 python3-venv" >&2
        exit 1
    fi
else
    echo "[SaveSync] Existing app/.venv found."
fi

echo "[SaveSync] Updating pip..."
app/.venv/bin/python -m pip install --upgrade pip

if app/.venv/bin/python -m pip show pygame >/dev/null 2>&1; then
    echo "[SaveSync] Replacing legacy pygame with pygame-ce..."
    app/.venv/bin/python -m pip uninstall -y pygame
fi

echo "[SaveSync] Installing dependencies..."
app/.venv/bin/python -m pip install -r app/requirements.txt

app/.venv/bin/python app/setup_layout.py --platform "$platform"

echo
echo "[SaveSync] Installation completed successfully."
