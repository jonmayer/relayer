#!/usr/bin/env bash
# Install the full relayer tool set onto a remote host (server TUI + client).
#
# Usage:
#   relayer_install.sh [user@]host
#   relayer_install.sh --identity ~/.ssh/id_ed25519 [user@]host
#   relayer_install.sh --no-identity [user@]host
#   relayer_install.sh --enable [user@]host
#
# Checks ~/relayer out of git (branch "private") so a later install can update it.
# Appends the default SSH public key to remote authorized_keys only
# (never copies the private key). Default: ~/.ssh/id_ed25519, else id_rsa.
# Enables systemd linger for the remote user so the user service can start at boot.

set -euo pipefail

REPO_URL="https://github.com/jonmayer/relayer.git"
REPO_BRANCH="private"
REMOTE=""
IDENTITY=""
INSTALL_IDENTITY=1
ENABLE_UNIT=0

log() { printf '[relayer-install] %s\n' "$*"; }
die() { printf '[relayer-install] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<EOF
Usage: relayer_install.sh [options] [user@]host

Install relayer (TUI/server + client) onto a remote host by checking out
the ${REPO_BRANCH} branch of ${REPO_URL}. A later run updates that checkout.
Overwrites ~/bin/relayer if already present.

Options:
  --identity PATH   Key whose .pub is appended (default: ~/.ssh/id_ed25519, else id_rsa)
  --no-identity     Do not touch authorized_keys
  --enable          Install and enable the relayer-client user service
  -h, --help        Show this help

Installs under the remote user's \$HOME:
  ~/relayer/                 git checkout of ${REPO_BRANCH} (cloned or updated)
  ~/bin/relayer              TUI launcher (overwritten)
  ~/.config/relayer/         config examples (existing relayer.config kept)
  ~/.ssh/authorized_keys     appends the public key only (no private key)
  ~/.config/systemd/user/    relayer-client.service (only with --enable)

Also runs: loginctl enable-linger <remote user>
Without --enable the relayer client is not started.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --identity)
      [[ -n "${2:-}" ]] || die "--identity requires a path"
      IDENTITY="$2"
      shift 2
      ;;
    --no-identity)
      INSTALL_IDENTITY=0
      shift
      ;;
    --enable)
      ENABLE_UNIT=1
      shift
      ;;
    --)
      shift
      break
      ;;
    -*)
      usage >&2
      die "unknown option: $1"
      ;;
    *)
      [[ -z "$REMOTE" ]] || die "unexpected argument: $1"
      REMOTE="$1"
      shift
      ;;
  esac
done

[[ -n "$REMOTE" ]] || { usage >&2; exit 2; }

default_identity() {
  if [[ -n "$IDENTITY" ]]; then
    printf '%s\n' "$IDENTITY"
    return 0
  fi
  if [[ -f "${HOME}/.ssh/id_ed25519" ]]; then
    printf '%s\n' "${HOME}/.ssh/id_ed25519"
    return 0
  fi
  if [[ -f "${HOME}/.ssh/id_rsa" ]]; then
    printf '%s\n' "${HOME}/.ssh/id_rsa"
    return 0
  fi
  return 1
}

IDENTITY_PATH=""
IDENTITY_PUB=""
IDENTITY_BASENAME=""
if (( INSTALL_IDENTITY )); then
  IDENTITY_PATH="$(default_identity)" || die "no default SSH identity (~/.ssh/id_ed25519 or id_rsa); pass --identity or --no-identity"
  IDENTITY_PATH="$(readlink -f "$IDENTITY_PATH")"
  # Accept either the private key path or an explicit .pub path.
  if [[ "$IDENTITY_PATH" == *.pub ]]; then
    IDENTITY_PUB="$IDENTITY_PATH"
  else
    IDENTITY_PUB="${IDENTITY_PATH}.pub"
  fi
  IDENTITY_BASENAME="$(basename "${IDENTITY_PUB%.pub}")"
  [[ -f "$IDENTITY_PUB" ]] || die "public key not found: ${IDENTITY_PUB}"
fi

log "installing relayer → ${REMOTE}"
log "source: ${REPO_URL} (${REPO_BRANCH})"
if (( INSTALL_IDENTITY )); then
  log "ssh public key (authorized_keys only): ${IDENTITY_PUB}"
else
  log "ssh public key: skipped"
fi

log "step 1/5: create remote directories"
ssh -o BatchMode=yes -o ConnectTimeout=15 "$REMOTE" \
  'mkdir -p "$HOME/bin" "$HOME/.config/relayer" "$HOME/.ssh" "$HOME/.local/state/relayer" "$HOME/.config/systemd/user" && chmod 700 "$HOME/.ssh"'
log "remote directories ready"

