"""Read-only directory benchmark; never invokes sync, config sync or layout migration."""
from __future__ import annotations

import argparse
import logging
import posixpath
import stat
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from core.config import load_config
from core.sftp_client import connect_sftp
from core.sftp_transport import SftpTransport


class DelayedClient:
    """Deterministic latency fixture, not a measurement of an SSH server."""

    def __init__(self, tree, delay):
        self.tree = tree
        self.delay = delay
        self.closed = False

    def listdir_attr(self, path):
        time.sleep(self.delay)
        if self.closed:
            raise EOFError("closed")
        return self.tree[path]

    def close(self):
        self.closed = True


class DelayedTransport(SftpTransport):
    def _open_scan_client(self):
        return DelayedClient(self.sftp.tree, self.sftp.delay)


def synthetic_tree():
    # 120 directories (including root), 204 files; unicode paths.
    tree = {"/": []}
    for slot in range(17):
        parent = f"/Игрок {slot} é"
        tree["/"].append(SimpleNamespace(filename=parent[1:], st_mode=stat.S_IFDIR))
        tree[parent] = []
        for save in range(6):
            name = f"Сохранение {save}"
            tree[parent].append(SimpleNamespace(filename=name, st_mode=stat.S_IFDIR))
            tree[parent + "/" + name] = [
                SimpleNamespace(filename=f"file-{i}.sav", st_mode=stat.S_IFREG,
                                st_size=1024 + save, st_mtime=1700000000 + slot)
                for i in range(2)]
    return tree


def benchmark(make_transport, repeats, output=None):
    output = output or print
    baseline = None
    baseline_directories = None
    summaries = {}
    all_valid = True
    for channels in (1, 2, 4, 8):
        elapsed = []
        errors = mismatches = 0
        for repeat in range(1, repeats + 1):
            transport = None
            started = time.perf_counter()
            try:
                transport = make_transport(channels)
                files = transport.scan()
                duration = time.perf_counter() - started
                dirs = transport.last_scan_directories
                if baseline is None:
                    if channels != 1:
                        raise RuntimeError("No sequential reference")
                    baseline, baseline_directories = files, set(dirs)
                matches = files == baseline and dirs == baseline_directories
                if not matches:
                    mismatches += 1
                    all_valid = False
                else:
                    elapsed.append(duration)
                output(f"channels={channels} run={repeat} directories={len(dirs)} files={len(files)} "
                       f"seconds={duration:.4f} metadata_match={matches} errors=0 retries=0")
            except Exception as exc:
                errors += 1
                all_valid = False
                # Error text can contain paths/connection settings. Print only its type.
                output(f"channels={channels} run={repeat} seconds={time.perf_counter() - started:.4f} "
                       f"errors=1 error_type={type(exc).__name__} retries=0")
            finally:
                if transport is not None:
                    transport.close()
        if elapsed:
            mean, median = statistics.mean(elapsed), statistics.median(elapsed)
            base = summaries.get(1, {}).get("median", median)
            output(f"channels={channels} mean={mean:.4f}s median={median:.4f}s speedup={base / median:.2f}x "
                   f"errors={errors} mismatches={mismatches} retries=0 valid_runs={len(elapsed)}/{repeats}")
            summaries[channels] = {"mean": mean, "median": median}
        else:
            output(f"channels={channels} mean=n/a median=n/a speedup=n/a errors={errors} "
                   f"mismatches={mismatches} retries=0 valid_runs=0/{repeats}")
    if all_valid and len(summaries) == 4:
        fastest = min(s["median"] for s in summaries.values())
        recommended = min(c for c, s in summaries.items() if s["median"] <= fastest * 1.10)
        output(f"recommended_channels={recommended} (smallest within 10% of fastest median)")
    else:
        output("No recommendation: errors, tree changes or metadata mismatches. Repeat with an idle tree.")
    return 0 if all_valid else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(Path(__file__).resolve().parents[1] / "config/config.yaml"))
    parser.add_argument("--device-config", default=None)
    parser.add_argument("--game", help="Game ID from SaveSync config (required for VPS)")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--synthetic", action="store_true", help="Latency simulation, not a VPS benchmark")
    parser.add_argument("--delay", type=float, default=0.02, help="Synthetic seconds per directory")
    args = parser.parse_args(argv)
    if args.repeats < 2 or not 0 <= args.delay < float("inf"):
        parser.error("--repeats must be >= 2 and --delay must be finite and >= 0")
    if args.synthetic:
        print(f"SYNTHETIC latency={args.delay}s/directory; no SSH connection; not a VPS result")
        tree = synthetic_tree()
        return benchmark(lambda n: DelayedTransport(DelayedClient(tree, args.delay), "/", n), args.repeats)
    if not args.game:
        parser.error("--game is required")
    ssh = initial = None
    # Suppress connector error strings too: reports never include auth/settings.
    logger = logging.getLogger("sftp-scan-benchmark")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    try:
        config = load_config(args.config, args.device_config)
        if config.storage_mode != "sftp":
            parser.error("Existing config must select storage.mode: sftp")
        if args.game not in {g.game_id for g in config.games}:
            parser.error("--game must match an existing game ID")
        settings = config.section("sftp")
        # Exactly one SSH connection, no connection retries in the benchmark.
        ssh, initial = connect_sftp({**settings, "retries": 1}, logger)
        root = posixpath.join(str(config.section("paths")["sftp_sync_root"]), args.game)
        factory = SftpTransport(initial, root, scan_timeout=float(settings.get("scan_timeout_seconds", 30)))

        def make_transport(channels):
            # Fresh primary SFTP session for each run on the same SSH transport.
            return SftpTransport(factory._open_scan_client(), root, channels, factory.scan_timeout)

        print("READ-ONLY VPS benchmark; includes SFTP channel startup; retries=0; SSH connect excluded")
        initial.close()
        # Keep only the Transport reference available to the factory after close.
        # Paramiko's closed channel retains get_transport().
        return benchmark(make_transport, args.repeats)
    except Exception as exc:
        print(f"Benchmark failed: {type(exc).__name__}; details/settings omitted", file=sys.stderr)
        return 1
    finally:
        if initial is not None:
            initial.close()
        if ssh is not None:
            ssh.close()


if __name__ == "__main__":
    sys.exit(main())
