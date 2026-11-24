# relayer

Curses TUI on **rezenge** to pick a reverse-SSH tunnel and connect.

**Path:** `/home/jonathan/relayer`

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

```json
{
  "version": 1,
  "tunnels": {
    "2222": {
      "hostname": "laptop",
      "remote_user": "jonathan",
      "ip_address": "192.168.1.10",
      "tunnel_port": 2222,
      "registered_at": 1730000000.0
    }
  }
}
```

Required fields: `hostname`, `remote_user`, `ip_address`, `tunnel_port`.

No HTTP API. No heartbeats / TTL. Liveness = **is the port listening right now?**

## How a remote notifies (practical path)

Run `remote_notify.py` **on the relay** so it can lock and update the local JSON. From the remote machine, SSH in after opening `-R`:

```bash
# 1) Reverse-forward your sshd onto rezenge (example port 2222)
ssh -fN -R 2222:localhost:22 jonathan@rezenge

# 2) Register on the relay (lock → update → unlock the JSON file)
ssh jonathan@rezenge python3 ~/relayer/remote_notify.py register \
  --hostname "$(hostname)" \
  --remote-user "$USER" \
  --ip-address "$(hostname -I 2>/dev/null | awk '{print $1}')" \
  --tunnel-port 2222
```

Optional cleanup when tearing down:

```bash
ssh jonathan@rezenge python3 ~/relayer/remote_notify.py unregister \
  --tunnel-port 2222
```

If you leave an entry after the tunnel dies, it shows as **DEAD** until you unregister (or the port comes back → **LIVE** again).

Same-host (already on rezenge):

```bash
python3 ~/relayer/remote_notify.py register \
  --hostname laptop --remote-user jonathan \
  --ip-address 192.168.1.10 --tunnel-port 2222
```

`remote_notify.py` uses `fcntl` exclusive lock + atomic rewrite of the registry.

## Removed / not used

- Background HTTP API (`serve`, port 7700, `/register`, `/heartbeat`)
- Heartbeat interval, miss count, TTL
- LocalForward-to-API notify path
