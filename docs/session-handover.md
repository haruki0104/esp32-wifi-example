# Session handover — 2026-12-03+ (pi)

Next session: start here. This file is the living handover; update it at the
next handoff. Firmware behavior and commands live in `README.md`; repo rules
in `AGENTS.md`; M0 architecture in `docs/csi-multi-node-design.md`;
run procedure in `docs/m0-acceptance.md`; diagrams in `docs/m0-topology.md`.

## Where things stand

- `origin/dev` = `d2d2347` (merge PR #31). Release v0.1.0 cut: PR #30
  (`dev`→`main`, frame v2) is MERGED. New work goes on `feat/*` → `dev`.
- M0 firmware done and merged: PR #15 (v2 + TX softAP/broadcast + RX node
  ids + S3-N16R8 headless envs) + PR #31 (W0-3: RX 10 s TX retry from
  uplink-only, `TX_RATE n/s` 1 Hz print). Issues #16 (no-retry) and #25
  (W0-3) are CLOSED.
- Host side (Hermes, separate worktree): v2 parser + aggregator (#14),
  monotonic clock fit + rate-aware grid (#28). Runbook (#17), topology
  diagrams (#21), clock/rate fixes (#28/#29) all merged.
- Codex (tests lane): feed-path stepping test merged (#20); W0-4 (#26)
  still OPEN.
- Hardware (user-confirmed, all on the bench): 1x classic ESP32 (TX,
  node 255, OLED) + 2x ESP32-S3-N16R8 (RX nodes 1/2, `-D NO_OLED`).
  ESP32-C5 is deferred — no board definitions in `espressif32@7.0.1`.
- Network that works: TX softAP `csi-tx` (ch 6); host static `192.168.4.50`
  (moved off DHCP because the TX pool handed `.4.2` to an RX board and
  collided with the host — do NOT put the host back on `.4.2`);
  `CSI_HOST_IP=192.168.4.50` baked into all three flashed firmwares.
  S3 boards enumerate as 303a:1001 for BOTH download mode and Arduino CDC
  — PID tells nothing; verify by behavior (serial output / frames).
- M0 10-min acceptance run1 DONE and PASS: `captures/m0-run1/` (node JSONLs
  + merged.csv, 12002 rows). Per node ~6200 frames (~10.3 fps), 0.6% UDP
  gaps, txmac stable and identical, malformed 0, heartbeats ~1 Hz. Abort
  gates all clear. Known non-blocking notes: beacon→CSI yield ~20%
  (50 Hz beacons → ~10 fps/node; X% never frozen), clock rms ~12 ms
  (sub-ms is the aspiration).

## TODO for next session (in order)

1. **#32 (firmware, mine): ENOMEM log flood.** When the host is
   unreachable every frame logs `endPacket: could not send data: 12`.
   Rate-limit the line (1 Hz + repeat count) and count send failures in
   `CsiCollector`, exposed as `CSI_SEND_FAIL <n>` on serial + OLED.
   Optional: stop calling send until one succeeds.
2. **#33 (firmware, mine): failed TX retry tears down the uplink.**
   A missed `csi-tx` attempt drops the working fallback link; the node
   then ladder-reconnects (~15–30 s) and may repeat. Preferred fix:
   scan for the SSID before switching; alternative is backoff. Related
   to W3-3 in #27 (unattended-site boot order).
3. **#26 (codex, tests):** feed-path/NTP-step/boot-gap tests + committed
   `m0-run1` fixture slice. Do not take this lane; review only.
4. After #32/#33 land and Hermes reviews: flash all three boards, re-run
   the 10-min acceptance, confirm the serial log stays readable.
5. #11 (old detector split) still OPEN — reconcile or close it.
6. Update this file at the next handoff.

## Watch-outs (paid for in hardware time)

- `include/secrets.h` is gitignored and required to build; never commit it.
- S3 boards do NOT auto-enter download mode (`esptool run` also lands back
  in download on a broken build); need physical BOOT+RESET per flash, and
  a manual RESET (BOOT released) to boot after flashing.
- Classic ESP32 USB-serial (CP210x) went wedged once (EIO) — physical
  replug fixed it; its serial can also go mute while the app runs fine
  (verify via network: heartbeats/frames, not USB text).
- A valid flash that won't boot + persistent download mode = suspect the
  SDK variant first (we shipped `qio_opi` for N16R8 after the `qio_qspi` +
  forced-PSRAM build boot-looped; verify with `pio run -v` SDK path).
- TX card hang precedent: beacons continue while UDP/IP is dead; `esptool
  chip_id` + reset revives. If frames stop but beacons persist, suspect TX.
- RX on a wrong network is silent by design (clock-only, issue #16 fix);
  check `activeSsid` via serial before assuming a dead board.
