"""List and fetch files that already are in a cloud account.

The originals are only read, never changed or deleted. All orders go
through ``accounts._Rclone``; this module only names them.
"""

import contextlib
import os
import re
import shutil
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from noxkeep import accounts
from noxkeep._files import _NO_SPACE, _SPARE_BYTES
from noxkeep._rclone import _SEND_OPTIONS, _running
from noxkeep.control import Control
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    ReadingEndedError,
    RemoteError,
    SignInNeededError,
)
from noxkeep.remote import _REFUSED_RE, _RECONNECT_RE, _is_int, _shorten

# rclone allows no "-" or space at the start and no space at the end.
_ACCOUNT_RE = re.compile(r"[\w.+@](?:[\w.+@ -]*[\w.+@-])?")
_LIST_SECONDS = 30 * 60
# How many folders are listed at the same time. Most of the time goes into
# waiting for the cloud, and rclone alone takes only 8.
_FOLDERS_AT_ONCE = 32
# Characters that mean something in a rclone filter pattern.
_PATTERN_CHARS = "*?[]{}\\"
# What OneDrive says about its Personal Vault: it is in the list of the top
# like any folder, but no program can look into it. Its name depends on the
# language of the account.
_LOCKED = "invalidRequest: invalidResourceId: ObjectHandle is Invalid"
# The name of the account with an access of its own, for its rclone only.
_READING_ACCOUNT = "noxkeep-import"
# The formats in which rclone fetches the documents of Google.
_GOOGLE_TYPE = "application/vnd.google-apps."
_OFFICE = {
    "document": ".docx",
    "spreadsheet": ".xlsx",
    "presentation": ".pptx",
    "drawing": ".svg",
}
# Google refuses the access itself, or a new one for it. What rclone says
# about a list or a file by its ID has no names that could look like this.
_READING_ENDED_RE = re.compile(
    r'"rclone config reconnect |\bauthError\b'
    r"|googleapi: (?:Error|got HTTP response code) 401\b"
)
# How rclone begins its error for a file by its ID; both are quoted by Go.
_COPY_ID_RE = re.compile(
    r'command "copyid" failed: failed copyid'
    r' "(?:[^"\\]|\\.)*" to "(?:[^"\\]|\\.)*": '
)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class CloudFile:
    """A readable file in the cloud account."""

    path: str  # with "/", relative to the top of the account
    size: int  # -1 if the cloud does not tell
    mtime_ns: int  # 0 if the cloud does not tell
    id: str = ""  # how to fetch it, if not by its path
    converted: bool = False  # Google makes an Office file of it


@dataclass(frozen=True)
class CloudListing:
    """What a listing found in the cloud account."""

    files: list[CloudFile]  # sorted by path
    folders: list[str]  # all folders, sorted
    free: int | None  # free bytes in the account, None if unknown
    # Folders that the cloud shows but does not open; not in ``folders``.
    unreadable: list[str] = field(default_factory=list)
    # Files that have no Office format, sorted; not in ``files``.
    unsupported: list[str] = field(default_factory=list)


def can_import(target: str) -> bool:
    """Return whether ``target`` names an account that can be imported.

    Only the text is looked at; nobody is asked.
    """
    if not isinstance(target, str):
        return False
    account, sep, path = target.partition(":")
    return (
        bool(sep)
        and _ACCOUNT_RE.fullmatch(account) is not None
        and ".." not in path.split("/")
        and all(unicodedata.category(char) != "Cc" for char in path)
    )


