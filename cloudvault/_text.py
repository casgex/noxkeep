"""Text for people: used by the commands and the window."""

import datetime
from typing import Sequence

from cloudvault.index import IndexEntry


def escape_text(text: str) -> str:
    """Return ``text`` with non-printable characters escaped."""
    if not isinstance(text, str):
        text = str(text)
    result: list[str] = []
    for char in text:
        if char == "\\":
            result.append("\\\\")
        elif char.isprintable():
            result.append(char)
        else:
            code = ord(char)
            if code < 0x100:
                result.append(f"\\x{code:02x}")
            elif code < 0x10000:
                result.append(f"\\u{code:04x}")
            else:
                result.append(f"\\U{code:08x}")
    return "".join(result)


def format_time(mtime_ns: int) -> str:
    """Return the local time of ``mtime_ns``, or ``?`` if it cannot show."""
    try:
        moment = datetime.datetime.fromtimestamp(mtime_ns // 1_000_000_000)
    except (OverflowError, ValueError, OSError):
        return "?"
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
        f"{moment.hour:02d}:{moment.minute:02d}"
    )


def format_size(size: int) -> str:
    """Return ``size`` bytes in a readable unit."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    unit = ""
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1023.95:
            break
    return f"{value:.1f} {unit}"


def count(number: int, one: str, many: str) -> str:
    """Return the number with the right word."""
    return f"{number:,} {one if number == 1 else many}"


def count_all(files: int, empty_folders: int, size: str = "") -> str:
    """Return a text such as ``2 files and 1 empty folder``."""
    parts = []
    if files or not empty_folders:
        parts.append(count(files, "file", "files") + size)
    if empty_folders:
        parts.append(count(empty_folders, "empty folder", "empty folders"))
    return " and ".join(parts)


def amount(entries: Sequence[IndexEntry], empty_folders: int = 0) -> str:
    """Return how much this is, such as ``2 files (5 B)``."""
    size = format_size(sum(entry.size for entry in entries))
    return count_all(len(entries), empty_folders, f" ({size})")


def delete_question(
    entries: Sequence[IndexEntry], hidden: int = 0, empty_folders: int = 0
) -> str:
    """Return the question before files and folders are deleted.

    A search hides ``hidden`` of them.
    """
    lines = [f"Delete {amount(entries, empty_folders)} from the vault?"]
    if hidden:
        lines.append(f"Your search hides {hidden:,} of them.")
    lines.append("This cannot be undone.")
    if entries:
        lines.append("The files on your computer stay.")
    return " ".join(lines)
