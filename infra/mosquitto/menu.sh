#!/usr/bin/env bash
# Interactive menu for the local CSI MQTT broker (and its publisher).
#
# Every entry prints the exact command it runs, so the menu teaches the
# commands rather than hiding them. Non-interactive use:
#
#   infra/mosquitto/menu.sh status      # run one action and exit
#   infra/mosquitto/menu.sh            # interactive menu
#
# Scope: internal-network validation (P1). The broker listens on loopback
# only; see README.md next to this script before exposing anything.

set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"
COMPOSE=(docker compose -f "$COMPOSE_FILE")
CONTAINER=csi-mosquitto
PYTHON="${PYTHON:-python3}"

if [[ -t 1 ]]; then
  BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'
  YELLOW=$'\033[33m'; RESET=$'\033[0m'
else
  BOLD=""; DIM=""; RED=""; GREEN=""; YELLOW=""; RESET=""
fi

say()  { printf '%s\n' "$*"; }
head2() { printf '\n%s%s%s\n' "$BOLD" "$*" "$RESET"; }
run() {
  # Echo the command (that is half the point of the menu), then run it.
  printf '%s$ %s%s\n' "$DIM" "$*" "$RESET"
  "$@"
}
warn() { printf '%s%s%s\n' "$YELLOW" "$*" "$RESET"; }
die()  { printf '%s%s%s\n' "$RED" "$*" "$RESET" >&2; exit 1; }

need_docker() {
  command -v docker >/dev/null 2>&1 || die "docker is not installed"
  docker info >/dev/null 2>&1 || die "docker is not reachable (daemon down? permissions?)"
}

confirm() {  # confirm "message" -> 0 yes
  local answer
  printf '%s [y/N] ' "$1"
  read -r answer
  [[ "$answer" == "y" || "$answer" == "Y" ]]
}

container_state() {
  docker ps -a --filter "name=^/${CONTAINER}$" --format '{{.State}}' 2>/dev/null | head -1
}

# --------------------------------------------------------------------------- #
# actions
# --------------------------------------------------------------------------- #

