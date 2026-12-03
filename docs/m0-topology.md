# M0 topology & program flow

Companion to [m0-acceptance.md](m0-acceptance.md) (procedure) and
[csi-multi-node-design.md](csi-multi-node-design.md) (frozen decisions).
Roles: TX = classic ESP32 (`esp32_tx`, node 255, OLED); RX = 2x
ESP32-S3-N16R8 (`esp32s3_rx1` node 1, `esp32s3_rx2` node 2, headless).

## Architecture: links, ports, frame types

```mermaid
flowchart LR
    subgraph TX["TX node — classic ESP32 (node 255)"]
        AP["softAP csi-tx\nch 6, 192.168.4.1"]
        BC["broadcast beacons\n255.255.255.255:5007\n20 ms cadence"]
        HB["heartbeat v2\nlen 0, role TX\nunicast → <host>:5005\n1 Hz"]
    end
    subgraph RX1["RX node 1 — S3-N16R8"]
        C1["station → csi-tx\nDHCP (run 1: .4.3)\nCSI filter = TX MAC\nv2 node_id 1 → <host>:5005"]
    end
    subgraph RX2["RX node 2 — S3-N16R8"]
        C2["station → csi-tx\nDHCP (run 1: .4.2)\nCSI filter = TX MAC\nv2 node_id 2 → <host>:5005"]
    end
    subgraph HOST["host (notebook)"]
        W["wlp3s0 → csi-tx\nSTATIC, outside the DHCP pool\n(e.g. .4.250)"]
        AGG["csi_aggregate.py\nmerge on (node_id, seq)\nclock fit → merged.csv"]
    end
    AP -.->|association| C1
    AP -.->|association| C2
    BC ==>|measurement traffic| C1
    BC ==>|measurement traffic| C2
    HB -->|liveness| AGG
    C1 -->|:5005| AGG
    C2 -->|:5005| AGG
    W --- AGG
```

Notes:

- The TX softAP has **no uplink**: the host must join `csi-tx`, on a static
  address outside the DHCP pool (DHCP reassignment silently breaks every
  unicast path, since `CSI_HOST_IP` is compiled into the RX firmware).
- Do not assume an address from the node order: in the first M0 run the RX
  boards held `192.168.4.3` (node 1) and `192.168.4.2` (node 2), while the
  host held something else. Verify from `sender_ip` in the capture, not from a
  diagram.
- Broadcast (`:5007`) is never archived; heartbeats (`:5005`, `len 0`) are
  counted then ignored by the aggregator.
- Every RX frame is attributable by `(node_id, seq)`; `rx_ts_us` is the RX
  node's `esp_timer_get_time()` at capture, fitted to host time per node.

## Firmware program flow

```mermaid
flowchart TB
    subgraph TXF["TX sketch — CSI_NODE_ID == 255"]
        TS["setup: softAP(csi-tx) + TX_BEACON_START\nOLED: TX"]
        TL["loop: every 20 ms broadcast beacon\n+ 1 Hz heartbeat\nOLED: TX rate / clients"]
        TS --> TL
    end
    subgraph RXF["RX sketch — node 1..254"]
        RS["setup: join csi-tx first,\nfall back to home APs"]
        G{"on csi-tx?"}
        RK["clock only\n(no CSI, serial notice)"]
        RC["CSI start:\nBSSID filter = TX MAC\nping gateway 100 ms\nLLTF → queue → sendPending"]
        RL["loop: sendPending → <host>:5005\nOLED: N-id rate / drops"]
        RS --> G
        G -- no --> RK
        G -- yes --> RC --> RL
    end
```

The RX gate (`activeSsid == CSI_TX_SSID`, `src/sketch_jul29a.ino`) is what
keeps a fallback-network capture from ever being forwarded as measurement —
a node on the wrong link does clock only. `CSI_NODE_ID == 0` is a build
error; the heartbeat carries the live `WiFi.channel()`.

## Experiment flow (see runbook for commands)

```mermaid
flowchart TD
    F1["flash TX (USB0) → TX_BEACON_START"]
    F2["host joins csi-tx on a static address\noutside the DHCP pool"]
    F3["flash RX1 → CSI_UDP_START\nflash RX2 → CSI_UDP_START"]
    V{"frames from node 1 AND 2\nin aggregator?"}
    R["10-min run → per-node summary\nframes/s, gaps, txmac, ppm/rms"]
    A{"abort? zero TX-MAC 5 min\nor < 5 fps or txmac change\nor malformed > 0"}
    OK["keep node-*.jsonl + merged.csv\n+ stdout + serial logs"]
    T["triage (runbook), fix topology,\nre-run — do not tune past abort"]
    F1 --> F2 --> F3 --> V
    V -- no --> T
    V -- yes --> R --> A
    A -- yes --> T
    A -- no --> OK
```
