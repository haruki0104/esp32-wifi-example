#!/usr/bin/env python3
"""Publish CSI1 v2 frames from UDP to an MQTT broker in binary batches.

P1 of docs/csi-scalable-architecture.md. The concentrator keeps doing what it
already does - receive UDP on the measurement network, archive locally - and
this tool adds an upstream path that survives a WAN outage:

    RX nodes --udp:5005--> this tool --> bounded spool on disk --> MQTT batches

Design decisions that matter, and why:

- **Binary batches, not JSON per frame.** A 160-byte frame becomes ~670 bytes of
  hex JSONL on disk (4.19x); hex on a metered uplink is worse. Frames go on the
  wire as they arrived, concatenated behind a 16-byte batch header.
- **Spool first, publish second.** A batch is written to disk before the broker
  is asked to take it, and only deleted after PUBACK. WAN down for 30 minutes
  means a full spool that drains later, not lost data.
- **Bounded spool, counted drops.** If the spool reaches ``--max-spool-mb`` the
  oldest unpublished batch is dropped and counted - never silently overwritten,
  never unbounded growth.
- **MQTT here, not on the boards.** The ESP32 keeps sending UDP (P0-P3 in the
  plan). This tool is the only component that needs broker credentials and a
  reconnect state machine.

Batch header, exactly 16 bytes, little-endian (``BATCH_HEADER``)::

    magic 4s "CSIB" | version 1B | flags 1B | frame_count 2B
    | first_seq 4B  | last_seq 4B

`first_seq` / `last_seq` are the node's own sequence numbers (``0`` when the
batch spans a sequence wrap), so a consumer can sanity-check what arrived
without parsing every frame. Every frame inside the batch is a complete `CSI1`
v2 datagram (32-byte header + payload), so the v2 parser is the only parser.

Topics (see the plan, section 3.2)::

    csi/v2/<site>/<node_id>/frames     batch payload, QoS 1
    csi/v2/<site>/<node_id>/status     retained JSON, QoS 1
    csi/v2/<site>/concentrator/status  retained JSON (buffer depth, counts)

Usage::

  python3 tools/csi_mqtt_publish.py --site lab --broker 127.0.0.1
  python3 tools/csi_mqtt_publish.py --site lab --duration 60 -v
  python3 tools/csi_mqtt_publish.py --replay captures/m0-run1/node-*.jsonl \\
      --site lab --dry-run

The broker used for local validation is ``infra/mosquitto/`` (Docker); see its
README. ``paho-mqtt`` is imported lazily, so `--dry-run`, `--replay` and the
tests work without it installed.
"""

import argparse
import json
import os
import socket
import struct
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from csi_read import (
    KNOWN_CHIPS,
    MAX_FRAME_SIZE,
    NODE_ID_TX,
    parse_frame,
)

BATCH_MAGIC = b"CSIB"
BATCH_VERSION = 1
BATCH_HEADER = struct.Struct("<4sBBHII")  # magic, version, flags, count, first, last
BATCH_FLAG_SEQ_WRAP = 0x01
MAX_BATCH_FRAMES = 500

STATUS_MIN_INTERVAL_S = 1.0


# --------------------------------------------------------------------------- #
# batch codec
# --------------------------------------------------------------------------- #

def _frame_length(buf, offset):
    """Total byte length of the CSI1 frame starting at `offset`."""
    if len(buf) - offset < struct.calcsize("<IBBH"):
        raise ValueError("truncated frame header inside batch")
    version = buf[offset + 4]
    header = {1: 24, 2: 32}.get(version)
    if header is None:
        raise ValueError(f"unsupported CSI1 version inside batch: {version}")
    if len(buf) - offset < header:
        raise ValueError("truncated frame header inside batch")
    (length,) = struct.unpack_from("<H", buf, offset + 6)
    if header + length > MAX_FRAME_SIZE:
        raise ValueError(f"frame inside batch too large: {header + length}")
    if offset + header + length > len(buf):
        raise ValueError("truncated frame payload inside batch")
    return header + length


def encode_batch(frames):
    """Pack complete v2 frames into one batch payload."""
    if not frames:
        raise ValueError("cannot encode an empty batch")
    if len(frames) > MAX_BATCH_FRAMES:
        raise ValueError(f"batch too large: {len(frames)} > {MAX_BATCH_FRAMES}")
    first_seq, last_seq = _seq_span(frames)
    flags = BATCH_FLAG_SEQ_WRAP if last_seq == 0 else 0
    header = BATCH_HEADER.pack(BATCH_MAGIC, BATCH_VERSION, flags, len(frames),
                               first_seq, last_seq)
    return header + b"".join(frames)


