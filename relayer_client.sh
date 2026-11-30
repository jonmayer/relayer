#!/usr/bin/env bash
# Open one SSH session: reverse-forward local sshd and run remote_notify hold
# on the relay in that same session. hold registers, blocks until hangup, then
# unregisters — so the tunnel stays up while registered.
#
# Usage: relayer_client.sh {start|stop|status|run} [[user@]host [tunnel_port]]
#
#   start     detach and supervise the tunnel
#   stop      stop the supervisor (session drop → remote unregister)
#   status    report whether the supervisor is running
#   run       supervise in the foreground
#
# user, client_user, hostname, tunnel_port, and enabled come from
# ~/.config/relayer/relayer.config. user is the SSH login on the relay.
# client_user is the local account. Arguments override the host and port.
# enabled=no makes start and run exit. If started as root, the process
# switches to client_user before doing anything else.
# LOCAL_PORT defaults to 22.
#
# status exits as an LSB init script:
#   0 running, 1 dead (stale pid file), 3 not running, 4 unknown
#
# The supervisor restarts ssh 27 seconds after it drops. ServerAlive* ends a
# dead session. Each new connection picks:
#   tunnel_port = configured base + random integer in [0, 3000]
# and passes that port to -R and remote_notify hold (reconnects get a fresh port).
# Remote command on the relay:
#   $HOME/relayer/remote_notify.py hold ...

set -euo pipefail

usage() {
  echo "Usage: relayer_client.sh {start|stop|status|run} [[user@]host [tunnel_port]]" >&2
  echo "  user, client_user, hostname, tunnel_port, and enabled are read from" >&2
  echo "  ~/.config/relayer/relayer.config; user is the relay SSH login" >&2
  echo "  host and port arguments override the file; enabled=no skips start and run" >&2
}

# Early version path (before RELAYER_DIR is set in the main body).
_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${1:-}" == "--version" || "${1:-}" == "-V" ]]; then
  tr -d '[:space:]' < "${_SCRIPT_DIR}/VERSION"
  echo
  exit 0
fi

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
  usage
  if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    exit 0
  fi
  exit 2
fi

COMMAND="$1"
shift

case "$COMMAND" in
  start|stop|status|run) ;;
  *)
    usage
    exit 2
    ;;
esac

if [[ $# -gt 2 ]]; then
  usage
  exit 2
fi

CONFIG_FILE="${HOME}/.config/relayer/relayer.config"
LOCAL_PORT="${LOCAL_PORT:-22}"
RECONNECT_WAIT=27

# shellcheck disable=SC2034
CFG_USER=""
CFG_CLIENT_USER=""
CFG_HOSTNAME=""
CFG_TUNNEL_PORT=""
CFG_ENABLED=""

load_config() {
  [[ -f "$CONFIG_FILE" ]] || return 0
  local line key value lineno=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    if [[ "$line" != *=* ]]; then
      echo "${CONFIG_FILE}:${lineno}: expected key=value" >&2
      exit 1
    fi
    key="${line%%=*}"
    value="${line#*=}"
    key="${key%"${key##*[![:space:]]}"}"
    key="${key#"${key%%[![:space:]]*}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ ${#value} -ge 2 && ( "$value" == \"*\" || "$value" == \'*\' ) ]]; then
      value="${value:1:$((${#value} - 2))}"
    fi
    case "$key" in
      user) CFG_USER="$value" ;;
      client_user) CFG_CLIENT_USER="$value" ;;
      hostname) CFG_HOSTNAME="$value" ;;
      tunnel_port) CFG_TUNNEL_PORT="$value" ;;
      enabled) CFG_ENABLED="$value" ;;
      *)
        echo "${CONFIG_FILE}:${lineno}: unknown key ${key}" >&2
        exit 1
        ;;
    esac
  done < "$CONFIG_FILE"
}

load_config

RELAY_USER="$CFG_USER"

