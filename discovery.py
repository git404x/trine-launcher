"""Dynamic discovery of Frozenbyte options.txt and Tailnet/interface IPv4."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
from typing import Optional

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows lacks fcntl

KNOWN_APP_DIRS: dict[str, str] = {
    "35700": "Trine1",
    "35720": "Trine2",
    "319910": "Trine3",
    "690640": "Trine4",
    "1436700": "Trine5",
    "91eac4ac00304bcc9d7d4a55a95894b3": "Trine1",
}

EXECUTABLE_HINTS: tuple[tuple[str, str], ...] = (
    ("trine5", "Trine5"),
    ("trine 5", "Trine5"),
    ("trine4", "Trine4"),
    ("trine 4", "Trine4"),
    ("trine3", "Trine3"),
    ("trine 3", "Trine3"),
    ("trine2", "Trine2"),
    ("trine 2", "Trine2"),
    ("trine1", "Trine1"),
    ("trine 1", "Trine1"),
    ("trine enchanted edition", "Trine1"),
    ("trineenchanted", "Trine1"),
)

_HEROIC_IMPORT_KEYS = {
    "WINEPREFIX",
    "STEAM_COMPAT_DATA_PATH",
    "STEAM_COMPAT_APP_ID",
    "SteamAppId",
    "HEROIC_APP_NAME",
}


def _parse_env_json(name: str) -> dict[str, object]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _set_env_if_missing(key: str, val: str) -> None:
    if val and not os.environ.get(key, "").strip():
        os.environ[key] = val


def import_heroic_script_env() -> dict[str, str]:
    """Import settings/prefix from Heroic beforeLaunchScriptPath env vars."""
    imported: dict[str, str] = {}

    app_name = os.environ.get("HEROIC_GAME_APP_NAME", "").strip()
    if app_name:
        _set_env_if_missing("HEROIC_APP_NAME", app_name)

    prefix = os.environ.get("HEROIC_GAME_PREFIX", "").strip()
    if prefix:
        _set_env_if_missing("WINEPREFIX", prefix)
        imported["WINEPREFIX"] = prefix

    info = _parse_env_json("HEROIC_GAME_INFO")
    info_app = info.get("app_name")
    if isinstance(info_app, str) and info_app.strip():
        _set_env_if_missing("HEROIC_APP_NAME", info_app.strip())
    install = info.get("install")
    if isinstance(install, dict):
        ipath = install.get("install_path")
        if isinstance(ipath, str) and ipath.strip():
            _set_env_if_missing("STEAM_COMPAT_INSTALL_PATH", ipath.strip())
        iexec = install.get("executable")
        if isinstance(iexec, str) and iexec.strip():
            _set_env_if_missing("HEROIC_GAME_EXEC", iexec.strip())

    settings = _parse_env_json("HEROIC_GAME_SETTINGS")
    cfg_prefix = settings.get("winePrefix")
    if isinstance(cfg_prefix, str) and cfg_prefix.strip():
        _set_env_if_missing("WINEPREFIX", cfg_prefix.strip())
        imported.setdefault("WINEPREFIX", cfg_prefix.strip())

    env_list = settings.get("enviromentOptions") or settings.get("environmentOptions") or []
    if isinstance(env_list, list):
        for item in env_list:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "")).strip()
            val = str(item.get("value", "")).strip()
            if not key:
                continue
            if key.startswith("TRINE_") or key in _HEROIC_IMPORT_KEYS:
                _set_env_if_missing(key, val)
                imported[key] = val

    return imported


def _find_roaming_dirs(prefix: Path) -> list[Path]:
    candidates: list[Path] = []
    for base in (prefix / "drive_c" / "users", prefix / "pfx" / "drive_c" / "users"):
        if not base.is_dir():
            continue
        steamuser = base / "steamuser" / "AppData" / "Roaming"
        if steamuser.is_dir():
            candidates.append(steamuser)
        for user_dir in sorted(base.iterdir()):
            if user_dir.name in ("Public", "steamuser") or not user_dir.is_dir():
                continue
            roaming = user_dir / "AppData" / "Roaming"
            if roaming.is_dir():
                candidates.append(roaming)

    seen: set[Path] = set()
    unique: list[Path] = []
    for cand in candidates:
        resolved = cand.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(cand)
    return unique


def _infer_game_dir_name(child_cmd: list[str], explicit_dir: Optional[str]) -> Optional[str]:
    if explicit_dir:
        return explicit_dir

    for env_key in ("SteamAppId", "STEAM_COMPAT_APP_ID", "HEROIC_APP_NAME", "HEROIC_GAME_APP_NAME"):
        val = os.environ.get(env_key, "").strip()
        if val and val in KNOWN_APP_DIRS:
            return KNOWN_APP_DIRS[val]

    cmd_joined = " ".join(child_cmd)
    for pattern in (r"\bAppId=(\d+)\b", r"compatdata[/\\](\d+)"):
        match = re.search(pattern, cmd_joined)
        if match and match.group(1) in KNOWN_APP_DIRS:
            return KNOWN_APP_DIRS[match.group(1)]

    hints = [
        os.environ.get("STEAM_COMPAT_INSTALL_PATH", ""),
        os.environ.get("HEROIC_GAME_EXEC", ""),
        os.environ.get("HEROIC_GAME_TITLE", ""),
        cmd_joined,
    ]
    if any(os.environ.get(k) for k in ("HEROIC_GAME_SETTINGS", "HEROIC_GAME_APP_NAME", "WINEPREFIX", "STEAM_COMPAT_DATA_PATH")):
        hints.append(Path.cwd().name)
    haystack = " ".join(hints).lower()
    for needle, folder in EXECUTABLE_HINTS:
        if needle in haystack:
            return folder
    return None


def _match_case_insensitive_dir(parent: Path, target_name: str) -> Optional[Path]:
    if not parent.is_dir():
        return None
    exact = parent / target_name
    if exact.is_dir():
        return exact
    low = target_name.lower()
    for entry in parent.iterdir():
        if entry.is_dir() and entry.name.lower() == low:
            return entry
    return None


def detect_options_file(
    child_cmd: list[str],
    explicit_path: Optional[str],
    explicit_dir: Optional[str],
) -> Optional[Path]:
    """Locate options.txt dynamically across Proton, Wine, and Native Linux."""
    if explicit_path:
        return Path(explicit_path).expanduser()

    dir_hint = _infer_game_dir_name(child_cmd, explicit_dir)

    search_roots: list[Path] = []
    for env_var in ("STEAM_COMPAT_DATA_PATH", "WINEPREFIX", "HEROIC_GAME_PREFIX"):
        raw = os.environ.get(env_var, "").strip()
        if raw:
            search_roots.extend(_find_roaming_dirs(Path(raw).expanduser()))

    has_wine_prefix = bool(search_roots)
    if not search_roots:
        if os.name == "nt":
            appdata = os.environ.get("APPDATA", "").strip()
            roaming = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
            for root in (roaming, Path.home() / "AppData" / "Local"):
                if root.is_dir():
                    search_roots.append(root)
        else:
            xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
            for root in (Path.home() / ".frozenbyte", xdg_cfg, Path.home() / ".local" / "share"):
                if root.is_dir():
                    search_roots.append(root)

    if dir_hint:
        for root in search_roots:
            matched = _match_case_insensitive_dir(root, dir_hint)
            if matched and (matched / "options.txt").is_file():
                return matched / "options.txt"

    if has_wine_prefix or child_cmd:
        for root in search_roots:
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                if entry.is_dir() and (entry / "options.txt").is_file():
                    if entry.name.lower().startswith("trine") or root.name == ".frozenbyte":
                        return entry / "options.txt"

    if dir_hint and search_roots:
        matched = _match_case_insensitive_dir(search_roots[0], dir_hint)
        return (matched or (search_roots[0] / dir_hint)) / "options.txt"

    return None


_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")


def _iter_iface_ipv4s() -> list[tuple[str, str]]:
    if os.name == "nt" or not shutil.which("ip"):
        return []
    try:
        res = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    pairs: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        toks = line.split()
        if "inet" in toks and toks.index("inet") + 1 < len(toks):
            idx = toks.index("inet")
            pairs.append((toks[1], toks[idx + 1].split("/", 1)[0]))
    return pairs


def _ioctl_ipv4(iface: str) -> Optional[str]:
    """Query IPv4 address for `iface` via SIOCGIFADDR without netlink (POSIX)."""
    if fcntl is None or os.name == "nt":
        return None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            ifreq = struct.pack("256s", iface.encode("utf-8")[:15])
            return socket.inet_ntoa(fcntl.ioctl(sock.fileno(), 0x8915, ifreq)[20:24])
    except OSError:
        return None


def _find_tailscale_cli() -> Optional[str]:
    found = shutil.which("tailscale")
    if found:
        return found
    if os.name == "nt":
        for root_env in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(root_env, "").strip()
            if not base:
                continue
            for rel in ("Tailscale\\tailscale.exe", "Tailscale IPN\\tailscale.exe"):
                cand = Path(base) / rel
                if cand.is_file():
                    return str(cand)
    return None


def _in_cgnat(ip_str: Optional[str]) -> bool:
    if not ip_str:
        return False
    try:
        return ipaddress.IPv4Address(ip_str) in _CGNAT_NET
    except ValueError:
        return False


def resolve_interface_and_ipv4(iface: str, mode: str = "tailnet") -> tuple[str, Optional[str]]:
    """Resolve `(iface_name, ipv4)` via tailscale CLI, dev/tun ioctl, 100.64/10 scan, or LAN."""
    iface_addrs = _iter_iface_ipv4s()
    ip_to_dev = {ip: dev for dev, ip in iface_addrs}

    ts_cli = _find_tailscale_cli() if (iface == "auto" or iface.startswith("tailscale")) else None
    if ts_cli:
        try:
            res = subprocess.run([ts_cli, "ip", "-4"], capture_output=True, text=True, timeout=2, check=False)
            for line in res.stdout.splitlines() if res.returncode == 0 else ():
                ip_str = line.strip()
                if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip_str):
                    default_dev = "Tailscale" if os.name == "nt" else ("tailscale0" if iface == "auto" else iface)
                    return ip_to_dev.get(ip_str, default_dev), ip_str
        except (OSError, subprocess.TimeoutExpired):
            pass

    if iface != "auto":
        for dev, ip_str in iface_addrs:
            if dev == iface:
                return dev, ip_str
        ip_str = _ioctl_ipv4(iface)
        if ip_str:
            return iface, ip_str

    if iface in ("auto", "tailscale0"):
        for dev, ip_str in iface_addrs:
            if dev.startswith(("tailscale", "tun")) and _in_cgnat(ip_str):
                return dev, ip_str
        for cand in ("tailscale0", "tun0", "tun1"):
            ip_str = _ioctl_ipv4(cand)
            if _in_cgnat(ip_str):
                return cand, ip_str
        for dev, ip_str in iface_addrs:
            if _in_cgnat(ip_str):
                return dev, ip_str
        if os.name == "nt":
            try:
                for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                    cand_ip = info[4][0]
                    if _in_cgnat(cand_ip):
                        return "Tailscale", cand_ip
            except OSError:
                pass

    if mode == "lan":
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("192.0.2.1", 80))
                local_ip = sock.getsockname()[0]
                if not local_ip.startswith("127."):
                    return ip_to_dev.get(local_ip, iface if iface != "auto" else "eth0"), local_ip
        except OSError:
            pass

    return ("tailscale0" if iface == "auto" else iface), None


def get_interface_ipv4(iface: str) -> Optional[str]:
    """Resolve IPv4 address for `iface` via tailscale CLI, iproute2, ioctl, or 100.64/10 scan."""
    return resolve_interface_and_ipv4(iface, "tailnet")[1]
