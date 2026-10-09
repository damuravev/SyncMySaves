"""Read-only local input; uploads only into an exclusively created scratch dir."""
from __future__ import annotations

import argparse
import cProfile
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
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from unittest.mock import patch

import paramiko
import cryptography

from core.backup import BackupManager
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core import normalized_transport
from core.progress import ProgressWriter
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine
from core.verifier import sha256_file
from sftp_diagnostics import SSHTrace, fit_write_payload, thread_switch_interval


METHODS = ("putfo", "legacy", "transport", "sync", "sync-json")
DIAGNOSTIC_METHODS = ("transport", "transport-fit", "transport-switch", "transport-fit-switch")
ALL_METHODS = METHODS + DIAGNOSTIC_METHODS[1:]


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
    source_read_seconds: float = 0.0
    thread_switch_seconds: float = 0.0
    write_payload_min_bytes: int = 0
    write_payload_max_bytes: int = 0
    ssh_trace: dict | None = None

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


class TimedReader(TimedFile):
    def read(self, size=-1):
        started = time.perf_counter()
        try:
            return self.file.read(size)
        finally:
            self.metrics.source_read_seconds += time.perf_counter() - started

    def __exit__(self, *exc):
        return self.file.__exit__(*exc)


@contextmanager
def timed_context(context, metrics, profiler=None):
    started = time.perf_counter()
    transfer_started = started
    metrics.tracking_upload = True
    if profiler is not None:
        profiler.enable()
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
            if profiler is not None:
                profiler.disable()
    else:
        started = time.perf_counter()
        try:
            context.__exit__(None, None, None)
        finally:
            metrics.close_seconds += time.perf_counter() - started
            metrics.transfer_seconds += time.perf_counter() - transfer_started
            metrics.tracking_upload = False
            if profiler is not None:
                profiler.disable()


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
            size = len(args[-1])
            metrics.write_payload_min_bytes = min(metrics.write_payload_min_bytes or size, size)
            metrics.write_payload_max_bytes = max(metrics.write_payload_max_bytes, size)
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


@contextmanager
def fitted_write(transport, name):
    with transport.open_write(name) as upload:
        upload.REQUEST_SIZE = fit_write_payload(upload)
        yield upload


def benchmark_one(sftp, source, remote_root, method, repeat, workdir,
                  trace_ssh=False, profile_dir=None):
    size = source.stat().st_size
    metrics = Measurements(method, repeat, size)
    metrics.tracking_upload = False
    switch = 0.001 if method.endswith("-switch") else None
    profiler = cProfile.Profile() if profile_dir is not None else None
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
        trace = SSHTrace(sftp, metrics) if trace_ssh else None
        with thread_switch_interval(switch), response_timings(sftp, metrics), \
                trace if trace is not None else nullcontext():
            metrics.thread_switch_seconds = sys.getswitchinterval()
            if method == "putfo":
                with TimedReader(source.open("rb"), metrics) as file:
                    if profiler is not None:
                        profiler.enable()
                    try:
                        sftp.putfo(file, posixpath.join(remote_root, name), file_size=size, confirm=True)
                    finally:
                        if profiler is not None:
                            profiler.disable()
            elif method == "legacy" or method.startswith("transport"):
                context = (legacy_write(sftp, posixpath.join(remote_root, name)) if method == "legacy"
                           else fitted_write(transport, name) if "-fit" in method
                           else transport.open_write(name))
                with TimedReader(source.open("rb"), metrics) as src, timed_context(context, metrics, profiler) as dst:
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
                local_transport = LocalTransport(local)
                original_read = local_transport.open_read
                with patch.object(transport, "open_write", lambda path: timed_context(original_write(path), metrics, profiler)), \
                        patch.object(local_transport, "open_read", lambda path: TimedReader(original_read(path), metrics)), \
                        patch("core.normalized_transport.sha256_file", timed_hash):
                    stats = engine.sync_game("benchmark", "Benchmark", local_transport, transport,
                                             selector=FileSelector(include_files=(name,)))
                if stats.failed or stats.copied != 1:
                    raise IOError("Full SaveSync transfer failed")
        if trace is not None:
            metrics.ssh_trace = trace.result()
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
        if profiler is not None:
            profiler.disable()
        # Remove only these exact benchmark paths, no recursive deletion.
        try:
            transport.remove(name + ".savesync.tmp")
            transport.remove(name)
        finally:
            if profiler is not None:
                profiler.dump_stats(str(profile_dir / f"{repeat}-{method}.pstats"))


