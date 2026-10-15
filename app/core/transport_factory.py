from __future__ import annotations

import posixpath
import hashlib
import json
from pathlib import Path

from .comparison_cache import ComparisonCache
from .local_transport import LocalTransport
from .sftp_transport import SftpTransport


def game_local_path(config, game) -> Path:
    return Path(game.local_path).expanduser()


def game_namespace(config, game) -> list:
    if config.storage_mode == "local":
        shared = ["local", str((Path(config.local_sync_root).expanduser() / game.game_id).resolve())]
    else:
        sftp = config.section("sftp")
        shared = ["sftp", str(sftp.get("host", "")), int(sftp.get("port", 22)),
                  str(sftp.get("username", "")),
                  posixpath.join(str(config.section("paths")["sftp_sync_root"]), game.game_id)]
    return [config.platform, game.game_id, str(game_local_path(config, game).resolve()), shared]


def game_state_scope(config, game) -> str:
    # Changing either path must never interpret missing files as old deletions.
    key = hashlib.sha256(json.dumps(game_namespace(config, game), ensure_ascii=False).encode("utf-8")).hexdigest()
    return f"{config.platform}_{key}"


def create_comparison_cache(config, game, state_directory: Path) -> ComparisonCache:
    return ComparisonCache(state_directory, game_namespace(config, game))


def create_game_transports(config, game, sftp_client=None):
    paths = config.section("paths")
    local_game = LocalTransport(game_local_path(config, game), require_existing_root=True)
    if config.storage_mode == "local":
        shared_root = Path(config.local_sync_root).expanduser() / game.game_id
        shared_game = LocalTransport(shared_root, require_existing_root=shared_root.is_dir())
    else:
        remote_root = posixpath.join(str(paths["sftp_sync_root"]), game.game_id)
        settings = config.section("sftp")
        shared_game = SftpTransport(sftp_client, remote_root,
                                    scan_channels=int(settings.get("scan_channels", 1)),
                                    scan_timeout=float(settings.get("scan_timeout_seconds", 30)))
    return local_game, shared_game


def create_shared_transport(config, sftp_client=None, subdir: str = ""):
    paths = config.section("paths")
    if config.storage_mode == "local":
        root = Path(config.local_sync_root)
        return LocalTransport(root / subdir if subdir else root)
    root = str(paths["sftp_sync_root"])
    return SftpTransport(sftp_client, posixpath.join(root, subdir) if subdir else root)
