"""Transfer of encrypted files with rclone for Noxkeep."""

import contextlib
import json
import os
import re
import select
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from noxkeep._files import write_all
from noxkeep import _rclone as _running_rclone
from noxkeep._rclone import (
    _SEND_OPTIONS,
    _Rclone,
    _RefusedError,
    _running,
)
from noxkeep.control import Control
from noxkeep.errors import (
    AccessEndedError,
    RemoteError,
    RemoteNotFoundError,
    TamperedError,
)

_NOT_FOUND_CODES = frozenset({3, 4})
_STATS_OPTIONS = [
    "--use-json-log",
    "--stats",
    "200ms",
    "--stats-log-level",
    "NOTICE",
]
# The first ones switch off settings of the user (RCLONE_VERBOSE and others)
# that would stop this call or hide its messages.
_DELETE_OPTIONS = [
    "--verbose=0",
    "--quiet=false",
    "--log-file=",
    "--max-delete=-1",
    "--use-json-log",
    "--log-level=INFO",
    "--stats=0",
]
_MAX_ERROR_BYTES = 64 * 1024
_MAX_MESSAGE_LENGTH = 500
_CLEAN_UP_CALL_SECONDS = 20
# For many files in one call, without a sign of life. What is left then stays
# in the cloud, and services slow down who asks for much.
_DELETE_MANY_SECONDS = 60
# rclone gives this advice in every message about an access that has ended.
# The message can also have text of the server, so only a possible name counts.
# With an option such as ``_SEND_OPTIONS``, rclone adds a mark to the name.
_RECONNECT_RE = re.compile(
    r'"rclone config reconnect ([\w.+@](?:[\w.+@ -]{0,98}[\w.+@-])?)'
    r'(?:\{[\w-]{1,10}\})?:"'
)
# Google and Microsoft refuse an access that did not run out yet, for example
# because the user took it back. rclone gives no advice then.
_REFUSED_RE = re.compile(r"\b(authError|InvalidAuthenticationToken)\b")
# What the rclone commands do by themselves: a running one is started with
# fewer tries, and it sends a file only once.
_ORDER_SETTINGS = {"LowLevelRetries": 10}
_SEND_TRIES = 3
_ORDER_SECONDS = 24 * 60 * 60
_NAMES_ONLY = {"noModTime": True, "noMimeType": True}
_Answer = TypeVar("_Answer")
_DROPPED_VARIABLES = tuple(
    f"RCLONE_{name}"
    for name in (
        "RC_", "EXCLUDE", "INCLUDE", "FILTER", "FILES_FROM", "HASH_FILTER",
        "METADATA_", "MIN_AGE", "MIN_SIZE", "MAX_AGE", "MAX_SIZE",
        "MAX_DEPTH", "IGNORE_CASE", "DELETE_EXCLUDED",
    )
)


