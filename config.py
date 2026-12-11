"""Deterministic parser, backup manager, and profile builder for Frozenbyte options.txt."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Optional


@dataclass
class SetOptionNode:
    """Parsed `setOption(module, "key", value)` statement."""

    indent: str
    module: str
    key: str
    raw_value: str
    suffix: str


@dataclass
class OptionsDocument:
    """In-memory options.txt preserving unrelated lines, comments, and line endings."""

    lines: list[str | SetOptionNode]
    newline: str


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in (" ", "\t"):
        pos += 1
    return pos


def _parse_quoted_string(text: str, pos: int) -> tuple[str, int]:
    if pos >= len(text) or text[pos] != '"':
        raise ValueError("Expected opening quote")
    pos += 1
    out: list[str] = []
    while pos < len(text):
        ch = text[pos]
        if ch == "\\":
            if pos + 1 >= len(text):
                raise ValueError("Dangling escape")
            nxt = text[pos + 1]
            out.append('"' if nxt == '"' else "\\" if nxt == "\\" else "\\" + nxt)
            pos += 2
            continue
        if ch == '"':
            return "".join(out), pos + 1
        out.append(ch)
        pos += 1
    raise ValueError("Unterminated string literal")


def parse_set_option_line(raw_line: str) -> Optional[SetOptionNode]:
    """Parse one line into a SetOptionNode if it is a valid setOption(...) call."""
    line = raw_line.rstrip("\r\n")
    indent_end = _skip_ws(line, 0)
    indent = line[:indent_end]
    rest = line[indent_end:]
    if not rest.startswith("setOption"):
        return None

    pos = _skip_ws(rest, len("setOption"))
    if pos >= len(rest) or rest[pos] != "(":
        return None
    pos = _skip_ws(rest, pos + 1)

    mod_start = pos
    while pos < len(rest) and (rest[pos].isalnum() or rest[pos] == "_"):
        pos += 1
    module = rest[mod_start:pos]
    if not module:
        return None

    pos = _skip_ws(rest, pos)
    if pos >= len(rest) or rest[pos] != ",":
        return None
    pos = _skip_ws(rest, pos + 1)

    try:
        key, pos = _parse_quoted_string(rest, pos)
    except ValueError:
        return None

    pos = _skip_ws(rest, pos)
    if pos >= len(rest) or rest[pos] != ",":
        return None
    pos = _skip_ws(rest, pos + 1)

    val_start = pos
    in_quotes = False
    depth = 1
    while pos < len(rest) and depth > 0:
        ch = rest[pos]
        if in_quotes:
            if ch == "\\" and pos + 1 < len(rest):
                pos += 2
                continue
            if ch == '"':
                in_quotes = False
        else:
            if ch == '"':
                in_quotes = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
        pos += 1

    if depth != 0 or pos >= len(rest) or rest[pos] != ")":
        return None

    raw_value = rest[val_start:pos].strip()
    if not raw_value:
        return None
    suffix = rest[pos + 1 :]
    if suffix.strip() and not suffix.lstrip().startswith(("--", "//")):
        return None

    return SetOptionNode(indent=indent, module=module, key=key, raw_value=raw_value, suffix=suffix)


def format_option_value(value: bool | int | float | str) -> str:
    """Serialize a Python primitive into Frozenbyte options.txt syntax."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def parse_cli_value(raw: str) -> str:
    """Normalize `--set module.Property=value` into options.txt literal syntax."""
    s = raw.strip()
    low = s.lower()
    if low in ("true", "false"):
        return low
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return s
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s
    return format_option_value(s)


def load_options(path: Path) -> OptionsDocument:
    """Load and parse options.txt from disk (defaulting to CRLF if new)."""
    if not path.exists():
        return OptionsDocument(lines=[], newline="\r\n")
    raw_bytes = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
    text = raw_bytes.decode("utf-8", errors="replace")
    return OptionsDocument(
        lines=[parse_set_option_line(ln) or ln for ln in text.splitlines()],
        newline=newline,
    )


def render_options(doc: OptionsDocument) -> bytes:
    """Serialize OptionsDocument back into bytes preserving original line endings."""
    rendered: list[str] = []
    for item in doc.lines:
        if isinstance(item, SetOptionNode):
            rendered.append(
                f'{item.indent}setOption({item.module}, "{item.key}", {item.raw_value}){item.suffix}'
            )
        else:
            rendered.append(item)
    body = doc.newline.join(rendered)
    if rendered:
        body += doc.newline
    return body.encode("utf-8")


