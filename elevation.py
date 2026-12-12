"""Host and sandbox-aware privilege escalation chain (run0, sudo, pkexec)."""

from __future__ import annotations

import base64
import itertools
import os
from pathlib import Path
import shutil
import sys
from typing import Optional

from trine_launcher.firewall_backends import run_cmd


def is_windows_admin() -> bool:
    """Return True if current Windows process runs with Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, ImportError, OSError):
        return False


def ps_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def ps_encoded(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")

_UNIT_SEQ = itertools.count(1)
_GUI_ENV_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def has_no_new_privs() -> bool:
    """Return True when kernel NoNewPrivs (e.g. bwrap/FHS sandbox) blocks setuid binaries."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("NoNewPrivs:"):
                return line.split(":", 1)[1].strip() == "1"
    except OSError:
        pass
    return False


def _has_gui() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _can_run0() -> Optional[str]:
    run0_bin = shutil.which("run0")
    if not run0_bin or not Path("/run/systemd/system").is_dir():
        return None
    if os.environ.get("DBUS_SYSTEM_BUS_ADDRESS") or Path("/run/dbus/system_bus_socket").exists():
        return run0_bin
    return None


def _can_systemd_run_user() -> bool:
    if not shutil.which("systemd-run"):
        return False
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return bool(runtime and (Path(runtime) / "bus").exists())


def _clean_unit_name(prefix: str = "trine-firewall", user_bus: bool = False) -> str:
    """Use clean `trine-firewall` unit name when unloaded, avoiding PID noise."""
    if shutil.which("systemctl"):
        cmd = ["systemctl", *(["--user"] if user_bus else []), "show", "-p", "LoadState", "--value", f"{prefix}.service"]
        res = run_cmd(cmd)
        if res.returncode == 0 and res.stdout.strip() == "not-found":
            return prefix
    return f"{prefix}-{os.getpid()}-{next(_UNIT_SEQ)}"


def _systemd_run_prefix(tool_cmd: list[str], desc: str) -> tuple[str, list[str]]:
    unit = _clean_unit_name(user_bus=True)
    cmd = [
        shutil.which("systemd-run") or "systemd-run",
        "--user",
        f"--unit={unit}",
        f"--description={desc}",
        "--wait",
        "--collect",
        "--quiet",
    ]
    for key in _GUI_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            cmd.append(f"--setenv={key}={val}")
    cmd.extend(tool_cmd)
    return unit, cmd


def choose_elevators(
    action: str = "open", iface: str = "tailscale0", start: int = 27300, end: int = 27315
) -> list[tuple[str, list[str], Optional[str], bool]]:
    """Return `(label, prefix_cmd, user_unit, devnull_stdin)` fallback chain."""
    if os.geteuid() == 0:
        return [("root", [], None, False)]

    sudo_bin = shutil.which("sudo")
    pkexec_bin = shutil.which("pkexec")
    run0_bin = _can_run0()
    has_gui = _has_gui()
    nnp = has_no_new_privs()
    desc = f"Trine firewall ({action} {iface} UDP/TCP {start}-{end})"
    chain: list[tuple[str, list[str], Optional[str], bool]] = []

    if not nnp and sudo_bin and run_cmd([sudo_bin, "-n", "true"]).returncode == 0:
        chain.append(("sudo -n", [sudo_bin, "-n"], None, False))
    elif nnp and sudo_bin and _can_systemd_run_user():
        _, probe = _systemd_run_prefix([sudo_bin, "-n", "true"], desc)
        if run_cmd(probe).returncode == 0:
            unit, cmd = _systemd_run_prefix([sudo_bin, "-n"], desc)
            chain.append(("systemd-run+sudo-n", cmd, unit, False))

    # run0 uses org.freedesktop.systemd1.manage-units (clean prompt, works under NoNewPrivs, no .policy needed).
    if run0_bin:
        unit = _clean_unit_name()
        cmd = [run0_bin, f"--unit={unit}", f"--description={desc}", "--pipe", "--background=", "--"]
        chain.append(("run0", cmd, None, has_gui))

    if nnp:
        if _can_systemd_run_user() and pkexec_bin:
            unit, cmd = _systemd_run_prefix([pkexec_bin], desc)
            chain.append(("systemd-run+pkexec", cmd, unit, has_gui))
        return chain

    if pkexec_bin and (has_gui or not sys.stdin.isatty()):
        chain.append(("pkexec", [pkexec_bin], None, False))
    if sudo_bin and sys.stdin.isatty():
        chain.append(("sudo", [sudo_bin], None, False))
    if pkexec_bin and all(label != "pkexec" for label, _, _, _ in chain):
        chain.append(("pkexec", [pkexec_bin], None, False))
    return chain


def stop_user_unit(unit: Optional[str]) -> None:
    """Stop a transient systemd --user unit if cleanup timed out."""
    if unit and shutil.which("systemctl"):
        run_cmd(["systemctl", "--user", "stop", f"{unit}.service"])
