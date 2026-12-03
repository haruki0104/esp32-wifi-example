#!/usr/bin/env python3
"""Merge CSI1 streams from several RX nodes into one timeline.

M0 host half of docs/csi-multi-node-design.md. Each RX node sends its own
UDP stream (same host and port; the frame carries `node_id`), and this tool:

- keys frames by `(node_id, sequence)` so duplicates and gaps are explicit;
- fits an affine map from each node's `rx_ts_us` onto the host clock, so the
  merged timeline is not hostage to UDP arrival jitter. The live path fits
  against `CLOCK_MONOTONIC` (a wall-clock step or NTP slew must not move the
  slope); `captured_at_utc` in the JSONL stays true wall clock, and a
  `host_mono` field is recorded so an archive can be re-fitted the same way;
- resamples the corrected times onto a fixed grid (`--dt`), emitting an
  explicit `is_gap` row per node and bucket instead of interpolating through
  a hole;
- writes one JSONL per node (the raw records, unchanged) plus a long-format
  merged CSV;
- reports each node's measured frames/s and warns when it falls under
  `--rate-floor` (5 fps, the M0 abort floor).

`--dt` defaults to 0.2 s because M0 measured ~10 frames/s per node: a 0.05 s
grid leaves half the buckets empty and every empty bucket reads as loss
downstream. Pass a smaller grid only for a stream that is actually faster.

Long CSV columns: `t_unix, node_id, amp_mean, amp_std, rssi_dbm, frames,
is_gap`. One row per (bucket, node); `frames == 0` and `is_gap == 1` mean the
node delivered nothing in that bucket. Rows are ordered by time, then node.

Examples:
  python3 tools/csi_aggregate.py --port 5005 -o captures/m0
  python3 tools/csi_aggregate.py --replay captures/n1.jsonl captures/n2.jsonl \\
      -o /tmp/m0 --dt 0.2
"""

import argparse
import csv
import heapq
import json
import math
import socket
import statistics
import sys
import time
from collections import deque
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path

from csi_frame import amplitude_spectrum
from csi_read import (
    KNOWN_CHIPS,
    MAX_FRAME_SIZE,
    NODE_ID_TX,
    frame_to_record,
    parse_frame,
)

DEFAULT_DT = 0.2
DEFAULT_RATE_FLOOR = 5.0
DEFAULT_FIT_WINDOW_S = 120.0
MIN_FIT_PAIRS = 20
TRIM_FRACTION = 0.10
# Refitting the clock on every frame costs O(window) per frame, which turns a
# ten-minute capture into minutes of wall time for no accuracy gain: the slack
# over 20 frames (0.5 s at 40 fps) moves a corrected timestamp by microseconds.
REFIT_EVERY_PAIRS = 20

CSV_COLUMNS = [
    "t_unix",
    "node_id",
    "amp_mean",
    "amp_std",
    "rssi_dbm",
    "frames",
    "is_gap",
]


def fit_clock(pairs, trim=TRIM_FRACTION):
    """Least-squares affine map node seconds -> host seconds.

    `pairs` is an iterable of (node_seconds, host_seconds). Returns
    (slope, intercept, rms_ms, used). The worst `trim` fraction of residuals
    is dropped once before the final fit, so a scheduling hiccup or a
    reordered datagram cannot tilt the slope.
    """
    pts = [(float(x), float(y)) for x, y in pairs]
    if len(pts) < 2:
        raise ValueError("need at least two clock pairs")

    def solve(sample):
        n = len(sample)
        sum_x = 0.0
        sum_y = 0.0
        for x, y in sample:
            sum_x += x
            sum_y += y
        mean_x = sum_x / n
        mean_y = sum_y / n
        sxx = 0.0
        sxy = 0.0
        for x, y in sample:
            dx = x - mean_x
            sxx += dx * dx
            sxy += dx * (y - mean_y)
        if sxx == 0:
            return 1.0, mean_y - mean_x
        slope = sxy / sxx
        return slope, mean_y - slope * mean_x

    slope, intercept = solve(pts)
    if trim > 0 and len(pts) >= 8:
        keep = max(2, int(round(len(pts) * (1.0 - trim))))
        residuals = heapq.nsmallest(
            keep,
            ((abs(y - (slope * x + intercept)), x, y) for x, y in pts),
            key=lambda item: item[0],
        )
        kept = [(x, y) for _, x, y in residuals]
        slope, intercept = solve(kept)
        pts = kept

    rms = math.sqrt(
        sum((y - (slope * x + intercept)) ** 2 for x, y in pts) / len(pts)
    )
    return slope, intercept, rms * 1000.0, len(pts)