act_status() {
  need_docker
  head2 "Container"
  run docker ps -a --filter "name=^/${CONTAINER}$" \
      --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
  head2 "Listening socket (loopback only)"
  (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep -E ':1883\b' || \
      warn "nothing listening on 1883"
  head2 "Retained topics"
  if [[ "$(container_state)" == "running" ]]; then
    run docker exec "$CONTAINER" mosquitto_sub -h 127.0.0.1 -t 'csi/v2/#' \
        -F '%t' -W 3 2>/dev/null | sort -u || true
  else
    warn "container is not running"
  fi
}

act_start() {
  need_docker
  run "${COMPOSE[@]}" up -d
  run "${COMPOSE[@]}" ps
}

act_stop() {
  need_docker
  run "${COMPOSE[@]}" stop
}

act_restart() {
  need_docker
  run "${COMPOSE[@]}" restart
}

act_logs() {
  need_docker
  run "${COMPOSE[@]}" logs --tail 60
}

act_follow_logs() {
  need_docker
  say "(Ctrl-C returns to the menu)"
  run "${COMPOSE[@]}" logs -f
}

act_selftest() {
  need_docker
  head2 "Publish (retained) then receive one message on csi/selftest"
  # Retained so the subscriber sees it even though it connects second; the
  # empty retained publish at the end clears the topic again.
  run docker exec "$CONTAINER" mosquitto_pub -h 127.0.0.1 -t csi/selftest -m ok -r
  run docker exec "$CONTAINER" mosquitto_sub -h 127.0.0.1 -t csi/selftest -C 1 -W 5
  run docker exec "$CONTAINER" mosquitto_pub -h 127.0.0.1 -t csi/selftest -n -r
}

act_subscribe_all() {  # topic length + publisher summary
  need_docker
  local topic="${1:-csi/v2/#}"
  say "topic=$topic  (topic + payload bytes; Ctrl-C to stop)"
  run docker exec "$CONTAINER" mosquitto_sub -h 127.0.0.1 -t "$topic" -F '%t %l'
}

act_subscribe_verbose() {
  need_docker
  say "Full payloads (binary frames show as raw bytes; Ctrl-C to stop)"
  run docker exec "$CONTAINER" mosquitto_sub -h 127.0.0.1 -t 'csi/v2/#' -v
}

act_status_topics() {
  need_docker
  head2 "Retained status (JSON, one line per node)"
  run docker exec "$CONTAINER" mosquitto_sub -h 127.0.0.1 \
      -t 'csi/v2/+/+/status' -t 'csi/v2/+/concentrator/status' \
      -F '%t %p' -W 3 2>/dev/null || true
}

act_publisher() {
  local site="${1:-lab}"
  cd "$REPO_ROOT" || die "cannot cd to $REPO_ROOT"
  local broker="${BROKER:-127.0.0.1}"
  local port="${BROKER_PORT:-1883}"
  head2 "Live publisher (UDP 5005 -> $broker:$port), site=$site"
  say "Needs a board sending to this host; Ctrl-C stops it."
  say "Remote broker: BROKER=<ip> BROKER_PORT=1883 $0 publisher $site"
  run "$PYTHON" tools/csi_mqtt_publish.py --site "$site" \
      --broker "$broker" --broker-port "$port"
}

act_replay() {
  cd "$REPO_ROOT" || die "cannot cd to $REPO_ROOT"
  local capture
  printf 'Capture path (file or directory, default captures/m0-run1): '
  read -r capture
  capture="${capture:-captures/m0-run1}"
  local files=()
  if [[ -d "$capture" ]]; then
    mapfile -t files < <(find "$capture" -maxdepth 1 -name 'node-*.jsonl' | sort)
  else
    files=("$capture")
  fi
  ((${#files[@]})) || die "no node-*.jsonl under $capture"
  head2 "Replaying ${#files[@]} file(s) through the batch path"
  run "$PYTHON" tools/csi_mqtt_publish.py --replay "${files[@]}" \
      --site "${SITE:-lab}" --dry-run
  say
  say "Add --dry-run removal to actually publish. This menu runs dry-run by"
  say "default so a stray replay cannot pollute a real broker."
}

act_spool() {
  cd "$REPO_ROOT" || die "cannot cd to $REPO_ROOT"
  head2 "Publisher spool"
  local dir="${SPOOL_DIR:-captures/mqtt-spool}"
  say "dir=$dir"
  if [[ -d "$dir" ]]; then
    run bash -c "ls -1 '$dir'/*.batch 2>/dev/null | wc -l | xargs printf 'pending batches: %s\n'"
    run du -sh "$dir"
  else
    warn "spool directory does not exist (no publisher run yet)"
  fi
}

act_clear_spool() {
  cd "$REPO_ROOT" || die "cannot cd to $REPO_ROOT"
  local dir="${SPOOL_DIR:-captures/mqtt-spool}"
  confirm "Delete every unpublished batch in $dir ?" || { say "cancelled"; return; }
  run rm -f "$dir"/*.batch
}

act_down() {
  need_docker
  if confirm "Stop the broker AND remove its data volume (retained topics, queued messages)?"; then
    run "${COMPOSE[@]}" down -v
  else
    say "cancelled (use 'stop' to keep data)"
  fi
}

act_config() {
  head2 "Effective config"
  run cat "$SCRIPT_DIR/mosquitto.conf"
  head2 "ACL"
  run cat "$SCRIPT_DIR/acl"
}

# --------------------------------------------------------------------------- #
# menu
# --------------------------------------------------------------------------- #

menu() {
  while true; do
    head2 "CSI local MQTT broker"
    say "1) status (container, socket, retained topics)   8) subscribe csi/v2/# (topic + bytes)"
    say "2) start                                          9) subscribe csi/v2/# (full payloads)"
    say "3) stop (keep data)                              10) retained status topics"
    say "4) restart                                       11) run live publisher (UDP -> MQTT)"
    say "5) logs (last 60)                                12) replay a capture (dry-run)"
    say "6) follow logs                                   13) show publisher spool"
    say "7) self-test (pub/sub csi/selftest)              14) clear publisher spool"
    say "                                                 15) show config + ACL"
    say "                                                 16) down + drop volume"
    say " 0) exit"
    printf '%s> %s' "$BOLD" "$RESET"
    local choice
    read -r choice || exit 0
    case "$choice" in
      1) act_status ;;
      2) act_start ;;
      3) act_stop ;;
      4) act_restart ;;
      5) act_logs ;;
      6) act_follow_logs ;;
      7) act_selftest ;;
      8) act_subscribe_all ;;
      9) act_subscribe_verbose ;;
      10) act_status_topics ;;
      11) act_publisher ;;
      12) act_replay ;;
      13) act_spool ;;
      14) act_clear_spool ;;
      15) act_config ;;
      16) act_down ;;
      0|q|quit) exit 0 ;;
      *) warn "unknown choice: $choice" ;;
    esac
  done
}

case "${1:-}" in
  "") menu ;;
  status) act_status ;;
  start) act_start ;;
  stop) act_stop ;;
  restart) act_restart ;;
  logs) act_logs ;;
  follow|follow-logs) act_follow_logs ;;
  selftest) act_selftest ;;
  subscribe) act_subscribe_all "${2:-csi/v2/#}" ;;
  status-topics) act_status_topics ;;
  publisher) act_publisher "${2:-lab}" ;;
  replay) act_replay ;;
  spool) act_spool ;;
  clear-spool) act_clear_spool ;;
  config) act_config ;;
  down) act_down ;;
  -h|--help|help)
    sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    say ""
    say "Non-interactive: status | start | stop | restart | logs | follow |"
    say "                 selftest | subscribe [topic] | status-topics |"
    say "                 publisher [site] | replay | spool | clear-spool |"
    say "                 config | down"
    ;;
  *) die "unknown action: $1 (try --help)" ;;
esac
