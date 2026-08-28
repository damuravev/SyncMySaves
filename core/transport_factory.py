from __future__ import annotations

import posixpath
from pathlib import Path

from .local_transport import LocalTransport
from .sftp_transport import SftpTransport


def create_game_transports(config, game, sftp_client=None):
    paths = config.section("paths")
    if config.platform == "windows":
        local_game = LocalTransport(game.windows_path)
        shared_game = LocalTransport(Path(str(paths["windows_sync_root"])) / game.game_id)
        return local_game, shared_game

    local_game = LocalTransport(game.steamos_path)
    remote_root = posixpath.join(str(paths["sftp_sync_root"]), game.game_id)
    shared_game = SftpTransport(sftp_client, remote_root)
    return local_game, shared_game
