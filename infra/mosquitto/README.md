# Local MQTT broker (Docker)

Internal-network validation for P1 of
[`docs/csi-scalable-architecture.md`](../../docs/csi-scalable-architecture.md).
Nothing here is exposed beyond this machine: the listener is bound to
`127.0.0.1:1883`.

## Start / stop

    docker compose -f infra/mosquitto/docker-compose.yml up -d
    docker compose -f infra/mosquitto/docker-compose.yml logs -f
    docker compose -f infra/mosquitto/docker-compose.yml down        # keeps data
    docker compose -f infra/mosquitto/docker-compose.yml down -v     # drops data

## Check it is actually serving

    docker exec csi-mosquitto mosquitto_sub -h 127.0.0.1 -t 'csi/#' -v -W 3

Publish retained, then read it back (the retained flag removes the
publish-before-subscribe race; the last line clears the topic):

    docker exec csi-mosquitto mosquitto_pub -h 127.0.0.1 -t csi/selftest -m ok -r
    docker exec csi-mosquitto mosquitto_sub -h 127.0.0.1 -t csi/selftest -C 1 -W 5
    docker exec csi-mosquitto mosquitto_pub -h 127.0.0.1 -t csi/selftest -n -r

## Menu

Every command in this README is also a menu entry, and each entry prints the
command it runs so the menu doubles as documentation:

    infra/mosquitto/menu.sh            # interactive
    infra/mosquitto/menu.sh status     # or run one action and exit

Actions: `status`, `start`, `stop`, `restart`, `logs`, `follow`, `selftest`,
`subscribe [topic]`, `status-topics`, `publisher [site]`, `replay`, `spool`,
`clear-spool`, `config`, `down`.

## Use with the publisher

    python3 tools/csi_mqtt_publish.py --site lab --broker 127.0.0.1

The publisher defaults to `127.0.0.1:1883`, so no flag is needed on this
machine. Watch the traffic it produces with:

    docker exec csi-mosquitto mosquitto_sub -h 127.0.0.1 -t 'csi/v2/#' -v -W 30

## What this broker is *not*

- Not authenticated: `allow_anonymous true`, restricted to the `csi/#` ACL and
  bound to loopback. Do not publish the port, do not bind `0.0.0.0`.
- Not TLS. P2 (EC2) replaces this file with mTLS and one client certificate per
  site — see the plan's §3.4.
- Not HA. Single container, `restart: unless-stopped`, persistent volume.
