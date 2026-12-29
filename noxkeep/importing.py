"""Import of the readable files in the cloud account of a vault."""

from typing import TYPE_CHECKING

from noxkeep.control import Control
from noxkeep.errors import CancelledError
from noxkeep.vault import Report, Vault

if TYPE_CHECKING:
    from noxkeep.source import CloudFile, CloudSource


def import_all(
    vault: Vault,
    source: "CloudSource",
    files: "list[CloudFile]",
    folders: list[str],
    control: Control,
) -> Report:
    """Import ``files`` in parts that are saved one after the other.

    ``files`` are sorted by path, as in ``CloudListing``. The report is
    about all parts. If an exception ends the import, what
    was saved until then is in its ``report``. ``vault.warnings`` has the
    warnings of all parts afterwards.
    """
    total = Report([], [], [])
    bytes_total = sum(max(file.size, 0) for file in files)
    files_before = bytes_before = 0
    warnings: list[str] = []
    control.begin()
    try:
        while True:
            control.check()
            vault.warnings = []
            try:
                part = vault.import_part(
                    source,
                    files[files_before:],
                    folders if files_before == 0 else (),
                    control=control.part(
                        files_before, bytes_before, len(files), bytes_total
                    ),
                )
            finally:
                warnings += [
                    text for text in vault.warnings if text not in warnings
                ]
            total.done += part.done
            total.skipped += part.skipped
            total.failed += part.failed
            total.unchanged += part.unchanged
            total.folders += part.folders
            total.refused += part.refused
            total.stopped = part.stopped
            if total.stopped or not part.more:
                control.commit()
                return total
            handled = (
                len(part.done) + len(part.failed) + len(part.unchanged)
            )
            bytes_before += sum(
                max(file.size, 0)
                for file in files[files_before:files_before + handled]
            )
            files_before += handled
    except BaseException as exc:
        # ``cancel`` said yes, so nothing else may come out.
        if (
            isinstance(exc, Exception)
            and not isinstance(exc, CancelledError)
            and control.close()
        ):
            cancelled = CancelledError("cancelled")
            cancelled.report = total
            for note in getattr(exc, "__notes__", ()):
                cancelled.add_note(note)
            raise cancelled from exc
        exc.report = total
        raise
    finally:
        vault.warnings = warnings
        control.end()
