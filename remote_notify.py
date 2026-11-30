#!/usr/bin/env python3
"""Update the relayer JSON registry on this relay host (lock → write → unlock).

Preferred flow — one SSH session from the remote client::

    ssh -R 2222:127.0.0.1:22 jonathan@rezenge \\
      python3 \\$HOME/relayer/remote_notify.py hold \\
        --hostname laptop --remote-user jonathan \\
        --ip-address 192.168.1.10 --tunnel-port 2222

``hold`` registers, blocks until the SSH session hangs up, then unregisters.
That keeps the reverse tunnel alive for the life of the registration.

One-shot helpers (manual)::

    python3 remote_notify.py register ...
    python3 remote_notify.py unregister --tunnel-port 2222

Registry: ~/.local/state/relayer/registry.json
Required fields: hostname, remote_user, ip_address, tunnel_port
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

_ROOT = Path(__file__).resolve().parent


def read_version() -> str:
    """Single tool-set version from VERSION (shared with relayer / client)."""
    try:
        return (_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"


VERSION = read_version()

DEFAULT_REGISTRY = Path.home() / ".local" / "state" / "relayer" / "registry.json"
# Drop a registry entry whose last heartbeat is older than this.
HEARTBEAT_TTL_SECONDS = 7 * 24 * 60 * 60
# How often a connected client refreshes last_seen.
HEARTBEAT_INTERVAL_SECONDS = 60.0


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


def with_registry_lock(path: Path, mutator: Callable[[dict[str, Any]], tuple[Any, dict[str, Any]]]) -> Any:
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
        "last_seen": now,
    }

    def mutator(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        tunnels = data.setdefault("tunnels", {})
        existing = tunnels.get(str(tunnel_port))
        if isinstance(existing, dict) and existing.get("registered_at"):
            entry["registered_at"] = existing["registered_at"]
        tunnels[str(tunnel_port)] = entry
        return entry, data

    return with_registry_lock(path, mutator)


def _seen_at(raw: dict[str, Any]) -> float | None:
    """Last heartbeat, or registration time for entries written before heartbeats."""
    for key in ("last_seen", "registered_at"):
        value = raw.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def touch_last_seen(path: Path, tunnel_port: int, now: float | None = None) -> bool:
    """Refresh ``last_seen`` for a connected client. Returns False if the entry is gone."""
    now = time.time() if now is None else now

    def mutator(data: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        tunnels = data.setdefault("tunnels", {})
        raw = tunnels.get(str(tunnel_port))
        if not isinstance(raw, dict):
            return False, data
        raw["last_seen"] = now
        raw.pop("dead_since", None)
        return True, data

    return bool(with_registry_lock(path, mutator))


def prune_stale(
    path: Path,
    *,
    max_age: float = HEARTBEAT_TTL_SECONDS,
    now: float | None = None,
) -> list[int]:
    """Remove entries whose last heartbeat is older than ``max_age`` (one week)."""
    now = time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = _read_unlocked(path)
            tunnels = data.setdefault("tunnels", {})
            removed: list[int] = []
            changed = False
            for key, raw in list(tunnels.items()):
                if not isinstance(raw, dict):
                    continue
                try:
                    port = int(raw.get("tunnel_port", key))
                except (TypeError, ValueError):
                    continue
                if "dead_since" in raw:
                    raw.pop("dead_since", None)
                    changed = True
                seen = _seen_at(raw)
                if seen is None:
                    raw["last_seen"] = now
                    changed = True
                    continue
                if now - seen >= max_age:
                    tunnels.pop(key, None)
                    removed.append(port)
                    changed = True
            if changed:
                _atomic_write(path, data)
            return removed
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def do_unregister(path: Path, *, tunnel_port: int) -> bool:
    def mutator(data: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        tunnels = data.setdefault("tunnels", {})
        removed = tunnels.pop(str(tunnel_port), None) is not None
        return removed, data

    return bool(with_registry_lock(path, mutator))


def _wait_until_hangup(
    on_tick: Callable[[], None] | None = None,
    interval: float = HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Block until the SSH session ends (SIGHUP/SIGTERM/SIGINT).

    Do **not** treat stdin EOF as hangup: client supervisors often run with
    stdin attached to ``/dev/null``, so EOF is immediate and would unregister
    right after register. sshd delivers SIGHUP when the session drops.

    ``on_tick`` runs about every ``interval`` seconds while the session lives
    (the client heartbeat). A signal interrupts the wait immediately.
    """
    stop = False

    def _stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass

    # Optional: if stdin is a real TTY, also exit on hangup/EOF — useful for
    # interactive smoke tests. Never do this for pipes/devnull.
    watch_stdin = False
    stdin_fd = -1
    try:
        if not sys.stdin.closed and sys.stdin.isatty():
            stdin_fd = sys.stdin.fileno()
            watch_stdin = True
    except (OSError, ValueError):
        watch_stdin = False

    while not stop:
        try:
            if watch_stdin and stdin_fd >= 0:
                ready, _, _ = select.select([stdin_fd], [], [], interval)
            else:
                ready = []
                select.select([], [], [], interval)
        except (InterruptedError, ValueError):
            continue
        if stop:
            break
        if watch_stdin and stdin_fd >= 0 and ready:
            try:
                chunk = os.read(stdin_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            continue
        if on_tick is not None:
            on_tick()


def do_hold(
    path: Path,
    *,
    hostname: str,
    remote_user: str,
    ip_address: str,
    tunnel_port: int,
) -> int:
    """Register, block until hangup, unregister. Keeps the SSH -R session up."""
    entry = do_register(
        path,
        hostname=hostname,
        remote_user=remote_user,
        ip_address=ip_address,
        tunnel_port=tunnel_port,
    )
    # Machine-readable version line first — relayer_client.sh logs it.
    print(f"relayer_version={VERSION}", flush=True)
    print(
        json.dumps(
            {
                "ok": True,
                "holding": True,
                "version": VERSION,
                "registry": str(path),
                "entry": entry,
            }
        ),
        flush=True,
    )
    print(
        f"relayer {VERSION}: holding registration for port {tunnel_port} "
        f"(unregister on session exit)",
        file=sys.stderr,
        flush=True,
    )

    def _heartbeat() -> None:
        touch_last_seen(path, tunnel_port)

    try:
        _wait_until_hangup(_heartbeat, HEARTBEAT_INTERVAL_SECONDS)
    finally:
        removed = do_unregister(path, tunnel_port=tunnel_port)
        print(
            json.dumps(
                {
                    "ok": True,
                    "holding": False,
                    "unregistered": removed,
                    "tunnel_port": tunnel_port,
                }
            ),
            flush=True,
        )
        print(
            f"relayer: unregistered port {tunnel_port} (removed={removed})",
            file=sys.stderr,
            flush=True,
        )
    return 0


def _add_identity_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--hostname", default="", help="Client hostname")
    parser.add_argument("--remote-user", required=True, help="SSH user for connect")
    parser.add_argument("--ip-address", default="", help="Client IP")
    parser.add_argument("--tunnel-port", type=int, required=True)


def main() -> int:
    p = argparse.ArgumentParser(
        description="Lock and update relayer's JSON registry on this host",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"relayer {VERSION}",
    )
    p.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY,
        help=f"Registry path (default {DEFAULT_REGISTRY})",
    )
    sub = p.add_subparsers(dest="command", required=True)

    hold = sub.add_parser(
        "hold",
        help="Register, block until hangup, then unregister (for ssh -R … hold)",
    )
    _add_identity_args(hold)

    reg = sub.add_parser("register", help="Add/update a tunnel entry (one-shot)")
    _add_identity_args(reg)

    unreg = sub.add_parser("unregister", help="Remove a tunnel entry")
    unreg.add_argument("--tunnel-port", type=int, required=True)

    args = p.parse_args()
    path = args.registry.expanduser()

    if args.command in {"hold", "register"}:
        hostname = args.hostname or socket.gethostname()
        ip_address = args.ip_address or guess_ip()
        if not (1 <= args.tunnel_port <= 65535):
            print("tunnel_port out of range", file=sys.stderr)
            return 1
        if args.command == "hold":
            return do_hold(
                path,
                hostname=hostname,
                remote_user=args.remote_user,
                ip_address=ip_address,
                tunnel_port=args.tunnel_port,
            )
        entry = do_register(
            path,
            hostname=hostname,
            remote_user=args.remote_user,
            ip_address=ip_address,
            tunnel_port=args.tunnel_port,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "version": VERSION,
                    "registry": str(path),
                    "entry": entry,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "unregister":
        removed = do_unregister(path, tunnel_port=args.tunnel_port)
        print(
            json.dumps(
                {
                    "ok": True,
                    "version": VERSION,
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
