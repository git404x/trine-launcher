"""DE/WM-agnostic active-window focus detectors (Hyprland IPC, Sway/i3 IPC, X11)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
from typing import Callable, Optional

_GAME_CLASSES = ("gamescope", "trine1", "trine2", "trine3", "trine4", "trine5", "steam_app_")


def is_pid_descendant(pid: Optional[int], root_pid: int) -> bool:
    """Return True if `pid` equals or descends from `root_pid` via `/proc`."""
    if not pid or pid <= 0 or root_pid <= 0:
        return False
    cur = pid
    for _ in range(32):
        if cur == root_pid:
            return True
        if cur <= 1:
            return False
        try:
            stat_text = Path(f"/proc/{cur}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                return False
            ppid = int(stat_text[rparen + 2 :].split()[1])
            if ppid == cur:
                return False
            cur = ppid
        except (OSError, ValueError, IndexError):
            return False
    return False


def match_game_window(win_pid: Optional[int], win_class: str, child_pid: Optional[int]) -> bool:
    """Match active window strictly by child PID tree or known game/gamescope classes."""
    if child_pid and is_pid_descendant(win_pid, child_pid):
        return True
    cls = win_class.lower()
    return any(tok in cls for tok in _GAME_CLASSES)


def _find_hyprland_socket() -> Optional[Path]:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()
    if not sig:
        return None
    bases = [Path(os.environ["XDG_RUNTIME_DIR"])] if os.environ.get("XDG_RUNTIME_DIR") else []
    bases.append(Path("/tmp"))
    for base in bases:
        sock = base / "hypr" / sig / ".socket.sock"
        if sock.exists():
            return sock
    return None


def _query_hyprland(sock_path: Path) -> tuple[Optional[int], str]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            s.connect(str(sock_path))
            s.sendall(b"j/activewindow")
            chunks: list[bytes] = []
            while True:
                buf = s.recv(8192)
                if not buf:
                    break
                chunks.append(buf)
        data = json.loads(b"".join(chunks).decode("utf-8", errors="replace") or "{}")
        return (data.get("pid") if isinstance(data.get("pid"), int) else None), str(data.get("class") or "")
    except (OSError, json.JSONDecodeError):
        return None, ""


def _find_sway_focused(node: dict[str, object]) -> tuple[Optional[int], str]:
    if node.get("focused") is True:
        pid = node.get("pid") if isinstance(node.get("pid"), int) else None
        props = node.get("window_properties")
        cls = props.get("class") if isinstance(props, dict) else ""
        return pid, str(node.get("app_id") or cls or "")
    for key in ("nodes", "floating_nodes"):
        for child in node.get(key, []) or []:
            if isinstance(child, dict):
                pid, cls = _find_sway_focused(child)
                if pid is not None or cls:
                    return pid, cls
    return None, ""


def _query_sway_i3(sock_path: Path) -> tuple[Optional[int], str]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            s.connect(str(sock_path))
            s.sendall(struct.pack("<6sII", b"i3-ipc", 0, 4))
            hdr = s.recv(14)
            if len(hdr) < 14:
                return None, ""
            magic, length, _ = struct.unpack("<6sII", hdr)
            if magic != b"i3-ipc":
                return None, ""
            payload = bytearray()
            while len(payload) < length:
                chunk = s.recv(length - len(payload))
                if not chunk:
                    break
                payload.extend(chunk)
        return _find_sway_focused(json.loads(payload.decode("utf-8", errors="replace")))
    except (OSError, json.JSONDecodeError, struct.error):
        return None, ""


def _query_x11() -> tuple[Optional[int], str]:
    try:
        r_id = subprocess.run(["xdotool", "getactivewindow"], capture_output=True, text=True, check=False, timeout=0.5)
        wid = r_id.stdout.strip()
        if r_id.returncode == 0 and wid:
            r_pid = subprocess.run(["xdotool", "getwindowpid", wid], capture_output=True, text=True, check=False, timeout=0.5)
            r_cls = subprocess.run(["xdotool", "getwindowclassname", wid], capture_output=True, text=True, check=False, timeout=0.5)
            pid = int(r_pid.stdout.strip()) if r_pid.stdout.strip().isdigit() else None
            return pid, r_cls.stdout.strip()
    except subprocess.TimeoutExpired:
        pass
    return None, ""


def detect_focus_checker(allow_unfocused: bool, logger: logging.Logger) -> Optional[Callable[[Optional[int]], bool]]:
    """Select an environment-appropriate focus predicate, or warn when unsupported."""
    hypr_sock = _find_hyprland_socket()
    if hypr_sock:
        logger.debug("Shift+Tab remap focus backend: Hyprland IPC (%s)", hypr_sock)
        return lambda cpid: match_game_window(*_query_hyprland(hypr_sock), cpid)

    for env_var in ("SWAYSOCK", "I3SOCK"):
        val = os.environ.get(env_var, "").strip()
        if val and Path(val).exists():
            logger.debug("Shift+Tab remap focus backend: Sway/i3 IPC (%s)", val)
            sock_p = Path(val)
            return lambda cpid: match_game_window(*_query_sway_i3(sock_p), cpid)

    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11" and shutil.which("xdotool"):
        logger.debug("Shift+Tab remap focus backend: X11 xdotool")
        return lambda cpid: match_game_window(*_query_x11(), cpid)

    if allow_unfocused:
        logger.warning("Focus introspection unavailable; Shift+Tab remap forced active while game runs")
        return lambda _cpid: True

    desk = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("XDG_SESSION_TYPE") or "unknown"
    logger.warning(
        "Focus detection unsupported on '%s' (supported: Hyprland, Sway/i3, X11 xdotool); skipping Shift+Tab remap",
        desk,
    )
    return None
