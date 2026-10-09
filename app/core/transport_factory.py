from __future__ import annotations

import posixpath
from pathlib import Path

from .comparison_cache import ComparisonCache
from .local_transport import LocalTransport
from .sftp_transport import SftpTransport


def create_comparison_cache(config, game, state_directory: Path) -> ComparisonCache:
    local_path = game.windows_path if config.platform == "windows" else game.steamos_path
    if config.storage_mode == "local":
        shared = ["local", str((Path(config.local_sync_root).expanduser() / game.game_id).resolve())]
    else:
        sftp = config.section("sftp")
        shared = ["sftp", str(sftp.get("host", "")), int(sftp.get("port", 22)),
                  str(sftp.get("username", "")),
                  posixpath.join(str(config.section("paths")["sftp_sync_root"]), game.game_id)]
    return ComparisonCache(state_directory, [config.platform, game.game_id,
                                             str(Path(local_path).expanduser().resolve()), shared])


def create_game_transports(config, game, sftp_client=None):
    paths = config.section("paths")
    local_path = game.windows_path if config.platform == "windows" else game.steamos_path
    local_game = LocalTransport(local_path)
    if config.storage_mode == "local":
        shared_game = LocalTransport(Path(config.local_sync_root) / game.game_id)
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
