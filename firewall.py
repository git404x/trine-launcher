"""Boot/reload-aware firewall status checks, sandbox-safe polkit/sudo fallback chain, and guards."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Optional, Union

from trine_launcher.elevation import choose_elevators, has_no_new_privs, is_windows_admin, ps_encoded, ps_quote, stop_user_unit
from trine_launcher.firewall_backends import SYS_PATH, detect_backend, rules_present_live, run_cmd
from trine_launcher.locks import acquire_file_lock, atomic_write_private, runtime_dir

BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def _boot_id() -> str:
    if os.name == "nt":
        return "windows-persistent"
    try:
        return BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _fw_service_fingerprint() -> str:
    """Return unprivileged systemd firewall.service state so reloads invalidate cache."""
    if os.name == "nt" or not shutil.which("systemctl"):
        return ""
    res = run_cmd([
        "systemctl", "show", "firewall.service",
        "-p", "InvocationID", "-p", "StateChangeTimestampMonotonic", "-p", "ExecReload",
    ])
    return res.stdout.strip() if res.returncode == 0 else ""


def _caller_id() -> str:
    return str(os.getuid()) if hasattr(os, "getuid") else "win"


def _state_file_path() -> Path:
    return runtime_dir() / f"trine-launcher-fw-{_caller_id()}.json"


def _fw_lock_path() -> Path:
    return runtime_dir() / f"trine-launcher-fw-{_caller_id()}.lock"


def _load_fw_state() -> dict[str, object]:
    p = _state_file_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if data.get("boot_id") != _boot_id() or data.get("fw_fp", "") != _fw_service_fingerprint():
        return {}
    return data if isinstance(data, dict) else {}


def _save_fw_state(entry: dict[str, object]) -> None:
    atomic_write_private(_state_file_path(), json.dumps(entry, indent=2).encode("utf-8"), 0o600)


def _clear_fw_state() -> None:
    try:
        _state_file_path().unlink(missing_ok=True)
    except OSError:
        pass


def _release_hold(handle: Optional[Union[int, Path]]) -> None:
    if isinstance(handle, int):
        try:
            os.close(handle)
        except OSError:
            pass
    elif isinstance(handle, Path):
        try:
            handle.unlink(missing_ok=True)
        except OSError:
            pass


def _is_auth_canceled(tool: str, rc: Optional[int], err: str) -> bool:
    low = err.lower()
    if "run0" in tool or "pkexec" in tool:
        return rc == 126 or any(t in low for t in ("access denied", "authorization denied", "not authorized", "dismissed", "canceled", "cancelled"))
    return False


def _read_stderr_note(err_path: Path) -> str:
    try:
        text = err_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-2:])


def _wait_ready(proc: subprocess.Popen[str], ready_fd: int, err_path: Path) -> str:
    remaining = 120.0
    while remaining > 0:
        if proc.poll() is not None:
            rlist, _, _ = select.select([ready_fd], [], [], 0.05)
            if rlist:
                msg = os.read(ready_fd, 512).decode("utf-8", errors="ignore").strip()
                if msg:
                    return msg
            note = _read_stderr_note(err_path)
            suffix = f": {note}" if note else ""
            return f"ERR:helper exited with code {proc.returncode}{suffix}"
        rlist, _, _ = select.select([ready_fd], [], [], 0.2)
        if rlist:
            msg = os.read(ready_fd, 512).decode("utf-8", errors="ignore").strip()
            if msg:
                return msg
        remaining -= 0.2
    return "ERR:timed out waiting for firewall helper"


def check_ports_status(iface: str, start: int, end: int) -> tuple[bool, str]:
    """Detect whether ports are open (live query if permitted, else boot/reload cache)."""
    if os.name == "nt":
        backend = detect_backend()
        live = rules_present_live(backend, iface, start, end, [])
        if live is True:
            return True, f"live-verified open ({backend})"
        if live is False:
            return False, f"live-verified closed ({backend})"
        state = _load_fw_state()
        if state.get("iface") == iface and state.get("start") == start and state.get("end") == end:
            return True, f"opened earlier ({state.get('backend', 'windows-fw')})"
        return False, "not yet opened"

    prev_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{SYS_PATH}:{prev_path}"
    try:
        backend = detect_backend()
        prefix: list[str] = []
        if os.geteuid() != 0 and not has_no_new_privs() and shutil.which("sudo"):
            if run_cmd(["sudo", "-n", "true"]).returncode == 0:
                prefix = ["sudo", "-n"]
        if os.geteuid() == 0 or prefix:
            live = rules_present_live(backend, iface, start, end, prefix)
            if live is True:
                return True, f"live-verified open ({backend})"
            if live is False:
                return False, f"live-verified closed ({backend})"
    finally:
        os.environ["PATH"] = prev_path

    state = _load_fw_state()
    if state.get("iface") == iface and state.get("start") == start and state.get("end") == end:
        return True, f"opened earlier this boot ({state.get('backend', 'unknown')})"
    return False, "not yet opened this boot"


def _wait_ready_file(proc: subprocess.Popen[str], ready_file: Path, err_path: Path) -> str:
    remaining = 120.0
    while remaining > 0:
        if ready_file.is_file():
            raw = ready_file.read_text(encoding="utf-8", errors="ignore")
            text = raw.strip()
            if text and ("\n" in raw or proc.poll() is not None):
                return text.splitlines()[0].strip()
        if proc.poll() is not None:
            note = _read_stderr_note(err_path)
            suffix = f": {note}" if note else ""
            return f"ERR:helper exited with code {proc.returncode}{suffix}"
        time.sleep(0.15)
        remaining -= 0.15
    return "ERR:timed out waiting for Windows firewall helper"


def _run_helper_windows(
    entrypoint: Path, action: str, iface: str, start: int, end: int, logger: logging.Logger, hold: bool
) -> tuple[str, Optional[subprocess.Popen[str]], Optional[Path], Optional[Union[int, Path]], Optional[str]]:
    tmpdir = Path(tempfile.mkdtemp(prefix="trine-fw-"))
    ready_file = tmpdir / "ready.txt"
    hold_file = tmpdir / "hold.lock"
    if hold:
        hold_file.write_bytes(b"")

    helper_args = [
        str(entrypoint), "--_fw-helper", action,
        "--iface", iface, "--ports", f"{start}-{end}", "--ready-fifo", str(ready_file),
    ]
    if hold:
        helper_args.extend(["--hold-fifo", str(hold_file)])

    if is_windows_admin():
        tool = "admin"
        cmd = [sys.executable, *helper_args]
    else:
        ps_bin = shutil.which("powershell") or shutil.which("powershell.exe") or shutil.which("pwsh")
        if not ps_bin:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise RuntimeError("PowerShell not available for Windows UAC firewall elevation")
        tool = "uac"
        arg_list = ", ".join(ps_quote(a) for a in helper_args)
        ps_script = (
            "try {\n"
            f"  $p = Start-Process -FilePath {ps_quote(sys.executable)} "
            f"-ArgumentList @({arg_list}) -Verb RunAs -Wait -PassThru -WindowStyle Hidden\n"
            "  if (-not $p) { exit 126 }\n"
            "  exit $p.ExitCode\n"
            "} catch { exit 126 }\n"
        )
        cmd = [ps_bin, "-NoProfile", "-NonInteractive", "-EncodedCommand", ps_encoded(ps_script)]

    logger.debug("Firewall elevation [%s]: %s", action, tool)
    err_path = tmpdir / "elev-win.err"
    proc: Optional[subprocess.Popen[str]] = None
    try:
        with open(err_path, "w", encoding="utf-8") as err_handle:
            proc = subprocess.Popen(cmd, stderr=err_handle, text=True)
        status = _wait_ready_file(proc, ready_file, err_path)
        if status.startswith("OK:"):
            if not hold:
                proc.wait(timeout=5)
            return status, proc, tmpdir, (hold_file if hold else None), None
        if proc.poll() == 126:
            raise RuntimeError(f"Firewall {action} canceled/denied by user (UAC)")
        raise RuntimeError(f"Firewall {action} failed ({tool}): {status}")
    except BaseException:
        _release_hold(hold_file if hold else None)
        _stop_proc_and_unit(proc, None)
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def _stop_proc_and_unit(proc: Optional[subprocess.Popen[str]], unit: Optional[str]) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    stop_user_unit(unit)


def _run_helper_elevated(
    entrypoint: Path, action: str, iface: str, start: int, end: int, logger: logging.Logger, hold: bool
) -> tuple[str, Optional[subprocess.Popen[str]], Optional[Path], Optional[Union[int, Path]], Optional[str]]:
    if os.name == "nt":
        return _run_helper_windows(entrypoint, action, iface, start, end, logger, hold)

    elevators = choose_elevators(action, iface, start, end)
    if not elevators:
        if has_no_new_privs():
            raise RuntimeError("NoNewPrivs sandbox blocks escalation without run0 or systemd --user bus; run `trine-launcher --fw-only` in terminal")
        raise RuntimeError("No privilege escalation tool available (root/run0/sudo/pkexec)")

    tmpdir = Path(tempfile.mkdtemp(prefix="trine-fw-"))
    os.chmod(tmpdir, 0o700)
    ready_fifo = tmpdir / "ready.fifo"
    os.mkfifo(ready_fifo, 0o600)
    hold_fifo = tmpdir / "hold.fifo"
    if hold:
        os.mkfifo(hold_fifo, 0o600)

    py_bin = os.path.realpath(sys.executable) or "python3"
    helper = [
        py_bin, str(entrypoint), "--_fw-helper", action,
        "--iface", iface, "--ports", f"{start}-{end}", "--ready-fifo", str(ready_fifo),
    ]
    if hold:
        helper.extend(["--hold-fifo", str(hold_fifo)])

    last_err = "unknown error"
    active_proc: Optional[subprocess.Popen[str]] = None
    active_unit: Optional[str] = None
    active_hold: Optional[Union[int, Path]] = None
    try:
        for idx, (tool, prefix, unit, devnull_stdin) in enumerate(elevators):
            logger.debug("Firewall elevation (%d/%d) [%s]: %s", idx + 1, len(elevators), action, tool)
            hold_fd = os.open(hold_fifo, os.O_RDWR) if hold else None
            active_hold, active_unit = hold_fd, unit
            ready_fd = os.open(ready_fifo, os.O_RDONLY | os.O_NONBLOCK)
            err_path = tmpdir / f"elev-{idx}.err"
            try:
                stdin_arg = subprocess.DEVNULL if devnull_stdin else None
                with open(err_path, "w", encoding="utf-8") as err_handle:
                    proc = subprocess.Popen([*prefix, *helper], stdin=stdin_arg, stderr=err_handle, text=True)
                active_proc = proc
                status = _wait_ready(proc, ready_fd, err_path)
            finally:
                os.close(ready_fd)

            if status.startswith("OK:"):
                if not hold:
                    proc.wait(timeout=5)
                active_proc = active_hold = active_unit = None
                return status, proc, tmpdir, hold_fd, unit

            last_err = status
            _release_hold(hold_fd)
            _stop_proc_and_unit(proc, unit)
            active_proc = active_hold = active_unit = None
            logger.warning("Elevation via '%s' failed: %s", tool, last_err)
            if _is_auth_canceled(tool, proc.returncode, last_err):
                raise RuntimeError(f"Firewall {action} canceled/denied by user ({tool})")

        raise RuntimeError(f"Firewall {action} failed: {last_err}")
    except BaseException:
        _release_hold(active_hold)
        _stop_proc_and_unit(active_proc, active_unit)
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def ensure_ports_open(
    entrypoint: Path, iface: str, start: int, end: int, dry_run: bool, logger: logging.Logger
) -> None:
    """Ensure UDP/TCP ports are open on `iface` (kept open until reboot or --fw-reset)."""
    with acquire_file_lock(_fw_lock_path()):
        already_open, reason = check_ports_status(iface, start, end)
        logger.info("Firewall check [%s UDP/TCP %d-%d]: %s", iface, start, end, reason)
        if already_open:
            return
        if dry_run:
            logger.info("[dry-run] Would open UDP/TCP %d-%d on %s (kept until reboot/--fw-reset)", start, end, iface)
            return
        status, _, tmpdir, _, _ = _run_helper_elevated(entrypoint, "open", iface, start, end, logger, hold=False)
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        parts = status.split(":", 3)
        backend = parts[1] if len(parts) > 1 else "unknown"
        outcome = parts[2] if len(parts) > 2 else "opened"
        detail = parts[3] if len(parts) > 3 else ""
        _save_fw_state({"boot_id": _boot_id(), "fw_fp": _fw_service_fingerprint(), "backend": backend, "iface": iface, "start": start, "end": end})
        logger.info("Firewall ready (%s, %s, %s): %s UDP/TCP %d-%d", backend, outcome, detail, iface, start, end)


def reset_firewall(
    entrypoint: Path, iface: str, start: int, end: int, dry_run: bool, logger: logging.Logger
) -> None:
    """Remove script rules and reload firewall daemon back to original state."""
    with acquire_file_lock(_fw_lock_path()):
        state = _load_fw_state()
        saved_iface = state.get("iface")
        target_iface = saved_iface if isinstance(saved_iface, str) and saved_iface and iface in ("auto", "tailscale0") else iface
        if dry_run:
            logger.info("[dry-run] Would remove UDP/TCP %d-%d on %s and reload firewall", start, end, target_iface)
            return
        status, _, tmpdir, _, _ = _run_helper_elevated(entrypoint, "reset", target_iface, start, end, logger, hold=False)
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        _clear_fw_state()
        logger.info("Firewall restored to original state (%s)", status)


class SessionFirewallGuard:
    """Optional auto-close firewall guard when --fw-close / TRINE_FW_CLOSE=1 is set."""

    def __init__(self, entrypoint: Path, iface: str, start: int, end: int, dry_run: bool, logger: logging.Logger) -> None:
        self.entrypoint, self.iface, self.start, self.end, self.dry_run, self.logger = entrypoint, iface, start, end, dry_run, logger
        self._tmpdir: Optional[Path] = None
        self._hold_fd: Optional[Union[int, Path]] = None
        self._proc: Optional[subprocess.Popen[str]] = None
        self._unit: Optional[str] = None

    def __enter__(self) -> "SessionFirewallGuard":
        with acquire_file_lock(_fw_lock_path()):
            _, reason = check_ports_status(self.iface, self.start, self.end)
            self.logger.info("Firewall check [%s UDP/TCP %d-%d]: %s", self.iface, self.start, self.end, reason)
            if self.dry_run:
                self.logger.info("[dry-run] Would open and auto-close+reload on exit")
                return self
            status, self._proc, self._tmpdir, self._hold_fd, self._unit = _run_helper_elevated(
                self.entrypoint, "session", self.iface, self.start, self.end, self.logger, hold=True
            )
            self.logger.info("Session firewall active (%s)", status)
            return self

    def __exit__(self, *_exc: object) -> None:
        _release_hold(self._hold_fd)
        self._hold_fd = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _stop_proc_and_unit(self._proc, self._unit)
            self._proc = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        if not self.dry_run:
            with acquire_file_lock(_fw_lock_path()):
                _clear_fw_state()
            self.logger.info("Session firewall closed and reloaded")
