"""Automatic uploads: the chosen folders, and one round over them."""

import os
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, NoReturn

from cloudvault.container import is_reliable
from cloudvault.control import Control, Progress
from cloudvault.errors import (
    CancelledError,
    ManyChangesError,
    UnsafePathError,
    VaultError,
    VaultStateError,
)
from cloudvault.vault import (
    Listing,
    Report,
    Vault,
    _inside,
    _read_json_file,
    _resolve,
    _write_json_file,
)

NAME = "automatic.json"
INTERVALS = (15, 60, 1440)  # minutes
DEFAULT_INTERVAL = 60

_DAMAGED = "the settings of the automatic uploads are damaged"
_FIELDS = {"format", "version", "every", "folders"}


@dataclass(frozen=True)
class Settings:
    """The folders chosen for automatic uploads and the interval."""

    folders: tuple[Path, ...] = ()
    every: int = DEFAULT_INTERVAL


def _damaged() -> NoReturn:
    """Raise the error for a damaged settings file."""
    raise VaultStateError(_DAMAGED)


def load(vault_folder: Path) -> Settings:
    """Return the saved settings, or the default if there is no file."""
    path = vault_folder / NAME
    if not os.path.lexists(path):
        return Settings()
    try:
        document = _read_json_file(path)
    except (VaultStateError, OSError):
        _damaged()
    if not isinstance(document, dict) or set(document) != _FIELDS:
        _damaged()
    if (
        document["format"] != "cloudvault-automatic"
        or type(document["version"]) is not int
        or document["version"] != 1
        or type(document["every"]) is not int
        or document["every"] not in INTERVALS
        or not isinstance(document["folders"], list)
    ):
        _damaged()
    folders: list[Path] = []
    seen_paths: set[Path] = set()
    seen_names: set[str] = set()
    for item in document["folders"]:
        if not isinstance(item, str) or "\x00" in item:
            _damaged()
        if not os.path.isabs(item) or os.path.normpath(item) != item:
            _damaged()
        try:
            os.fsencode(item)
        except UnicodeEncodeError:
            _damaged()
        folder = Path(item)
        if folder in seen_paths or folder.name in seen_names:
            _damaged()
        seen_paths.add(folder)
        seen_names.add(folder.name)
        folders.append(folder)
    return Settings(folders=tuple(folders), every=document["every"])


def save(vault_folder: Path, settings: Settings) -> None:
    """Write ``settings`` to ``automatic.json`` in ``vault_folder``."""
    _write_json_file(
        vault_folder / NAME,
        {
            "every": settings.every,
            "folders": [str(folder) for folder in settings.folders],
            "format": "cloudvault-automatic",
            "version": 1,
        },
    )


def check_new(
    folder: Path, settings: Settings, vault_folder: Path
) -> Path:
    """Return ``folder`` in stored form, or raise if it cannot be chosen."""
    chosen = _resolve(folder)
    try:
        info = os.lstat(chosen)
    except OSError as exc:
        raise ValueError("this is not a folder") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("this is not a folder")
    if _inside(chosen, vault_folder):
        raise ValueError("this folder belongs to the vault")
    chosen_real = os.path.realpath(chosen)
    for other in settings.folders:
        if other == chosen or os.path.realpath(other) == chosen_real:
            raise ValueError("this folder is already on the list")
        try:
            other_info = os.lstat(other)
        except OSError:
            continue
        if (
            other_info.st_dev == info.st_dev
            and other_info.st_ino == info.st_ino
        ):
            raise ValueError("this folder is already on the list")
    for other in settings.folders:
        if _inside(chosen, other):
            raise ValueError(
                f'this folder is inside "{other.name}", '
                "which is already on the list"
            )
    for other in settings.folders:
        if _inside(other, chosen):
            raise ValueError(
                f'this folder contains "{other.name}", '
                "which is already on the list"
            )
    for other in settings.folders:
        if other.name == chosen.name:
            raise ValueError(
                f'another folder on the list is called '
                f'"{chosen.name}" too'
            )
    if chosen == Path("/"):
        raise ValueError("the whole disk cannot be chosen")
    return chosen


def add(settings: Settings, folder: Path) -> Settings:
    """Return ``settings`` with ``folder`` added at the end."""
    return Settings(
        folders=(*settings.folders, Path(folder)),
        every=settings.every,
    )


def remove(settings: Settings, folder: Path) -> Settings:
    """Return ``settings`` without ``folder``.

    An unknown folder changes nothing.
    """
    wanted = Path(folder)
    return Settings(
        folders=tuple(
            folder for folder in settings.folders if folder != wanted
        ),
        every=settings.every,
    )