class CloudSource:
    """The files in the account of a vault, through one running rclone."""

    def __init__(
        self, target: str, access: accounts.ReadAccess | None = None
    ) -> None:
        """Prepare a source for the vault at ``target``, "name:path".

        ``access`` is used instead of the access of the vault.
        """
        if not can_import(target):
            raise ValueError("invalid import target")
        self._account, _sep, vault = target.partition(":")
        if access is not None:
            self._account = _READING_ACCOUNT
        # "/a//b/" and "a/b" are the same folder.
        self._vault = "/".join(
            part for part in vault.split("/") if part not in ("", ".")
        )
        self._access = access
        self._rclone: accounts._Rclone | None = None
        self._control: Control | None = None

    @contextlib.contextmanager
    def open(self, control: Control) -> Iterator["CloudSource"]:
        """Open the source and check the account; yield ``self``."""
        with _running(
            control,
            # The vault uses this rclone too.
            (f"--checkers={_FOLDERS_AT_ONCE}", *_SEND_OPTIONS),
            own_settings=self._access is not None,
        ) as rclone:
            self._rclone = rclone
            self._control = control
            try:
                if self._access is None:
                    self._check_account(rclone)
                else:
                    self._add_account(rclone, self._access)
                yield self
            finally:
                self._rclone = None

    def forget(self) -> None:
        """Erase the access at once, whatever still points to this source.

        What was opened before goes on; it cannot be opened again.
        """
        if self._access is not None:
            self._access.settings.clear()

    @property
    def rclone(self) -> accounts._Rclone | None:
        """The running rclone, while the source is open.

        None if it does not know the account of the vault.
        """
        rclone = self._require_open()
        return rclone if self._access is None else None

    @property
    def runs(self) -> bool:
        """Whether the rclone that reads has not ended."""
        return self._require_open().runs

    def listing(self) -> CloudListing:
        """Return the files and folders in the account, less the vault."""
        if self._access is not None:
            return self._google_listing()
        files: list[CloudFile] = []
        folders: list[str] = []
        unreadable = self._locked_at_the_top()
        waiting = [""]
        known = {""}
        while waiting:
            self._control.check()
            folder = waiting.pop()
            deeper = False
            try:
                answer = self._list(folder, recurse=True, without=unreadable)
            except accounts._RefusedError as exc:
                if not str(exc).endswith(_LOCKED):
                    raise self._listing_failure(str(exc)) from None
                # One folder in it spoils the whole list: find out which.
                try:
                    answer = self._list(folder, recurse=False)
                except accounts._RefusedError as again:
                    if not folder or not str(again).endswith(_LOCKED):
                        raise self._listing_failure(str(again)) from None
                    unreadable.append(folder)
                    continue
                deeper = True
            some_files, some_folders = _parse_listing(answer, self._vault)
            files += some_files
            folders += some_folders
            if deeper:
                new = set(some_folders) - known
                waiting += new
                known |= new
        closed = set(unreadable)
        return CloudListing(
            files=sorted(files, key=lambda one: one.path),
            folders=sorted(set(folders) - closed),
            free=self._free(),
            unreadable=sorted(closed),
        )

    def _google_listing(self) -> CloudListing:
        """Return the listing of Google Drive, with an access of its own.

        The user can have made folders with the same path as the vault. In
        one list their content cannot be told from that of the vault, so
        each of them has a list of its own.
        """
        files, places, unsupported = self._list_google()
        twins = []
        if self._vault:
            twins = sorted(
                {
                    number for path, number in places
                    if path == self._vault and number != self._access.vault
                }
            )
            places.discard((self._vault, self._access.vault))
        folders = {path for path, _number in places}

        def stays(path: str, is_dir: bool = False) -> bool:
            """Return whether ``path`` is not in the vault."""
            if self._vault:
                return not path.startswith(f"{self._vault}/")
            return not _excluded(path, is_dir, "")

        files = {file for file in files if stays(file.path)}
        folders = {path for path in folders if stays(path, True)}
        unsupported = [path for path in unsupported if stays(path)]
        for number in twins:
            more = self._list_google(number)
            files |= more[0]
            folders.update(path for path, _number in more[1])
            unsupported += more[2]
        return CloudListing(
            files=_with_own_names(files, folders),
            folders=sorted(folders),
            free=self._free(),
            unsupported=sorted(unsupported),
        )

    def _list_google(
        self, twin: str | None = None
    ) -> tuple[set[CloudFile], set[tuple[str, str]], list[str]]:
        """Return what ``_parse_google`` finds in the whole account.

        Or only in the folder with the ID ``twin`` and the path of the
        vault. With a filter, rclone would go by the paths and miss some of
        those that are the same.
        """
        # Else documents without an Office format are missing.
        place = f"{self._account},show_all_gdocs=true"
        try:
            answer = self._require_open().call(
                "operations/list",
                {
                    "fs": (
                        accounts.by_id(place, twin) if twin is not None
                        else f"{place}:"
                    ),
                    "remote": "",
                    "opt": {"recurse": True},
                },
                _LIST_SECONDS,
            )
        except accounts._RefusedError as exc:
            raise _reading_failure(str(exc)) from None
        return _parse_google(
            answer, "" if twin is None else f"{self._vault}/"
        )

    def _locked_at_the_top(self) -> list[str]:
        """Return the folders at the top that the cloud does not open.

        One of them spoils a list of everything, but only at its end. So
        it is cheaper to ask for each of them first, all at once.
        """
        try:
            top = _parse_listing(self._list("", recurse=False), self._vault)
        except accounts._RefusedError as exc:
            raise self._listing_failure(str(exc)) from None

        def is_locked(folder: str) -> bool:
            """Ask for one folder; other refusals show up again later."""
            self._control.check()
            try:
                self._list(folder, recurse=False)
            except accounts._RefusedError as exc:
                return str(exc).endswith(_LOCKED)
            return False

        with ThreadPoolExecutor(_FOLDERS_AT_ONCE) as pool:
            locked = list(pool.map(is_locked, top[1]))
        return [name for name, one in zip(top[1], locked) if one]

    def _list(
        self, folder: str, *, recurse: bool, without: Iterable[str] = ()
    ) -> dict[str, Any]:
        """Return what rclone lists in ``folder``, "" for the top."""
        rules = [f"/{_escape(name)}/**" for name in without]
        if self._vault:
            rules.append(f"/{_escape(self._vault)}/**")
        else:
            rules.extend(["/index/**", "/objects/**"])
        rules.append("*.cvlt")
        return self._require_open().call(
            "operations/list",
            {
                "fs": f"{self._account}:",
                "remote": folder,
                "opt": {"recurse": recurse, "noMimeType": True},
                "_filter": {"ExcludeRule": rules, "IgnoreCase": True},
            },
            _LIST_SECONDS,
        )

    def _listing_failure(self, text: str) -> RemoteError:
        """Return the error for a refused listing.

        The text can have the name of a folder that looks like an access
        that has ended. If it has, not even the top can be listed, and a
        refusal of the top has no name of a folder.
        """
        if not isinstance(_failure(text), AccessEndedError):
            return _failure(text)
        try:
            self._require_open().call(
                "operations/list", {"fs": f"{self._account}:", "remote": ""}
            )
        except accounts._RefusedError as exc:
            error = _failure(str(exc))
            if isinstance(error, AccessEndedError) and error.account in (
                None, self._account
            ):
                return error
        return _plain_failure(text)

    def look_up(self, file: CloudFile, control: Control) -> None:
        """Let rclone find the folder of ``file``, so that a fetch is quick.

        A problem is no news: the fetch has it too.
        """
        if self._access is not None:
            return
        with contextlib.suppress(
            accounts._RefusedError, RemoteError, CancelledError
        ):
            self.rclone.used_by(control).call(
                "operations/stat",
                {"fs": f"{self._account}:", "remote": file.path},
            )

    def fetch(
        self,
        file: CloudFile,
        local: Path,
        on_bytes: Callable[[int], None] | None = None,
        control: Control | None = None,
    ) -> None:
        """Fetch ``file`` to ``local``; an error leaves nothing behind.

        Several threads can do this at the same time, each with a
        ``control`` that can stop its file.
        """
        rclone = self._require_open()
        if control is not None:
            rclone = rclone.used_by(control)
        local = Path(os.path.abspath(local))

        def meanwhile() -> None:
            """Watch the disk: the size in the listing can be wrong."""
            if shutil.disk_usage(local.parent).free < _SPARE_BYTES:
                raise RemoteError(_NO_SPACE)

        # rclone writes partial files, shortens long names for them and
        # reads some characters of a name in its own way. So it writes a
        # plain name in a folder of its own, removed with all in it.
        with tempfile.TemporaryDirectory(
            prefix="fetch-", dir=local.parent, ignore_cleanup_errors=True
        ) as temp:
            try:
                if self._access is None:
                    rclone.copy_file(
                        (f"{self._account}:", file.path),
                        (temp, "file"),
                        {},
                        meanwhile,
                        on_bytes,
                    )
                else:
                    rclone.copy_id(
                        (f"{self._account}:", file.id),
                        f"{temp}/file",
                        meanwhile,
                        on_bytes,
                    )
            except accounts._RefusedError as exc:
                text = str(exc)
                if self._access is None:
                    raise _failure(text, file.path) from None
                text = _COPY_ID_RE.sub("", text, count=1)
                for private in (temp, file.id):
                    text = text.replace(private, "…")
                raise _reading_failure(text) from None
            os.replace(Path(temp) / "file", local)

    @staticmethod
    def _add_account(
        rclone: accounts._Rclone, access: accounts.ReadAccess
    ) -> None:
        """Give ``access`` to an rclone with settings of its own."""
        if not access.settings:
            raise ReadingEndedError()
        # A shortcut can lead to the files of others, or show the same file
        # twice.
        settings = {**access.settings, "skip_shortcuts": "true"}
        try:
            rclone.call(
                "config/create",
                {
                    "name": _READING_ACCOUNT,
                    "type": accounts.GOOGLE.kind,
                    "parameters": settings,
                    "opt": {"nonInteractive": True},
                },
            )
        except accounts._RefusedError:
            # The text could repeat the settings.
            raise RemoteError(
                "rclone did not take the sign-in for this import"
            ) from None
        finally:
            # The traceback of an error would keep them.
            settings.clear()

    def _check_account(self, rclone: accounts._Rclone) -> None:
        """Raise unless the account is known and not Google Drive."""
        try:
            # The answer holds the access token: keep only the type.
            kind = rclone.call("config/get", {"name": self._account}).get(
                "type"
            )
        except accounts._RefusedError as exc:
            raise _failure(str(exc)) from None
        if not isinstance(kind, str) or not kind:
            raise RemoteError("rclone does not know this account")
        if kind == "drive":
            raise SignInNeededError(
                "importing from Google Drive needs a sign-in"
            )

    def _free(self) -> int | None:
        """Return the free bytes in the account, or None if unknown."""
        rclone = self._require_open()
        try:
            answer = rclone.call(
                "operations/about", {"fs": f"{self._account}:"}
            )
        except accounts._RefusedError:
            return None
        free = answer.get("free")
        if not _is_int(free) or free < 0:
            return None
        return free

    def _require_open(self) -> accounts._Rclone:
        """Return the running rclone, or raise if not open."""
        if self._rclone is None:
            raise ValueError("the source is not open")
        return self._rclone


