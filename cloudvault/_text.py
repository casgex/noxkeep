"""Text for people: used by the commands and the window."""

import datetime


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
