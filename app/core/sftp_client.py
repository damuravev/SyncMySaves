from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import paramiko

from .errors import TransportError


WINDOWS_SEND_BUFFER_BYTES = 1024 * 1024


def connect_sftp(settings: dict, logger) -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
    retries = max(1, int(settings.get("retries", 3)))
    delay = max(0, int(settings.get("retry_delay_seconds", 5)))
    timeout = max(1, int(settings.get("connect_timeout_seconds", 10)))
    auth = settings.get("auth", {}) or {}

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        client = paramiko.SSHClient()
        known_hosts = auth.get("known_hosts_file")
        if known_hosts and Path(str(known_hosts)).expanduser().is_file():
            client.load_host_keys(str(Path(str(known_hosts)).expanduser()))
        else:
            client.load_system_host_keys()

        if bool(auth.get("allow_unknown_host", False)):
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        else:
            client.set_missing_host_key_policy(paramiko.RejectPolicy())

        kwargs = {
            "hostname": str(settings.get("host", "")),
            "port": int(settings.get("port", 22)),
            "username": str(settings.get("username", "")),
            "timeout": timeout,
            "banner_timeout": timeout,
            "auth_timeout": timeout,
            "look_for_keys": False,
            "allow_agent": False,
        }
        auth_type = str(auth.get("type", "key")).lower()
        if auth_type == "password":
            kwargs["password"] = auth.get("password")
        elif auth_type == "key":
            kwargs["key_filename"] = str(Path(str(auth.get("key_file", ""))).expanduser())
            if auth.get("passphrase"):
                kwargs["passphrase"] = auth.get("passphrase")
        else:
            raise TransportError("sftp.auth.type должен быть key или password.")

        sock = None
        try:
            if sys.platform == "win32":
                # Windows measurements: the default 64 KiB send buffer caused
                # long socket.send waits; 1 MiB removed the upload bottleneck.
                # Configure the owned TCP socket before handing it to Paramiko.
                # Leave Linux/SteamOS buffering and larger buffers untouched.
                sock = socket.create_connection((kwargs["hostname"], kwargs["port"]), timeout=timeout)
                try:
                    current = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
                    if current < WINDOWS_SEND_BUFFER_BYTES:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, WINDOWS_SEND_BUFFER_BYTES)
                    logger.debug("SFTP буфер отправки TCP: %s байт",
                                 sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF))
                except OSError as exc:
                    # Tuning is optional: unsupported socket options must not
                    # prevent an otherwise usable and verified SSH connection.
                    logger.warning("Не удалось настроить буфер отправки SFTP: %s", exc)
                kwargs["sock"] = sock
            client.connect(**kwargs)
            # A larger receive window avoids stalling prefetched downloads
            # while waiting for SSH window acknowledgements on slower links.
            sftp = paramiko.SFTPClient.from_transport(client.get_transport(), window_size=8 * 1024 * 1024)
            return client, sftp
        except BaseException as exc:
            try:
                client.close()
            finally:
                if sock is not None:
                    # SSHClient may fail before Transport takes ownership.
                    sock.close()
            if not isinstance(exc, Exception):
                raise
            last_error = exc
            logger.warning("SFTP недоступен, попытка %s/%s: %s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(delay)

    raise TransportError(f"Не удалось подключиться к SFTP после {retries} попыток: {last_error}")
