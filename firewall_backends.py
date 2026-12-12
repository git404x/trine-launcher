"""Cross-platform firewall backend operations and privileged helper entrypoint."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Optional

SYS_PATH = "/run/current-system/sw/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Execute a system command capturing stdout/stderr without raising."""
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def port_range_arg(start: int, end: int) -> str:
    return f"{start}:{end}" if start != end else str(start)


def win_rule_names(iface: str, start: int, end: int) -> tuple[str, str]:
    safe_if = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in iface) or "iface"
    return (
        f"trine-launcher-{safe_if}-{start}-{end}-udp",
        f"trine-launcher-{safe_if}-{start}-{end}-tcp",
    )


def _is_win_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, ImportError, OSError):
        return False


def detect_backend() -> str:
    """Detect active firewall backend (Linux or Windows Defender Firewall)."""
    if os.name == "nt":
        return "windows-fw" if shutil.which("netsh") else "none"
    if shutil.which("iptables") and run_cmd(["iptables", "-S", "nixos-fw"]).returncode == 0:
        return "nixos-fw"
    if shutil.which("firewall-cmd") and run_cmd(["firewall-cmd", "--state"]).returncode == 0:
        return "firewalld"
    if shutil.which("ufw") and "Status: active" in run_cmd(["ufw", "status"]).stdout:
        return "ufw"
    if shutil.which("iptables"):
        return "iptables-input"
    if shutil.which("nft") and run_cmd(["nft", "list", "tables"]).returncode == 0:
        return "nftables"
    return "none"


def rules_present_live(
    backend: str, iface: str, start: int, end: int, prefix: list[str]
) -> Optional[bool]:
    """Return True/False if live rules can be queried, or None when unprivileged."""
    if backend == "windows-fw":
        udp_name, tcp_name = win_rule_names(iface, start, end)
        if _is_win_admin():
            return all(
                run_cmd(["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"]).returncode == 0
                for name in (udp_name, tcp_name)
            )
        try:
            import winreg
            key_path = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                vals: list[str] = []
                i = 0
                while True:
                    try:
                        _, val, _ = winreg.EnumValue(key, i)
                        if isinstance(val, str):
                            vals.append(val)
                        i += 1
                    except OSError:
                        break
            return all(any(f"Name={n}|" in v and "Active=TRUE" in v for v in vals) for n in (udp_name, tcp_name))
        except OSError:
            return None

    prange = port_range_arg(start, end)
    if backend in ("nixos-fw", "iptables-input"):
        chain = "nixos-fw" if backend == "nixos-fw" else "INPUT"
        target = "nixos-fw-accept" if backend == "nixos-fw" else "ACCEPT"
        for proto in ("udp", "tcp"):
            res = run_cmd([*prefix, "iptables", "-C", chain, "-i", iface, "-p", proto, "--dport", prange, "-j", target])
            if res.returncode != 0:
                if "Permission denied" in res.stderr or "must be root" in res.stderr:
                    return None
                return False
        return True
    if backend == "firewalld":
        for proto in ("udp", "tcp"):
            res = run_cmd([*prefix, "firewall-cmd", f"--query-port={start}-{end}/{proto}"])
            if res.returncode != 0:
                return None if "Authorization" in res.stderr else False
        return True
    if backend == "nftables":
        res = run_cmd([*prefix, "nft", "list", "table", "inet", "trine_launcher"])
        if "Permission denied" in res.stderr or "Operation not permitted" in res.stderr:
            return None
        return res.returncode == 0
    return None


