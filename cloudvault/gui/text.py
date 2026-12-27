"""Texts of the window. Nothing here needs Qt."""

from cloudvault._text import count, escape_text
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


def summary(report: Report, *, upload: bool) -> str:
    """Return one line with the numbers of ``report``."""
    if not upload:
        number = f"{len(report.done):,}"
        if report.folders:
            files = count(len(report.done), "file", "files")
            folders = count(len(report.folders), "folder", "folders")
            number = f"{files} and {folders}"
        return f"{number} restored, {len(report.failed):,} failed"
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
