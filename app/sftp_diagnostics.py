"""Opt-in benchmark probes; never install these in the production transport.

Record durations/counts only. Do not capture packet contents, authentication
arguments, key material, or exception messages. Durations of nested layers
overlap; only their differences can be used to estimate exclusive time.
"""
from __future__ import annotations

import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch


@contextmanager
def thread_switch_interval(seconds: float | None):
    """Temporary process-wide scheduling experiment, restored on every exit."""
    previous = sys.getswitchinterval()
    if seconds is not None:
        sys.setswitchinterval(seconds)
    try:
        yield
    finally:
        if seconds is not None:
            sys.setswitchinterval(previous)


@dataclass
class CallTimes:
    calls: int = 0
    seconds: float = 0.0
    max_seconds: float = 0.0
    histogram: dict[str, int] = field(default_factory=dict)

    def add(self, elapsed):
        self.calls += 1
        self.seconds += elapsed
        self.max_seconds = max(self.max_seconds, elapsed)
        bounds = ((0.001, "<1ms"), (0.005, "1-5ms"), (0.015, "5-15ms"),
                  (0.030, "15-30ms"), (0.060, "30-60ms"), (0.250, "60-250ms"))
        bucket = next((name for bound, name in bounds if elapsed < bound), ">=250ms")
        self.histogram[bucket] = self.histogram.get(bucket, 0) + 1

    def result(self):
        return {"calls": self.calls, "seconds": self.seconds,
                "mean_ms": self.seconds / max(self.calls, 1) * 1000,
                "max_ms": self.max_seconds * 1000, "histogram": self.histogram}


class SSHTrace:
    def __init__(self, sftp, metrics):
        self.channel = sftp.get_channel()
        self.transport = self.channel.get_transport()
        self.metrics = metrics
        self.main_thread = threading.get_ident()
        self.times: dict[str, CallTimes] = {}
        self.window_empty_calls = 0
        self.stack = ExitStack()

    def _probe(self, obj, method, name):
        original = getattr(obj, method)
        stats = self.times.setdefault(name, CallTimes())

        def measured(*args, **kwargs):
            # Exclude the transport's reader thread and all readback/scanning.
            # In particular, do not subtract another thread's nested timings.
            if not self.metrics.tracking_upload or threading.get_ident() != self.main_thread:
                return original(*args, **kwargs)
            if name == "channel_window" and self.channel.out_window_size == 0:
                self.window_empty_calls += 1
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                stats.add(time.perf_counter() - started)

        self.stack.enter_context(patch.object(obj, method, measured))

    def __enter__(self):
        try:
            self._probe(self.channel, "send", "channel_send")
            self._probe(self.channel, "_wait_for_send_window", "channel_window")
            self._probe(self.transport, "_send_user_message", "transport_send")
            self._probe(self.transport.packetizer, "send_message", "packet_send")
            self._probe(self.transport.packetizer, "write_all", "socket_write_all")
        except BaseException:
            self.stack.close()
            raise
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def result(self):
        data = {name: stats.result() for name, stats in self.times.items()}
        data["window_empty_calls"] = self.window_empty_calls
        packet = self.times["packet_send"].seconds
        data["transport_gate_estimate_seconds"] = max(0, self.times["transport_send"].seconds - packet)
        data["packet_overhead_estimate_seconds"] = max(0, packet - self.times["socket_write_all"].seconds)
        # Above are estimates including probe overhead. Packet overhead also
        # includes lock waits and GIL scheduling; it is NOT encryption CPU time.
        return data


def fit_write_payload(upload) -> int:
    """Fit a complete SFTP WRITE frame into one normal SSH channel send.

    Paramiko 3/4 reserve 64 bytes in Channel._wait_for_send_window. A WRITE
    frame costs 25 bytes plus the handle. Smaller remaining windows may still
    split it; this experiment does not modify SSH windows or packet limits.
    """
    capacity = upload.sftp.get_channel().out_max_packet_size - 64
    payload = capacity - (25 + len(upload.file.handle))
    if payload < 1:
        raise ValueError("SSH channel packet cannot fit an SFTP WRITE header")
    return min(upload.REQUEST_SIZE, payload)