def reload_backend(backend: str) -> str:
    """Reload firewall daemon to apply or restore declarative rules."""
    if backend == "windows-fw":
        return "windows defender firewall updated"
    if backend == "nixos-fw" and shutil.which("systemctl"):
        res = run_cmd(["systemctl", "reload", "firewall.service"])
        return "reloaded firewall.service" if res.returncode == 0 else f"reload err: {res.stderr.strip()}"
    if backend == "firewalld" and shutil.which("firewall-cmd"):
        res = run_cmd(["firewall-cmd", "--reload"])
        return "reloaded firewalld" if res.returncode == 0 else f"reload err: {res.stderr.strip()}"
    if backend == "ufw" and shutil.which("ufw"):
        res = run_cmd(["ufw", "reload"])
        return "reloaded ufw" if res.returncode == 0 else f"reload err: {res.stderr.strip()}"
    return "no reload daemon needed"


def open_rules(backend: str, iface: str, start: int, end: int) -> tuple[bool, str]:
    """Insert UDP/TCP firewall rules if absent; return (changed, detail_msg)."""
    if backend == "windows-fw":
        udp_name, tcp_name = win_rule_names(iface, start, end)
        prange_win = f"{start}-{end}" if start != end else str(start)
        remote_args = ["remoteip=100.64.0.0/10"] if iface.lower().startswith(("tailscale", "tun")) else []
        added: list[str] = []
        for proto, rname in (("UDP", udp_name), ("TCP", tcp_name)):
            if run_cmd(["netsh", "advfirewall", "firewall", "show", "rule", f"name={rname}"]).returncode != 0:
                cmd = [
                    "netsh", "advfirewall", "firewall", "add", "rule",
                    f"name={rname}", "dir=in", "action=allow", f"protocol={proto}",
                    f"localport={prange_win}", *remote_args, "profile=any",
                ]
                res = run_cmd(cmd)
                if res.returncode != 0:
                    raise RuntimeError(f"netsh add rule ({proto}) failed: {(res.stderr or res.stdout).strip()}")
                added.append(proto.lower())
        return bool(added), f"opened {','.join(added) or 'already-present'}"

    prange = port_range_arg(start, end)
    if backend in ("nixos-fw", "iptables-input"):
        chain = "nixos-fw" if backend == "nixos-fw" else "INPUT"
        target = "nixos-fw-accept" if backend == "nixos-fw" else "ACCEPT"
        added = []
        for proto in ("udp", "tcp"):
            spec = ["-i", iface, "-p", proto, "--dport", prange, "-j", target]
            if run_cmd(["iptables", "-C", chain, *spec]).returncode != 0:
                res = run_cmd(["iptables", "-I", chain, "1", *spec])
                if res.returncode != 0:
                    raise RuntimeError(f"iptables -I {chain} ({proto}) failed: {res.stderr.strip()}")
                added.append(proto)
        # nixos-fw runtime rules are active immediately; firewall-reload flushes back to NixOS config.
        return bool(added), f"opened {','.join(added) or 'already-present'}"

    if backend == "firewalld":
        added = []
        for proto in ("udp", "tcp"):
            if run_cmd(["firewall-cmd", "--permanent", f"--query-port={start}-{end}/{proto}"]).returncode != 0:
                res = run_cmd(["firewall-cmd", "--permanent", f"--add-port={start}-{end}/{proto}"])
                if res.returncode != 0:
                    raise RuntimeError(f"firewall-cmd ({proto}) failed: {res.stderr.strip()}")
                added.append(proto)
        return bool(added), reload_backend(backend) if added else "already-present"

    if backend == "ufw":
        for proto in ("udp", "tcp"):
            res = run_cmd(["ufw", "allow", "in", "on", iface, "proto", proto, "to", "any", "port", prange])
            if res.returncode != 0:
                raise RuntimeError(f"ufw ({proto}) failed: {res.stderr.strip()}")
        return True, reload_backend(backend)

    if backend == "nftables":
        if run_cmd(["nft", "list", "table", "inet", "trine_launcher"]).returncode == 0:
            return False, "already-present"
        for cmd in (
            ["nft", "add", "table", "inet", "trine_launcher"],
            ["nft", "add", "chain", "inet", "trine_launcher", "input", "{", "type", "filter", "hook", "input", "priority", "-10", ";", "policy", "accept", ";", "}"],
            ["nft", "add", "rule", "inet", "trine_launcher", "input", "iifname", f'"{iface}"', "udp", "dport", f"{start}-{end}", "accept"],
            ["nft", "add", "rule", "inet", "trine_launcher", "input", "iifname", f'"{iface}"', "tcp", "dport", f"{start}-{end}", "accept"],
        ):
            res = run_cmd(cmd)
            if res.returncode != 0:
                raise RuntimeError(f"nft failed: {res.stderr.strip()}")
        return True, "created inet trine_launcher"

    raise RuntimeError("No supported firewall backend found (iptables/firewalld/ufw/nft/netsh)")


