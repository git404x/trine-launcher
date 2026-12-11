"""Argument parsing and Heroic TRINE_* environment variable defaults."""

from __future__ import annotations

import argparse
import os

from trine_launcher.config import parse_cli_value
from trine_launcher.log import DEFAULT_LOG_PATH

DEFAULT_PORT_START = 27300
DEFAULT_PORT_END = 27315
DEFAULT_IFACE = "tailscale0"

VALUE_FLAGS = {
    "-m", "--mode", "-i", "--iface", "--ip", "-p", "--ports",
    "--kbit", "-o", "--options-file", "-g", "--game", "--app-dir",
    "-s", "--set", "--ready-fifo", "--hold-fifo", "--_fw-helper",
}


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def parse_port_range(spec: str) -> tuple[int, int]:
    """Parse `START-END` or single `PORT` into validated `(start, end)`."""
    a, b = spec.split("-", 1) if "-" in spec else (spec, spec)
    start, end = int(a), int(b)
    if not (1 <= start <= end <= 65535):
        raise argparse.ArgumentTypeError(f"Invalid port range: {spec}")
    return start, end


def parse_set_override(spec: str) -> tuple[str, str, str]:
    """Parse `module.Property=value` into `(module, key, formatted_value)`."""
    if "=" not in spec or "." not in spec.split("=", 1)[0]:
        raise argparse.ArgumentTypeError(f"Invalid --set '{spec}'. Expected module.Property=value")
    lhs, rhs = spec.split("=", 1)
    module, key = lhs.split(".", 1)
    if not module.strip() or not key.strip():
        raise argparse.ArgumentTypeError(f"Invalid --set '{spec}'")
    return module.strip(), key.strip(), parse_cli_value(rhs)


def split_wrapper_argv(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split trine-launcher flags from child command (supports optional `--`)."""
    if "--" in argv:
        idx = argv.index("--")
        return argv[:idx], argv[idx + 1 :]
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f"{f}=") for f in VALUE_FLAGS if f.startswith("--")):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return argv[:i], argv[i:]
    return argv, []


def build_parser() -> argparse.ArgumentParser:
    env_mode = os.environ.get("TRINE_MODE", "online").strip().lower() or "online"
    if env_mode not in ("online", "tailnet", "lan"):
        env_mode = "online"
    env_kbit = os.environ.get("TRINE_KBIT", "").strip()
    remap_env = os.environ.get("TRINE_REMAP_OVERLAY", "auto").strip().lower()
    remap_default = "on" if remap_env in ("1", "true", "yes", "on") else ("off" if remap_env in ("0", "false", "no", "off") else "auto")

    parser = argparse.ArgumentParser(
        prog="trine-launcher",
        description="Modular Headscale/Tailnet, LAN, and Online launcher for Trine & Frozenbyte games.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Heroic Environment Variables (visual key-value config):
  TRINE_MODE=tailnet|lan|online   TRINE_FW=1|0            TRINE_FW_CLOSE=1|0
  TRINE_IFACE=tailscale0|auto     TRINE_IP=auto|none      TRINE_PORTS=27300-27315
  TRINE_KBIT=10000                TRINE_GAME=Trine1       TRINE_KEEP=1|0
  TRINE_REMAP_OVERLAY=auto|1|0    TRINE_REMAP_ALWAYS=1|0

Steam Launch Options:
  trine-launcher --tailnet -- %command%
  trine-launcher --tailnet --fw -- %command%

Firewall-only commands:
  trine-launcher --fw-only        Open tailscale0 ports for this boot (no game launch)
  trine-launcher --fw-reset       Remove rules and reload firewall back to original state

Diagnostic log: {DEFAULT_LOG_PATH}
""",
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("-m", "--mode", choices=("online", "tailnet", "lan"), default=env_mode)
    mode_grp.add_argument("--tailnet", action="store_const", const="tailnet", dest="mode", help="Shortcut for --mode tailnet")
    mode_grp.add_argument("--lan", action="store_const", const="lan", dest="mode", help="Shortcut for --mode lan")
    mode_grp.add_argument("--online", action="store_const", const="online", dest="mode", help="Shortcut for --mode online")

    parser.add_argument("-i", "--iface", default=os.environ.get("TRINE_IFACE", DEFAULT_IFACE))
    parser.add_argument("--ip", default=os.environ.get("TRINE_IP", "auto"))
    parser.add_argument("-p", "--ports", default=os.environ.get("TRINE_PORTS", f"{DEFAULT_PORT_START}-{DEFAULT_PORT_END}"))
    parser.add_argument("--kbit", type=int, default=int(env_kbit) if env_kbit.isdigit() else None)
    parser.add_argument("--lan-lobbies", action="store_true", default=env_bool("TRINE_LAN_LOBBIES"))

    fw_grp = parser.add_mutually_exclusive_group()
    fw_grp.add_argument("-f", "--fw", "--firewall", dest="fw", action="store_true", default=env_bool("TRINE_FW"))
    fw_grp.add_argument("--no-fw", dest="fw", action="store_false", help="Disable TRINE_FW env override for this run")
    parser.add_argument("--fw-close", action="store_true", default=env_bool("TRINE_FW_CLOSE"), help="Auto-close and reload firewall when game exits")
    parser.add_argument("--fw-only", action="store_true", help="Only open firewall ports and exit")
    parser.add_argument("--fw-reset", action="store_true", help="Remove opened rules, reload firewall, and exit")

    parser.add_argument("-o", "--options-file", default=os.environ.get("TRINE_OPTIONS_FILE") or None)
    parser.add_argument("-g", "--game", "--app-dir", dest="app_dir", default=os.environ.get("TRINE_GAME") or None)
    parser.add_argument("-s", "--set", dest="extra_sets", action="append", default=[], type=parse_set_override)

    rm_grp = parser.add_mutually_exclusive_group()
    rm_grp.add_argument("--remap-overlay", action="store_const", const="on", dest="remap_overlay", default=remap_default, help="Force Shift+Tab -> Shift+F3 EOS overlay remap")
    rm_grp.add_argument("--no-remap-overlay", action="store_const", const="off", dest="remap_overlay", help="Disable Shift+Tab -> Shift+F3 remap")
    parser.add_argument("--remap-always", action="store_true", default=env_bool("TRINE_REMAP_ALWAYS"), help="Allow remap even if DE/WM focus cannot be detected")

    parser.add_argument("--keep", action="store_true", default=env_bool("TRINE_KEEP"))
    parser.add_argument("--dry-run", action="store_true", default=env_bool("TRINE_DRY_RUN"))
    parser.add_argument("-v", "--verbose", action="store_true", default=env_bool("TRINE_VERBOSE"))
    parser.add_argument("--_fw-helper", dest="fw_helper", choices=("open", "reset", "session"), default=None, help=argparse.SUPPRESS)
    parser.add_argument("--ready-fifo", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--hold-fifo", default=None, help=argparse.SUPPRESS)
    return parser