log "step 2/5: checkout ${REPO_BRANCH} from ${REPO_URL}"
ssh -o BatchMode=yes -o ConnectTimeout=30 "$REMOTE" \
  "REPO_URL=$(printf '%q' "$REPO_URL") REPO_BRANCH=$(printf '%q' "$REPO_BRANCH") bash -s" <<'REMOTE_CHECKOUT'
set -euo pipefail
export GIT_TERMINAL_PROMPT=0

if ! command -v git >/dev/null 2>&1; then
  echo "[remote] ERROR: git is not installed" >&2
  exit 1
fi

# github.com/jonmayer/relayer from either an https or git@ URL.
repo_slug() {
  local url="$1"
  url="${url%.git}"
  url="${url#*github.com[:/]}"
  printf '%s\n' "$url"
}

want="$(repo_slug "$REPO_URL")"
dest="$HOME/relayer"

if [[ -d "$dest/.git" ]]; then
  origin="$(git -C "$dest" remote get-url origin)"
  have="$(repo_slug "$origin")"
  if [[ "$have" != "$want" ]]; then
    echo "[remote] ERROR: $dest is already a checkout of $origin" >&2
    exit 1
  fi
  echo "[remote] updating $dest to origin/${REPO_BRANCH}"
  git -C "$dest" fetch --prune origin
  git -C "$dest" checkout -B "$REPO_BRANCH" "origin/${REPO_BRANCH}"
  git -C "$dest" reset --hard "origin/${REPO_BRANCH}"
else
  if [[ -e "$dest" ]]; then
    echo "[remote] replacing non-git $dest with a checkout"
    rm -rf "$dest"
  fi
  echo "[remote] cloning ${REPO_URL} (${REPO_BRANCH})"
  git clone --branch "$REPO_BRANCH" --single-branch "$REPO_URL" "$dest"
fi

echo "[remote] $(git -C "$dest" rev-parse --short HEAD) on $(git -C "$dest" rev-parse --abbrev-ref HEAD)"
REMOTE_CHECKOUT
log "checkout ready"

log "step 3/5: remote chmod, launcher, configs"
if (( ENABLE_UNIT )); then
  log "  and enable relayer-client.service"
else
  log "  client service left disabled (pass --enable to start it)"
fi
# Remote setup as a single quoted script — no nested heredocs on the local side.
ssh -o BatchMode=yes "$REMOTE" "ENABLE_UNIT=${ENABLE_UNIT} bash -s" <<'REMOTE_SETUP'
set -euo pipefail
echo "[remote] chmod tools"
chmod 755 "$HOME/relayer/relayer.py" \
  "$HOME/relayer/remote_notify.py" \
  "$HOME/relayer/relayer_client.sh" \
  "$HOME/relayer/relayer_install.sh"

echo "[remote] write ~/bin/relayer launcher (overwrite)"
printf '%s\n' '#!/usr/bin/env bash' 'exec python3 "$HOME/relayer/relayer.py" "$@"' > "$HOME/bin/relayer"
chmod 755 "$HOME/bin/relayer"

echo "[remote] install config examples"
mkdir -p "$HOME/.config/relayer"
cp -f "$HOME/relayer/relayer.config.example" "$HOME/.config/relayer/relayer.config.example"
cp -f "$HOME/relayer/config.example.toml" "$HOME/.config/relayer/config.example.toml"
# Do not overwrite an existing live client config.
if [[ ! -f "$HOME/.config/relayer/relayer.config" ]]; then
  cp "$HOME/relayer/relayer.config.example" "$HOME/.config/relayer/relayer.config"
  echo "[remote] seeded ~/.config/relayer/relayer.config"
else
  echo "[remote] kept existing ~/.config/relayer/relayer.config"
fi

echo "[remote] enable linger for ${USER}"
if ! command -v loginctl >/dev/null 2>&1; then
  echo "[remote] ERROR: loginctl not found" >&2
  exit 1
fi
if loginctl show-user "$USER" -p Linger 2>/dev/null | grep -qx 'Linger=yes'; then
  echo "[remote] linger already enabled for ${USER}"
elif loginctl enable-linger "$USER"; then
  echo "[remote] linger enabled for ${USER}"
elif sudo -n loginctl enable-linger "$USER"; then
  echo "[remote] linger enabled for ${USER}"
else
  echo "[remote] ERROR: loginctl enable-linger ${USER} failed" >&2
  exit 1
fi

