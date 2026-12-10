# Move the CSI collector to BeagleY-AI

Use Ethernet (or another management link) for SSH and Wi-Fi for the ESP32
TX softAP. The bench Beagle has used `192.168.212.159` and
`192.168.212.160` on Ethernet. Verify the current address before connecting
or reserve a management DHCP lease. Reserve a separate, unused IPv4 address
in the TX softAP subnet for the collector's Wi-Fi interface. Verify the
management route stays on the management link after joining the softAP.

## Reuse the three boards with a different collector

- Keep the classic ESP32 on `esp32_tx` (ID 255) and the two S3 boards on
  `esp32s3_rx1` (ID 1) and `esp32s3_rx2` (ID 2). Record the USB hardware
  IDs and physical placements before moving the kit.
- Check out the same tested Git revision on the new Linux host. The
  repository includes the collector, MQTT publisher and broker configuration.
  Keep `include/secrets.h`, site-specific service values, capture archives
  and MQTT spool data local. Transfer archives or spool data separately
  where needed.
- If the new collector takes over the previous collector's softAP address,
  disconnect the previous host from that address before assigning it.
  Otherwise set `CSI_HOST_IP` to the new collector's softAP address in the
  local firmware configuration and rebuild TX and both RX images. Maintain
  the prior configuration for rollback. The management IP is used for SSH.
- For local MQTT, use the [broker runbook](../infra/mosquitto/README.md) on
  the new host. Docker with Compose and the publisher's Python dependency
  are required for that setup. The broker listens on loopback. Give the new
  site its own publisher `--site` and spool directory. Replay a short capture
  before attempting live MQTT, since the live aggregator and publisher both
  use UDP 5005 by default.

## Stages and milestones

1. **Management access.** Confirm the Beagle's SSH host key, login, OS, Python
   3.10+, systemd, writable storage, and both network paths. The Raspberry Pi
   4B is a later target for the same Linux service.
2. **Parallel pilot.** Install the service on Beagle and exercise it with a
   controlled stream. Keep the laptop's collector, network settings, archives
   and existing ESP32 destinations available. Verify the service writes separate
   JSONL files and a merged CSV.
3. **Hardware cutover.** In a coordinated test window, change the firmware
   destination to the Beagle's **softAP-side IP**. Preserve the previous values
   and firmware builds for rollback. A ten-minute run must show both RX IDs
   from distinct senders, a stable shared TX BSSID, zero malformed frames,
   at least 5 frames/s per RX, and TX heartbeats. Check sequence gaps and
   arrival-clock fit as well. Confirm SSH can disconnect without stopping
   capture and verify service recovery after a planned reboot before relying
   on unattended operation. Follow [M0 acceptance](m0-acceptance.md).
4. **TODO — Local MQTT.** After UDP acceptance, validate the existing publisher
   and loopback broker on Beagle. Agree with Hermes on a single ingress owner
   or explicit packet fan-out before running the publisher and aggregator
   together. Both currently expect to bind UDP 5005. Verify disk spool and
   reconnect recovery, live data and replay, and continued local archiving.
5. **TODO — MQTT live waveform.** Add a subscriber that decodes CSI batches,
   separates site/node streams and plots live per-subcarrier amplitude and a
   rolling waterfall. Verify replay parity, QoS 1 redelivery dedupe, handling
   of gaps and TX heartbeats, and reconnect behavior with a bounded display
   buffer.

## Parallel install

From the repo checkout on the Beagle, install these files as root:

```sh
sudo install -d /opt/csi-collector/tools
sudo install -m 0644 tools/csi_aggregate.py tools/csi_frame.py tools/csi_read.py /opt/csi-collector/tools/
sudo install -m 0644 deploy/collector/csi-collector.service /etc/systemd/system/
sudo install -m 0644 deploy/collector/csi-collector.env.example /etc/csi-collector.env
sudoedit /etc/csi-collector.env
sudo systemctl daemon-reload
sudo systemctl start csi-collector
sudo journalctl -u csi-collector -f
```

The example environment-file install is for first deployment. Preserve an
existing `/etc/csi-collector.env` on upgrades. Set `CSI_LISTEN_IP` explicitly
before starting. Use the Python standard library for collection.

The service archives finite 600-second sessions under
`/var/lib/csi-collector/captures/agg-<UTC>`. JSONL is written during capture and
the merged CSV is finalized at the end of a session. There is a short receive
gap between sessions. A manual stop can leave JSONL without a merged CSV;
replay those JSONL files to rebuild the CSV. Verify both expected IDs and
heartbeats manually from the summary because `--nodes` alone does not enforce
their presence. Monitor disk use and set archive retention before enabling
unattended recording. Enable boot startup only after the pilot:

```sh
sudo systemctl enable csi-collector
```

For rollback after a destination change, restore and flash the prior
`CSI_HOST_IP` on TX and both RX builds (keep the RX role/ID assignments), then
run a short laptop capture to confirm both RX streams and the TX heartbeat.
Beagle archives remain available even if its service is stopped.