def _escape(path: str) -> str:
    """Escape the rclone pattern characters in ``path``."""
    return "".join(
        "\\" + char if char in _PATTERN_CHARS else char for char in path
    )


def _entries(answer: Any) -> Iterator[tuple[dict[str, Any], str, bool, int]]:
    """Yield each entry in an answer of ``operations/list``.

    With it come its path, whether it is a folder, and its size.
    """
    if not isinstance(answer, dict) or not isinstance(
        answer.get("list"), list
    ):
        raise RemoteError("invalid rclone output")
    for entry in answer["list"]:
        if not isinstance(entry, dict):
            raise RemoteError("invalid rclone output")
        path = entry.get("Path")
        is_dir = entry.get("IsDir")
        if (
            not isinstance(path, str)
            or not path
            or not isinstance(is_dir, bool)
        ):
            raise RemoteError("invalid rclone output")
        size = entry.get("Size", -1)
        if not _is_int(size) or size < -1:
            raise RemoteError("invalid rclone output")
        yield entry, path, is_dir, size


def _parse_listing(
    answer: Any, vault: str
) -> tuple[list[CloudFile], list[str]]:
    """Return the files and folders in an answer of ``operations/list``."""
    files: list[CloudFile] = []
    folders: list[str] = []
    for entry, path, is_dir, size in _entries(answer):
        if _excluded(path, is_dir, vault):
            continue
        if is_dir:
            folders.append(path)
        else:
            files.append(
                CloudFile(path, size, _mtime_ns(entry.get("ModTime")))
            )
    files.sort(key=lambda one: one.path)
    folders.sort()
    return files, folders


