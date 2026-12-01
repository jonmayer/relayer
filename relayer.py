#!/usr/bin/env python3
"""relayer — curses TUI for reverse-SSH tunnels on this relay host.

State: JSON registry at ``~/.local/state/relayer/registry.json`` (sole source
of truth). Remotes update it by running ``remote_notify.py`` *on this host*
(typically ``ssh rezenge python3 ~/relayer/remote_notify.py register …``).

LIVE  = registry entry present AND tunnel_port listening on 127.0.0.1
DEAD  = registry entry present AND port not listening

Connect: ``ssh -p <tunnel_port> <remote_user>@127.0.0.1``
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent


def read_version() -> str:
    """Single tool-set version from VERSION (shared with remote_notify / client)."""
    try:
        return (_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"


VERSION = read_version()

DEFAULT_PORT_MIN = 2200
DEFAULT_PORT_MAX = 2999
BANNER_TIMEOUT = 0.4
POLL_INTERVAL = 1.0
DEFAULT_REGISTRY = Path.home() / ".local" / "state" / "relayer" / "registry.json"
CONFIG_PATHS = (
    Path.home() / ".config" / "relayer" / "config.toml",
    Path.home() / ".config" / "relayer" / "config.json",
    Path(__file__).resolve().parent / "config.toml",
    Path(__file__).resolve().parent / "config.json",
)
REQUIRED_FIELDS = ("hostname", "remote_user", "ip_address", "tunnel_port")


@dataclass
class Config:
    client_user: str = ""
    registry_path: Path = field(default_factory=lambda: DEFAULT_REGISTRY)
    port_min: int = DEFAULT_PORT_MIN
    port_max: int = DEFAULT_PORT_MAX
    exclude_ports: list[int] = field(default_factory=list)
    ssh_binary: str = "ssh"
    ssh_extra_args: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    require_ssh_banner: bool = True


@dataclass
class Registration:
    hostname: str
    remote_user: str
    ip_address: str
    tunnel_port: int
    registered_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hostname": self.hostname,
            "remote_user": self.remote_user,
            "ip_address": self.ip_address,
            "tunnel_port": self.tunnel_port,
            "registered_at": self.registered_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Registration:
        missing = [k for k in REQUIRED_FIELDS if k not in data or data[k] in (None, "")]
        if missing:
            raise ValueError(f"missing required fields: {', '.join(missing)}")
        port = int(data["tunnel_port"])
        if not (1 <= port <= 65535):
            raise ValueError("tunnel_port out of range")
        return cls(
            hostname=str(data["hostname"]),
            remote_user=str(data["remote_user"]),
            ip_address=str(data["ip_address"]),
            tunnel_port=port,
            registered_at=float(data.get("registered_at") or time.time()),
        )


@dataclass
class Tunnel:
    tunnel_port: int
    hostname: str
    remote_user: str
    ip_address: str
    source: str  # "registered" | "passive"
    banner: str = ""
    listening: bool = True
    registered_at: float | None = None

    def display_name(self) -> str:
        return self.hostname or f"port-{self.tunnel_port}"

    @property
    def connectable(self) -> bool:
        return self.listening and bool(self.remote_user) and self.source == "registered"


def load_config(path: Path | None = None) -> Config:
    cfg = Config()
    candidates = [path] if path else list(CONFIG_PATHS)
    for candidate in candidates:
        if candidate is None or not candidate.is_file():
            continue
        data = _read_config_file(candidate)
        if not data:
            continue
        import remote_notify

        cfg.client_user = str(data.get("client_user") or "").strip()
        if not cfg.client_user:
            cfg.client_user = remote_notify.configured_local_user(candidate.parent)
        if "registry_path" in data:
            cfg.registry_path = remote_notify.expand_config_path(
                str(data["registry_path"]), cfg.client_user
            )
        elif cfg.client_user:
            cfg.registry_path = remote_notify.default_registry_path(cfg.client_user)
        cfg.port_min = int(data.get("port_min", cfg.port_min))
        cfg.port_max = int(data.get("port_max", cfg.port_max))
        cfg.exclude_ports = [int(p) for p in data.get("exclude_ports", cfg.exclude_ports)]
        cfg.ssh_binary = str(data.get("ssh_binary", cfg.ssh_binary))
        cfg.ssh_extra_args = list(data.get("ssh_extra_args", cfg.ssh_extra_args))
        labels = data.get("labels") or {}
        cfg.labels = {str(k): str(v) for k, v in labels.items()}
        cfg.require_ssh_banner = bool(data.get("require_ssh_banner", cfg.require_ssh_banner))
        break
    if not cfg.client_user:
        import remote_notify

        cfg.client_user = remote_notify.configured_local_user()
        if cfg.client_user:
            cfg.registry_path = remote_notify.default_registry_path(cfg.client_user)
    return cfg


def _read_config_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    if path.suffix == ".toml":
        import tomllib

        return tomllib.loads(text)
    raise ValueError(f"Unsupported config format: {path}")


def read_registry(path: Path) -> list[Registration]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    tunnels = data.get("tunnels")
    if not isinstance(tunnels, dict):
        return []
    out: list[Registration] = []
    for raw in tunnels.values():
        if not isinstance(raw, dict):
            continue
        try:
            out.append(Registration.from_dict(raw))
        except ValueError:
            continue
    return out


def parse_ss_listeners() -> list[tuple[str, int]]:
    if not shutil.which("ss"):
        return _parse_proc_net_tcp()
    try:
        out = subprocess.check_output(
            ["ss", "-tlnH"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return _parse_proc_net_tcp()

    results: list[tuple[str, int]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        host, port = _split_host_port(parts[3])
        if host is None or port is None:
            continue
        if not _is_loopback(host):
            continue
        results.append((host, port))
    return results


def _parse_proc_net_tcp() -> list[tuple[str, int]]:
    results: list[tuple[str, int]] = []
    for path, ipv6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 4 or cols[3] != "0A":
                continue
            try:
                addr_hex, port_hex = cols[1].split(":")
                port = int(port_hex, 16)
            except ValueError:
                continue
            host = _hex_ip_to_str(addr_hex, ipv6=ipv6)
            if host and _is_loopback(host):
                results.append((host, port))
    return results


def _hex_ip_to_str(addr_hex: str, ipv6: bool) -> str | None:
    try:
        raw = bytes.fromhex(addr_hex)
    except ValueError:
        return None
    if not ipv6:
        return socket.inet_ntoa(raw[::-1])
    parts = [raw[i : i + 4][::-1] for i in range(0, 16, 4)]
    packed = b"".join(parts)
    try:
        return socket.inet_ntop(socket.AF_INET6, packed)
    except OSError:
        return None


def _split_host_port(local: str) -> tuple[str | None, int | None]:
    if local.startswith("["):
        try:
            host, port_s = local[1:].rsplit("]:", 1)
            return host, int(port_s)
        except ValueError:
            return None, None
    if local.count(":") == 1:
        host, port_s = local.split(":", 1)
        try:
            return host, int(port_s)
        except ValueError:
            return None, None
    if local.startswith("*:"):
        try:
            return "0.0.0.0", int(local[2:])
        except ValueError:
            return None, None
    return None, None


def _is_loopback(host: str) -> bool:
    h = host.lower().split("%", 1)[0]
    return h in {"127.0.0.1", "::1", "localhost"} or h.startswith("127.")


def probe_ssh_banner(host: str, port: int, timeout: float = BANNER_TIMEOUT) -> str | None:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            data = sock.recv(256)
    except OSError:
        return None
    if not data.startswith(b"SSH-"):
        return None
    return data.decode("utf-8", errors="replace").strip().splitlines()[0]


def port_is_listening(port: int, listeners: list[tuple[str, int]] | None = None) -> bool:
    if listeners is None:
        listeners = parse_ss_listeners()
    for lh, lp in listeners:
        if lp == port and (_is_loopback(lh) or lh in {"0.0.0.0", "::"}):
            return True
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def discover_tunnels(cfg: Config) -> list[Tunnel]:
    listeners = parse_ss_listeners()
    listening_ports = {p for _, p in listeners}
    tunnels: dict[int, Tunnel] = {}

    registrations = read_registry(cfg.registry_path)
    try:
        import remote_notify

        remote_notify.prune_stale(cfg.registry_path)
        registrations = read_registry(cfg.registry_path)
    except (OSError, ImportError):
        pass

    for reg in registrations:
        listening = reg.tunnel_port in listening_ports or port_is_listening(
            reg.tunnel_port, listeners
        )
        banner = ""
        if listening:
            banner = probe_ssh_banner("127.0.0.1", reg.tunnel_port) or ""
        tunnels[reg.tunnel_port] = Tunnel(
            tunnel_port=reg.tunnel_port,
            hostname=reg.hostname,
            remote_user=reg.remote_user,
            ip_address=reg.ip_address,
            source="registered",
            banner=banner,
            listening=listening,
            registered_at=reg.registered_at,
        )

    for host, port in listeners:
        if port in tunnels:
            continue
        if port < cfg.port_min or port > cfg.port_max:
            continue
        if port in cfg.exclude_ports:
            continue
        banner = probe_ssh_banner(host, port)
        if cfg.require_ssh_banner and not banner:
            continue
        label = cfg.labels.get(str(port), "")
        tunnels[port] = Tunnel(
            tunnel_port=port,
            hostname=label or f"port-{port}",
            remote_user="",
            ip_address="",
            source="passive",
            banner=banner or "",
            listening=True,
        )

    return sorted(
        tunnels.values(),
        key=lambda t: (
            0 if t.connectable else 1,
            t.hostname.lower(),
            t.tunnel_port,
        ),
    )


def build_ssh_command(cfg: Config, tunnel: Tunnel) -> list[str]:
    if not tunnel.remote_user:
        raise ValueError("registered remote_user is required to connect")
    return [
        cfg.ssh_binary,
        "-p",
        str(tunnel.tunnel_port),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        *cfg.ssh_extra_args,
        f"{tunnel.remote_user}@127.0.0.1",
    ]


def _attach_controlling_tty() -> None:
    """Put the controlling terminal on stdin, stdout, and stderr.

    curses nodelay() sets O_NONBLOCK on stdin and endwin() does not clear it.
    exec'd ssh inherits those fds, so they must be the tty and blocking or the
    session has no normal terminal.
    """
    try:
        tty_fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        tty_fd = -1
    if tty_fd >= 0:
        for target in (0, 1, 2):
            if tty_fd != target:
                try:
                    os.dup2(tty_fd, target)
                except OSError:
                    pass
        if tty_fd > 2:
            os.close(tty_fd)
    for fd in (0, 1, 2):
        try:
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        except OSError:
            continue
        fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    try:
        import termios
    except ImportError:
        return
    try:
        attrs = termios.tcgetattr(0)
        attrs[3] |= termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(0, termios.TCSANOW, attrs)
    except (OSError, termios.error):
        pass


def connect_tunnel(cfg: Config, tunnel: Tunnel) -> int:
    try:
        cmd = build_ssh_command(cfg, tunnel)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(
        f"  {tunnel.display_name()}  user={tunnel.remote_user}  "
        f"ip={tunnel.ip_address or '-'}",
        flush=True,
    )
    if tunnel.banner:
        print(f"  banner: {tunnel.banner}", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    _attach_controlling_tty()
    command = shlex.join(cmd)
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            print(command, file=tty, flush=True)
    except OSError:
        print(command, flush=True)
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        print(f"Failed to exec ssh: {exc}", file=sys.stderr)
        return 1
    return 0


def _tunnel_dict(t: Tunnel) -> dict[str, Any]:
    return {
        "tunnel_port": t.tunnel_port,
        "hostname": t.hostname,
        "remote_user": t.remote_user,
        "ip_address": t.ip_address,
        "source": t.source,
        "banner": t.banner,
        "listening": t.listening,
        "live": t.connectable,
        "registered_at": t.registered_at,
    }


# ---------------------------------------------------------------------------
# Curses TUI
# ---------------------------------------------------------------------------

def interactive_loop(cfg: Config) -> int:
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        return _simple_menu_loop(cfg)
    try:
        import curses
    except ImportError:
        return _simple_menu_loop(cfg)

    selected: Tunnel | None = None

    def _run(stdscr: Any) -> None:
        nonlocal selected
        selected = _curses_ui(stdscr, cfg)

    try:
        curses.wrapper(_run)
    except curses.error:
        return _simple_menu_loop(cfg)
    except KeyboardInterrupt:
        return 0

    if selected is not None:
        return connect_tunnel(cfg, selected)
    return 0


def _curses_ui(stdscr: Any, cfg: Config) -> Tunnel | None:
    import curses

    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_CYAN, -1)
        curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_WHITE)

    index = 0
    message = ""
    message_until = 0.0
    last_refresh = 0.0
    tunnels: list[Tunnel] = []

    while True:
        now = time.time()
        if now - last_refresh >= POLL_INTERVAL:
            tunnels = discover_tunnels(cfg)
            last_refresh = now
            if tunnels:
                index = max(0, min(index, len(tunnels) - 1))
            else:
                index = 0

        height, width = stdscr.getmaxyx()
        stdscr.erase()

        title = f" relayer {VERSION} — reverse SSH "
        try:
            stdscr.attron(curses.color_pair(3) | curses.A_BOLD)
            stdscr.addnstr(0, 0, title.ljust(max(0, width - 1)), max(0, width - 1))
            stdscr.attroff(curses.color_pair(3) | curses.A_BOLD)
        except curses.error:
            pass

        meta = f" registry {cfg.registry_path} "
        try:
            stdscr.addnstr(1, 0, meta[: max(0, width - 1)], max(0, width - 1))
        except curses.error:
            pass

        header = (
            f"  {'STATE':<6} {'HOSTNAME':<16} {'PORT':<6} {'USER':<12} "
            f"{'IP':<15} BANNER"
        )
        try:
            stdscr.attron(curses.A_DIM)
            stdscr.addnstr(3, 0, header[: max(0, width - 1)], max(0, width - 1))
            stdscr.attroff(curses.A_DIM)
        except curses.error:
            pass

        list_top = 4
        list_bottom = max(list_top, height - 3)
        visible = max(1, list_bottom - list_top)

        if not tunnels:
            try:
                stdscr.addnstr(
                    list_top,
                    0,
                    "  (no tunnels — remotes: ssh here and run remote_notify.py register)",
                    max(0, width - 1),
                )
            except curses.error:
                pass
        else:
            scroll = 0
            if index >= visible:
                scroll = index - visible + 1
            for row, t in enumerate(tunnels[scroll : scroll + visible]):
                abs_i = scroll + row
                y = list_top + row
                state = "LIVE" if t.connectable else "DEAD"
                line = (
                    f"  {state:<6} {t.display_name()[:16]:<16} {t.tunnel_port:<6} "
                    f"{(t.remote_user or '-')[:12]:<12} "
                    f"{(t.ip_address or '-')[:15]:<15} "
                    f"{(t.banner or '-')}"
                )
                line = line[: max(0, width - 1)]
                try:
                    if abs_i == index:
                        stdscr.attron(curses.color_pair(4) | curses.A_BOLD)
                        stdscr.addnstr(y, 0, line.ljust(max(0, width - 1)), max(0, width - 1))
                        stdscr.attroff(curses.color_pair(4) | curses.A_BOLD)
                    else:
                        pair = 1 if t.connectable else 2
                        stdscr.attron(curses.color_pair(pair))
                        stdscr.addnstr(y, 0, line, max(0, width - 1))
                        stdscr.attroff(curses.color_pair(pair))
                except curses.error:
                    pass

        help_line = " ↑/↓ move   Enter connect   r refresh   q quit "
        if message and now < message_until:
            help_line = f" {message} "
        try:
            stdscr.attron(curses.A_REVERSE)
            stdscr.addnstr(
                height - 1,
                0,
                help_line.ljust(max(0, width - 1))[: max(0, width - 1)],
                max(0, width - 1),
            )
            stdscr.attroff(curses.A_REVERSE)
        except curses.error:
            pass

        stdscr.refresh()

        try:
            key = stdscr.getch()
        except curses.error:
            key = -1

        if key == -1:
            time.sleep(0.05)
            continue
        if key in (ord("q"), ord("Q"), 27):
            return None
        if key in (ord("r"), ord("R")):
            last_refresh = 0.0
            continue
        if key in (curses.KEY_UP, ord("k")):
            if tunnels:
                index = (index - 1) % len(tunnels)
            continue
        if key in (curses.KEY_DOWN, ord("j")):
            if tunnels:
                index = (index + 1) % len(tunnels)
            continue
        if key in (curses.KEY_ENTER, 10, 13):
            if not tunnels:
                message = "No tunnels to connect"
                message_until = now + 2
                continue
            tunnel = tunnels[index]
            if not tunnel.connectable:
                message = f"{tunnel.display_name()} is DEAD — not connectable"
                message_until = now + 2.5
                continue
            return tunnel


def _simple_menu_loop(cfg: Config) -> int:
    message = ""

    def _shutdown(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    while True:
        tunnels = discover_tunnels(cfg)
        print(f"\nrelayer {VERSION} — reverse SSH tunnels (simple menu)")
        print(f"registry  {cfg.registry_path}")
        if not tunnels:
            print("  (no tunnels)")
        else:
            for i, t in enumerate(tunnels, start=1):
                state = "LIVE" if t.connectable else "DEAD"
                print(
                    f"  {i}. [{state}] {t.display_name()}  "
                    f"port={t.tunnel_port}  user={t.remote_user or '-'}  "
                    f"ip={t.ip_address or '-'}"
                )
        print("  [number] connect   r refresh   q quit")
        if message:
            print(f"  {message}")
        message = ""
        try:
            choice = input("> ").strip().lower()
        except EOFError:
            print()
            break
        if not choice or choice in {"r", "refresh"}:
            continue
        if choice in {"q", "quit", "exit"}:
            break
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(tunnels):
                tunnel = tunnels[idx - 1]
                if not tunnel.connectable:
                    message = f"{tunnel.display_name()} is DEAD — not connectable"
                    continue
                return connect_tunnel(cfg, tunnel)
            message = f"Invalid selection: {choice}"
            continue
        message = f"Unknown command: {choice!r}"
    return 0


def cmd_list(cfg: Config, as_json: bool) -> int:
    tunnels = discover_tunnels(cfg)
    if as_json:
        print(json.dumps([_tunnel_dict(t) for t in tunnels], indent=2))
        return 0
    if not tunnels:
        print("No reverse-SSH tunnels found.")
        return 0
    for t in tunnels:
        bits = [
            str(t.tunnel_port),
            t.display_name(),
            f"user={t.remote_user or '-'}",
            f"ip={t.ip_address or '-'}",
            "LIVE" if t.connectable else "DEAD",
        ]
        if t.banner:
            bits.append(t.banner)
        print("  ".join(bits))
    return 0


def cmd_connect(cfg: Config, selector: str) -> int:
    tunnels = discover_tunnels(cfg)
    tunnel: Tunnel | None = None
    if selector.isdigit():
        port = int(selector)
        tunnel = next((t for t in tunnels if t.tunnel_port == port), None)
    else:
        needle = selector.lower()
        matches = [t for t in tunnels if needle in t.display_name().lower()]
        if len(matches) == 1:
            tunnel = matches[0]
        elif len(matches) > 1:
            print(f"Ambiguous hostname {selector!r}; matches:", file=sys.stderr)
            for t in matches:
                print(f"  {t.tunnel_port}  {t.display_name()}", file=sys.stderr)
            return 1

    if tunnel is None:
        print(f"No tunnel matched {selector!r}", file=sys.stderr)
        return 1
    if not tunnel.connectable:
        print(
            f"Tunnel {tunnel.display_name()} (port {tunnel.tunnel_port}) is DEAD",
            file=sys.stderr,
        )
        return 1
    return connect_tunnel(cfg, tunnel)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="relayer",
        description="Curses TUI for reverse-SSH tunnels (JSON registry).",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"relayer {VERSION}",
    )
    p.add_argument("-c", "--config", type=Path, help="Path to config.toml / config.json")
    p.add_argument(
        "--registry",
        type=Path,
        help=f"JSON registry path (default {DEFAULT_REGISTRY})",
    )
    p.add_argument("--port-min", type=int, help="Passive scan range minimum")
    p.add_argument("--port-max", type=int, help="Passive scan range maximum")
    p.add_argument(
        "--no-banner-check",
        action="store_true",
        help="Accept passive listeners without an SSH banner",
    )

    sub = p.add_subparsers(dest="command")
    sub.add_parser("menu", help="Curses TUI (default)")
    sub.add_parser("tui", help="Alias for menu")
    ls = sub.add_parser("list", help="List tunnels and exit")
    ls.add_argument("--json", action="store_true", help="JSON output")
    conn = sub.add_parser("connect", help="Connect by port or hostname")
    conn.add_argument("target", help="tunnel_port or hostname substring")
    return p


def apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    if args.registry:
        import remote_notify

        cfg.registry_path = remote_notify.expand_config_path(args.registry, cfg.client_user)
    if args.port_min is not None:
        cfg.port_min = args.port_min
    if args.port_max is not None:
        cfg.port_max = args.port_max
    if args.no_banner_check:
        cfg.require_ssh_banner = False
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = apply_cli_overrides(load_config(args.config), args)
    command = args.command or "menu"

    if command in {"menu", "tui"}:
        return interactive_loop(cfg)
    if command == "list":
        return cmd_list(cfg, as_json=bool(getattr(args, "json", False)))
    if command == "connect":
        return cmd_connect(cfg, args.target)
    parser.error(f"unknown command {command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
