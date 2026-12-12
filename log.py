"""Structured symlink-safe 0600 logging to /tmp/trine-launcher.log and stderr."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import stat
import sys
import tempfile

from trine_launcher.locks import runtime_dir

_DEFAULT_RAW = (
    str(Path(tempfile.gettempdir()) / "trine-launcher.log")
    if os.name == "nt"
    else "/tmp/trine-launcher.log"
)
DEFAULT_LOG_PATH = Path(os.environ.get("TRINE_LAUNCHER_LOG", _DEFAULT_RAW))


def _resolve_safe_log_path(target: Path) -> Path:
    """Validate log path against symlink/ownership tampering (POSIX) and return writable path."""
    candidates = [target, runtime_dir() / "trine-launcher.log"]
    if os.name == "nt":
        for cand in candidates:
            try:
                cand.parent.mkdir(parents=True, exist_ok=True)
                with open(cand, "a", encoding="utf-8"):
                    return cand
            except OSError:
                continue
        return target

    uid = os.getuid()
    for cand in candidates:
        try:
            cand.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                    raise OSError(f"Unexpected owner/type for log {cand}")
                os.fchmod(fd, 0o600)
                return cand
            finally:
                os.close(fd)
        except OSError:
            continue
    return target


def setup_logging(verbose: bool = False) -> logging.Logger:
    """Configure logger writing detailed diagnostics to file and concise lines to stderr."""
    logger = logging.getLogger("trine-launcher")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)

    file_fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] [pid=%(process)d] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        safe_path = _resolve_safe_log_path(DEFAULT_LOG_PATH)
        fh = RotatingFileHandler(safe_path, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(file_fmt)
        logger.addHandler(fh)
    except OSError as exc:
        print(f"[trine-launcher] Warning: could not open log {DEFAULT_LOG_PATH}: {exc}", file=sys.stderr)

    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(logging.Formatter("[trine-launcher] %(message)s"))
    logger.addHandler(sh)
    return logger