def _parse_google(
    answer: Any, above: str
) -> tuple[set[CloudFile], set[tuple[str, str]], list[str]]:
    """Return the files, the folders and the documents without a format.

    Files and folders can have the same path; each has its ID. ``above`` is
    what comes before each path.
    """
    # A file can be in the list twice if it is moved meanwhile.
    files: set[CloudFile] = set()
    folders: set[tuple[str, str]] = set()
    unsupported: list[str] = []
    for entry, path, is_dir, size in _entries(answer):
        number, kind = entry.get("ID"), entry.get("MimeType")
        if (
            not isinstance(number, str)
            or not isinstance(kind, str)
            or not (number or is_dir)
        ):
            raise RemoteError("invalid rclone output")
        path = above + path
        if is_dir:
            folders.add((path, number))
            continue
        extension = ""
        is_document = kind.startswith(_GOOGLE_TYPE)
        if is_document:
            extension = _OFFICE.get(kind.removeprefix(_GOOGLE_TYPE), "")
        path += extension
        if _folded(path).endswith(".cvlt"):
            continue
        if is_document and not extension:
            unsupported.append(path)
        else:
            files.add(
                CloudFile(
                    path, size, _mtime_ns(entry.get("ModTime")), number,
                    is_document,
                )
            )
    return files, folders, unsupported


