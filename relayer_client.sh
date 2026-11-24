#!/usr/bin/env bash
# Open a reverse SSH tunnel to a relay and register it there.
#
# Usage: relayer_client.sh [user@]host [tunnel_port]
#
#   tunnel_port   port the relay listens on (default: ${RELAY_PORT:-2222})
#   LOCAL_PORT    local sshd port to publish (default: 22)
#
# autossh keeps  relay:<tunnel_port> -> 127.0.0.1:$LOCAL_PORT  up.
# Once the tunnel is listening, this runs on the relay:
#   $HOME/relayer/remote_notify.py register ...
# Ctrl-C (or autossh exiting) unregisters and tears the tunnel down.
# Key-based SSH auth is required; autossh cannot prompt.

set -euo pipefail

usage() {
  echo "Usage: relayer_client.sh [user@]host [tunnel_port]" >&2
  echo "  tunnel_port defaults to \${RELAY_PORT:-2222}; LOCAL_PORT defaults to 22" >&2
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" || $# -lt 1 ]]; then
  usage
  exit 2
fi

REMOTE="$1"
TUNNEL_PORT="${2:-${RELAY_PORT:-2222}}"
LOCAL_PORT="${LOCAL_PORT:-22}"

if [[ "$REMOTE" != *@* ]]; then
  REMOTE="${USER}@${REMOTE}"
fi

if ! [[ "$TUNNEL_PORT" =~ ^[0-9]+$ ]] || (( TUNNEL_PORT < 1 || TUNNEL_PORT > 65535 )); then
  echo "tunnel_port out of range: ${TUNNEL_PORT}" >&2
  exit 1
fi
if ! [[ "$LOCAL_PORT" =~ ^[0-9]+$ ]] || (( LOCAL_PORT < 1 || LOCAL_PORT > 65535 )); then
  echo "LOCAL_PORT out of range: ${LOCAL_PORT}" >&2
  exit 1
fi

if ! command -v autossh >/dev/null 2>&1; then
  echo "autossh not found" >&2
  exit 1
fi

CLIENT_HOST="$(hostname)"
CLIENT_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
CLIENT_IP="${CLIENT_IP:-0.0.0.0}"

CONTROL_DIR="${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}"
tag="$(printf '%s' "$REMOTE" | cksum | awk '{print $1}')"
CONTROL_PATH="${CONTROL_DIR}/rl-${tag}-${TUNNEL_PORT}.sock"

AUTOSSH_PID=""
REGISTERED=0

# $HOME must expand on the relay, where remote_notify.py lives.
remote_notify() {
  local action="$1"
  local cmd
  cmd="python3 \"\$HOME/relayer/remote_notify.py\" ${action} --tunnel-port ${TUNNEL_PORT}"
  if [[ "$action" == "register" ]]; then
    cmd+=" --hostname $(printf '%q' "$CLIENT_HOST")"
    cmd+=" --remote-user $(printf '%q' "$USER")"
    cmd+=" --ip-address $(printf '%q' "$CLIENT_IP")"
  fi
  ssh -o BatchMode=yes -o ConnectTimeout=10 \
    -o ControlMaster=no -o ControlPath="$CONTROL_PATH" \
    "$REMOTE" "$cmd"
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [[ -S "$CONTROL_PATH" ]]; then
    if (( REGISTERED )); then
      remote_notify unregister || true
    fi
    ssh -o BatchMode=yes -o ConnectTimeout=5 \
      -o ControlMaster=no -o ControlPath="$CONTROL_PATH" \
      -O exit "$REMOTE" >/dev/null 2>&1 || true
  fi
  if [[ -n "$AUTOSSH_PID" ]] && kill -0 "$AUTOSSH_PID" 2>/dev/null; then
    kill "$AUTOSSH_PID" 2>/dev/null || true
    wait "$AUTOSSH_PID" 2>/dev/null || true
  fi
  rm -f "$CONTROL_PATH"
  exit "$rc"
}
trap cleanup EXIT INT TERM

if [[ -S "$CONTROL_PATH" ]]; then
  if ssh -o BatchMode=yes -o ConnectTimeout=3 \
      -o ControlMaster=no -o ControlPath="$CONTROL_PATH" \
      -O check "$REMOTE" >/dev/null 2>&1; then
    echo "tunnel already running for ${REMOTE} port ${TUNNEL_PORT}" >&2
    # Don't tear down the existing session on the way out.
    trap - EXIT INT TERM
    exit 1
  fi
  rm -f "$CONTROL_PATH"
fi

export AUTOSSH_GATETIME="${AUTOSSH_GATETIME:-0}"
export AUTOSSH_PIDFILE="${CONTROL_DIR}/rl-${tag}-${TUNNEL_PORT}.pid"

# -M 0: rely on ServerAlive* instead of a monitor port (Debian's wrapper
# still honors an explicit -M). StreamLocalBindUnlink lets autossh recreate
# the control socket after a dropped connection.
autossh -M 0 -N \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -o ControlMaster=yes \
  -o ControlPersist=no \
  -o StreamLocalBindUnlink=yes \
  -o "ControlPath=${CONTROL_PATH}" \
  -R "${TUNNEL_PORT}:127.0.0.1:${LOCAL_PORT}" \
  "$REMOTE" &
AUTOSSH_PID=$!

ready=0
for ((i = 0; i < 40; i++)); do
  if ssh -o BatchMode=yes -o ConnectTimeout=5 \
      -o ControlMaster=no -o ControlPath="$CONTROL_PATH" \
      -O check "$REMOTE" >/dev/null 2>&1; then
    ready=1
    break
  fi
  if ! kill -0 "$AUTOSSH_PID" 2>/dev/null; then
    echo "autossh exited before the tunnel came up" >&2
    exit 1
  fi
  sleep 0.5
done

if (( ready == 0 )); then
  echo "timed out waiting for reverse tunnel to ${REMOTE}" >&2
  exit 1
fi

remote_notify register
REGISTERED=1
echo "relayer: ${CLIENT_HOST} registered on ${REMOTE} port ${TUNNEL_PORT} (local sshd ${LOCAL_PORT})" >&2

wait "$AUTOSSH_PID"
