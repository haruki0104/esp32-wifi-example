import json
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from csi_mqtt_publish import (
    BATCH_FLAG_SEQ_WRAP,
    BATCH_HEADER,
    BATCH_MAGIC,
    BatchCollector,
    DryRunSink,
    Spool,
    StatusBook,
    decode_batch,
    encode_batch,
    record_to_frame,
    replay_paths,
    topic_frames,
    topic_status,
)
from csi_read import HEADER_V2, MAGIC, parse_frame


def make_frame(node_id=1, sequence=1, rx_ts_us=1_700_000_000_000_000,
               payload_len=128, rssi=-45, channel=6, flags=0):
    payload = bytes((i * 7 + node_id) & 0xFF for i in range(payload_len))
    header = HEADER_V2.pack(MAGIC, 2, 2, payload_len, sequence, rx_ts_us,
                            node_id, flags, rssi, channel, 0,
                            bytes.fromhex("aabbccddeeff"))
    return header + payload


def make_record(node_id=1, sequence=1, payload_len=128):
    return {
        "node_id": node_id,
        "sequence": sequence,
        "rx_ts_us": 1_700_000_000_000_000 + sequence * 25_000,
        "chip": 2,
        "rssi_dbm": -45,
        "channel": 6,
        "first_word_invalid": False,
        "bandwidth_mhz": 20,
        "firmware_drops_since_previous_frame": 0,
        "source_mac": "aa:bb:cc:dd:ee:ff",
        "csi_payload_hex": make_frame(node_id, sequence, payload_len=payload_len)[32:].hex(),
    }


class BatchCodecTests(unittest.TestCase):
    def test_round_trip_preserves_frames(self):
        frames = [make_frame(sequence=n) for n in range(1, 4)]
        header, decoded = decode_batch(encode_batch(frames))
        self.assertEqual(header["count"], 3)
        self.assertEqual(header["first_seq"], 1)
        self.assertEqual(header["last_seq"], 3)
        self.assertEqual(decoded, frames)

    def test_batch_header_is_sixteen_bytes(self):
        self.assertEqual(BATCH_HEADER.size, 16)
        payload = encode_batch([make_frame()])
        magic, version, _flags, count, first, last = BATCH_HEADER.unpack_from(payload)
        self.assertEqual(magic, BATCH_MAGIC)
        self.assertEqual(version, 1)
        self.assertEqual((count, first, last), (1, 1, 1))

    def test_rejects_trailing_bytes(self):
        payload = encode_batch([make_frame()]) + b"\x00"
        with self.assertRaises(ValueError):
            decode_batch(payload)

    def test_rejects_bad_magic_and_count(self):
        payload = bytearray(encode_batch([make_frame()]))
        payload[0:4] = b"XXXX"
        with self.assertRaises(ValueError):
            decode_batch(bytes(payload))

        payload = bytearray(encode_batch([make_frame()]))
        struct.pack_into("<H", payload, 6, 0)
        with self.assertRaises(ValueError):
            decode_batch(bytes(payload))

    def test_sequence_wrap_is_flagged(self):
        frames = [make_frame(sequence=0xFFFFFFFE), make_frame(sequence=0xFFFFFFFF),
                  make_frame(sequence=1)]
        header, decoded = decode_batch(encode_batch(frames))
        self.assertEqual(header["flags"] & BATCH_FLAG_SEQ_WRAP, BATCH_FLAG_SEQ_WRAP)
        self.assertEqual(header["last_seq"], 0)
        self.assertEqual(len(decoded), 3)

    def test_empty_batch_is_refused(self):
        with self.assertRaises(ValueError):
            encode_batch([])