def get_option(doc: OptionsDocument, module: str, key: str) -> Optional[str]:
    """Return raw literal string for `(module, key)`, or None if absent."""
    for item in doc.lines:
        if isinstance(item, SetOptionNode) and item.module == module and item.key == key:
            return item.raw_value
    return None


def set_option(doc: OptionsDocument, module: str, key: str, raw_value: Optional[str]) -> None:
    """Update, insert inside the module block, or remove `(module, key)`."""
    last_mod_idx = -1
    for idx, item in enumerate(doc.lines):
        if isinstance(item, SetOptionNode) and item.module == module:
            last_mod_idx = idx
            if item.key == key:
                if raw_value is None:
                    doc.lines.pop(idx)
                    if idx > 0 and doc.lines[idx - 1] == "" and (
                        idx >= len(doc.lines) or doc.lines[idx] == ""
                    ):
                        doc.lines.pop(idx - 1)
                else:
                    item.raw_value = raw_value
                return

    if raw_value is None:
        return

    node = SetOptionNode(indent="", module=module, key=key, raw_value=raw_value, suffix="")
    if last_mod_idx != -1:
        doc.lines.insert(last_mod_idx + 1, node)
    else:
        if doc.lines and doc.lines[-1] != "":
            doc.lines.append("")
        doc.lines.append(node)


def atomic_write(path: Path, data: bytes) -> None:
    """Atomically replace `path` preserving existing file permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def backup_options(path: Path) -> None:
    """Maintain first-run immutable .orig and pre-launch .bak backups."""
    if not path.exists():
        return
    orig = path.with_name(f"{path.name}.orig")
    bak = path.with_name(f"{path.name}.bak")
    if not orig.exists():
        shutil.copy2(path, orig)
    shutil.copy2(path, bak)


def build_desired_options(
    mode: str,
    ip_addr: Optional[str],
    port_start: int,
    port_end: int,
    kbit: Optional[int],
    lan_lobbies: bool,
    extra_sets: list[tuple[str, str, str]],
) -> dict[tuple[str, str], str]:
    """Build the `(module, key) -> raw_value` table for the selected mode."""
    desired: dict[tuple[str, str], str] = {}

    if mode == "online":
        desired[("networkModule", "UseLANOnly")] = "false"
        desired[("networkModule", "DisableSteamRelay")] = "false"
        desired[("networkModule", "FixedLocalAddress")] = '""'
        desired[("networkModule", "FixedExternalAddress")] = '""'
        desired[("networkModule", "AllowSteamConnections")] = "true"
        desired[("networkModule", "AllowNonSteamConnections")] = "true"
        desired[("networkModule", "AutoAdjustNetworkSync")] = "true"
        if lan_lobbies:
            desired[("networkModule", "UseLANLobbies")] = "false"
        if kbit is not None:
            desired[("networkModule", "NetworkPresetKbit")] = str(kbit)
    elif mode in ("tailnet", "lan"):
        is_lan = mode == "lan"
        desired[("networkModule", "UseLANOnly")] = format_option_value(is_lan)
        if lan_lobbies or is_lan:
            desired[("networkModule", "UseLANLobbies")] = format_option_value(is_lan)
        desired[("networkModule", "DisableSteamRelay")] = "true"
        desired[("networkModule", "UseFixedPortRange")] = "true"
        desired[("networkModule", "FixedPortRangeStart")] = str(port_start)
        desired[("networkModule", "FixedPortRangeEnd")] = str(port_end)
        desired[("networkModule", "AllowSteamConnections")] = "true"
        desired[("networkModule", "AllowNonSteamConnections")] = "true"
        effective_kbit = kbit if kbit is not None else 10000
        desired[("networkModule", "NetworkPresetKbit")] = str(effective_kbit)
        desired[("networkModule", "AutoAdjustNetworkSync")] = (
            "false" if effective_kbit >= 10000 else "true"
        )
        quoted_ip = format_option_value(ip_addr) if ip_addr else '""'
        desired[("networkModule", "FixedLocalAddress")] = quoted_ip
        desired[("networkModule", "FixedExternalAddress")] = quoted_ip
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    for mod, key, raw_val in extra_sets:
        desired[(mod, key)] = raw_val

    return desired
