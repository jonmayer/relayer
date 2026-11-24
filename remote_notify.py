#!/usr/bin/env python3
"""Update the relayer JSON registry on this relay host (lock → write → unlock).

Run **on the relay** (rezenge), not as a long-lived HTTP client. From a remote
that has just opened a reverse tunnel, SSH back (or use the same session) and
invoke this script:

    # On remote — open reverse forward, then register on the relay:
    ssh -fN -R 2222:localhost:22 jonathan@rezenge
    ssh jonathan@rezenge python3 ~/relayer/remote_notify.py register \\
      --hostname "$(hostname)" \\
      --remote-user "$USER" \\
      --ip-address "$(hostname -I | awk '{print $1}')" \\
      --tunnel-port 2222

    # On disconnect (optional cleanup):
    ssh jonathan@rezenge python3 ~/relayer/remote_notify.py unregister \\
      --tunnel-port 2222

Registry path: ~/.local/state/relayer/registry.json
Required fields: hostname, remote_user, ip_address, tunnel_port
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_REGISTRY = Path.home() / ".local" / "state" / "relayer" / "registry.json"
REQUIRED = ("hostname", "remote_user", "ip_address", "tunnel_port")


def guess_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "0.0.0.0"


def _empty() -> dict[str, Any]:
    return {"version": 1, "tunnels": {}}


def _read_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return _empty()
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return _empty()
        data = json.loads(text)
    except (OSError, json.JSONDecodeError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    if not isinstance(data.get("tunnels"), dict):
        data["tunnels"] = {}
    data.setdefault("version", 1)
    return data


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".registry.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def with_registry_lock(path: Path, mutator) -> Any:
    """Exclusive flock around read-modify-write of the registry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = _read_unlocked(path)
            result, data = mutator(data)
            _atomic_write(path, data)
            return result
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def do_register(
    path: Path,
    *,
    hostname: str,
    remote_user: str,
    ip_address: str,
    tunnel_port: int,
) -> dict[str, Any]:
    now = time.time()
    entry = {
        "hostname": hostname,
        "remote_user": remote_user,
        "ip_address": ip_address,
        "tunnel_port": tunnel_port,
        "registered_at": now,
    }

    def mutator(data: dict[str, Any]):
        tunnels = data.setdefault("tunnels", {})
        existing = tunnels.get(str(tunnel_port))
        if isinstance(existing, dict) and existing.get("registered_at"):
            entry["registered_at"] = existing["registered_at"]
        tunnels[str(tunnel_port)] = entry
        return entry, data

    return with_registry_lock(path, mutator)


def do_unregister(path: Path, *, tunnel_port: int) -> bool:
    def mutator(data: dict[str, Any]):
        tunnels = data.setdefault("tunnels", {})
        removed = tunnels.pop(str(tunnel_port), None) is not None
        return removed, data

    return bool(with_registry_lock(path, mutator))


def main() -> int:
    p = argparse.ArgumentParser(
        description="Lock and update relayer's JSON registry on this host",
    )
    p.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY,
        help=f"Registry path (default {DEFAULT_REGISTRY})",
    )
    sub = p.add_subparsers(dest="command", required=True)

    reg = sub.add_parser("register", help="Add/update a tunnel entry")
    reg.add_argument("--hostname", default="", help="Default: this machine's hostname")
    reg.add_argument("--remote-user", required=True, help="SSH user for connect")
    reg.add_argument("--ip-address", default="", help="Default: guessed local IP")
    reg.add_argument("--tunnel-port", type=int, required=True)

    unreg = sub.add_parser("unregister", help="Remove a tunnel entry")
    unreg.add_argument("--tunnel-port", type=int, required=True)

    args = p.parse_args()
    path = args.registry.expanduser()

    if args.command == "register":
        hostname = args.hostname or socket.gethostname()
        ip_address = args.ip_address or guess_ip()
        if not (1 <= args.tunnel_port <= 65535):
            print("tunnel_port out of range", file=sys.stderr)
            return 1
        entry = do_register(
            path,
            hostname=hostname,
            remote_user=args.remote_user,
            ip_address=ip_address,
            tunnel_port=args.tunnel_port,
        )
        print(json.dumps({"ok": True, "registry": str(path), "entry": entry}, indent=2))
        return 0

    if args.command == "unregister":
        removed = do_unregister(path, tunnel_port=args.tunnel_port)
        print(
            json.dumps(
                {
                    "ok": True,
                    "removed": removed,
                    "tunnel_port": args.tunnel_port,
                    "registry": str(path),
                },
                indent=2,
            )
        )
        return 0 if removed else 1

    p.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