class CollectorTests(unittest.TestCase):
    def test_flushes_on_frame_count(self):
        collector = BatchCollector(1, max_frames=3, max_seconds=10)
        self.assertIsNone(collector.add(make_frame(sequence=1), 0.0))
        self.assertIsNone(collector.add(make_frame(sequence=2), 0.1))
        payload = collector.add(make_frame(sequence=3), 0.2)
        header, frames = decode_batch(payload)
        self.assertEqual(header["count"], 3)
        self.assertEqual(len(frames), 3)
        self.assertEqual(collector.frames, [])

    def test_flushes_on_age_even_when_the_rate_is_low(self):
        collector = BatchCollector(1, max_frames=50, max_seconds=1.0)
        collector.add(make_frame(sequence=1), 0.0)
        self.assertIsNone(collector.due(0.5))
        payload = collector.due(1.2)
        self.assertIsNotNone(payload)
        header, _ = decode_batch(payload)
        self.assertEqual(header["count"], 1)


class SpoolTests(unittest.TestCase):
    def test_writes_and_removes_batches(self):
        with TemporaryDirectory() as tmp:
            spool = Spool(tmp, max_bytes=10 * 1024 * 1024)
            path = spool.write(1, b"x" * 100)
            self.assertTrue(path.exists())
            self.assertEqual(len(spool.pending()), 1)
            spool.remove(path)
            self.assertEqual(spool.pending(), [])

    def test_cap_drops_the_oldest_and_counts_it(self):
        with TemporaryDirectory() as tmp:
            payload = b"y" * 1000
            spool = Spool(tmp, max_bytes=2500)
            first = spool.write(1, payload)
            spool.write(1, payload)
            spool.write(1, payload)  # 3 kB > 2.5 kB cap
            self.assertEqual(spool.dropped, 1)
            self.assertFalse(first.exists())
            self.assertEqual(len(spool.pending()), 2)


class StatusTests(unittest.TestCase):
    def test_rate_and_counters(self):
        book = StatusBook("lab", window_s=10.0)
        fields = parse_frame(make_frame(sequence=5), {1, 2})
        for step in range(5):
            book.frame(fields, step * 0.5)  # 5 frames in 2 s
        payload = json.loads(book.payload(1, 2.0, buffered=1, dropped=0,
                                          published=3))
        self.assertEqual(payload["site"], "lab")
        self.assertEqual(payload["frames"], 5)
        self.assertEqual(payload["last_seq"], 5)
        self.assertEqual(payload["tx_mac"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(payload["buffered_batches"], 1)
        self.assertGreater(payload["rate_fps"], 2.0)

    def test_topics_carry_site_and_node(self):
        self.assertEqual(topic_frames("lab", 2), "csi/v2/lab/2/frames")
        self.assertEqual(topic_status("lab", 2), "csi/v2/lab/2/status")


class ReplayTests(unittest.TestCase):
    def write_jsonl(self, path, node_id, frames=120):
        with Path(path).open("w", encoding="utf-8") as handle:
            for index in range(frames):
                handle.write(json.dumps(make_record(node_id, index + 1)) + "\n")

    def test_record_round_trips_through_the_parser(self):
        record = make_record(1, 7)
        fields = parse_frame(record_to_frame(record), {1, 2})
        self.assertEqual(fields.node_id, 1)
        self.assertEqual(fields.sequence, 7)
        self.assertEqual(fields.version, 2)
        self.assertEqual(len(fields.payload), 128)

    def test_v1_records_are_rejected(self):
        record = make_record(1, 1)
        record.pop("node_id")
        with self.assertRaises(ValueError):
            record_to_frame(record)

    def test_replay_batches_every_frame(self):
        with TemporaryDirectory() as tmp:
            one = Path(tmp) / "node-1.jsonl"
            self.write_jsonl(one, 1, frames=120)
            sink = DryRunSink()
            status = StatusBook("lab")
            with TemporaryDirectory() as spool_tmp:
                spool = Spool(spool_tmp, max_bytes=1024 * 1024)
                frames, batches = replay_paths(
                    [one], "lab", sink, spool,
                    lambda node_id: BatchCollector(node_id, 50, 1.0), status)
            self.assertEqual(frames, 120)
            self.assertEqual(batches, 3)     # 50 + 50 + 20
            self.assertEqual(sum(count for _t, count, _b in sink.published), 120)
            self.assertEqual(sink.published[0][0], "csi/v2/lab/1/frames")


if __name__ == "__main__":
    unittest.main()