class Remote:
    """An rclone target, such as ``gdrive:backup`` or a local folder."""

    def __init__(self, target: str) -> None:
        """Create a remote for ``target``."""
        if (
            not isinstance(target, str)
            or not target
            or "\x00" in target
            or target.startswith("-")
        ):
            raise ValueError("invalid rclone target")
        if target.startswith(":local"):
            raise ValueError("give a local folder as a plain path")
        if target.startswith("/") or ":" not in target:
            self.local_path: Path | None = Path(os.path.abspath(target))
            self.target = str(self.local_path)
        else:
            self.local_path = None
            self.target = target
        self.control: Control | None = None
        self._rclone: _Rclone | None = None

    @contextlib.contextmanager
    def connected(self, rclone: _Rclone | None = None) -> Iterator[None]:
        """Do everything with one running rclone, for a target in a cloud.

        Each command signs in and looks up the folders again; this does it
        once. ``rclone`` is one that runs already, without the variables of
        the user. If there are any that matter, it is not used.
        """
        if self.local_path is not None or self._rclone is not None:
            yield
            return
        if (
            rclone is not None
            and _environment() == _running_rclone._environment()
        ):
            running = contextlib.nullcontext(rclone)
        else:
            running = _running(
                self.control or Control(),
                _SEND_OPTIONS,
                environment=_environment(),
            )
        with running as self._rclone:
            try:
                yield
            finally:
                self._rclone = None

    @property
    def shares_access(self) -> bool:
        """Whether several files can be sent at the same time.

        Without one running rclone, each file has its own. Several of them
        could renew the access to the cloud at once, and some clouds take
        the token for that only once.
        """
        return self.local_path is not None or self._rclone is not None

    def _is_connected(self) -> bool:
        """Return whether to give orders to the running rclone.

        The clean-up goes on with commands if that one has ended.
        """
        return self._rclone is not None and (
            self._rclone.runs
            or self.control is None
            or not self.control.deleting
        )

    def _order(
        self,
        order: Callable[[_Rclone, Callable[[], None]], _Answer],
        on_look: Callable[[], bool] | None = None,
        clean_up_seconds: float | None = None,
    ) -> _Answer:
        """Give ``order`` to the running rclone, like ``_watch``.

        It gets the rclone and what to call while it waits. ``on_look`` is
        called then too, and returns whether rclone did something.
        """
        control = self.control or Control()
        control.check()
        started = time.monotonic()

        def look() -> None:
            """Stop a call of the clean-up that hangs."""
            nonlocal started
            if on_look is not None and on_look():
                started = time.monotonic()
            _check_clean_up(control, started, clean_up_seconds)

        try:
            return order(self._rclone.used_by(control), look)
        except _RefusedError as exc:
            text = " ".join(str(exc).split())
            error = _explained(text, f"rclone failed: {text}")
            if exc.status == 404 and type(error) is RemoteError:
                error = RemoteNotFoundError(str(error))
            raise error from None

    def _call(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """Return the answer to one order about the target."""
        return self._order(
            lambda rclone, look: rclone.call(
                path,
                {"fs": self.target, "_config": _ORDER_SETTINGS, **params},
                _ORDER_SECONDS,
                look,
            )
        )

    def upload(self, local: Path, name: str, *, check: bool = True) -> None:
        """Upload ``local`` to ``name`` and verify its size there.

        Without ``check`` the caller must look at the size in the cloud.
        """
        local = Path(local)
        expected = os.stat(local).st_size
        if self._is_connected():
            self._send(local, name, expected)
        elif self.control is not None:
            self._upload_controlled(local, name, expected, self.control)
        else:
            result = self._run(
                "copyto",
                ["--ignore-times", *_SEND_OPTIONS],
                [str(local), self._address(name)],
            )
            if result.returncode in _NOT_FOUND_CODES:
                raise self._failure(
                    "copyto", result.returncode, result.stderr
                )
        if check and self.size(name) != expected:
            raise RemoteError("uploaded file has the wrong size")

    def _send(self, local: Path, name: str, expected: int) -> None:
        """Send ``local`` with the running rclone."""

        def report(sent: int) -> None:
            """Report the bytes sent."""
            if self.control is not None:
                self.control.advance(min(sent, expected))

        for tries_left in reversed(range(_SEND_TRIES)):
            try:
                self._order(
                    lambda rclone, look: rclone.copy_file(
                        (str(local.absolute().parent), local.name),
                        (self.target, name),
                        # The name is new, so nobody has to look for it.
                        {
                            **_ORDER_SETTINGS,
                            "IgnoreTimes": True,
                            "NoCheckDest": True,
                        },
                        look,
                        report,
                    )
                )
                return
            except AccessEndedError:
                raise
            except RemoteError as exc:
                if tries_left:
                    continue
                if isinstance(exc, RemoteNotFoundError):
                    raise RemoteError(str(exc)) from None
                raise

    def _upload_controlled(
        self, local: Path, name: str, expected: int, control: Control
    ) -> None:
        """Run ``copyto`` and report the bytes sent to ``control``."""

        def report(line: bytes) -> bool:
            """Report a line of statistics; return whether it was one."""
            sent = _sent_bytes(line)
            if sent is None:
                return False
            control.advance(min(max(sent, 0), expected))
            return True

        returncode, errors = _watch(
            self._command(
                "copyto",
                ["--ignore-times", *_SEND_OPTIONS, *_STATS_OPTIONS],
                [str(local), self._address(name)],
            ),
            control,
            on_output=lambda chunk: None,
            on_error_line=report,
        )
        if returncode != 0:
            raise self._failure("copyto", returncode, errors)

    def size(self, name: str) -> int | None:
        """Return the size of ``name``, or ``None`` if it does not exist."""
        if self._is_connected():
            answer = self._call(
                "operations/stat", {"remote": name, "opt": _NAMES_ONLY}
            )
            if "item" in answer and answer["item"] is None:
                return None
            return _size_of(answer.get("item"))
        result = self._run(
            "lsjson", ["--stat"], [self._address(name)]
        )
        if result.returncode in _NOT_FOUND_CODES:
            return None
        try:
            data = json.loads(result.stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise RemoteError("invalid rclone output") from exc
        return _size_of(data)

    def download(self, name: str, local: Path, max_size: int) -> None:
        """Download ``name`` to ``local``, which must not already exist.

        At most ``max_size`` bytes are accepted. On any error or
        interruption, ``local`` is removed if this call created it.
        """
        local = Path(local)
        fd = os.open(
            local,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        succeeded = False
        try:
            if self._is_connected():
                self._fetch(name, local, max_size)
            elif self.control is None:
                self._cat(name, fd, max_size)
            else:
                self._cat_controlled(name, fd, max_size, self.control)
            succeeded = True
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            if not succeeded:
                try:
                    os.unlink(local)
                except OSError:
                    pass

    def _fetch(self, name: str, local: Path, max_size: int) -> None:
        """Replace ``local`` by ``name``, with the running rclone."""
        control = self.control or Control()
        with tempfile.TemporaryDirectory(
            prefix="fetch-", dir=local.parent, ignore_cleanup_errors=True
        ) as temp:
            file = Path(temp) / "file"

            def look() -> bool:
                """Report the bytes received, and stop if there are more."""
                try:
                    size = os.lstat(file).st_size
                except FileNotFoundError:
                    return False
                _check_download_size(size, max_size)
                control.advance(size)
                return False

            try:
                self._order(
                    lambda rclone, wait: rclone.copy_file(
                        (self.target, name),
                        # No space is taken for a size that is only claimed.
                        (
                            ":local,no_preallocate:" + os.path.abspath(temp),
                            "file",
                        ),
                        # rclone itself stops at the limit, so nobody has
                        # to ask for the size first.
                        {
                            **_ORDER_SETTINGS,
                            "Inplace": True,
                            "MaxTransfer": max_size,
                            "CutoffMode": "HARD",
                        },
                        wait,
                    ),
                    look,
                )
            except RemoteError as exc:
                if "max transfer limit reached" in str(exc):
                    _check_download_size(max_size + 1, max_size)
                raise
            if not file.is_file():
                raise RemoteError("rclone delivered no file")
            look()
            os.chmod(file, 0o600)
            os.replace(file, local)

    def _cat(self, name: str, fd: int, max_size: int) -> None:
        """Write the content of ``name`` to ``fd``."""
        proc = None
        stderr_file = None
        succeeded = False
        try:
            try:
                stderr_file = tempfile.TemporaryFile()
                proc = subprocess.Popen(
                    self._command("cat", [], [self._address(name)]),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                )
            except FileNotFoundError as exc:
                raise RemoteError("rclone is not installed") from exc
            total = 0
            while True:
                chunk = os.read(proc.stdout.fileno(), 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                _check_download_size(total, max_size)
                write_all(fd, chunk)
            self._check_cat(proc.wait(), _stderr_bytes(stderr_file))
            succeeded = True
        finally:
            if not succeeded and proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait()
                except Exception:
                    pass
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except Exception:
                    pass

    def _cat_controlled(
        self, name: str, fd: int, max_size: int, control: Control
    ) -> None:
        """Like ``_cat``, with progress and Cancel."""
        total = 0

        def store(chunk: bytes) -> None:
            """Write one piece of the content."""
            nonlocal total
            total += len(chunk)
            _check_download_size(total, max_size)
            write_all(fd, chunk)
            control.advance(total)

        returncode, errors = _watch(
            self._command("cat", [], [self._address(name)]),
            control,
            on_output=store,
        )
        self._check_cat(returncode, errors)

    def _check_cat(self, returncode: int, stderr: bytes) -> None:
        """Raise the error that belongs to the exit code of ``cat``."""
        if returncode == 0:
            return
        failure = self._failure("cat", returncode, stderr)
        if returncode in _NOT_FOUND_CODES:
            raise RemoteNotFoundError(str(failure))
        raise failure

    def delete(self, name: str) -> None:
        """Delete ``name``; not finding it is fine."""
        if self._is_connected():
            with contextlib.suppress(RemoteNotFoundError):
                self._call("operations/deletefile", {"remote": name})
            return
        result = self._run("deletefile", [], [self._address(name)])
        if result.returncode in _NOT_FOUND_CODES:
            return

    def delete_many(
        self,
        folder: str,
        names: list[str],
        work: Path,
        on_deleted: Callable[[], None],
    ) -> None:
        """Delete ``names`` in ``folder`` with one call of rclone.

        Names that are not there are fine. ``on_deleted`` is called for
        each deleted file. ``work`` is for the list that rclone reads.
        """
        if not names:
            return
        if any("\n" in name or "\r" in name or not name for name in names):
            raise ValueError("invalid name")
        waiting = set(names)

        def report(line: bytes) -> bool:
            """Report a deleted file; return whether the line was one."""
            name = _deleted_name(line)
            if name not in waiting:
                return False
            waiting.remove(name)
            on_deleted()
            return True

        fd, list_path = tempfile.mkstemp(prefix="delete-", dir=work)
        try:
            try:
                write_all(fd, "".join(f"{n}\n" for n in names).encode())
            finally:
                os.close(fd)
            if self._is_connected():
                self._delete_listed(folder, list_path, len(names), on_deleted)
                return
            command = self._command(
                "delete",
                [*_DELETE_OPTIONS, "--files-from-raw", list_path],
                [self._address(folder)],
            )
            if self.control is not None:
                returncode, errors = _watch(
                    command,
                    self.control,
                    on_output=lambda chunk: None,
                    on_error_line=report,
                    clean_up_seconds=_DELETE_MANY_SECONDS,
                )
            else:
                try:
                    result = subprocess.run(
                        command,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                    )
                except FileNotFoundError as exc:
                    raise RemoteError("rclone is not installed") from exc
                output = _ErrorOutput(report)
                output.feed(result.stderr)
                returncode, errors = result.returncode, output.rest()
        finally:
            os.unlink(list_path)
        if returncode not in (0, *_NOT_FOUND_CODES):
            raise self._failure("delete", returncode, errors)

    def _delete_listed(
        self,
        folder: str,
        list_path: str,
        most: int,
        on_deleted: Callable[[], None],
    ) -> None:
        """Delete the files in a list, with the running rclone."""
        group = f"delete-{os.path.basename(list_path)}"
        rclone = self._rclone.used_by(Control())
        deleted = 0

        def look() -> bool:
            """Report what was deleted; return whether it was something."""
            nonlocal deleted
            try:
                now = rclone.call("core/stats", {"group": group}, 5)
            except (_RefusedError, RemoteError):
                return False
            now = now.get("deletes")
            new = min(now, most) - deleted if _is_int(now) else 0
            for _ in range(new):
                deleted += 1
                on_deleted()
            return new > 0

        try:
            with contextlib.suppress(RemoteNotFoundError):
                self._order(
                    lambda running, wait: running.call(
                        "operations/delete",
                        {
                            "fs": self._address(folder),
                            "_filter": {"FilesFromRaw": [list_path]},
                            # A setting of the user would stop it.
                            "_config": {**_ORDER_SETTINGS, "MaxDelete": -1},
                            "_group": group,
                        },
                        _ORDER_SECONDS,
                        wait,
                    ),
                    look,
                    _DELETE_MANY_SECONDS,
                )
        finally:
            look()

    def names(self, folder: str) -> list[str]:
        """Return the sorted names directly in ``folder``."""
        if self._is_connected():
            return sorted(
                _name_of(item)
                for item in self._items(self.target, folder, filesOnly=True)
            )
        result = self._run("lsf", ["--files-only"], [self._address(folder)])
        if result.returncode in _NOT_FOUND_CODES:
            return []
        found = [
            os.fsdecode(line)
            for line in result.stdout.splitlines()
            if line
        ]
        return sorted(found)

    def sizes(self, folder: str) -> dict[str, int]:
        """Return ``{name: size}`` for files directly in ``folder``.

        A size of -1 means unknown; a name seen twice with different
        sizes also maps to -1.
        """
        if self._is_connected():
            return _sizes_of(
                self._items(self.target, folder, filesOnly=True)
            )
        result = self._run(
            "lsjson",
            ["--files-only", "--no-modtime", "--no-mimetype"],
            [self._address(folder)],
        )
        if result.returncode in _NOT_FOUND_CODES:
            return {}
        try:
            data = json.loads(result.stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise RemoteError("invalid rclone output") from exc
        return _sizes_of(data)

    def _items(
        self, target: str, folder: str, **options: bool
    ) -> list[dict[str, Any]]:
        """Return what is directly in ``folder``, with the running rclone."""
        try:
            answer = self._call(
                "operations/list",
                {
                    "fs": target,
                    "remote": folder,
                    "opt": {**_NAMES_ONLY, **options},
                },
            )
        except RemoteNotFoundError:
            return []
        items = answer.get("list")
        if not isinstance(items, list):
            raise RemoteError("invalid rclone output")
        return items

    def is_empty(self) -> bool:
        """Return whether the target holds nothing.

        Empty folders named ``index`` and ``objects``, which a failed
        attempt can leave behind, do not count.
        """
        top = self._listing(self.target)
        if not set(top) <= {b"index/", b"objects/"}:
            return False
        return not any(
            self._listing(self._address(os.fsdecode(name[:-1])))
            for name in top
        )

    def _listing(self, address: str) -> list[bytes]:
        """Return the raw names of files and folders at ``address``."""
        if self._is_connected():
            return [
                os.fsencode(_name_of(item))
                + (b"/" if item.get("IsDir") else b"")
                for item in self._items(address, "")
            ]
        result = self._run("lsf", [], [address])
        if result.returncode in _NOT_FOUND_CODES:
            return []
        return [line for line in result.stdout.splitlines() if line]

    def _address(self, name: str) -> str:
        """Return the rclone address of ``name`` below the target."""
        if not name:
            return self.target
        if self.target.endswith(("/", ":")):
            return self.target + name
        return self.target + "/" + name

    @staticmethod
    def _command(
        subcommand: str, options: list[str], args: list[str]
    ) -> list[str]:
        """Build the command line for an rclone invocation."""
        return [
            "rclone",
            subcommand,
            "--ask-password=false",
            "--progress=false",
            *options,
            "--",
            *args,
        ]

    def _run(
        self, subcommand: str, options: list[str], args: list[str]
    ) -> subprocess.CompletedProcess[bytes]:
        """Run rclone, raising ``RemoteError`` for unexpected failures."""
        if self.control is None:
            try:
                result = subprocess.run(
                    self._command(subcommand, options, args),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                )
            except FileNotFoundError as exc:
                raise RemoteError("rclone is not installed") from exc
        else:
            command = self._command(subcommand, options, args)
            output: list[bytes] = []
            returncode, errors = _watch(
                command, self.control, on_output=output.append
            )
            result = subprocess.CompletedProcess(
                command, returncode, b"".join(output), errors
            )
        if result.returncode not in (0, *_NOT_FOUND_CODES):
            raise self._failure(
                subcommand, result.returncode, result.stderr
            )
        return result

    @staticmethod
    def _failure(
        subcommand: str, returncode: int, stderr: bytes
    ) -> RemoteError:
        """Return the error for a failed rclone run."""
        message = f"rclone {subcommand} failed with exit code {returncode}"
        last = last_error = ""
        for line in stderr.decode("utf-8", errors="replace").splitlines():
            text, is_error = _log_text(line)
            last = text or last
            if is_error:
                last_error = text or last_error
        text = last_error or last
        return _explained(text, f"{message}: {text}" if text else message)


def _explained(text: str, message: str) -> RemoteError:
    """Return the error for a text of rclone, by default with ``message``."""
    if ended := _RECONNECT_RE.search(text):
        return AccessEndedError(ended[1])
    if _REFUSED_RE.search(text):
        return AccessEndedError(None)
    return RemoteError(_shorten(message))


def _environment() -> dict[str, str]:
    """Return the variables for a running rclone.

    As for the commands, the settings of the user apply, but nobody else
    may give it orders. A filter could hide a newer index, so none applies.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if key != "RCLONE_RC" and not key.startswith(_DROPPED_VARIABLES)
    }


def _check_clean_up(
    control: Control, started: float, seconds: float | None
) -> None:
    """Raise if a call of the clean-up is not wanted or takes too long."""
    if seconds is None:
        seconds = _CLEAN_UP_CALL_SECONDS
    if control.deleting and (
        control.clean_up_skipped or time.monotonic() - started > seconds
    ):
        raise RemoteError("rclone took too long")


def _name_of(item: Any) -> str:
    """Return the name in an entry of a list of rclone."""
    if not isinstance(item, dict) or not isinstance(item.get("Name"), str):
        raise RemoteError("invalid rclone output")
    return item["Name"]


def _size_of(item: Any) -> int:
    """Return the size in what rclone tells about one file."""
    if (
        not isinstance(item, dict)
        or not _is_int(item.get("Size"))
        or item["Size"] < 0
        or item.get("IsDir") is not False
    ):
        raise RemoteError("invalid rclone output")
    return item["Size"]


def _sizes_of(items: Any) -> dict[str, int]:
    """Return ``{name: size}`` for a list of rclone, as in ``sizes``."""
    if not isinstance(items, list):
        raise RemoteError("invalid rclone output")
    found: dict[str, int] = {}
    for item in items:
        name = _name_of(item)
        size = item.get("Size")
        if not _is_int(size) or size < -1:
            raise RemoteError("invalid rclone output")
        if name in found and found[name] != size:
            found[name] = -1
        elif name not in found:
            found[name] = size
    return found


def _log_text(line: str) -> tuple[str, bool]:
    """Return the text of a line of rclone, and if it is a JSON error.

    Lines are plain, or JSON with ``--use-json-log``. Statistics and
    JSON that was cut off have no text.
    """
    line = line.strip()
    if not line.startswith("{"):
        return line, False
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return "", False
    if "stats" in data or not isinstance(data.get("msg"), str):
        return "", False
    is_error = data.get("level") in ("error", "critical", "fatal")
    return " ".join(data["msg"].split()), is_error


def _watch(
    command: list[str],
    control: Control,
    on_output: Callable[[bytes], None],
    on_error_line: Callable[[bytes], bool] | None = None,
    clean_up_seconds: float | None = None,
) -> tuple[int, bytes]:
    """Run ``command`` so that a cancel is noticed within 0.1 seconds.

    ``on_output`` gets the output in pieces. ``on_error_line`` gets each
    complete line of the error output and returns whether it is used up;
    the time limit of the clean-up begins again then.
    Returns the exit code and the end of the remaining error output.
    After any exception the process no longer runs.
    """
    control.check()
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RemoteError("rclone is not installed") from exc
    started = time.monotonic()

    def on_line(line: bytes) -> bool:
        """Pass a line on; one that is used up shows that rclone works."""
        nonlocal started
        if on_error_line is None or not on_error_line(line):
            return False
        started = time.monotonic()
        return True

    errors = _ErrorOutput(on_line)

    def check() -> None:
        """Stop for a cancel, or if a call of the clean-up hangs."""
        control.check()
        _check_clean_up(control, started, clean_up_seconds)

    try:
        sinks = {
            proc.stdout.fileno(): on_output,
            proc.stderr.fileno(): errors.feed,
        }
        poller = select.poll()
        for fd in sinks:
            poller.register(fd, select.POLLIN)
        while sinks:
            # Another process may keep the pipes open. Once rclone has
            # ended, all it wrote is there, so nothing more is awaited.
            ended = proc.poll() is not None
            ready = poller.poll(0 if ended else 100)
            if ended and not ready:
                break
            for fd, _event in ready:
                chunk = os.read(fd, 1024 * 1024)
                if chunk:
                    sinks[fd](chunk)
                else:
                    poller.unregister(fd)
                    del sinks[fd]
            check()
        while not _ended(proc, 0.1):
            check()
    except BaseException:
        _stop(proc)
        raise
    proc.stdout.close()
    proc.stderr.close()
    return proc.returncode, errors.rest()


class _ErrorOutput:
    """The error output of rclone, with a limited use of memory."""

    def __init__(self, on_line: Callable[[bytes], bool] | None) -> None:
        """Keep the lines for which ``on_line`` returns false."""
        self._on_line = on_line
        self._kept = bytearray()
        self._line = b""

    def feed(self, chunk: bytes) -> None:
        """Take the next piece."""
        *lines, self._line = (self._line + chunk).split(b"\n")
        for line in lines:
            if self._on_line is None or not self._on_line(line):
                self._kept += line[-_MAX_ERROR_BYTES:] + b"\n"
                # Not after each line: many short ones would be slow.
                if len(self._kept) > 4 * _MAX_ERROR_BYTES:
                    del self._kept[:-_MAX_ERROR_BYTES]
        self._line = self._line[-_MAX_ERROR_BYTES:]

    def rest(self) -> bytes:
        """Return the end of what was kept."""
        return (bytes(self._kept) + self._line)[-_MAX_ERROR_BYTES:]


def _sent_bytes(line: bytes) -> int | None:
    """Return the bytes sent from a line of statistics, else ``None``."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    stats = data.get("stats") if isinstance(data, dict) else None
    sent = stats.get("bytes") if isinstance(stats, dict) else None
    return sent if _is_int(sent) else None


def _deleted_name(line: bytes) -> str | None:
    """Return the name from a line about a deleted file, else ``None``."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("msg") != "Deleted":
        return None
    name = data.get("object")
    return name if isinstance(name, str) else None


def _ended(proc: subprocess.Popen, seconds: float) -> bool:
    """Wait for ``proc``; return whether it ended.

    The exception for a timeout holds the whole command, so it must not
    become the context of another exception.
    """
    try:
        proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def _stop(proc: subprocess.Popen) -> None:
    """Stop ``proc``: politely, and by force after 5 seconds."""
    try:
        proc.terminate()
        _ended(proc, 5)
    finally:
        # Also after a second Ctrl-C while waiting.
        proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def _check_download_size(total: int, max_size: int) -> None:
    """Refuse a download with more than ``max_size`` bytes."""
    if total > max_size:
        raise TamperedError("the file in the cloud is larger than expected")


def _shorten(message: str) -> str:
    """Limit the length of a message that has text from rclone."""
    if len(message) <= _MAX_MESSAGE_LENGTH:
        return message
    return message[: _MAX_MESSAGE_LENGTH - 3] + "..."


def _stderr_bytes(stderr_file) -> bytes:
    """Return the contents of a temporary file holding rclone's stderr."""
    stderr_file.seek(0)
    return stderr_file.read()


def _is_int(value: Any) -> bool:
    """Return whether ``value`` is an int but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)