# Root must not keep the tunnel, the ssh key, or the pid file. Become
# client_user and re-exec so HOME and ssh use that account.
if [[ "$(id -u)" -eq 0 ]]; then
  if [[ -z "$CFG_CLIENT_USER" || "$CFG_CLIENT_USER" == "root" ]]; then
    echo "refusing to run as root; set client_user= in ${CONFIG_FILE} to a non-root account" >&2
    exit 1
  fi
  if ! id "$CFG_CLIENT_USER" >/dev/null 2>&1; then
    echo "client_user ${CFG_CLIENT_USER} does not exist" >&2
    exit 1
  fi
  if ! command -v runuser >/dev/null 2>&1; then
    echo "runuser not found; cannot drop privileges to ${CFG_CLIENT_USER}" >&2
    exit 1
  fi
  exec runuser -u "$CFG_CLIENT_USER" -- env \
    -u XDG_RUNTIME_DIR \
    -u DBUS_SESSION_BUS_ADDRESS \
    -u SSH_AUTH_SOCK \
    "$0" "$COMMAND" "$@"
fi
RELAY_HOSTNAME="$CFG_HOSTNAME"
TUNNEL_PORT="$CFG_TUNNEL_PORT"

if [[ $# -ge 1 ]]; then
  if [[ "$1" == *@* ]]; then
    RELAY_USER="${1%%@*}"
    RELAY_HOSTNAME="${1#*@}"
  else
    RELAY_HOSTNAME="$1"
  fi
fi
if [[ $# -ge 2 ]]; then
  TUNNEL_PORT="$2"
fi

if [[ -z "$RELAY_USER" ]]; then
  RELAY_USER="$USER"
fi
if [[ -z "$RELAY_HOSTNAME" ]]; then
  echo "hostname missing: set it in ${CONFIG_FILE} or pass [user@]host" >&2
  exit 1
fi
if [[ -z "$TUNNEL_PORT" ]]; then
  TUNNEL_PORT="${RELAY_PORT:-2222}"
fi

# Configured value is a base; each session uses base + random[0, 3000].
TUNNEL_PORT_BASE="$TUNNEL_PORT"
PORT_RANDOM_SPAN=3000

REMOTE="${RELAY_USER}@${RELAY_HOSTNAME}"

# Missing enabled means yes. start and run honor it; stop and status do not.
config_enabled() {
  local value="${CFG_ENABLED,,}"
  case "$value" in
    ""|1|yes|true|on) return 0 ;;
    0|no|false|off) return 1 ;;
    *)
      echo "${CONFIG_FILE}: enabled must be yes or no, not ${CFG_ENABLED}" >&2
      exit 1
      ;;
  esac
}

if ! [[ "$TUNNEL_PORT_BASE" =~ ^[0-9]+$ ]] || (( TUNNEL_PORT_BASE < 1 )); then
  echo "tunnel_port base out of range: ${TUNNEL_PORT_BASE}" >&2
  exit 1
fi
if (( TUNNEL_PORT_BASE + PORT_RANDOM_SPAN > 65535 )); then
  echo "tunnel_port base ${TUNNEL_PORT_BASE} + ${PORT_RANDOM_SPAN} exceeds 65535" >&2
  exit 1
fi
if ! [[ "$LOCAL_PORT" =~ ^[0-9]+$ ]] || (( LOCAL_PORT < 1 || LOCAL_PORT > 65535 )); then
  echo "LOCAL_PORT out of range: ${LOCAL_PORT}" >&2
  exit 1
fi

CLIENT_HOST="$(hostname)"
CLIENT_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
CLIENT_IP="${CLIENT_IP:-0.0.0.0}"

RUNTIME_DIR="${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/relayer"
tag="$(printf '%s' "$REMOTE" | cksum | awk '{print $1}')"
# Pid/log keyed by base port (supervisor identity), not the ephemeral chosen port.
PID_FILE="${RUNTIME_DIR}/client-${tag}-${TUNNEL_PORT_BASE}.pid"
LOG_FILE="${RUNTIME_DIR}/client-${tag}-${TUNNEL_PORT_BASE}.log"
SELF="$(readlink -f "$0")"
RELAYER_DIR="$(dirname "$SELF")"
RELAYER_VERSION="$(tr -d '[:space:]' < "${RELAYER_DIR}/VERSION" 2>/dev/null || echo 0.0.0)"

SSH_PID=""
SLEEP_PID=""

pick_tunnel_port() {
  # tunnel_port = base + random integer in [0, 3000]
  printf '%s\n' "$((TUNNEL_PORT_BASE + RANDOM % (PORT_RANDOM_SPAN + 1)))"
}

# Remote command for the same SSH session that owns -R.
# $HOME expands on the relay. Identity values are the client's.
hold_remote_cmd() {
  local port="$1"
  printf 'python3 "$HOME/relayer/remote_notify.py" hold --tunnel-port %q --hostname %q --remote-user %q --ip-address %q' \
    "$port" "$CLIENT_HOST" "$USER" "$CLIENT_IP"
}

# Print the supervisor pid if the pid file names a live process.
live_pid() {
  local pid=""
  [[ -f "$PID_FILE" ]] || return 1
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s\n' "$pid"
}

claim_pid() {
  local old=""
  mkdir -p "$RUNTIME_DIR"
  chmod 700 "$RUNTIME_DIR"
  if [[ -f "$PID_FILE" ]]; then
    old="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ "$old" =~ ^[0-9]+$ ]] && kill -0 "$old" 2>/dev/null && [[ "$old" != "$$" ]]; then
      echo "relayer_client (pid ${old}) is already running: ${REMOTE} base=${TUNNEL_PORT_BASE}" >&2
      exit 1
    fi
    rm -f "$PID_FILE"
  fi
  echo $$ > "${PID_FILE}.tmp"
  mv -f "${PID_FILE}.tmp" "$PID_FILE"
}

drop_pid() {
  local current=""
  [[ -f "$PID_FILE" ]] || return 0
  current="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ "$current" == "$$" ]]; then
    rm -f "$PID_FILE"
  fi
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM HUP
  if [[ -n "$SSH_PID" ]] && kill -0 "$SSH_PID" 2>/dev/null; then
    kill "$SSH_PID" 2>/dev/null || true
    wait "$SSH_PID" 2>/dev/null || true
  fi
  if [[ -n "$SLEEP_PID" ]] && kill -0 "$SLEEP_PID" 2>/dev/null; then
    kill "$SLEEP_PID" 2>/dev/null || true
    wait "$SLEEP_PID" 2>/dev/null || true
  fi
  drop_pid
  exit "$rc"
}

supervise() {
  # Own process group so stop's SIGTERM hits this supervisor; killing ssh
  # drops the session and remote hold unregisters.
  set -m
  cd /

  claim_pid
  echo "----- $(date -Is) pid $$ relayer ${RELAYER_VERSION} ${REMOTE} base=${TUNNEL_PORT_BASE} -----"

  trap cleanup EXIT INT TERM HUP

  while true; do
    local tunnel_port remote_cmd fifo
    tunnel_port="$(pick_tunnel_port)"
    remote_cmd="$(hold_remote_cmd "$tunnel_port")"
    echo "connecting ${REMOTE} (-R :${tunnel_port} -> 127.0.0.1:${LOCAL_PORT} + hold) [relayer ${RELAYER_VERSION}; base ${TUNNEL_PORT_BASE}]" >&2
    # One session: reverse forward + remote hold (register → block → unregister).
    # Capture remote stdout so we can log shared relayer version on hold start.
    fifo="$(mktemp -u "${RUNTIME_DIR}/hold-XXXXXX.fifo")"
    mkfifo "$fifo"
    # shellcheck disable=SC2029
    ssh \
      -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=30 \
      -o ServerAliveCountMax=3 \
      -o ConnectTimeout=15 \
      -R "${tunnel_port}:127.0.0.1:${LOCAL_PORT}" \
      "$REMOTE" \
      "$remote_cmd" >"$fifo" &
    SSH_PID=$!

    (
      logged=0
      while IFS= read -r line || [[ -n "$line" ]]; do
        if (( logged == 0 )) && [[ "$line" == relayer_version=* ]]; then
          echo "relayer ${line#relayer_version=} connected: ${REMOTE}:${tunnel_port}" >&2
          logged=1
        fi
        # Keep forwarding remote stdout into the supervisor log stream.
        printf '%s\n' "$line"
      done <"$fifo"
    ) &
    reader_pid=$!

    rc=0
    wait "$SSH_PID" || rc=$?
    SSH_PID=""
    wait "$reader_pid" 2>/dev/null || true
    rm -f "$fifo"
    echo "session closed (ssh exit ${rc}); reconnecting in ${RECONNECT_WAIT}s with a new random port" >&2

    sleep "$RECONNECT_WAIT" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
  done
}

cmd_start() {
  local pid=""
  if pid="$(live_pid)"; then
    echo "relayer_client (pid ${pid}) is already running: ${REMOTE} base=${TUNNEL_PORT_BASE}"
    exit 0
  fi
  if ! command -v setsid >/dev/null 2>&1; then
    echo "setsid not found" >&2
    exit 1
  fi
  mkdir -p "$RUNTIME_DIR"
  chmod 700 "$RUNTIME_DIR"
  touch "$LOG_FILE"
  (
    exec setsid "$SELF" run "$REMOTE" "$TUNNEL_PORT_BASE" \
      </dev/null >>"$LOG_FILE" 2>&1
  ) &
  local i
  for ((i = 0; i < 30; i++)); do
    if pid="$(live_pid)"; then
      echo "relayer_client started (pid ${pid}): ${REMOTE} base=${TUNNEL_PORT_BASE}"
      echo "log: ${LOG_FILE}"
      exit 0
    fi
    sleep 0.1
  done
  echo "relayer_client failed to start; see ${LOG_FILE}" >&2
  exit 1
}

cmd_stop() {
  local pid=""
  if ! pid="$(live_pid)"; then
    if [[ -f "$PID_FILE" ]]; then
      rm -f "$PID_FILE"
      echo "relayer_client is not running (removed stale pid file): ${REMOTE} base=${TUNNEL_PORT_BASE}"
    else
      echo "relayer_client is not running: ${REMOTE} base=${TUNNEL_PORT_BASE}"
    fi
    exit 0
  fi
  echo "Stopping relayer_client (pid ${pid})..."
  kill -TERM "$pid" 2>/dev/null || true
  local i
  for ((i = 0; i < 200; i++)); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      echo "relayer_client stopped: ${REMOTE} base=${TUNNEL_PORT_BASE}"
      exit 0
    fi
    sleep 0.1
  done
  echo "relayer_client (pid ${pid}) did not exit; sending SIGKILL" >&2
  kill -KILL "$pid" 2>/dev/null || true
  rm -f "$PID_FILE"
  exit 1
}

cmd_status() {
  local pid=""
  if [[ ! -f "$PID_FILE" ]]; then
    echo "relayer_client is not running: ${REMOTE} base=${TUNNEL_PORT_BASE}"
    exit 3
  fi
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
    echo "relayer_client status unknown: ${REMOTE} base=${TUNNEL_PORT_BASE}" >&2
    exit 4
  fi
  if kill -0 "$pid" 2>/dev/null; then
    echo "relayer_client (pid ${pid}) is running: ${REMOTE} base=${TUNNEL_PORT_BASE}"
    exit 0
  fi
  echo "relayer_client is dead (stale pid ${pid}): ${REMOTE} base=${TUNNEL_PORT_BASE}"
  exit 1
}

case "$COMMAND" in
  start|run)
    if ! config_enabled; then
      echo "relayer_client is disabled in ${CONFIG_FILE}" >&2
      exit 0
    fi
    ;;
esac

case "$COMMAND" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  run) supervise ;;
esac
