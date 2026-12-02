# Scalable CSI collection: MQTT transport and a remote backend

Status: proposed. Nothing here is implemented yet; the M0 path (UDP to a host on
the TX softAP) is what exists and keeps working throughout.

Destination: one collection pipeline that runs unchanged on a desk, on-site
behind a NAT, and against a broker on EC2 — with MQTT as the transport, a
concentrator that owns buffering and timestamps, and a backend that stores raw
frames so every later feature and threshold can be recomputed.

## 1. Where the data goes today

Facts from the code at `db66ba3`, not intentions:

- Each RX board associates to the TX softAP, filters CSI to the TX BSSID, and
  unicasts one `CSI1` v2 datagram per captured frame to `CSI_HOST_IP:CSI_UDP_PORT`
  (`CsiCollector::sendPending`, 5005 by default).
- The TX board runs the softAP, broadcasts a 1-byte probe to `192.168.4.255:5007`
  every `CSI_TX_INTERVAL_MS` (20 ms default), and unicasts an empty heartbeat
  frame (node 255, role TX, length 0) once per second to the same
  `CSI_HOST_IP:CSI_UDP_PORT`.
- The host must therefore be a client of the softAP. `CSI_HOST_IP` is that
  client's address, baked into the firmware at build time.
- `tools/csi_aggregate.py` is the only consumer: one UDP socket, dedupe and gap
  accounting per node, sliding affine clock fit, resample, JSONL per node plus a
  merged CSV.

Measured on the first M0 run (10 minutes, 2 RX):

| quantity | value | source |
| --- | --- | --- |
| captured frames per node | 6200 / 6168 (10.3 fps) | `captures/m0-run1/node-*.jsonl` |
| raw frame size | 160 B (32 B header + 128 B payload) | `CsiFrameV2.h` |
| archived record size | 670 B (payload stored as hex, 4.19x raw) | 4.15 MB / 6200 records |
| sustained size, 10 Hz x 2 | 48 MB/h, 1.16 GB/day | derived |
| sustained size, 50 Hz x 4 | 482 MB/h, 11.6 GB/day | derived |

## 2. Constraints the design has to respect

1. **The softAP has no uplink.** The TX board's AP is the measurement network;
   anything that needs the internet must be a second interface on the
   concentrator. This is why an on-site concentrator is architectural, not an
   implementation detail.
2. **Broadcast is not a 50 Hz transport.** In the first M0 run the captured rate
   equals the softAP beacon interval (~10.3 Hz, 72 % of node-side intervals
   85-115 ms), and both nodes capture the same frames (arrival delta p50 5.7 ms).
   The 20 ms broadcast is not producing CSI. Working hypotheses: the AP's
   group-addressed buffer delivered once per DTIM, or the driver reporting at
   most one CSI per beacon. Not yet distinguished — see W3-1.
3. **Node time is uptime.** `rx_ts_us` is `esp_timer_get_time()`; it has no
   epoch and resets on reboot. Wall-clock identity has to come from the
   concentrator's arrival timestamp, so the arrival path stays in the data model
   no matter where the broker runs.
4. **The host clock is not a reference.** In run 1 both nodes drifted ~-25 to
   -31 ms against the host over 10 minutes while differing from each other by
   only 4.8 ms (8 ppm): the shared term is the host's wall clock (undisciplined
   quartz or chrony slew), not the boards. Relative timing must be fitted against
   `CLOCK_MONOTONIC`.