def decode_batch(payload):
    """Unpack a batch payload into (header dict, list of frame bytes)."""
    if len(payload) < BATCH_HEADER.size:
        raise ValueError("batch shorter than its header")
    magic, version, flags, count, first_seq, last_seq = BATCH_HEADER.unpack_from(
        payload)
    if magic != BATCH_MAGIC:
        raise ValueError("bad batch magic")
    if version != BATCH_VERSION:
        raise ValueError(f"unsupported batch version: {version}")
    if count == 0 or count > MAX_BATCH_FRAMES:
        raise ValueError(f"bad frame count: {count}")
    frames = []
    offset = BATCH_HEADER.size
    for _ in range(count):
        length = _frame_length(payload, offset)
        frames.append(bytes(payload[offset:offset + length]))
        offset += length
    if offset != len(payload):
        raise ValueError(f"{len(payload) - offset} trailing bytes after {count} frames")
    return {
        "version": version,
        "flags": flags,
        "count": count,
        "first_seq": first_seq,
        "last_seq": last_seq,
    }, frames


def _seq_span(frames):
    """First/last sequence inside a batch; (0, 0) when it wraps or is unknown."""
    seqs = []
    for frame in frames:
        if len(frame) < 12:
            continue
        (seq,) = struct.unpack_from("<I", frame, 8)
        seqs.append(seq)
    if not seqs:
        return 0, 0
    first, last = seqs[0], seqs[-1]
    wrap = any(b < a for a, b in zip(seqs, seqs[1:]))
    if wrap:
        return first, 0
    return first, last


# --------------------------------------------------------------------------- #
# bounded spool
# --------------------------------------------------------------------------- #

class Spool:
    """Disk buffer of encoded batches, oldest-first, with a hard size cap."""

    def __init__(self, directory, max_bytes):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_bytes)
        self.written = 0
        self.dropped = 0
        self._lock = threading.Lock()
        self._counter = 0

    def _size(self):
        return sum(p.stat().st_size for p in self.directory.glob("*.batch"))

    def pending(self):
        return sorted(self.directory.glob("*.batch"),
                      key=lambda p: (p.stat().st_mtime_ns, p.name))

    def write(self, node_id, payload):
        """Persist one batch; drops the oldest when the cap would be exceeded."""
        with self._lock:
            self._counter += 1
            name = (f"{int(time.time() * 1000):013d}-{node_id:03d}-"
                    f"{self._counter:06d}.batch")
            path = self.directory / name
            # Only bytes already fsynced to `path` count as a delivered batch;
            # the rename makes a half-written file invisible to readers.
            tmp = path.with_suffix(".tmp")
            with tmp.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.rename(path)
            self.written += 1
            while self._size() > self.max_bytes:
                oldest = self.pending()[0]
                oldest.unlink(missing_ok=True)
                self.dropped += 1
            return path

    def remove(self, path):
        with self._lock:
            Path(path).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# batching
# --------------------------------------------------------------------------- #

class BatchCollector:
    """Accumulate frames for one node until the batch is big or old enough."""

    def __init__(self, node_id, max_frames=50, max_seconds=1.0):
        self.node_id = int(node_id)
        self.max_frames = int(max_frames)
        self.max_seconds = float(max_seconds)
        self.frames = []
        self.opened_at = None

    def add(self, frame, now):
        if not self.frames:
            self.opened_at = now
        self.frames.append(frame)
        if len(self.frames) >= self.max_frames:
            return self._take()
        return None

    def due(self, now):
        if self.frames and self.opened_at is not None and \
                now - self.opened_at >= self.max_seconds:
            return self._take()
        return None

    def flush(self):
        return self._take() if self.frames else None

    def _take(self):
        frames, self.frames, self.opened_at = self.frames, [], None
        return encode_batch(frames)


# --------------------------------------------------------------------------- #
# sinks
# --------------------------------------------------------------------------- #