def seq_gap(previous, current):
    """Forward gap between two wrapped uint32 sequences (0 = contiguous)."""
    if previous is None:
        return 0
    diff = (int(current) - int(previous)) & 0xFFFFFFFF
    return diff - 1 if 0 < diff < 0x80000000 else 0


def bucket_index(t_unix, dt):
    """Fixed-grid bucket for a timestamp; negative times keep their sign.

    The tiny epsilon absorbs float division error (10.2 / 0.1 evaluates to
    101.99999999999999), which would otherwise push a boundary frame into
    the previous bucket.
    """
    if dt <= 0:
        raise ValueError("dt must be positive")
    return int(math.floor(float(t_unix) / dt + 1e-9))


class NodeStream:
    """Per-node bookkeeping: dedupe, gaps, clock fit, bucket aggregation."""

    def __init__(self, node_id, dt, fit_window_s=DEFAULT_FIT_WINDOW_S,
                 clock=None):
        self.node_id = int(node_id)
        self.chip: int | None = None
        self.dt = float(dt)
        self.fit_window_s = float(fit_window_s)
        self.clock = clock or LinearClock(fit_window_s)
        self.last_seq = None
        self.seen = deque(maxlen=256)
        self.frames = 0
        self.duplicates = 0
        self.gaps = 0
        self.last_mac = None
        self.mac_changes = 0
        self.buckets = {}
        self.first_host = None
        self.last_host = None

    @property
    def span_s(self):
        """Seconds between the first and last frame this node delivered."""
        if self.first_host is None or self.last_host is None:
            return 0.0
        return self.last_host - self.first_host

    @property
    def rate(self):
        """Measured frames/s over the node's own span (0.0 when it cannot)."""
        span = self.span_s
        if span <= 0 or self.frames == 0:
            return 0.0
        return self.frames / span

    def add(self, sequence, payload, first_word_invalid, rssi, host_time,
            node_time_s=None, mac=None):
        """Register one frame; returns False when it is a duplicate."""
        seq = int(sequence) & 0xFFFFFFFF
        if seq in self.seen:
            self.duplicates += 1
            return False
        self.seen.append(seq)

        self.gaps += seq_gap(self.last_seq, seq)
        self.last_seq = seq

        if self.first_host is None:
            self.first_host = float(host_time)
        self.last_host = float(host_time)

        # The TX MAC should never change for a node: a new one means the board
        # re-associated to a different AP (the fallback network) and its frames
        # are no longer the measurement link.
        if mac is not None:
            if self.last_mac is not None and bytes(mac) != self.last_mac:
                self.mac_changes += 1
            self.last_mac = bytes(mac)

        if node_time_s is not None:
            self.clock.add(node_time_s, host_time)
            corrected = self.clock.map(node_time_s, fallback=host_time)
        else:
            corrected = host_time

        spectrum = amplitude_spectrum(payload, first_word_invalid)
        index = bucket_index(corrected, self.dt)
        bucket = self.buckets.setdefault(
            index, {"amp": [], "rssi": [], "frames": 0})
        bucket["amp"].append(statistics.fmean(spectrum))
        bucket["amp_std"] = (
            statistics.pstdev(spectrum) if len(spectrum) > 1 else 0.0)
        bucket["rssi"].append(int(rssi))
        bucket["frames"] += 1
        self.frames += 1
        return True

    def flush_before(self, t_unix):
        """Yield (t_unix, row_dict) for buckets strictly older than t_unix."""
        cutoff = bucket_index(t_unix, self.dt)
        for index in sorted(i for i in self.buckets if i < cutoff):
            yield from self._emit(index)

    def flush_all(self):
        for index in sorted(self.buckets):
            yield from self._emit(index)

    def _emit(self, index):
        bucket = self.buckets.pop(index)
        amp_means = bucket["amp"]
        yield index * self.dt, {
            "node_id": self.node_id,
            "amp_mean": statistics.fmean(amp_means),
            "amp_std": bucket.get("amp_std", 0.0),
            "rssi_dbm": statistics.fmean(bucket["rssi"]),
            "frames": bucket["frames"],
            "is_gap": 0,
        }

    def gap_rows(self, start_index, end_index):
        """Explicit holes so downstream code cannot mistake silence for data."""
        for index in range(start_index, end_index):
            if index in self.buckets:
                continue
            yield index * self.dt, {
                "node_id": self.node_id,
                "amp_mean": None,
                "amp_std": None,
                "rssi_dbm": None,
                "frames": 0,
                "is_gap": 1,
            }


