from __future__ import annotations

import hashlib

from .transport import Transport


def sha256_file(transport: Transport, relative_path: str) -> str:
    digest = hashlib.sha256()
    with transport.open_read(relative_path) as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