@dataclass
class FolderResult:
    """What came out of one folder in a round of automatic uploads."""

    folder: Path
    # The parts together, or ``None`` if nothing was tried.
    report: Report | None = None
    # Why nothing was tried, as a sentence.
    problem: str = ""
    # Set if the user must first look at the files.
    changes: ManyChangesError | None = None
    # Whether everything in it was tried.
    finished: bool = False


@dataclass
class RoundResult:
    """What came out of one round of automatic uploads."""

    folders: list[FolderResult] = field(default_factory=list)
    # What is in the vault now, if the round changed it.
    listing: Listing | None = None
    warnings: list[str] = field(default_factory=list)
    # Why the round ended early; a ``CancelledError`` after ``cancel``.
    error: BaseException | None = None

    @property
    def saved(self) -> bool:
        """Return whether something was saved in the vault."""
        return any(r.report and r.report.done for r in self.folders)


class Round:
    """Uploads the changes in all chosen folders once.

    ``cancel`` may be called from any thread. What was saved in the vault
    before stays; at most the last minutes are lost and sent again.
    """

    def __init__(
        self,
        vault: Vault,
        folders: Iterable[Path],
        allowed: Iterable[Path] = (),
        *,
        read: bool = False,
        last: Iterable[str] = (),
    ) -> None:
        """Prepare a round; in ``allowed`` many files may change.

        ``read`` returns the list of files also if nothing was sent.
        ``last`` are the stored names to try after all others.
        """
        self._read = read
        self._last = frozenset(last)
        self._vault: Vault | None = vault
        self._folders = tuple(folders)
        self.allowed = frozenset(allowed)
        self._lock = threading.Lock()
        self._cancelled = False
        self._skip = False
        self._control: Control | None = None
        # The folder in work and how far it is, for the window.
        self.folder: Path | None = None
        self.latest: Progress | None = None

    def cancel(self, *, quickly: bool = False) -> None:
        """Stop as soon as possible.

        ``quickly`` leaves what was sent in vain in the cloud.
        """
        with self._lock:
            self._cancelled = True
            self._skip = self._skip or quickly
            if self._control is not None:
                self._control.cancel()
                if self._skip:
                    self._control.skip_clean_up()

    def run(self) -> RoundResult:
        """Do the round once; problems are in the result, not raised."""
        result = RoundResult()
        try:
            for folder in self._folders:
                self.folder = folder
                self.latest = None
                item = FolderResult(folder)
                result.folders.append(item)
                self._upload(item, result.warnings)
            if self._read or result.saved:
                result.listing = self._vault.list_all(
                    control=self._new_control()
                )
        except (VaultError, OSError, CancelledError) as exc:
            result.error = exc
        finally:
            self.folder = None
            self.latest = None
            with self._lock:
                # The control and this object point to each other, so
                # Python could keep the key for a long time.
                self._control = None
                self._vault = None
        return result

    def _new_control(self) -> Control:
        """Return the control for the next operation, or stop here."""
        with self._lock:
            if self._cancelled:
                raise CancelledError("cancelled")
            self._control = Control(self._note)
            return self._control

    def _note(self, progress: Progress) -> None:
        """Keep the newest progress."""
        self.latest = progress

    def _upload(self, item: FolderResult, warnings: list[str]) -> None:
        """Upload one folder in parts."""
        folder = item.folder
        if not _is_folder(folder):
            item.problem = "Not found"
            return
        if not is_reliable(folder):
            item.problem = "Changes cannot be recognised on this disk"
            return
        done: dict[str, None] = {}
        failed: dict[str, str] = {}
        refused = 0
        many = folder in self.allowed
        while True:
            try:
                part = self._vault.upload_part(
                    folder,
                    leave={*done, *failed},
                    many=many,
                    last=self._last,
                    control=self._new_control(),
                )
            except ManyChangesError as exc:
                item.changes = exc
                return
            except (ValueError, UnsafePathError) as exc:
                text = str(exc)
                item.problem = text[:1].upper() + text[1:]
                return
            finally:
                warnings += [
                    text for text in self._vault.warnings
                    if text not in warnings
                ]
            done.update(dict.fromkeys(part.done))
            failed.update(part.failed)
            refused += part.refused
            item.report = Report(
                list(done), part.skipped, sorted(failed.items()),
                part.unchanged, refused=refused, stopped=part.stopped,
            )
            if part.stopped:
                return
            if not part.more:
                item.finished = True
                return


def _is_folder(path: Path) -> bool:
    """Return whether ``path`` is a folder and not a link to one."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False
