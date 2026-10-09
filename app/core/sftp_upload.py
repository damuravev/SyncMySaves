"""Bounded WRITE pipeline for Paramiko 3.4–4.x.

Paramiko's public pipelining API drains entire batches and registers WRITE
responses without an owner. It can discard out-of-order errors and CLOSE
errors. Keep this small protocol adapter isolated; test both supported major
versions against a real SFTP server. Do not share a client with another reader
while uploading (the same restriction applies to Paramiko's own SFTPFile).
"""
from __future__ import annotations

import paramiko
from paramiko.sftp import CMD_CLOSE, CMD_STATUS, CMD_WRITE, SFTPError, int64

from .errors import TransportError


class PipelinedUpload:
    REQUEST_SIZE = 32768
    MAX_PENDING = 128

    def __init__(self, file: paramiko.SFTPFile):
        version = tuple(int(part) for part in paramiko.__version__.split(".")[:2])
        if not (3, 4) <= version < (5, 0):
            raise TransportError("SFTP upload поддерживает Paramiko >=3.4,<5")
        self.file = file
        self.sftp = file.sftp
        self.pending: set[int] = set()
        self.offset = 0
        self.closed = False
        self._error: Exception | None = None

    def _async_response(self, packet_type, message, request_id):
        self.pending.discard(request_id)
        try:
            if packet_type != CMD_STATUS:
                raise SFTPError("Expected WRITE status")
            self.sftp._convert_status(message)
        except Exception as exc:
            if self._error is None:
                self._error = exc

    def _check_exception(self):
        if self._error is not None:
            raise self._error

    def write(self, data: bytes) -> int:
        if self.closed:
            raise ValueError("write to closed SFTP upload")
        self._check_exception()
        for start in range(0, len(data), self.REQUEST_SIZE):
            # Replenish the pipeline after a reply, rather than draining it
            # completely every 101 requests as SFTPFile._write() does.
            while len(self.pending) >= self.MAX_PENDING:
                self.sftp._read_response()
                self._check_exception()
            chunk = data[start:start + self.REQUEST_SIZE]
            request = self.sftp._async_request(
                self, CMD_WRITE, self.file.handle, int64(self.offset), chunk)
            self.pending.add(request)
            self.offset += len(chunk)
        return len(data)

    def flush(self) -> None:
        if self.closed:
            raise ValueError("flush of closed SFTP upload")
        # Consume ALL replies, even after an error, to leave the channel usable
        # for temporary-file cleanup and the next upload.
        while self.pending:
            self.sftp._read_response()
        self._check_exception()

    def close(self) -> None:
        if self.closed:
            return
        error = self._error
        try:
            self.flush()
        except Exception as exc:
            error = error or exc
        finally:
            self.closed = True
            # Own CLOSE explicitly: SFTPFile.close() suppresses IOError/EOFError.
            # Mark its handle closed first so __exit__/GC cannot close it twice.
            self.file._closed = True
            try:
                packet_type, _ = self.sftp._request(CMD_CLOSE, self.file.handle)
                if packet_type != CMD_STATUS:
                    raise SFTPError("Expected CLOSE status")
            except Exception as exc:
                error = error or exc
        if error is not None:
            raise error
