"""Texts of the window. Nothing here needs Qt."""

import time
from pathlib import Path
from typing import TYPE_CHECKING

from noxkeep._text import count, count_all, escape_text
from noxkeep.automatic import FolderResult
from noxkeep.control import Progress
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    RemoteError,
    TamperedError,
    VaultBusyError,
    VaultStateError,
)
from noxkeep.vault import Report

if TYPE_CHECKING:
    from noxkeep.gui.background import Background

_STEPS = {
    "reading": "Reading the list of files",
    "fetching": "Downloading",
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


def import_summary(
    report: Report, files: int, folders: int, *, complete: bool
) -> str:
    """Return one line about an import of ``files`` and empty ``folders``.

    What it did not reach counts as not imported. The report does not
    name folders that were there already, so only a ``complete`` import
    can tell them from those.
    """
    number = f"{len(report.done):,}"
    if report.folders:
        number = count_all(len(report.done), len(report.folders))
    there = len(report.unchanged)
    if complete:
        there += folders - len(report.folders) - len(report.skipped)
    imported = len(report.done) + len(report.folders)
    missing = files + folders - imported - there
    return (
        f"{number} imported, {there:,} already there, "
        f"{missing:,} not imported"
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


def _progress(latest: Progress | None) -> str:
    """Return how far an automatic upload is, such as ``: 3 of 9 files``."""
    if latest is None or not latest.files_total:
        return ""
    files = count(latest.files_total, "file", "files")
    return f": {latest.files_done:,} of {files}"


def _clock(moment: float) -> str:
    """Return the time of day, with the date if it was not today."""
    then = time.localtime(moment)
    if then[:3] == time.localtime()[:3]:
        return time.strftime("%H:%M", then)
    return time.strftime("%Y-%m-%d %H:%M", then)


def _folder_state(item: FolderResult | None) -> str:
    """Return what came out of the last upload of a folder."""
    if item is None:
        return "Not uploaded yet"
    if item.changes is not None:
        return (
            f"{item.changes.changed:,} of {item.changes.known:,} files "
            "have changed. Are they all right?"
        )
    if item.problem:
        return escape_text(item.problem)
    if item.report is None or not (item.finished or item.report.stopped):
        return "Not finished yet"
    if item.report.failed:
        files = count(len(item.report.failed), "file", "files")
        return f"{files} could not be uploaded"
    return "Up to date"


def automatic_rows(
    background: "Background",
) -> list[tuple[Path, str, bool]]:
    """Return folder, state and whether the user must allow the upload."""
    running = background.running
    rows = []
    for folder in background.settings.folders:
        item = background.results.get(folder)
        if running is not None and running.folder == folder:
            text = f"Uploading{_progress(running.latest)}"
            rows.append((folder, text, False))
        else:
            asks = item is not None and item.changes is not None
            rows.append((folder, _folder_state(item), asks))
    return rows


def tray_status(background: "Background") -> str:
    """Return one line for the icon next to the clock.

    Everybody who sees the screen can read it, so it has no names. The
    message of an unusual error could have some.
    """
    known = (AccessEndedError, VaultBusyError, RemoteError)
    if (
        background.running is None
        and background.error is not None
        and not isinstance(background.error, known)
    ):
        return "The automatic uploads have a problem."
    return (
        automatic_status(background, here=False)
        or "Automatic uploads are on"
    )


def automatic_status(background: "Background", *, here: bool) -> str:
    """Return one line about the automatic uploads.

    ``here`` is for the screen with the folders.
    """
    if background.settings_error:
        text = "The automatic uploads do not work."
        return text if here else f"{text} Open them to see why."
    if not background.active:
        return ""
    if background.running is not None:
        latest = background.running.latest
        return f"Automatic upload{_progress(latest) or ' is running'}"
    results = background.results.values()
    if any(item.changes is not None for item in results):
        text = "Many files have changed."
        return (
            f"{text} Check them before you upload them."
            if here
            else f"{text} Open the automatic uploads."
        )
    error = background.error
    if isinstance(error, AccessEndedError):
        return "The sign-in to your cloud has ended. Press Refresh."
    if isinstance(error, VaultBusyError):
        return "The vault is in use by another program. It is tried again."
    if isinstance(error, RemoteError):
        text = "The automatic upload did not work. It is tried again."
        return f"{text}\n{describe_error(error)}" if here else text
    if error is not None:
        return describe_error(error)
    if background.last_time is None:
        if any(item.problem for item in results):
            return "The automatic upload did not find your folders."
        return ""
    text = f"Last automatic upload: {_clock(background.last_time)}"
    failed = sum(
        len(item.report.failed)
        for item in results
        if item.report is not None
    )
    missing = sum(bool(item.problem) for item in results)
    if failed or missing:
        text += ", but not everything worked"
    return text
