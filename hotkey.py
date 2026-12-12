"""Shift+Tab -> Shift+F3 EOS overlay remapper using non-grabbing evdev + uinput."""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
import select
import struct
import threading
import time
from typing import Callable, Optional

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows lacks fcntl/evdev/uinput

from trine_launcher.focus import detect_focus_checker

_DEBOUNCE_SEC = 0.20

_EV_SYN = 0x00
_EV_KEY = 0x01
_KEY_TAB = 15
_KEY_LEFTSHIFT = 42
_KEY_RIGHTSHIFT = 54
_KEY_F3 = 61
_VIRTUAL_NAME = "trine-launcher-hotkey"

_EVIOCGNAME = 0x81004506
_EVIOCGBIT_KEY = 0x80604521
_UI_DEV_CREATE = 0x5501
_UI_DEV_DESTROY = 0x5502
_UI_DEV_SETUP = 0x405C5503
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565

_EVENT_STRUCT = struct.Struct("llHHi")


def _open_keyboards() -> list[int]:
    fds: list[int] = []
    for entry in sorted(Path("/dev/input").glob("event*")):
        try:
            fd = os.open(entry, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            name_buf = bytearray(256)
            fcntl.ioctl(fd, _EVIOCGNAME, name_buf)
            name = name_buf.split(b"\x00", 1)[0].decode("utf-8", "ignore")
            if name == _VIRTUAL_NAME:
                os.close(fd)
                continue
            kbits = bytearray(96)
            fcntl.ioctl(fd, _EVIOCGBIT_KEY, kbits)
            if (kbits[_KEY_TAB // 8] & (1 << (_KEY_TAB % 8))) and (
                kbits[_KEY_LEFTSHIFT // 8] & (1 << (_KEY_LEFTSHIFT % 8))
            ):
                fds.append(fd)
                continue
        except OSError:
            pass
        os.close(fd)
    return fds


def _create_uinput_keyboard() -> int:
    fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
        fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_SYN)
        fcntl.ioctl(fd, _UI_SET_KEYBIT, _KEY_LEFTSHIFT)
        fcntl.ioctl(fd, _UI_SET_KEYBIT, _KEY_F3)
        setup = struct.pack("<HHHH80sI", 0x03, 0x1234, 0x5678, 1, _VIRTUAL_NAME.encode("ascii"), 0)
        fcntl.ioctl(fd, _UI_DEV_SETUP, setup)
        fcntl.ioctl(fd, _UI_DEV_CREATE)
        return fd
    except OSError:
        os.close(fd)
        raise


def _emit_shift_f3(uinput_fd: int) -> None:
    def _send(ev_type: int, code: int, val: int) -> None:
        os.write(uinput_fd, _EVENT_STRUCT.pack(0, 0, ev_type, code, val))

    _send(_EV_KEY, _KEY_LEFTSHIFT, 1)
    _send(_EV_KEY, _KEY_F3, 1)
    _send(_EV_SYN, 0, 0)
    time.sleep(0.02)
    _send(_EV_KEY, _KEY_F3, 0)
    _send(_EV_KEY, _KEY_LEFTSHIFT, 0)
    _send(_EV_SYN, 0, 0)


class OverlayHotkeyRemapper:
    """Context manager mapping Shift+Tab -> Shift+F3 while wrapped game window has focus."""

    def __init__(
        self, enabled: bool, allow_unfocused: bool, get_child_pid: Callable[[], Optional[int]], logger: logging.Logger
    ) -> None:
        self.enabled = enabled
        self.allow_unfocused = allow_unfocused
        self.get_child_pid = get_child_pid
        self.logger = logger
        self._io_lock = threading.Lock()
        self._kbd_fds: list[int] = []
        self._uinput_fd: Optional[int] = None
        self._stop_r: Optional[int] = None
        self._stop_w: Optional[int] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "OverlayHotkeyRemapper":
        if not self.enabled:
            return self
        if os.name == "nt" or fcntl is None:
            self.logger.debug("Shift+Tab -> Shift+F3 remap is Linux-only; skipped")
            return self
        focus_fn = detect_focus_checker(self.allow_unfocused, self.logger)
        if focus_fn is None:
            return self
        try:
            self._uinput_fd = _create_uinput_keyboard()
        except OSError as exc:
            self.logger.warning("Cannot open /dev/uinput (%s); Shift+Tab overlay remap disabled", exc)
            return self
        self._kbd_fds = _open_keyboards()
        if not self._kbd_fds:
            self.logger.warning("No readable keyboard device in /dev/input/event*; Shift+Tab overlay remap disabled")
            self.__exit__()
            return self

        self._stop_r, self._stop_w = os.pipe()
        self._thread = threading.Thread(target=self._loop, args=(focus_fn,), daemon=True)
        self._thread.start()
        self.logger.info("Shift+Tab -> Shift+F3 overlay remap active (%d keyboard device(s))", len(self._kbd_fds))
        return self

    def _drop_kbd_fd(self, fd: int, shifts: dict[int, set[int]]) -> None:
        if fd in self._kbd_fds:
            self._kbd_fds.remove(fd)
        shifts.pop(fd, None)
        try:
            os.close(fd)
        except OSError:
            pass
        self.logger.debug("Detached disconnected keyboard fd=%d (%d remaining)", fd, len(self._kbd_fds))

    def _loop(self, focus_fn: Callable[[Optional[int]], bool]) -> None:
        shifts: dict[int, set[int]] = {fd: set() for fd in self._kbd_fds}
        last_fire = 0.0
        ev_size = _EVENT_STRUCT.size
        while self._stop_r is not None and self._kbd_fds:
            try:
                readable, _, _ = select.select([self._stop_r, *self._kbd_fds], [], [], None)
            except (OSError, ValueError):
                break
            if self._stop_r in readable:
                break
            for fd in readable:
                try:
                    data = os.read(fd, ev_size * 32)
                    if not data:
                        self._drop_kbd_fd(fd, shifts)
                        continue
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    self._drop_kbd_fd(fd, shifts)
                    continue
                for pos in range(0, len(data) - ev_size + 1, ev_size):
                    _, _, ev_type, code, value = _EVENT_STRUCT.unpack_from(data, pos)
                    if ev_type != _EV_KEY:
                        continue
                    if code in (_KEY_LEFTSHIFT, _KEY_RIGHTSHIFT):
                        shifts[fd].discard(code) if value == 0 else shifts[fd].add(code)
                    elif code == _KEY_TAB and value == 1 and shifts[fd]:
                        now = time.monotonic()
                        if now - last_fire >= _DEBOUNCE_SEC and focus_fn(self.get_child_pid()):
                            last_fire = now
                            self.logger.debug("Remapped Shift+Tab -> Shift+F3")
                            with self._io_lock:
                                if self._uinput_fd is None:
                                    return
                                try:
                                    _emit_shift_f3(self._uinput_fd)
                                except OSError as exc:
                                    self.logger.warning("Failed emitting Shift+F3 via uinput: %s", exc)

    def __exit__(self, *_exc: object) -> None:
        if self._stop_w is not None:
            try:
                os.write(self._stop_w, b"x")
                os.close(self._stop_w)
            except OSError:
                pass
            self._stop_w = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._stop_r is not None:
            try:
                os.close(self._stop_r)
            except OSError:
                pass
            self._stop_r = None
        for fd in list(self._kbd_fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self._kbd_fds.clear()
        with self._io_lock:
            if self._uinput_fd is not None:
                try:
                    fcntl.ioctl(self._uinput_fd, _UI_DEV_DESTROY)
                except OSError:
                    pass
                try:
                    os.close(self._uinput_fd)
                except OSError:
                    pass
                self._uinput_fd = None