def run_benchmark(sftp, source, remote_dir, repeats=3, methods=METHODS,
                  trace_ssh=False, profile_dir=None, on_result=None):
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
                    result = benchmark_one(sftp, source, scratch, method, repeat, Path(tmp),
                                           trace_ssh=trace_ssh, profile_dir=profile_dir)
                    results.append(result)
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                    if on_result is not None:
                        on_result(result)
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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--methods", nargs="+", choices=ALL_METHODS)
    modes.add_argument("--diagnostic-suite", action="store_true",
                       help="Compare baseline, SSH frame fitting, 1ms thread switching, and both")
    parser.add_argument("--trace-ssh", action="store_true", help="Measure SSH layers; durations overlap")
    parser.add_argument("--profile-dir", type=Path, help="Save upload-only cProfile data in a new run subdirectory")
    parser.add_argument("--tcp-nodelay", action="store_true", help="Diagnostic A/B: disable TCP Nagle")
    parser.add_argument("--send-buffer-kib", type=int,
                        help="Diagnostic A/B on a fresh connection: request SO_SNDBUF in KiB")
    parser.add_argument("--output", type=Path, help="Optional JSON report (no credentials)")
    args = parser.parse_args()
    methods = args.methods or (DIAGNOSTIC_METHODS if args.diagnostic_suite else METHODS)
    if not args.file.is_file() or args.repeats < 1 or (args.key and args.password):
        parser.error("Provide an existing file, positive repeats, and one authentication method")
    if args.send_buffer_kib is not None and not 1 <= args.send_buffer_kib <= 65536:
        parser.error("Send buffer must be between 1 and 65536 KiB")
    if args.output and args.output.resolve() == args.file.resolve():
        parser.error("Report must not overwrite the source file")
    # Suppress external library logs too: no authentication details in reports.
    logging.getLogger().addHandler(logging.NullHandler())
    logging.getLogger().setLevel(logging.CRITICAL)
    ssh = paramiko.SSHClient()
    sock = None
    report = {"status": "running", "results": []}

    def save_report():
        if args.output:
            args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    def result_ready(result):
        report["results"].append(result)
        save_report()

    try:
        ssh.load_system_host_keys()
        if args.known_hosts:
            ssh.load_host_keys(str(args.known_hosts.expanduser()))
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        profile_dir = None
        if args.profile_dir:
            profile_dir = args.profile_dir / ("run-" + uuid.uuid4().hex)
            profile_dir.mkdir(parents=True)
        sock = socket.create_connection((args.host, args.port), timeout=15)
        send_buffer_initial = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        if args.send_buffer_kib is not None:
            # Apply only to this new benchmark connection. On Windows an
            # explicit SO_SNDBUF disables dynamic buffering; setting the old
            # numeric size again would not restore the untouched baseline.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, args.send_buffer_kib * 1024)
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
                        "thread_switch_seconds_initial": sys.getswitchinterval(),
                        "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
                        "cryptography": cryptography.__version__,
                        "socket_send_buffer_initial_bytes": send_buffer_initial,
                        "socket_send_buffer_requested_bytes": args.send_buffer_kib * 1024 if args.send_buffer_kib else None,
                        "socket_send_buffer_actual_bytes": sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF),
                        "socket_receive_buffer_bytes": sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF),
                        "source_size_bytes": args.file.stat().st_size}
            print(json.dumps({"environment": metadata}), flush=True)
            report["environment"] = metadata
            save_report()
            run_benchmark(sftp, args.file, args.remote_dir, args.repeats, methods,
                          trace_ssh=args.trace_ssh or args.diagnostic_suite,
                          profile_dir=profile_dir, on_result=result_ready)
        report["status"] = "completed"
        save_report()
        return 0
    except Exception as exc:
        # Exception messages may include server-controlled strings. Print only
        # the type; credentials, settings and tracebacks are never logged.
        print(f"Benchmark failed ({type(exc).__name__}); check host key, access and scratch cleanup.",
              file=sys.stderr)
        report["status"] = "failed"
        report["error_type"] = type(exc).__name__
        return 1
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        return 130
    finally:
        ssh.close()
        if sock is not None:
            sock.close()
        try:
            save_report()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
