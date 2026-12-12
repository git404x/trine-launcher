"""Runtime orchestrator for trine-launcher (options.txt, firewall, overlay remap, signals)."""

from __future__ import annotations

from contextlib import ExitStack
import logging
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
from typing import Optional

from trine_launcher.args import build_parser, parse_port_range, parse_set_override, split_wrapper_argv
from trine_launcher.config import (
    atomic_write,
    backup_options,
    build_desired_options,
    get_option,
    load_options,
    render_options,
    set_option,
)
from trine_launcher.discovery import (
    detect_options_file,
    import_heroic_script_env,
    resolve_interface_and_ipv4,
)
from trine_launcher.firewall import SessionFirewallGuard, check_ports_status, ensure_ports_open, reset_firewall
from trine_launcher.firewall_backends import run_fw_helper
from trine_launcher.hotkey import OverlayHotkeyRemapper
from trine_launcher.locks import acquire_file_lock
from trine_launcher.log import setup_logging

_SECRET_FLAG_RE = re.compile(r"^([-/]{0,2}(?:auth_?(?:password|login|token)|password|token|secret)=)(.+)$", re.I)


def _redact_cmd(cmd: list[str]) -> list[str]:
    return [_SECRET_FLAG_RE.sub(r"\1<redacted>", tok) for tok in cmd]


def _resolve_remap_enabled(setting: str) -> bool:
    if setting == "on":
        return True
    if setting == "off":
        return False
    source = os.environ.get("HEROIC_APP_SOURCE", "").strip().lower()
    store = os.environ.get("STORE", "").strip().lower()
    app_id = (os.environ.get("HEROIC_APP_NAME") or os.environ.get("HEROIC_GAME_APP_NAME") or "").strip()
    return source == "epic" or store == "egs" or bool(re.fullmatch(r"[0-9a-f]{32}", app_id))


def _apply_options(
    options_path: Optional[Path], mode: str, ip_addr: Optional[str], desired: dict[tuple[str, str], str], dry_run: bool, logger: logging.Logger
) -> dict[tuple[str, str], Optional[str]]:
    if options_path is None:
        logger.warning("Could not auto-detect options.txt (pass --options-file or --game / TRINE_GAME)")
        return {}
    lock_path = options_path.parent / f".{options_path.name}.lock"
    saved_before: dict[tuple[str, str], Optional[str]] = {}
    with acquire_file_lock(lock_path):
        doc = load_options(options_path)
        for (mod, key), new_val in desired.items():
            saved_before[(mod, key)] = get_option(doc, mod, key)
            set_option(doc, mod, key, new_val)
        if dry_run:
            logger.info("[dry-run] mode=%s ip=%s options=%s", mode, ip_addr, options_path)
            for (mod, key), new_val in desired.items():
                logger.info("[dry-run]   %s.%s: %s -> %s", mod, key, saved_before[(mod, key)], new_val)
        else:
            backup_options(options_path)
            atomic_write(options_path, render_options(doc))
            logger.info("Applied mode='%s' ip=%s -> %s", mode, ip_addr or "none", options_path)
    return saved_before


def _restore_options(
    options_path: Path, saved_before: dict[tuple[str, str], Optional[str]], logger: logging.Logger
) -> None:
    lock_path = options_path.parent / f".{options_path.name}.lock"
    with acquire_file_lock(lock_path):
        post_doc = load_options(options_path)
        for (mod, key), prev_val in saved_before.items():
            set_option(post_doc, mod, key, prev_val)
        atomic_write(options_path, render_options(post_doc))
    logger.info("Restored pre-launch network options in %s", options_path)