def _with_own_names(
    files: set[CloudFile], folders: set[str]
) -> list[CloudFile]:
    """Return ``files`` sorted by path, each with a path of its own.

    Of those with the same path, the first by ID keeps it, unless a folder
    has it. The others get a number, always the same one if nothing in the
    cloud changes.
    """
    used = {*folders, *(file.path for file in files)}
    taken = set(folders)
    # The next number to try for each path.
    numbers: dict[str, int] = {}
    result = []
    for file in sorted(files, key=lambda one: (one.path, one.id)):
        if file.path in taken:
            start, extension = os.path.splitext(file.path)
            number = numbers.get(file.path, 2)
            while (path := f"{start} ({number}){extension}") in used:
                number += 1
            used.add(path)
            numbers[file.path] = number + 1
            file = replace(file, path=path)
        taken.add(file.path)
        result.append(file)
    return sorted(result, key=lambda one: one.path)


def _excluded(path: str, is_dir: bool, vault: str) -> bool:
    """Return whether ``path`` is left out of a listing, again in Python."""
    folded = _folded(path)
    if not is_dir and folded.endswith(".cvlt"):
        return True
    if vault:
        return f"{folded}/".startswith(f"{_folded(vault)}/")
    top, sep, _rest = folded.partition("/")
    return top in ("index", "objects") and (is_dir or bool(sep))


def _folded(path: str) -> str:
    """Return ``path`` in a form that is the same for all spellings."""
    return unicodedata.normalize("NFC", path).casefold()


def _mtime_ns(value: Any) -> int:
    """Return the nanoseconds for an RFC 3339 time, or 0 if unusable."""
    if not isinstance(value, str) or not value:
        return 0
    head, dot, rest = value.partition(".")
    fraction = 0
    if dot:
        digits = ""
        for char in rest:
            if char not in "0123456789":
                break
            digits += char
        fraction = int((digits + "000000000")[:9] or "0")
        text = head + rest[len(digits):]
    else:
        text = value
    try:
        moment = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    delta = moment - _EPOCH
    seconds = delta.days * 86400 + delta.seconds
    # The last year of ``datetime`` is far below what the index can hold.
    return seconds * 1_000_000_000 + fraction if seconds >= 0 else 0


def _failure(text: str, path: str = "") -> RemoteError:
    """Return the error for a refusal by rclone, as in ``Remote``.

    ``path`` is the file it is about. rclone repeats its name, sometimes in
    quotes, and a name must not pass for an access that has ended.
    """
    names = '"' + path.replace("/", '" "') + '"'
    if _RECONNECT_RE.search(names) or _REFUSED_RE.search(names):
        return _plain_failure(text)
    if ended := _RECONNECT_RE.search(text):
        return AccessEndedError(ended[1])
    if _REFUSED_RE.search(text):
        return AccessEndedError(None)
    return _plain_failure(text)


def _reading_failure(text: str) -> RemoteError:
    """Return the error for a refusal of an access of its own."""
    if _READING_ENDED_RE.search(text):
        return ReadingEndedError()
    return _plain_failure(text)


def _plain_failure(text: str) -> RemoteError:
    """Return the error with the text of rclone, whatever it says."""
    return RemoteError(_shorten(" ".join(text.split())) or "rclone refused")