if (( ENABLE_UNIT )); then
  unit_src="$HOME/relayer/relayer-client.service"
  if [[ ! -f "$unit_src" ]]; then
    echo "[remote] ERROR: $unit_src is missing; cannot enable the client" >&2
    exit 1
  fi
  mkdir -p "$HOME/.config/systemd/user"
  cp -f "$unit_src" "$HOME/.config/systemd/user/relayer-client.service"
  echo "[remote] installed systemd user unit"
  uid="$(id -u)"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${uid}}"
  if [[ -S "${XDG_RUNTIME_DIR}/bus" && -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
  fi
  if ! systemctl --user daemon-reload; then
    sudo -n systemctl start "user@${uid}.service" || true
    systemctl --user daemon-reload
  fi
  systemctl --user enable --now relayer-client.service
  echo "[remote] enabled and started relayer-client.service"
else
  echo "[remote] leaving relayer_client.sh stopped (re-run with --enable)"
fi

for rc in "$HOME/.profile" "$HOME/.bashrc"; do
  [[ -f "$rc" ]] || continue
  if ! grep -q 'HOME/bin' "$rc" 2>/dev/null; then
    printf '\n# relayer: ensure ~/bin on PATH\nexport PATH="$HOME/bin:$PATH"\n' >> "$rc"
    echo "[remote] added ~/bin to PATH in $(basename "$rc")"
  fi
done

echo "[remote] tool tree ready under $HOME/relayer"
REMOTE_SETUP
log "remote setup complete"

if (( INSTALL_IDENTITY )); then
  log "step 4/5: append public key to remote authorized_keys (${IDENTITY_BASENAME}.pub)"
  log "  private key is NOT copied"
  remote_stage="$(ssh -o BatchMode=yes "$REMOTE" 'mktemp -d "$HOME/.ssh/.relayer-stage.XXXXXX"')"
  # Stage only the .pub line file — avoid quoting issues in the remote command.
  scp -q -p "$IDENTITY_PUB" "${REMOTE}:${remote_stage}/pubkey.line"

  ssh -o BatchMode=yes "$REMOTE" \
    "IDENTITY_BASENAME=$(printf '%q' "$IDENTITY_BASENAME") STAGE=$(printf '%q' "$remote_stage") bash -s" <<'REMOTE_KEYS'
set -euo pipefail
umask 077
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
pubkey_line_file="${STAGE}/pubkey.line"
PUB_TEXT="$(tr -d '\r' < "$pubkey_line_file" | head -n 1)"
PUB_TEXT="${PUB_TEXT#"${PUB_TEXT%%[![:space:]]*}"}"
PUB_TEXT="${PUB_TEXT%"${PUB_TEXT##*[![:space:]]}"}"
rm -f "$pubkey_line_file"
rmdir "$STAGE" 2>/dev/null || rm -rf "$STAGE"

# Compare by key type + blob (ignore comment / trailing whitespace).
key_id="$(printf '%s\n' "$PUB_TEXT" | awk '{print $1 " " $2}')"
[[ -n "$key_id" && "$key_id" != " " ]] || {
  echo "[remote] ERROR: empty public key" >&2
  exit 1
}

auth="$HOME/.ssh/authorized_keys"
touch "$auth"
chmod 600 "$auth"

already=0
if awk -v k="$key_id" '
  NF >= 2 && ($1 " " $2) == k { found=1; exit }
  END { exit found ? 0 : 1 }
' "$auth"; then
  already=1
fi

if (( already == 0 )); then
  printf '%s\n' "$PUB_TEXT" >> "$auth"
  echo "[remote] appended ${IDENTITY_BASENAME}.pub to authorized_keys"
else
  echo "[remote] authorized_keys already has ${IDENTITY_BASENAME}.pub (no duplicate append)"
fi

# Dedupe: keep the first line for each type+blob.
tmp="$(mktemp "$HOME/.ssh/.authorized_keys.XXXXXX")"
awk '
  NF < 2 { print; next }
  {
    id = $1 " " $2
    if (seen[id]++) next
    print
  }
' "$auth" > "$tmp"
if ! cmp -s "$auth" "$tmp"; then
  mv -f "$tmp" "$auth"
  chmod 600 "$auth"
  echo "[remote] removed duplicate authorized_keys entries"
else
  rm -f "$tmp"
fi

echo "[remote] public key install done (no private key written)"
REMOTE_KEYS
  log "public key ensured on remote (private key stayed local)"
else
  log "step 4/5: skip SSH public key"
fi

log "step 5/5: verify remote VERSION"
remote_ver="$(ssh -o BatchMode=yes "$REMOTE" 'tr -d "[:space:]" < "$HOME/relayer/VERSION"')"
log "installed relayer ${remote_ver} on ${REMOTE}"
log "done"
log "linger enabled for the remote user"
log "next on remote: edit ~/.config/relayer/relayer.config if needed"
if (( ENABLE_UNIT )); then
  log "relayer-client.service is enabled"
else
  log "relayer_client.sh was not started; pass --enable to install and enable the user service"
fi
log "on a relay host: run  relayer"