def _run(raw_argv: Optional[list[str]] = None, entrypoint: Optional[Path] = None) -> int:
    argv = sys.argv[1:] if raw_argv is None else raw_argv
    script_argv, child_cmd = split_wrapper_argv(argv)
    imported_heroic = {} if "--_fw-helper" in script_argv else import_heroic_script_env()
    args = build_parser().parse_args(script_argv)
    port_start, port_end = parse_port_range(args.ports)

    if args.fw_helper:
        return run_fw_helper(
            args.fw_helper, args.iface, port_start, port_end,
            Path(args.ready_fifo) if args.ready_fifo else None,
            Path(args.hold_fifo) if args.hold_fifo else None,
        )

    logger = setup_logging(verbose=args.verbose)
    entry = entrypoint or Path(__file__).resolve().parent / "trine-launcher"
    if imported_heroic:
        logger.debug("Imported Heroic script env: %s", imported_heroic)
    logger.debug("Launch mode=%s iface=%s fw=%s fw_close=%s child=%s", args.mode, args.iface, args.fw, args.fw_close, _redact_cmd(child_cmd))

    fw_iface = (
        resolve_interface_and_ipv4(args.iface, "tailnet")[0]
        if args.iface == "auto" or (os.name == "nt" and args.iface == "tailscale0")
        else args.iface
    )
    try:
        if args.fw_reset:
            reset_firewall(entry, fw_iface, port_start, port_end, args.dry_run, logger)
            return 0
        if args.fw_only:
            ensure_ports_open(entry, fw_iface, port_start, port_end, args.dry_run, logger)
            return 0
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    resolved_ip: Optional[str] = None
    active_iface = fw_iface
    if args.mode in ("tailnet", "lan") and args.ip != "none":
        if args.ip == "auto":
            active_iface, resolved_ip = resolve_interface_and_ipv4(args.iface, args.mode)
        else:
            resolved_ip = args.ip
        if not resolved_ip:
            logger.error("Could not detect IPv4 on '%s'. Check Tailscale or pass --ip <addr|none>.", args.iface)
            return 2

    options_path = detect_options_file(child_cmd, args.options_file, args.app_dir)
    desired = build_desired_options(
        mode=args.mode, ip_addr=resolved_ip, port_start=port_start, port_end=port_end,
        kbit=args.kbit, lan_lobbies=args.lan_lobbies, extra_sets=args.extra_sets,
    )
    saved_before = _apply_options(options_path, args.mode, resolved_ip, desired, args.dry_run, logger)

    if not args.fw:
        _, fw_reason = check_ports_status(active_iface, port_start, port_end)
        logger.info("Firewall status [%s UDP/TCP %d-%d]: %s", active_iface, port_start, port_end, fw_reason)

    remap_enabled = _resolve_remap_enabled(args.remap_overlay)
    if not child_cmd:
        if remap_enabled and os.name != "nt":
            logger.info("Shift+Tab remap inactive in beforeLaunchScript mode; move launcher to Heroic Wrappers to enable")
        if args.fw:
            try:
                ensure_ports_open(entry, active_iface, port_start, port_end, args.dry_run, logger)
            except RuntimeError as exc:
                logger.error("%s", exc)
                return 1
        return 0

    if args.dry_run:
        if args.fw_close:
            with SessionFirewallGuard(entry, active_iface, port_start, port_end, True, logger):
                pass
        elif args.fw:
            ensure_ports_open(entry, active_iface, port_start, port_end, True, logger)
        logger.info("[dry-run] Would exec (remap=%s): %s", remap_enabled, shlex.join(_redact_cmd(child_cmd)))
        return 0

    child_proc: Optional[subprocess.Popen[bytes]] = None
    sigint_count = 0
    cleanup_interrupted = False

    def _forward_signal(signum: int, _frame: object) -> None:
        nonlocal sigint_count
        if signum == signal.SIGINT:
            sigint_count += 1
        if child_proc is not None and child_proc.poll() is None:
            if os.name == "nt":
                child_proc.kill() if sigint_count >= 2 else child_proc.terminate()
            elif signum == signal.SIGINT and sigint_count == 2:
                child_proc.terminate()
            elif signum == signal.SIGINT and sigint_count >= 3:
                child_proc.kill()
            else:
                child_proc.send_signal(signum)

    def _defer_during_cleanup(_signum: int, _frame: object) -> None:
        nonlocal cleanup_interrupted
        cleanup_interrupted = True

    prev_int = signal.signal(signal.SIGINT, _forward_signal)
    prev_term = signal.signal(signal.SIGTERM, _forward_signal)
    rc = 0
    try:
        with ExitStack() as stack:
            if args.fw_close:
                stack.enter_context(SessionFirewallGuard(entry, active_iface, port_start, port_end, False, logger))
            elif args.fw:
                ensure_ports_open(entry, active_iface, port_start, port_end, False, logger)
            stack.enter_context(
                OverlayHotkeyRemapper(remap_enabled, args.remap_always, lambda: child_proc.pid if child_proc else None, logger)
            )
            child_proc = subprocess.Popen(child_cmd)
            rc = child_proc.wait()
            signal.signal(signal.SIGINT, _defer_during_cleanup)
            signal.signal(signal.SIGTERM, _defer_during_cleanup)
        logger.debug("Child exited with code %d", rc)
    except RuntimeError as exc:
        logger.error("%s", exc)
        rc = 1
    finally:
        # Shield atomic options.txt restore from repeated Ctrl+C / SIGTERM mid-cleanup.
        signal.signal(signal.SIGINT, _defer_during_cleanup)
        signal.signal(signal.SIGTERM, _defer_during_cleanup)
        try:
            if not args.keep and options_path is not None and saved_before:
                _restore_options(options_path, saved_before, logger)
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
    if sigint_count > 0 or cleanup_interrupted:
        return 130
    return rc


def main(raw_argv: Optional[list[str]] = None, entrypoint: Optional[Path] = None) -> int:
    try:
        return _run(raw_argv, entrypoint)
    except KeyboardInterrupt:
        log = logging.getLogger("trine-launcher")
        if log.handlers:
            log.info("Interrupted by user (Ctrl+C); exiting cleanly")
        else:
            print("[trine-launcher] Interrupted (Ctrl+C); exiting.", file=sys.stderr)
        return 130
