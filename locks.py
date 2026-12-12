"""Process-level advisory file locks, private runtime directory, and atomic writes."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import getpass
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Iterator

_IS_WIN = os.name == "nt"
if _IS_WIN:
    import msvcrt
else:
    import fcntl


def runtime_dir() -> Path:
    """Return a user-owned runtime directory (0700 on POSIX, temp user dir on Windows)."""
    if _IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        user = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in getpass.getuser()) or "user"
        win_dir = base / f"trine-launcher-{user}"
        win_dir.mkdir(parents=True, exist_ok=True)
        return win_dir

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
    """Serialize cross-process operations via advisory flock (POSIX) or msvcrt lock (Windows)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _IS_WIN:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        locked = False
        try:
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            yield
        finally:
            if locked:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(fd)
        return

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
    """Atomically write a private file (e.g. state JSON) preserving strict permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        if not _IS_WIN:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