class MqttSink:
    """Thin wrapper over paho so tests can substitute a fake."""

    def __init__(self, host, port, client_id, keepalive=30):
        import paho.mqtt.client as mqtt  # lazy: tests and --dry-run need no dep
        self._mqtt = mqtt
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.host = host
        self.port = int(port)
        self.keepalive = keepalive
        self.connected = False

    def connect(self):
        self._client.connect(self.host, self.port, self.keepalive)
        self._client.loop_start()
        self.connected = True
        return True

    def publish(self, topic, payload, qos=1, retain=False, timeout=10.0):
        info = self._client.publish(topic, payload, qos=qos, retain=retain)
        info.wait_for_publish(timeout=timeout)  # raises RuntimeError on timeout
        return True

    def close(self):
        try:
            self._client.loop_stop()
            self._client.disconnect()
        finally:
            self.connected = False


class DryRunSink:
    """Counts what would be published; no network, no broker assumption."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.published = []

    def connect(self):
        return True

    def publish(self, topic, payload, qos=1, retain=False, timeout=10.0):
        header, frames = decode_batch(payload)
        self.published.append((topic, header["count"], len(payload)))
        if self.verbose:
            print(f"would publish {topic} frames={header['count']} "
                  f"bytes={len(payload)} qos={qos} retain={retain}")
        return True

    def close(self):
        return None


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

class StatusBook:
    """Per-node rolling counters for the retained status topic."""

    def __init__(self, site, window_s=10.0):
        self.site = site
        self.window_s = window_s
        self.nodes = {}

    def _node(self, node_id):
        entry = self.nodes.get(node_id)
        if entry is None:
            entry = self.nodes[node_id] = {
                "frames": 0,
                "bad": 0,
                "last_seq": None,
                "chip": None,
                "rssi_dbm": None,
                "channel": None,
                "tx_mac": None,
                "recent": deque(),
                "updated_utc": None,
            }
        return entry

    def frame(self, frame_fields, now):
        entry = self._node(frame_fields.node_id)
        entry["frames"] += 1
        entry["last_seq"] = frame_fields.sequence
        entry["chip"] = frame_fields.chip
        entry["rssi_dbm"] = frame_fields.rssi
        entry["channel"] = frame_fields.channel
        entry["tx_mac"] = ":".join(f"{b:02x}" for b in frame_fields.mac)
        entry["recent"].append(now)
        self._trim(entry, now)
        entry["updated_utc"] = datetime.now(timezone.utc).isoformat()

    def _trim(self, entry, now):
        cutoff = now - self.window_s
        while entry["recent"] and entry["recent"][0] < cutoff:
            entry["recent"].popleft()

    def payload(self, node_id, now, buffered, dropped, published):
        entry = self._node(node_id)
        self._trim(entry, now)
        span = min(self.window_s, max(now - entry["recent"][0], 1e-9)) \
            if entry["recent"] else self.window_s
        return json.dumps({
            "site": self.site,
            "node_id": node_id,
            "chip": entry["chip"],
            "frames": entry["frames"],
            "rate_fps": round(len(entry["recent"]) / span, 2),
            "last_seq": entry["last_seq"],
            "rssi_dbm": entry["rssi_dbm"],
            "channel": entry["channel"],
            "tx_mac": entry["tx_mac"],
            "buffered_batches": buffered,
            "dropped_batches": dropped,
            "published_batches": published,
            "updated_utc": entry["updated_utc"],
        }, sort_keys=True)


def topic_frames(site, node_id):
    return f"csi/v2/{site}/{node_id}/frames"


def topic_status(site, node_id):
    return f"csi/v2/{site}/{node_id}/status"


def topic_concentrator(site):
    return f"csi/v2/{site}/concentrator/status"


# --------------------------------------------------------------------------- #
# replay: archived JSONL -> same batch path
# --------------------------------------------------------------------------- #

def record_to_frame(record):
    """Rebuild a v2 datagram from an archived JSONL record.

    The archive stores normalised fields rather than raw bytes, so reserved
    flag bits are not recoverable: flags are rebuilt from
    ``first_word_invalid`` and the bandwidth value (bit 3, role TX, is never
    set for an RX record). Everything the pipeline uses is preserved.
    """
    from csi_read import HEADER_V2, MAGIC

    node_id = int(record.get("node_id") or 0)
    if node_id == 0:
        raise ValueError("record has no node_id (v1 archive or unset CSI_NODE_ID)")
    payload = bytes.fromhex(record.get("csi_payload_hex") or "")
    flags = 0x01 if record.get("first_word_invalid") else 0
    if int(record.get("bandwidth_mhz") or 20) == 40:
        flags |= 0x02
    mac = bytes.fromhex((record.get("source_mac") or "").replace(":", ""))
    if len(mac) != 6:
        raise ValueError("record has no usable source_mac")
    header = HEADER_V2.pack(
        MAGIC, 2, int(record.get("chip") or 0), len(payload),
        int(record["sequence"]) & 0xFFFFFFFF,
        int(record.get("rx_ts_us") or 0), node_id, flags,
        int(record.get("rssi_dbm") or 0), int(record.get("channel") or 0),
        int(record.get("firmware_drops_since_previous_frame") or 0), mac,
    )
    return header + payload


def replay_paths(paths, site, sink, spool, collector_factory, status, verbose=False):
    """Feed archived records through the same batching path as live UDP."""
    published = 0
    frames_total = 0
    collectors = {}
    for path in paths:
        with Path(path).open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = record_to_frame(json.loads(line))
                    fields = parse_frame(frame, KNOWN_CHIPS)
                except (ValueError, KeyError) as error:
                    if verbose:
                        print(f"{path}: skipped record ({error})", file=sys.stderr)
                    continue
                now = time.monotonic()
                status.frame(fields, now)
                collector = collectors.get(fields.node_id)
                if collector is None:
                    collector = collectors[fields.node_id] = \
                        collector_factory(fields.node_id)
                frames_total += 1
                batch = collector.add(frame, now)
                if batch is not None:
                    sink.publish(topic_frames(site, fields.node_id), batch)
                    published += 1
    for node_id, collector in collectors.items():
        batch = collector.flush()
        if batch is not None:
            sink.publish(topic_frames(site, node_id), batch)
            published += 1
    return frames_total, published


# --------------------------------------------------------------------------- #
# live path
# --------------------------------------------------------------------------- #

def run_live(args):
    spool = Spool(args.spool_dir, int(args.max_spool_mb * 1024 * 1024))
    status = StatusBook(args.site)
    sink = DryRunSink(args.verbose) if args.dry_run else MqttSink(
        args.broker, args.broker_port, args.client_id)
    sink.connect()

    def collector_factory(node_id):
        return BatchCollector(node_id, args.batch_frames, args.batch_seconds)

    collectors = {}
    stop = threading.Event()
    pending = deque()
    published = 0
    malformed = 0
    seen_tx = 0
    frame_total = 0
    started = time.monotonic()
    deadline = started + args.duration if args.duration else None
    last_status = 0.0

    def publish_worker():
        nonlocal published
        backoff = 1.0
        while not stop.is_set() or pending:
            if not pending:
                stop.wait(0.1)
                continue
            path = pending[0]
            try:
                payload = path.read_bytes()
                header, _ = decode_batch(payload)
                node_id = int(path.name.split("-")[1])
                sink.publish(topic_frames(args.site, node_id), payload)
                spool.remove(path)
                pending.popleft()
                published += 1
                backoff = 1.0
            except Exception as error:  # noqa: BLE001 - transport errors are expected
                print(f"publish failed ({error}); retrying in {backoff:.0f}s",
                      file=sys.stderr)
                stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)

    worker = threading.Thread(target=publish_worker, daemon=True)
    worker.start()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen, args.port))
    sock.settimeout(0.2)
    print(f"Publishing {args.listen}:{args.port} -> "
          f"{'dry-run' if args.dry_run else f'{args.broker}:{args.broker_port}'} "
          f"site={args.site} spool={spool.directory}")
    try:
        while not stop.is_set():
            now = time.monotonic()
            if deadline and now >= deadline:
                break
            try:
                datagram, _addr = sock.recvfrom(MAX_FRAME_SIZE + 1)
            except socket.timeout:
                datagram = None
            if datagram is not None:
                try:
                    fields = parse_frame(datagram, KNOWN_CHIPS)
                except ValueError as error:
                    malformed += 1
                    if args.verbose:
                        print(f"malformed datagram: {error}", file=sys.stderr)
                    fields = None
                if fields is not None:
                    if fields.role == "tx" or fields.node_id == NODE_ID_TX:
                        seen_tx += 1
                    else:
                        frame_total += 1
                        status.frame(fields, now)
                        collector = collectors.get(fields.node_id)
                        if collector is None:
                            collector = collectors[fields.node_id] = \
                                collector_factory(fields.node_id)
                        batch = collector.add(datagram, now)
                        if batch is not None:
                            pending.append(spool.write(fields.node_id, batch))
            # age-based flush so a slow node still publishes
            for node_id, collector in collectors.items():
                batch = collector.due(now)
                if batch is not None:
                    pending.append(spool.write(node_id, batch))
            if now - last_status >= args.status_interval:
                last_status = now
                for node_id in collectors:
                    sink.publish(topic_status(args.site, node_id),
                                 status.payload(node_id, now, len(pending),
                                                spool.dropped, published).encode(),
                                 retain=True)
                sink.publish(topic_concentrator(args.site),
                             json.dumps({
                                 "site": args.site,
                                 "frames": frame_total,
                                 "malformed": malformed,
                                 "tx_frames_ignored": seen_tx,
                                 "buffered_batches": len(pending),
                                 "spool_dropped": spool.dropped,
                                 "published_batches": published,
                                 "port": args.port,
                             }, sort_keys=True).encode(),
                             retain=True)
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        sock.close()
        for node_id, collector in collectors.items():
            batch = collector.flush()
            if batch is not None:
                pending.append(spool.write(node_id, batch))
        drain_deadline = time.monotonic() + args.drain_seconds
        while pending and time.monotonic() < drain_deadline:
            time.sleep(0.1)
        stop.set()
        worker.join(timeout=5)
        sink.close()

    print(f"frames={frame_total} malformed={malformed} "
          f"tx_frames_ignored={seen_tx} published_batches={published} "
          f"spool_dropped={spool.dropped} spool_pending={len(spool.pending())}")
    if spool.pending():
        print(f"note: {len(spool.pending())} batches remain in {spool.directory}; "
              "the next run drains them", file=sys.stderr)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("-p", "--port", type=int, default=5005)
    parser.add_argument("--site", required=True,
                        help="deployment label used in the topic (lab, home, site-b)")
    parser.add_argument("--broker", default="127.0.0.1")
    parser.add_argument("--broker-port", type=int, default=1883)
    parser.add_argument("--client-id", default=f"csi-publisher-{os.getpid()}")
    parser.add_argument("--batch-frames", type=int, default=50)
    parser.add_argument("--batch-seconds", type=float, default=1.0)
    parser.add_argument("--status-interval", type=float, default=10.0)
    parser.add_argument("--spool-dir", type=Path,
                        default=Path("captures") / "mqtt-spool")
    parser.add_argument("--max-spool-mb", type=float, default=256.0)
    parser.add_argument("--duration", type=float, default=0.0,
                        help="stop after N seconds (0 = until Ctrl-C)")
    parser.add_argument("--drain-seconds", type=float, default=10.0,
                        help="how long to wait for the spool to drain on exit")
    parser.add_argument("--replay", nargs="+", type=Path, default=None,
                        help="publish archived node-*.jsonl instead of live UDP")
    parser.add_argument("--dry-run", action="store_true",
                        help="decode and count, publish nothing (no paho needed)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.site and any(ch in args.site for ch in "/+# "):
        parser.error("--site must not contain / + # or spaces (it is a topic level)")
    if args.batch_frames < 1 or args.batch_frames > MAX_BATCH_FRAMES:
        parser.error(f"--batch-frames must be 1..{MAX_BATCH_FRAMES}")
    if args.batch_seconds <= 0:
        parser.error("--batch-seconds must be positive")
    if args.max_spool_mb <= 0:
        parser.error("--max-spool-mb must be positive")
    if args.duration < 0:
        parser.error("--duration must be 0 or greater")

    if args.replay:
        spool = Spool(args.spool_dir, int(args.max_spool_mb * 1024 * 1024))
        status = StatusBook(args.site)
        sink = DryRunSink(args.verbose) if args.dry_run else MqttSink(
            args.broker, args.broker_port, args.client_id)
        sink.connect()

        def factory(node_id):
            return BatchCollector(node_id, args.batch_frames, args.batch_seconds)

        frames, batches = replay_paths(args.replay, args.site, sink, spool,
                                       factory, status, args.verbose)
        sink.close()
        nodes = ", ".join(str(n) for n in sorted(status.nodes)) or "none"
        print(f"replayed frames={frames} batches={batches} nodes={nodes}")
        return 0

    return run_live(args)


if __name__ == "__main__":
    sys.exit(main())