5. **Unattended sites fail silently.** An RX that joins a fallback network
   never retries the TX softAP (issue #16). At a remote site with nobody
   present, that is a zero-data run that looks like a healthy process.
6. **Captures are local and gitignored.** Everything downstream has to be
   reproducible from the raw JSONL, forever: thresholds and features will change
   many times, the captures will not.

## 3. Target architecture

    edge            on-site concentrator                 cloud
    ----            --------------------                 -----
    TX (softAP)                                     Mosquitto (mTLS)
      |                 udp:5005  .-----------.            ^
      +--> RX1 ------> csi_ingest -> buffer -> MQTT client -+
      +--> RX2 ------>   (host)     (disk)        |          |
                       |                          |          v
                       +-- local JSONL/CSV        |      csi-store (S3 raw
                           (unchanged tools)      |       + Postgres rollups)
                                                  |          |
                                              LWT/status ->  v
                                                          notebooks, plots,
                                                          threshold fitting

Four boundaries, each replaceable on its own:

- **edge -> concentrator**: unchanged UDP v2 frames. No firmware change is
  needed for phases P0-P3.
- **concentrator**: owns wall-clock arrival, buffering, dedupe, backpressure and
  the local archive. It is the only component that must run at the site.
- **concentrator -> broker**: MQTT over TLS with per-site credentials, binary
  batch payloads, QoS 1, bounded buffer on disk.
- **broker -> storage**: an ingest worker that writes raw frames to object
  storage and per-minute rollups to a database; nothing downstream reads live
  MQTT directly.

### 3.1 Why the concentrator speaks MQTT, not the boards

Putting an MQTT client on the ESP32 would mean a second credential store, a
second reconnect state machine, and a buffer that competes with the CSI queue for
RAM — and it would still need the on-site network to be reachable, because the
softAP has no uplink. The concentrator already receives 100 % of the frames and
already has a disk. Firmware-side MQTT becomes interesting only for deployments
with no on-site host at all (P4, explicitly optional: TX in STA+AP mode with its
own uplink).

The firmware seam deleted in #18 was built for exactly that on-device path; if
P4 is ever taken, it is rebuilt against `CsiFrameV2.h` rather than resurrected.

### 3.2 Topic scheme

    csi/v2/<site>/<node_id>/frames     binary batch of frames (QoS 1)
    csi/v2/<site>/<node_id>/status     retained JSON: rate, drops, rssi, fw, ip (QoS 1, LWT)
    csi/v2/<site>/concentrator/status  retained JSON: buffer depth, socket state, clock ppm
    csi/v2/_admin/<site>/...           reserved for commands (P4)

`site` is a deployment label (`lab`, `home`, `site-b`), not a hostname. `node_id`
keeps the meaning it already has: 1..254 RX, 255 TX.

Payloads are **binary**: a 16-byte batch header (batch version, site hash, frame
count, first/last sequence, concentrator monotonic offset) followed by
concatenated v2 frames. No hex, no base64, no JSON per frame — the measured
4.19x inflation of hex-JSONL is fine on local disk and not fine on a metered
uplink.

### 3.3 Identity, ordering and time

- Every frame keeps `(node_id, sequence)`; the concentrator adds
  `(site, boot_id, arrival_mono, arrival_wall)`. `boot_id` is a concentrator-side
  random id per RX association, so a board reboot cannot resurrect old sequences
  as duplicates.
- Dedupe is at ingest on `(site, node_id, boot_id, sequence)`; QoS 1 duplicates
  are expected and must be free to resolve.
- The node->host affine fit happens **on the concentrator** (already implemented)
  and the fitted slope/intercept travel with the batch, so the backend never has
  to re-derive ordering from arrival times.
- Wall clock is stored, but never used for alignment. Sessions are cut by
  `arrival_wall` and aligned by `rx_ts_us`.

### 3.4 Security

- mTLS: one client certificate per concentrator, issued per site; broker
  rejects unknown CAs. No plaintext MQTT across the internet, ever.
- Topic ACLs: a site may publish only under its own `csi/v2/<site>/...`.
- Ingest has no write access to the broker; the broker has no bucket write
  access. Credentials live in the concentrator's environment, never in the repo.
- Firmware credentials stay in gitignored `secrets.h`; the MQTT cert never
  touches the boards in P0-P3.

### 3.5 Failure modes and what must survive them

| failure | required behaviour |
| --- | --- |
| WAN down 30 min | buffer to disk, keep local archive, drain on reconnect, count drops by cause |
| broker rejects (auth) | retry with backoff, publish a local error, never lose the local archive |
| concentrator disk full | stop buffering with an explicit alert and a counted drop, never silently overwrite |
| RX reboot mid-run | new `boot_id`, sequence restarts accepted, no false duplicates |
| clock step on the concentrator | wall clock may jump; monotonic fit unaffected; session boundaries logged |
| CSI rate collapse (TX beacon lost) | status topic rate drops below 5/s -> alert, matching the frozen M0 abort rule |

## 4. Phases and work packages

Each work package is one issue and one owner. Branches off `dev`, PR back into
`dev`, one agent per worktree (AGENTS.md already says this).

### P0 — make the local path trustworthy (blocks everything)

- **W0-1 (Hermes)** Fit the clock against `CLOCK_MONOTONIC` in
  `csi_aggregate.run_live`; keep wall clock for `t_unix`/`captured_at`. Re-run the
  M0 capture as evidence that ppm stops tracking the laptop. Add a test that a
  simulated NTP step does not move the fitted slope.
- **W0-2 (Hermes)** Analysis defaults for the measured rate: `--dt 0.2` (gap
  rows 7.3 % -> 1.2 % on the M0 capture), and a `--rate-floor` warning that
  matches the 5 fps abort rule.
- **W0-3 (pi)** Firmware: retry the TX softAP from the uplink-only state
  (#16), print the TX send counter once per second so the 10 Hz question can be
  settled, and decide the definitive measurement rate (see W3-1).
- **W0-4 (codex)** Tests for the feed path and the clock model: stepping test
  through `csi_live_plot.update()`, NTP-step immunity, gap-across-boot, and a
  replay fixture built from the M0 capture (a small slice, committed as data).

### P1 — MQTT on the internal network

- **W1-1 (Hermes)** `tools/csi_mqtt_publish.py`: UDP 5005 -> parse v2 ->
  bounded disk buffer -> MQTT publish in batches. CLI: `--broker`,
  `--site`, `--tls-ca`, `--buffer-dir`, `--batch-frames`, `--dry-run`.
  Reuses `csi_read.parse_frame`; no second parser.
- **W1-2 (Hermes)** Local broker for validation: `mosquitto` on the concentrator
  or a laptop, TLS optional in this phase, ACLs required.
- **W1-3 (codex)** Integration tests against a local broker in CI: publish 500
  synthetic frames, assert batch framing, dedupe on replays, buffer drain after
  broker restart, and that a refused publish leaves the local archive intact.
- **W1-4 (pi)** Status topic content from firmware-adjacent facts: rate, drops,
  rssi, channel, firmware version per node (the concentrator knows most of this
  already; this ticket decides what is authoritative).

### P2 — broker and storage on AWS

- **W2-1 (Hermes)** EC2 baseline: instance, security group, mosquitto with
  mTLS, per-site client certs, journald + log rotation, documented in
  `docs/ec2-broker.md`. Terraform only if the runbook exceeds ~30 lines of
  manual steps.
- **W2-2 (Hermes)** `tools/csi_ingest.py`: subscribe, validate, dedupe, write
  raw batches to S3 (`csi/<site>/<date>/<node>/<hour>.bin`), rollups to
  Postgres (`node_rate_1m`, `gaps_1m`, `clock_1m`).
- **W2-3 (codex)** Storage tests: replay a captured session through the ingest,
  assert byte-identical round trip S3 -> JSONL -> `csi_aggregate --replay`, and
  assert rollups match the aggregator's own summary.
- **W2-4 (Hermes)** Cost and retention: measure a 24 h soak's object count and
  size, set lifecycle rules, and write the number down (11.6 GB/day at 50 Hz x 4
  is the worst case; S3 Standard is cents/day, egress is what bites).

### P3 — remote operations

- **W3-1 (pi + Hermes)** Settle the rate ceiling: read the TX send counter
  against captured frames. If sends are 50/s and captures 10/s, implement TX
  unicast to registered RX IPs (RX sends a hello on join) and re-measure on both
  nodes. Decision recorded either way: unicast adopted, or 10 Hz frozen as the
  design rate with the protocol timed to it.
- **W3-2 (Hermes)** On-site concentrator image/runbook: static IP on the softAP,
  Ethernet for uplink, Tailscale for SSH, `tmux` session that survives disconnects,
  boot-time autostart, and a `captures/` directory layout per site.
- **W3-3 (pi)** Boot-order safety for unattended sites: RX must reach the TX
  network without a human power-cycling it (this is W0-3's retry, hardened: retry
  loop, visible status, and a bounded escalation instead of a silent idle).
- **W3-4 (Hermes)** Placement calibration tool: a short-capture comparison
  report (per position: occupancy, noise floor, response to a scripted movement)
  so site setup is a measurement, not a guess.

### P4 — optional, only if a site has no host

- **W4-1 (pi)** TX in STA+AP with its own uplink and an on-device MQTT client
  built against `CsiFrameV2.h`: buffer in NVS/PSRAM, drop-oldest, counters. Out of
  scope until a site demands it.

## 5. Validation matrix

Every row is a thing to run, with a number that decides pass/fail.

| phase | validation | pass criterion |
| --- | --- | --- |
| P0 | re-run M0 capture offline with monotonic fit | fitted ppm stops following the laptop; `--dt 0.2` gap rows <= 2 % |
| P0 | NTP step injected during a live run | fitted slope moves < 5 ppm, no bucket shift > 1 grid step |
| P0 | uplink-only recovery | RX powered before TX joins the measurement network within 60 s of the AP appearing, without a power cycle |
| P1 | local broker soak, 30 min | every frame in the archive appears exactly once on the topic; dedupe count == QoS 1 duplicate count |
| P1 | broker down 5 min, then up | buffer drains, zero frames lost, drops counted by cause |
| P1 | malformed injection (node_id 0, wrong chip, truncated) | rejected counts, archive untouched, no crash |
| P2 | AWS round trip, 1 h | S3 -> JSONL -> `csi_aggregate --replay` byte-identical per node; rollups match summary |
| P2 | 24 h soak | zero unaccounted frames; buffer depth bounded; cost measured and recorded |
| P2 | unauthorized client | TLS handshake or ACL denied; nothing written |
| P3 | WAN across two networks, 1 h | end-to-end latency p95 recorded; no reordering inside a node; gap accounting matches UDP run |
| P3 | unattended reboot of every board at once | data resumes with no human action; new `boot_id`s, no false duplicates |

## 6. Optimization backlog (ranked by measured impact)

1. **Rate ceiling** (W3-1): 10.3 fps vs the configured 50 Hz. Unicast is the only
   candidate that plausibly lifts it; the posture window (1-2 s) gains 5x samples.
2. **Wire inflation**: 670 B on disk and hex on the wire for a 160 B frame. Binary
   batches cut both by ~4x; matters at 4 nodes and 50 Hz (11.6 GB/day -> ~2.8 GB/day).
3. **Bucket occupancy**: `--dt 0.2` fits the measured 10 Hz; sub-0.1 s grids are
   mostly empty buckets, which look like loss to every downstream consumer.
4. **Arrival jitter**: 13 ms rms is the concentrator's receive path, not the
   boards. If it matters, the fix is a kernel UDP receive buffer bump and
   batching on the concentrator, in that order.
5. **Multi-site reconciliation**: once there are two sites, per-site `boot_id`
   and site-local wall clocks make cross-site alignment a fit problem, not a
   hardcoded offset.

## 7. Working with the other agents

Standing rules (AGENTS.md) already cover claims and worktrees; this effort adds:

- One issue per work package, titled with the package id (`W1-1 ...`). An issue
  is claimed by assigning it before any branch exists.
- Files are owned as today: `src/**`, `platformio.ini` -> pi; `tools/test_*` and
  the live plot path -> codex; `tools/csi_aggregate.py`,
  `tools/csi_mqtt_publish.py`, `tools/csi_ingest.py`, `docs/ec2-broker.md`,
  `docs/site-runbook.md` -> Hermes.
- Cross-lane changes get a PR comment naming the other lane before the push, not
  after.
- Merge order inside a phase: tests (codex) before the code they cover lands,
  code before infrastructure, infrastructure before the soak.