class LinearClock:
    """Sliding affine map from node time to host time."""

    def __init__(self, window_s=DEFAULT_FIT_WINDOW_S, min_pairs=MIN_FIT_PAIRS,
                 max_offset_s=5.0, refit_every=REFIT_EVERY_PAIRS):
        self.window_s = float(window_s)
        self.min_pairs = int(min_pairs)
        self.max_offset_s = float(max_offset_s)
        self.refit_every = max(1, int(refit_every))
        self.pairs = deque()
        self.slope = 1.0
        self.intercept = 0.0
        self.rms_ms = 0.0
        self.fitted_pairs = 0
        self.since_fit = 0
        self.refits = 0
        self.ready = False
        self.fallbacks = 0

    def add(self, node_s, host_s):
        self.pairs.append((float(node_s), float(host_s)))
        newest = self.pairs[-1][0]
        while self.pairs and self.pairs[0][0] < newest - self.window_s:
            self.pairs.popleft()
        self.since_fit += 1
        if len(self.pairs) < self.min_pairs:
            return
        # Refit at a bounded cadence; see REFIT_EVERY_PAIRS for the error budget.
        if self.ready and self.since_fit < self.refit_every:
            return
        self.slope, self.intercept, self.rms_ms, self.fitted_pairs = (
            fit_clock(self.pairs))
        self.since_fit = 0
        self.refits += 1
        self.ready = True

    def map(self, node_s, fallback):
        """Node seconds -> host-clock seconds, or `fallback` when untrusted.

        Until the fit has enough pairs, node and host clocks share no epoch
        (they differ by boot time, tens of thousands of seconds), so arrival
        time is the only safe timeline. After that, a corrected time that
        disagrees with arrival by more than `max_offset_s` is treated as a
        clock reset rather than trusted.
        """
        if not self.ready:
            return float(fallback)
        corrected = self.slope * float(node_s) + self.intercept
        if abs(corrected - float(fallback)) > self.max_offset_s:
            self.fallbacks += 1
            return float(fallback)
        return corrected

    @property
    def ppm(self):
        return (self.slope - 1.0) * 1e6


def record_from_jsonl(record):
    """Normalise one archived JSONL record to the fields the aggregator needs."""
    node_id = record.get("node_id")
    if node_id in (None, 0):
        raise ValueError("record has no node_id (v1 capture or unset CSI_NODE_ID)")
    payload = bytes.fromhex(record.get("csi_payload_hex", ""))
    stamp = record.get("captured_at_utc")
    if stamp:
        host_time = datetime.fromisoformat(stamp).timestamp()
    else:
        host_time = float(record["unix_time"])
    rx_ts_us = record.get("rx_ts_us")
    return {
        "node_id": int(node_id),
        "chip": int(record.get("chip", 1)),
        "sequence": int(record["sequence"]),
        "payload": payload,
        "first_word_invalid": bool(record.get("first_word_invalid", False)),
        "rssi": int(record.get("rssi_dbm", 0)),
        "mac": bytes.fromhex(record.get("source_mac", "").replace(":", "")),
        "host_time": host_time,
        # Newer archives also carry the monotonic receipt time (W0-1); replay
        # prefers it so a wall-clock step in the original run cannot tilt the
        # fitted slope.
        "host_mono": record.get("host_mono"),
        "node_time_s": (rx_ts_us / 1e6) if rx_ts_us else None,
    }


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in CSV_COLUMNS})


def merged_rows(streams, start_index, end_index, dt):
    """Long-format rows for a bucket range, gaps included, time-ordered."""
    for index in range(start_index, end_index):
        t_unix = index * dt
        for stream in streams:
            bucket = stream.buckets.get(index)
            if bucket is None:
                yield t_unix, {
                    "t_unix": t_unix,
                    "node_id": stream.node_id,
                    "amp_mean": None,
                    "amp_std": None,
                    "rssi_dbm": None,
                    "frames": 0,
                    "is_gap": 1,
                }
            else:
                amp_means = bucket["amp"]
                yield t_unix, {
                    "t_unix": t_unix,
                    "node_id": stream.node_id,
                    "amp_mean": statistics.fmean(amp_means),
                    "amp_std": bucket.get("amp_std", 0.0),
                    "rssi_dbm": statistics.fmean(bucket["rssi"]),
                    "frames": bucket["frames"],
                    "is_gap": 0,
                }


