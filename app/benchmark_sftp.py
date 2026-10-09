"""Read-only local input; uploads only into an exclusively created scratch dir."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import logging
import platform
import posixpath
import shutil
import socket
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from unittest.mock import patch

import paramiko

from core.backup import BackupManager
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core import normalized_transport
from core.progress import ProgressWriter
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine
from core.verifier import sha256_file


METHODS = ("putfo", "legacy", "transport", "sync", "sync-json")


@dataclass
class Measurements:
    method: str
    repeat: int
    size_bytes: int
    open_seconds: float = 0.0
    write_seconds: float = 0.0
    close_seconds: float = 0.0
    response_seconds: float = 0.0  # Overlaps write/close; do not add to them.
    response_calls: int = 0
    write_requests: int = 0
    max_pending_writes: int = 0
    sha256_seconds: float = 0.0
    operation_seconds: float = 0.0
    transfer_seconds: float = 0.0
    cpu_seconds: float = 0.0
    sha256_ok: bool = False

    def result(self):
        data = asdict(self)
        transfer = self.transfer_seconds
        data["transfer_mib_s"] = self.size_bytes / max(transfer, 1e-9) / 1024**2
        data["operation_mib_s"] = self.size_bytes / max(self.operation_seconds, 1e-9) / 1024**2
        return data


class TimedFile:
    def __init__(self, file, metrics, started=None):
        self.file, self.metrics = file, metrics
        self.started = started

    def __getattr__(self, name):
        return getattr(self.file, name)

    def write(self, data):
        started = time.perf_counter()
        try:
            return self.file.write(data)
        finally:
            self.metrics.write_seconds += time.perf_counter() - started

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        started = time.perf_counter()
        try:
            return self.file.__exit__(*exc)
        finally:
            self.metrics.close_seconds += time.perf_counter() - started
            if self.started is not None:
                self.metrics.transfer_seconds += time.perf_counter() - self.started
                self.metrics.tracking_upload = False


@contextmanager
def timed_context(context, metrics):
    started = time.perf_counter()
    transfer_started = started
    metrics.tracking_upload = True
    file = context.__enter__()
    metrics.open_seconds += time.perf_counter() - started
    try:
        yield TimedFile(file, metrics)
    except BaseException:
        exc = sys.exc_info()
        started = time.perf_counter()
        try:
            if not context.__exit__(*exc):
                raise
        finally:
            metrics.close_seconds += time.perf_counter() - started
            metrics.transfer_seconds += time.perf_counter() - transfer_started
            metrics.tracking_upload = False
    else:
        started = time.perf_counter()
        try:
            context.__exit__(None, None, None)
        finally:
            metrics.close_seconds += time.perf_counter() - started
            metrics.transfer_seconds += time.perf_counter() - transfer_started
            metrics.tracking_upload = False


@contextmanager
def legacy_write(sftp, path):
    """The pre-optimization SaveSync upload, for same-session A/B measurement."""
    with sftp.open(path, "wb") as file:
        file.set_pipelined(True)
        yield file
        while file._reqs:
            sftp._read_response(file._reqs.popleft())


@contextmanager
def response_timings(sftp, metrics):
    read_response = sftp._read_response
    async_request = sftp._async_request
    active_file = [None]

    def request(owner, command, *args):
        if command == paramiko.sftp.CMD_WRITE:
            metrics.write_requests += 1
            active_file[0] = owner if owner is not type(None) else active_file[0]
        number = async_request(owner, command, *args)
        if command == paramiko.sftp.CMD_WRITE:
            # The caller adds this ID to its queue after this function returns.
            file = active_file[0]
            count = len(getattr(file, "pending", getattr(file, "_reqs", ()))) + 1
            metrics.max_pending_writes = max(metrics.max_pending_writes, count)
        return number

    def response(*args, **kwargs):
        if not metrics.tracking_upload:
            return read_response(*args, **kwargs)
        started = time.perf_counter()
        try:
            return read_response(*args, **kwargs)
        finally:
            metrics.response_calls += 1
            metrics.response_seconds += time.perf_counter() - started

    original_open = sftp.open
    original_file = sftp.file

    def opened(*args, **kwargs):
        file = original_open(*args, **kwargs)
        active_file[0] = file
        return file

    def file_opened(*args, **kwargs):
        started = time.perf_counter()
        metrics.tracking_upload = True
        file = original_file(*args, **kwargs)
        metrics.open_seconds += time.perf_counter() - started
        active_file[0] = file
        return TimedFile(file, metrics, started)

    with patch.object(sftp, "_read_response", response), \
            patch.object(sftp, "_async_request", request), \
            patch.object(sftp, "open", opened), patch.object(sftp, "file", file_opened):
        yield


def benchmark_one(sftp, source, remote_root, method, repeat, workdir):
    size = source.stat().st_size
    metrics = Measurements(method, repeat, size)
    metrics.tracking_upload = False
    transport = SftpTransport(sftp, remote_root)
    transport._directories.add(remote_root)  # Scratch dir already exists.
    name = f"{repeat}-{method}.bin"
    expected = hashlib.sha256()
    with source.open("rb") as file:
        while chunk := file.read(1024**2):
            expected.update(chunk)
    try:
        if method.startswith("sync"):
            # Exercise backup-before-overwrite in isolation, never a real save.
            sftp.putfo(io.BytesIO(b"benchmark previous version"),
                       posixpath.join(remote_root, name))
            sftp.utime(posixpath.join(remote_root, name), (1, 1))
            local = workdir / name
            local.mkdir()
            shutil.copyfile(source, local / name)
        started, cpu_started = time.perf_counter(), time.process_time()
        with response_timings(sftp, metrics):
            if method == "putfo":
                with source.open("rb") as file:
                    sftp.putfo(file, posixpath.join(remote_root, name), file_size=size, confirm=True)
            elif method in ("legacy", "transport"):
                context = (legacy_write(sftp, posixpath.join(remote_root, name)) if method == "legacy"
                           else transport.open_write(name))
                with source.open("rb") as src, timed_context(context, metrics) as dst:
                    while chunk := src.read(1024**2):
                        dst.write(chunk)
            else:
                # Same payload as other methods, with a disposable filename and
                # a newer mtime to force upload through NormalizedTransport.
                original_write = transport.open_write
                original_verify = normalized_transport.sha256_file

                def timed_hash(*args):
                    start = time.perf_counter()
                    try:
                        return original_verify(*args)
                    finally:
                        metrics.sha256_seconds += time.perf_counter() - start

                progress = ProgressWriter(str(workdir / "progress.json") if method == "sync-json" else None)
                engine = SyncEngine(logging.getLogger("benchmark"), False, 1, True, True,
                                    ".savesync.tmp", BackupManager(workdir / "backups"), progress)
                with patch.object(transport, "open_write", lambda path: timed_context(original_write(path), metrics)), \
                        patch("core.normalized_transport.sha256_file", timed_hash):
                    stats = engine.sync_game("benchmark", "Benchmark", LocalTransport(local), transport,
                                             selector=FileSelector(include_files=(name,)))
                if stats.failed or stats.copied != 1:
                    raise IOError("Full SaveSync transfer failed")
        # All modes get the same SHA256 readback. Full SyncEngine already did it.
        if not method.startswith("sync"):
            verify_started = time.perf_counter()
            metrics.sha256_ok = sha256_file(transport, name) == expected.hexdigest()
            metrics.sha256_seconds = time.perf_counter() - verify_started
        else:
            metrics.sha256_ok = True
        if not metrics.sha256_ok:
            raise IOError("SHA256 mismatch")
        metrics.operation_seconds = time.perf_counter() - started
        metrics.cpu_seconds = time.process_time() - cpu_started
        return metrics.result()
    finally:
        # Remove only these exact benchmark paths, no recursive deletion.
        transport.remove(name + ".savesync.tmp")
        transport.remove(name)


def run_benchmark(sftp, source, remote_dir, repeats=3, methods=METHODS):
    # mkdir must succeed; never reuse or truncate a directory with this name.
    scratch = posixpath.join(remote_dir, "savesync-benchmark-" + uuid.uuid4().hex)
    sftp.mkdir(scratch)
    results = []
    try:
        with tempfile.TemporaryDirectory(prefix="savesync-benchmark-") as tmp:
            for repeat in range(1, repeats + 1):
                # Rotate order to reduce warm-cache/connection-order bias.
                order = list(methods)
                offset = (repeat - 1) % len(order)
                for method in order[offset:] + order[:offset]:
                    result = benchmark_one(sftp, source, scratch, method, repeat, Path(tmp))
                    results.append(result)
                    print(json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        sftp.rmdir(scratch)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--username", required=True)
    parser.add_argument("--remote-dir", required=True, help="Existing directory on the same filesystem as saves")
    parser.add_argument("--key", type=Path)
    parser.add_argument("--password", action="store_true", help="Prompt securely; no password in arguments")
    parser.add_argument("--ask-passphrase", action="store_true")
    parser.add_argument("--known-hosts", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--methods", nargs="+", choices=METHODS, default=list(METHODS))
    parser.add_argument("--tcp-nodelay", action="store_true", help="Diagnostic A/B: disable TCP Nagle")
    parser.add_argument("--output", type=Path, help="Optional JSON report (no credentials)")
    args = parser.parse_args()
    if not args.file.is_file() or args.repeats < 1 or (args.key and args.password):
        parser.error("Provide an existing file, positive repeats, and one authentication method")
    if args.output and args.output.resolve() == args.file.resolve():
        parser.error("Report must not overwrite the source file")
    # Suppress external library logs too: no authentication details in reports.
    logging.getLogger().addHandler(logging.NullHandler())
    logging.getLogger().setLevel(logging.CRITICAL)
    ssh = paramiko.SSHClient()
    ssh.load_system_host_keys()
    if args.known_hosts:
        ssh.load_host_keys(str(args.known_hosts.expanduser()))
    ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
    sock = None
    try:
        sock = socket.create_connection((args.host, args.port), timeout=15)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, int(args.tcp_nodelay))
        ssh.connect(args.host, port=args.port, username=args.username, sock=sock,
                    key_filename=str(args.key.expanduser()) if args.key else None,
                    password=getpass.getpass("SSH password: ") if args.password else None,
                    passphrase=getpass.getpass("Key passphrase: ") if args.ask_passphrase else None,
                    look_for_keys=not (args.key or args.password), allow_agent=not args.password,
                    timeout=15, banner_timeout=15, auth_timeout=15)
        with paramiko.SFTPClient.from_transport(ssh.get_transport(), window_size=8 * 1024**2) as sftp:
            channel = sftp.get_channel()
            channel.settimeout(60)
            metadata = {"paramiko": paramiko.__version__, "python": platform.python_version(),
                        "platform": platform.system(), "tcp_nodelay": args.tcp_nodelay,
                        "ssh_receive_window": channel.in_window_size,
                        "ssh_send_window_initial": channel.out_window_size,
                        "ssh_send_max_packet": channel.out_max_packet_size,
                        "cipher_upload": ssh.get_transport().local_cipher,
                        "source_size_bytes": args.file.stat().st_size}
            print(json.dumps({"environment": metadata}), flush=True)
            results = run_benchmark(sftp, args.file, args.remote_dir, args.repeats, args.methods)
        if args.output:
            args.output.write_text(json.dumps({"environment": metadata, "results": results},
                                             indent=2, ensure_ascii=False), encoding="utf-8")
        return 0
    except Exception as exc:
        # Exception messages may include server-controlled strings. Print only
        # the type; credentials, settings and tracebacks are never logged.
        print(f"Benchmark failed ({type(exc).__name__}); check host key, access and scratch cleanup.",
              file=sys.stderr)
        return 1
    finally:
        ssh.close()
        if sock is not None:
            sock.close()


if __name__ == "__main__":
    raise SystemExit(main())
