"""Texts of the window. Nothing here needs Qt."""

from cloudvault._text import escape_text
from cloudvault.errors import (
    CancelledError,
    TamperedError,
    VaultStateError,
)
from cloudvault.vault import Report

_STEPS = {
    "reading": "Reading the list of files",
    "encrypting": "Encrypting",
    "sending": "Sending",
    "downloading": "Downloading",
    "decrypting": "Decrypting",
    "finishing": "Finishing",
    "cleaning up": "Cleaning up",
}


def step_text(step: str) -> str:
    """Return the text for a step of ``Progress``."""
    return _STEPS.get(step, "Working")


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


def summary(report: Report, *, upload: bool) -> str:
    """Return one line with the numbers of ``report``."""
    if not upload:
        return f"{len(report.done):,} restored, {len(report.failed):,} failed"
    return (
        f"{len(report.done):,} uploaded, "
        f"{len(report.unchanged):,} unchanged, "
        f"{len(report.skipped):,} skipped, {len(report.failed):,} failed"
    )


def describe_error(exc: BaseException) -> str:
    """Return the message of ``exc`` with its notes, safe to show."""
    if isinstance(exc, MemoryError):
        lines = ["Not enough memory."]
    elif isinstance(exc, CancelledError):
        lines = ["Cancelled."]
        if isinstance(exc.__cause__, (TamperedError, VaultStateError)):
            lines.append(f"Before that: {exc.__cause__}")
    else:
        text = str(exc) or type(exc).__name__
        lines = [text[:1].upper() + text[1:]]
    lines += getattr(exc, "__notes__", [])
    return "\n".join(escape_text(line) for line in lines)