def replay(paths, dt):
    """Build node streams from archived JSONL files (no hardware needed).

    Records written by the live path carry `host_mono`; when present the fit
    uses the monotonic receipt time plus a constant offset taken from the first
    such record, so `t_unix` still reads as unix time while a wall-clock step in
    the original run cannot tilt the slope. Older archives fall back to the
    archived wall timestamp.
    """
    streams = {}
    mono_offset = None
    for path in paths:
        with Path(path).open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = record_from_jsonl(json.loads(line))
                except (ValueError, KeyError) as error:
                    print(f"{path}: skipped record ({error})", file=sys.stderr)
                    continue
                if record["host_mono"] is not None:
                    if mono_offset is None:
                        mono_offset = record["host_time"] - float(
                            record["host_mono"])
                    host_time = float(record["host_mono"]) + mono_offset
                else:
                    host_time = record["host_time"]
                stream = streams.get(record["node_id"])
                if stream is None:
                    stream = streams[record["node_id"]] = NodeStream(
                        record["node_id"], dt)
                stream.chip = record["chip"]
                stream.add(
                    sequence=record["sequence"],
                    payload=record["payload"],
                    first_word_invalid=record["first_word_invalid"],
                    rssi=record["rssi"],
                    host_time=host_time,
                    node_time_s=record["node_time_s"],
                    mac=record["mac"],
                )
    return streams


def run_live(listen, port, dt, duration, output_dir, expected_nodes,
             expected_chips: Collection[int] = KNOWN_CHIPS):
    """Receive all RX streams on one socket; node_id comes from the frame."""
    streams = {}
    writers = {}
    frame_total = 0
    malformed = 0
    seen_tx = 0
    started = time.monotonic()
    # One fixed offset from the monotonic clock: the fitted timeline must not
    # move when the wall clock is slewed or stepped, but t_unix should still
    # look like unix time for anyone reading the CSV.
    epoch_offset = time.time() - started
    deadline = started + duration if duration else None
    last_flush = started

    def writer_for(node_id):
        handle = writers.get(node_id)
        if handle is None:
            path = output_dir / f"node-{node_id}.jsonl"
            handle = writers[node_id] = path.open("a", encoding="utf-8")
        return handle

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((listen, port))
            sock.settimeout(0.25)
            while deadline is None or time.monotonic() < deadline:
                try:
                    datagram, addr = sock.recvfrom(MAX_FRAME_SIZE + 1)
                except socket.timeout:
                    continue
                host_mono = time.monotonic()
                # Fit and bucket on the monotonic clock (see DEFAULT_FIT note).
                host_time = host_mono + epoch_offset
                try:
                    frame = parse_frame(datagram, expected_chips)
                except ValueError as error:
                    malformed += 1
                    print(f"Ignored malformed datagram from {addr[0]}: {error}",
                          file=sys.stderr)
                    continue
                if frame.role == "tx" or frame.node_id == NODE_ID_TX:
                    seen_tx += 1
                    continue
                if expected_nodes and frame.node_id not in expected_nodes:
                    print(f"Warning: unexpected node_id {frame.node_id} from "
                          f"{addr[0]}", file=sys.stderr)
                stream = streams.get(frame.node_id)
                if stream is None:
                    stream = streams[frame.node_id] = NodeStream(
                        frame.node_id, dt)
                stream.chip = frame.chip
                stream.add(
                    sequence=frame.sequence,
                    payload=frame.payload,
                    first_word_invalid=frame.first_word_invalid,
                    rssi=frame.rssi,
                    host_time=host_time,
                    node_time_s=((frame.rx_ts_us / 1e6)
                                 if frame.rx_ts_us else None),
                    mac=frame.mac,
                )
                record = frame_to_record(frame)
                record["sender_ip"] = addr[0]
                record["sender_port"] = addr[1]
                # Monotonic receipt time: lets a future re-analysis fit against
                # a clock the wall clock cannot move (W0-1).
                record["host_mono"] = host_mono
                writer_for(frame.node_id).write(json.dumps(record) + "\n")
                frame_total += 1
                if time.monotonic() - last_flush >= 1.0:
                    for handle in writers.values():
                        handle.flush()
                    last_flush = time.monotonic()
    finally:
        for handle in writers.values():
            handle.close()

    return streams, frame_total, malformed, seen_tx


