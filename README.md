# relayer

Curses TUI on **rezenge** to pick a reverse-SSH tunnel and connect.

**Version:** `0.1.0` (single source: `/home/jonathan/relayer/VERSION`)  
**Path:** `/home/jonathan/relayer`

## Install onto another host

From a machine that already has the tool set (e.g. rezenge):

```bash
~/relayer/relayer_install.sh user@remote-host
~/relayer/relayer_install.sh --identity ~/.ssh/id_ed25519 user@remote-host
~/relayer/relayer_install.sh --no-identity user@remote-host   # tools only
~/relayer/relayer_install.sh --enable user@remote-host        # also enable the user service
```

Checks out the `private` branch of `https://github.com/jonmayer/relayer.git` into `~/relayer`. A later run fetches that branch and resets the checkout to it. Keeps a live `~/.config/relayer/relayer.config` if present.

Installs **both** ends of the tool set under the remote `$HOME`:

| Destination | Contents |
|-------------|----------|
| `~/relayer/` | git checkout of `private` (clone on first install, update after that) |
| `~/bin/relayer` | TUI launcher |
| `~/.config/relayer/` | config examples (does not overwrite an existing `relayer.config`) |
| `~/.ssh/authorized_keys` | appends the installer host’s **public** key only |
| `~/.config/systemd/user/` | `relayer-client.service`, only when `--enable` is passed |

Without `--enable`, the installer does not start `relayer_client.sh`.

**Default SSH identity:** `~/.ssh/id_ed25519` if present, else `~/.ssh/id_rsa`.  
On rezenge that is **`/home/jonathan/.ssh/id_ed25519`**. The install appends the matching **`.pub`** to the remote `authorized_keys` (so the relay can connect back through the tunnel). It does **not** copy the private key.

Requires working SSH to the target (`BatchMode`). Random tunnel port offset (`base + [0,3000]`) is already in `relayer_client.sh`.

## Login (relay host)

```bash
relayer
# or: python3 ~/relayer/relayer.py
```

`~/bin/relayer` launches the TUI.

| Keys | Action |
|------|--------|
| ↑ / ↓ (or k / j) | Move |
| Enter | Connect to a **LIVE** row |
| r | Refresh |
| q / Esc | Quit |

- **LIVE** (top): registry entry + `tunnel_port` listening on loopback →  
  `ssh -p <tunnel_port> <remote_user>@127.0.0.1`
- **DEAD** (below): registry entry present but port not listening → visible, not connectable

Also: `relayer list`, `relayer connect <port|hostname>`.

## State

Sole source of truth:

`/home/jonathan/.local/state/relayer/registry.json`

Required fields: `hostname`, `remote_user`, `ip_address`, `tunnel_port`.

Liveness = **entry present and port listening**. A connected client refreshes `last_seen` every minute; an entry with no heartbeat for a week is removed.

## Remote client (one SSH session)

`relayer_client.sh` opens a **single** SSH to the relay with `-R` and runs `remote_notify.py hold` as the remote command in that same session:

1. Pick `tunnel_port = configured base + random integer in [0, 3000]` (fresh on every connect/reconnect)
2. Reverse-forward: `-R <tunnel_port>:127.0.0.1:<local_sshd>` (default local 22)
3. On the relay, `hold` **registers** that port in the JSON registry
4. `hold` prints `relayer_version=0.1.0` (client logs `relayer 0.1.0 connected: …`), then **blocks** until hangup
5. On hangup / exit, `hold` **unregisters** automatically
6. Client supervisor waits 27s and reconnects with a **new** random port (`ServerAlive*` kills dead sessions)

Config `tunnel_port` (or the CLI port argument) is the **base**, not the exact listen port.

```bash
# On the remote machine (or via systemd: relayer-client.service)
~/relayer/relayer_client.sh start                  # uses ~/.config/relayer/relayer.config
~/relayer/relayer_client.sh start jonathan@rezenge 2222
~/relayer/relayer_client.sh status
~/relayer/relayer_client.sh stop
```

Config (`~/.config/relayer/relayer.config`):

```
user=jonathan
client_user=jonathan
hostname=rezenge
tunnel_port=2222
enabled=yes
```

`user` is the SSH login on the relay. `client_user` is the local account; root switches to it.

With base `2222`, actual ports fall in **2222–5222**.

Equivalent manual one-liner (fixed port; the client script randomizes for you):

```bash
PORT=$((2222 + RANDOM % 3001))
ssh -o ExitOnForwardFailure=yes \
  -R "${PORT}:127.0.0.1:22" jonathan@rezenge \
  python3 "\$HOME/relayer/remote_notify.py" hold \
    --hostname "$(hostname)" \
    --remote-user "$USER" \
    --ip-address "$(hostname -I 2>/dev/null | awk '{print $1}')" \
    --tunnel-port "$PORT"
```

One-shot register/unregister (no hold) still exist for debugging:

```bash
ssh jonathan@rezenge python3 \$HOME/relayer/remote_notify.py register ...
ssh jonathan@rezenge python3 \$HOME/relayer/remote_notify.py unregister --tunnel-port 2222
```
