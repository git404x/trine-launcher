"""Process-level advisory file locks, private runtime directory, and atomic writes."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import tempfile
from typing import Iterator


def runtime_dir() -> Path:
    """Return a user-owned 0700 runtime directory, safely checking symlinks/ownership."""
    uid = os.getuid()
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        p = Path(xdg)
        try:
            st = os.lstat(p)
            if not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) and st.st_uid == uid:
                return p
        except OSError:
            pass

    fallback = Path(f"/tmp/trine-launcher-{uid}")
    fallback.mkdir(mode=0o700, exist_ok=True)
    st = os.lstat(fallback)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise OSError(f"Unsafe runtime directory: {fallback}")
    os.chmod(fallback, 0o700)
    return fallback


@contextmanager
def acquire_file_lock(lock_path: Path) -> Iterator[None]:
    """Serialize cross-process operations via non-blocking-wait advisory flock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def atomic_write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically write a private file (e.g. state JSON) preserving strict permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