def summarise(streams, output_dir, dt, rate_floor=None):
    lines = []
    low_rate = []
    for node_id in sorted(streams):
        stream = streams[node_id]
        lines.append(
            f"node {node_id} (chip {stream.chip}): {stream.frames} frames "
            f"({stream.rate:.2f}/s), "
            f"{stream.gaps} seq gaps, "
            f"{stream.duplicates} duplicates, "
            f"txmac {stream.last_mac.hex() if stream.last_mac else '?'}"
            f"{f', {stream.mac_changes} TX-MAC CHANGES (wrong AP!)' if stream.mac_changes else ''}, "
            f"clock {stream.clock.ppm:+.1f} ppm rms {stream.clock.rms_ms:.2f} ms"
            f"{f', {stream.clock.fallbacks} arrival fallbacks' if stream.clock.fallbacks else ''}"
        )
        if rate_floor is not None and stream.rate < rate_floor:
            low_rate.append(node_id)
    rows = 0
    if streams:
        indices = [i for s in streams.values() for i in s.buckets]
        if indices:
            rows = (max(indices) - min(indices) + 1) * len(streams)
    lines.append(f"{len(streams)} node(s), {rows} merged rows at dt={dt}s")
    return "\n".join(lines), low_rate


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("-p", "--port", type=int, default=5005)
    parser.add_argument("--replay", nargs="+", type=Path, default=None,
                        help="one or more v2 JSONL captures instead of UDP")
    parser.add_argument("--dt", type=float, default=DEFAULT_DT,
                        help=f"resample grid in seconds (default {DEFAULT_DT}, "
                             "sized for the measured ~10 frames/s)")
    parser.add_argument("--rate-floor", type=float, default=DEFAULT_RATE_FLOOR,
                        help="warn when a node's measured rate is below this "
                             "many frames/s (default "
                             f"{DEFAULT_RATE_FLOOR}, the M0 abort floor)")
    parser.add_argument("--strict", action="store_true",
                        help="exit non-zero when any node is below --rate-floor")
    parser.add_argument("--nodes", default="",
                        help="expected node ids, comma separated (warns on others)")
    parser.add_argument("--chips", default="1,2",
                        help="accepted chip ids, comma separated "
                             "(1 = ESP32, 2 = ESP32-S3; default 1,2)")
    parser.add_argument("--duration", type=float, default=0,
                        help="stop after N seconds of live capture (0 = Ctrl-C)")
    parser.add_argument("-o", "--output-dir", type=Path, default=None,
                        help="output directory (default captures/agg-<UTC>)")
    args = parser.parse_args(argv)

    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.dt <= 0:
        parser.error("--dt must be positive")
    if args.rate_floor < 0:
        parser.error("--rate-floor must be 0 or greater")
    if args.duration < 0:
        parser.error("--duration must be 0 or greater")
    expected = {int(part) for part in args.nodes.split(",") if part.strip()}
    try:
        expected_chips = {int(part) for part in args.chips.split(",")
                          if part.strip()}
    except ValueError:
        parser.error("--chips must be comma-separated integers")
    unsupported = expected_chips - KNOWN_CHIPS
    if unsupported:
        parser.error(
            f"unsupported chip id(s) {sorted(unsupported)}; "
            f"this host understands {sorted(KNOWN_CHIPS)}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = args.output_dir or Path("captures") / f"agg-{stamp}"
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.replay:
        try:
            streams = replay(args.replay, args.dt)
        except OSError as error:
            print(f"cannot read replay input: {error}", file=sys.stderr)
            return 2
        frame_total = sum(s.frames for s in streams.values())
        malformed = seen_tx = 0
    else:
        print(f"Aggregating CSI1 v2 streams on {args.listen}:{args.port}")
        print("Press Ctrl-C to stop.")
        try:
            streams, frame_total, malformed, seen_tx = run_live(
                args.listen, args.port, args.dt, args.duration,
                output_dir, expected, expected_chips)
        except KeyboardInterrupt:
            print("\nStopped by user.")
            streams, frame_total, malformed, seen_tx = {}, 0, 0, 0
        except OSError as error:
            print(f"aggregator failed: {error}", file=sys.stderr)
            return 2

    if not streams:
        print("No frames aggregated; nothing written.", file=sys.stderr)
        return 1

    indices = [i for s in streams.values() for i in s.buckets]
    start, end = min(indices), max(indices) + 1
    csv_path = output_dir / "merged.csv"
    write_csv(csv_path, (row for _, row in merged_rows(
        list(streams.values()), start, end, args.dt)))
    summary, low_rate = summarise(streams, output_dir, args.dt, args.rate_floor)
    print(summary)
    print(f"frames={frame_total} malformed={malformed} tx_frames_ignored={seen_tx}")
    print(f"wrote {csv_path}")
    if low_rate:
        print(f"WARNING: node(s) {low_rate} below --rate-floor "
              f"{args.rate_floor} frames/s", file=sys.stderr)
        if args.strict:
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