def reset_rules(backend: str, iface: str, start: int, end: int) -> str:
    """Remove script rules and reload firewall daemon back to original state."""
    if backend == "windows-fw":
        for rname in win_rule_names(iface, start, end):
            run_cmd(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={rname}"])
        return reload_backend(backend)

    prange = port_range_arg(start, end)
    if backend in ("nixos-fw", "iptables-input"):
        chain = "nixos-fw" if backend == "nixos-fw" else "INPUT"
        target = "nixos-fw-accept" if backend == "nixos-fw" else "ACCEPT"
        for proto in ("udp", "tcp"):
            spec = ["-i", iface, "-p", proto, "--dport", prange, "-j", target]
            while run_cmd(["iptables", "-C", chain, *spec]).returncode == 0:
                run_cmd(["iptables", "-D", chain, *spec])
        return reload_backend(backend)
    if backend == "firewalld":
        for proto in ("udp", "tcp"):
            run_cmd(["firewall-cmd", "--permanent", f"--remove-port={start}-{end}/{proto}"])
        return reload_backend(backend)
    if backend == "ufw":
        for proto in ("udp", "tcp"):
            run_cmd(["ufw", "delete", "allow", "in", "on", iface, "proto", proto, "to", "any", "port", prange])
        return reload_backend(backend)
    if backend == "nftables":
        run_cmd(["nft", "delete", "table", "inet", "trine_launcher"])
        return "deleted inet trine_launcher"
    return "no backend"


def run_fw_helper(
    action: str, iface: str, start: int, end: int, ready_fifo: Optional[Path], hold_fifo: Optional[Path]
) -> int:
    """Privileged pure-Python helper entrypoint invoked via root/sudo/pkexec/UAC."""
    if os.name != "nt":
        os.environ["PATH"] = f"{SYS_PATH}:{os.environ.get('PATH', '')}"

    def _emit(msg: str) -> None:
        if ready_fifo is not None:
            with open(ready_fifo, "w", encoding="utf-8") as wf:
                wf.write(msg + "\n")
        else:
            print(msg, file=sys.stdout)

    if action in ("open", "reset"):
        try:
            backend = detect_backend()
            if action == "reset":
                _emit(f"OK:{backend}:{reset_rules(backend, iface, start, end)}")
            else:
                changed, detail = open_rules(backend, iface, start, end)
                _emit(f"OK:{backend}:{'opened' if changed else 'existing'}:{detail}")
            return 0
        except BaseException as exc:
            _emit(f"ERR:{exc}")
            return 1

    if action == "session" and ready_fifo is not None and hold_fifo is not None:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
        backend = "none"
        hold_rd: Optional[int] = None
        try:
            backend = detect_backend()
            changed, detail = open_rules(backend, iface, start, end)
            _emit(f"OK:{backend}:{'opened' if changed else 'existing'}:{detail}")
            if os.name == "nt":
                while hold_fifo.exists():
                    time.sleep(0.3)
            else:
                hold_rd = os.open(hold_fifo, os.O_RDONLY)
                while os.read(hold_rd, 64):
                    pass
        except BaseException as exc:
            _emit(f"ERR:{exc}")
            return 1
        finally:
            if backend != "none":
                reset_rules(backend, iface, start, end)
            if hold_rd is not None:
                try:
                    os.close(hold_rd)
                except OSError:
                    pass
        return 0

    return 2
