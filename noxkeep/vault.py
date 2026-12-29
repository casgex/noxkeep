"""Vault operations for Noxkeep: create, recover, open, upload."""

import contextlib
import copy
import errno
import fcntl
import json
import os
import re
import shutil
import stat
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Sequence,
)

from noxkeep._files import (
    _NO_SPACE,
    _SPARE_BYTES,
    TEMP_PREFIX,
    finish_temp_file,
    hold_interrupts,
    open_regular,
    write_all,
)
from noxkeep.container import (
    Metadata,
    _validate_path,
    decrypt_file,
    encrypted_size,
    encrypt_file_observed,
    is_reliable,
    max_encrypted_size,
    read_metadata,
)
from noxkeep.control import Control, Progress
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    FormatError,
    ManyChangesError,
    RemoteError,
    RemoteNotFoundError,
    SourceChangedError,
    TamperedError,
    UnsafePathError,
    VaultBusyError,
    VaultError,
    VaultStateError,
)
from noxkeep.index import (
    Index,
    IndexEntry,
    file_id,
    index_key,
    read_index,
    write_index,
)
from noxkeep.keys import (
    KdfParams,
    _passphrase_for_creation,
    create_key_file,
    from_recovery_code,
    load_key_file,
    to_recovery_code,
    vault_id,
)
from noxkeep.remote import Remote

if TYPE_CHECKING:
    from noxkeep._rclone import _Rclone
    from noxkeep.source import CloudFile, CloudSource

_MAX_JSON_SIZE = 64 * 1024
_RECORD_NAME = "uploaded.json"
_MAX_RECORD_SIZE = 1024**3
_MIN_CTIME_AGE_NS = 60_000_000_000
_COARSE_CTIME_NS = 10_000_000
# The longest name of a file or folder on Linux, in bytes.
_NAME_MAX = 255
_GENERATION_MAX = 999_999_999_999
_HEX_DIGITS = frozenset("0123456789abcdef")
_TEMP_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")
_INDEX_RE = re.compile(r"([0-9]{12})\.cvlt")
_DAY_NS = 86_400 * 1_000_000_000
# Automatic uploads and imports save what they have sent after this time.
_PART_SECONDS = 300
# When so many files have changed, they may have been damaged.
_MANY_LEAST = 20
_MANY_SHARE = 4
_MANY_ALWAYS = 500
# So many files in a row may be refused by a cloud that answers.
_REFUSED_IN_ROW = 10
# So many files in a row may be impossible to fetch or encrypt. The next
# import begins with the same ones, so it must be able to get past them.
_UNREADABLE_IN_ROW = 100
# So many files are handled at the same time, with together so many readable
# bytes, or one bigger file alone.
_FILES_AT_ONCE = 8
_BYTES_AT_ONCE = 1024**3
# What counts for a document that the cloud converts: it does not tell the
# size, but such files are small.
_CONVERTED_BYTES = 32 * 1024**2
# Linux refuses paths of 4096 bytes; the folder of a restore needs a few.
_IMPORT_PATH_MAX = 4000
_WRONG_SIZE = "uploaded file has the wrong size"
# What is wrong with only one file, if it comes up before it is sent.
_FILE_ERRORS = (
    SourceChangedError, UnsafePathError, ValueError, OSError, FormatError
)


@dataclass
class Report:
    """Result of an upload, import or restore."""

    done: list[str]
    skipped: list[tuple[str, str]]
    failed: list[tuple[str, str]]
    unchanged: list[str] = field(default_factory=list)
    # Created folders that were restored, deleted or imported.
    folders: list[str] = field(default_factory=list)
    # Why a restore could not go on, if the access to the cloud ended.
    access_ended: AccessEndedError | None = None
    # Whether an automatic upload or an import has more files to send.
    more: bool = False
    # How many files the cloud did not take, although it answers.
    refused: int = 0
    # Whether it ended early because too many files in a row failed.
    stopped: bool = False


@dataclass(frozen=True)
class _Automatic:
    """What is different in an upload that nobody looks at."""

    # Stored names that this upload has already dealt with.
    leave: Collection[str]
    # Whether the user agreed that many files are replaced.
    many: bool
    # Stored names to try last, because the cloud refused them before.
    last: Collection[str]


@dataclass(frozen=True)
class _LocalFile:
    """A file on this computer to upload; like a ``CloudFile``."""

    path: str  # the stored name
    size: int
    source: Path
    converted: bool = False


@dataclass
class _Job:
    """One file on its way through its own thread."""

    position: int
    file: "CloudFile | _LocalFile"
    # Only for this file: that of the operation belongs to its thread.
    control: Control | None
    latest: Progress | None = None
    future: Future[None] | None = None
    # Set by the thread; with an id, something may be in the cloud.
    object_id: str = ""
    sent_size: int = 0
    entry: IndexEntry | None = None
    # For the record of uploaded files.
    row: tuple[int, int, int, int] | None = None

    def result(self) -> None:
        """Raise the error of the thread, if any; only once.

        An error points to where it came up, so with it this object would
        point to itself and Python could keep the key for a long time.
        """
        future, self.future = self.future, None
        # Many jobs are kept until the end.
        self.control = self.latest = None
        try:
            future.result()
        finally:
            del future


class _Threads:
    """Threads for the files of one operation, a few at the same time.

    All of them have ended when this ends, whatever happens.
    """

    def __init__(self) -> None:
        """Prepare them; nothing is started yet."""
        self._pool = ThreadPoolExecutor(_FILES_AT_ONCE)
        # One mark for each piece of work that a thread is doing.
        self._running: set[object] = set()
        self._ended = False
        # For work that belongs to no file.
        self.control = Control()
        self.control.begin()
        self.under_way: list[_Job] = []
        self._jobs: list[_Job] = []
        # Those that are ready, in this order.
        self._ready: SimpleQueue[_Job] = SimpleQueue()

    def __enter__(self) -> "_Threads":
        """Return this object."""
        return self

    def __exit__(self, *_args: object) -> None:
        """Stop what still runs and wait for its end."""
        self._end()

    def _end(self) -> None:
        """Stop what still runs and wait for its end; again does nothing.

        Also if another Ctrl-C comes meanwhile: a thread that goes on could
        send a file after the clean-up. If a Ctrl-C came while the pool
        started a thread, the pool does not know it and does not wait for it.
        """
        interrupt = None
        while True:
            try:
                self._ended = True
                self.control.cancel()
                for job in self.under_way:
                    job.control.cancel()
                self._pool.shutdown()
                while self._running:
                    time.sleep(0.01)
                break
            except BaseException as exc:
                interrupt = exc
        for job in self.under_way:
            job.future = None
        if interrupt is not None:
            raise interrupt

    def submit(self, work: Callable[..., Any], *args: object) -> Future[Any]:
        """Do ``work`` in a thread."""
        return self._pool.submit(self._run, work, args)

    def _run(self, work: Callable[..., Any], args: tuple[Any, ...]) -> Any:
        """Do ``work`` in its thread, unless the end has come.

        In this order, ``_end`` sees the mark or this sees the end.
        """
        mark = object()
        self._running.add(mark)
        try:
            if self._ended:
                raise CancelledError("cancelled")
            return work(*args)
        finally:
            self._running.discard(mark)

    def start(
        self, job: _Job, work: Callable[..., None], *args: object
    ) -> None:
        """Do ``work`` for ``job`` in a thread."""
        self._jobs.append(job)
        self.under_way.append(job)
        job.future = self.submit(work, job, *args)
        job.future.add_done_callback(lambda _done: self._ready.put(job))

    def next_ready(self, ctl: Control) -> _Job | None:
        """Return a job that has ended, or None after a moment."""
        ctl.under_way([job.latest for job in self.under_way])
        try:
            job = self._ready.get(timeout=0.1)
        except Empty:
            return None
        self.under_way.remove(job)
        return job

    def object_ids(self) -> list[str]:
        """Return all objects that may be in the cloud, also in part.

        Nothing more arrives after this.
        """
        # A Ctrl-C right at the start of ``__exit__`` could have skipped it.
        self._end()
        return [job.object_id for job in self._jobs if job.object_id]


@dataclass(frozen=True)
class Listing:
    """What is in a vault, both sorted by path.

    ``folders`` are the ones that were created, not those that exist only
    because a file is in them.
    """

    files: list[IndexEntry]
    folders: list[str]

    def empty_folders(self) -> list[str]:
        """Return the created folders without a file at any depth."""
        above = _above(entry.path for entry in self.files)
        return [path for path in self.folders if path not in above]


@dataclass(frozen=True)
class _NewestIndex:
    """The newest readable index and numbers that could not be read."""

    index: Index
    index_id: str
    highest: int
    unreadable: tuple[tuple[int, str | None], ...]
    names: tuple[str, ...]


def _resolve(path: Path | str) -> Path:
    """Resolve ``path`` against the cwd, resolving only its parent."""
    joined = os.path.join(os.getcwd(), path)
    stripped = joined.rstrip("/")
    if not stripped:
        return Path(os.path.realpath(joined))
    if "/" in stripped:
        parent, last = stripped.rsplit("/", 1)
        if not parent:
            parent = "/"
    else:
        parent, last = "", stripped
    if last in ("", ".", ".."):
        return Path(os.path.realpath(joined))
    if not parent:
        parent = os.getcwd()
    return Path(os.path.realpath(parent)) / last


class Vault:
    """An opened vault on this computer."""

    def __init__(
        self,
        folder: Path,
        remote: Remote,
        master_key: bytes,
        vault_id_value: str | None = None,
    ) -> None:
        """Create a vault handle for ``folder``."""
        self.folder = _resolve(folder)
        self.remote = remote
        self.master_key = bytes(master_key)
        if vault_id_value is None:
            self.vault_id = vault_id(master_key)
        else:
            self.vault_id = vault_id_value
        self.warnings: list[str] = []

    def owns_index(self, path: Path) -> bool:
        """Return whether the file at ``path`` is an index of this vault."""
        try:
            read_metadata(path, index_key(self.master_key))
        except VaultError:
            return False
        return True

    def list_files(
        self, *, control: Control | None = None
    ) -> list[IndexEntry]:
        """Return the stored files, sorted by path."""
        return self.list_all(control=control).files

    def list_all(self, *, control: Control | None = None) -> Listing:
        """Return the stored files and the created folders."""
        with self._locked(control) as ctl:
            ctl.step("reading")
            index = self._read_newest_index().index
            self._warn_broken_objects(index)
            ctl.commit()
            return _listing(index)

    def create_folder(
        self, path: str, *, control: Control | None = None
    ) -> Listing:
        """Make an empty folder in the vault; return what is in it now.

        Missing folders above it are made too.
        """
        with self._locked(control) as ctl:
            return self._create_folder_locked(path, ctl)

    def upload(
        self,
        source: Path | Iterable[Path],
        *,
        stored_as: str | None = None,
        into: str | None = None,
        again: bool = False,
        control: Control | None = None,
    ) -> Report:
        """Encrypt ``source``, one or several, and send it to the cloud.

        ``into`` is a folder of the vault, instead of the top.
        """
        if isinstance(source, (str, os.PathLike)):
            sources = [Path(source)]
        else:
            sources = [Path(item) for item in source]
        with self._locked(control) as ctl:
            return self._upload_locked(
                sources, stored_as, into, again, ctl
            )

    def upload_part(
        self,
        source: Path,
        *,
        leave: Collection[str] = (),
        many: bool = False,
        last: Collection[str] = (),
        control: Control | None = None,
    ) -> Report:
        """Upload changes in ``source`` for some minutes and save them.

        For uploads that nobody looks at. If ``more`` is set in the report,
        call it again, with the stored names of all reports so far in
        ``leave``. ``ManyChangesError`` means that nothing was sent because
        too many files have changed; ``many`` allows it. The files in
        ``last`` are tried after all others.
        """
        with self._locked(control) as ctl:
            return self._upload_locked(
                [Path(source)], None, None, False, ctl,
                _Automatic(frozenset(leave), many, frozenset(last)),
            )

    def import_part(
        self,
        source: "CloudSource",
        files: "Sequence[CloudFile]",
        folders: Iterable[str] = (),
        *,
        control: Control | None = None,
    ) -> Report:
        """Import readable files of the cloud for some minutes; save them.

        Takes ``files``, which are sorted by path as in ``CloudListing``,
        in order; each one taken is in ``done``, ``unchanged`` or
        ``failed`` of the report. If ``more`` is set, call
        it again with the rest. Nothing in the vault is ever replaced.
        ``folders`` are created; those that cannot be are in ``skipped``.
        """
        # One running rclone is enough for both.
        local = self.remote.local_path is not None
        rclone = None if local else source.rclone
        with self._locked(control, rclone) as ctl:
            return self._import_locked(source, files, folders, ctl)

    def another(self) -> "Vault":
        """Return the same vault for use in another thread."""
        return Vault(
            self.folder,
            Remote(self.remote.target),
            self.master_key,
            self.vault_id,
        )

    def delete(
        self,
        entries: Iterable[IndexEntry],
        folders: Iterable[str] = (),
        *,
        control: Control | None = None,
    ) -> Report:
        """Delete files and created folders, as ``list_all`` gave them.

        This is for ever. If one of them is not in the vault like that any
        more, nothing is deleted. Files on this computer are not touched.
        """
        chosen = list(entries)
        chosen_folders = sorted(set(folders))
        with self._locked(control) as ctl:
            return self._delete_locked(chosen, chosen_folders, ctl)

    def restore(
        self,
        destination: Path,
        *,
        path: str | Iterable[str] | None = None,
        overwrite: bool = False,
        control: Control | None = None,
    ) -> Report:
        """Download files from the cloud to ``destination``.

        ``path`` is one or several files or folders, or ``None`` for all.
        """
        paths = [path] if isinstance(path, str) else path
        if paths is not None:
            paths = list(paths)
        try:
            with self._locked(control) as ctl:
                return self._restore_locked(
                    Path(destination), paths, overwrite, ctl
                )
        except CancelledError as exc:
            if exc.report is None:
                exc.report = Report([], [], [])
            raise

    # -- locked operations -----------------------------------------------

    @contextlib.contextmanager
    def _locked(
        self,
        control: Control | None = None,
        rclone: "_Rclone | None" = None,
    ) -> Iterator[Control]:
        """Hold the vault lock and empty ``work/`` for one operation.

        Gives ``control``, or one that nobody can cancel if it is None.
        With a ``control`` or a running ``rclone``, one rclone does all.
        """
        ctl = control if control is not None else Control()
        ctl.begin()
        lock_path = self.folder / "lock"
        fd: int | None = None
        try:
            fd = os.open(
                lock_path,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise VaultBusyError(
                    "the vault is in use by another command"
                ) from exc
            # Only the holder of the lock may touch ``remote.control``.
            self.remote.control = control
            try:
                self._empty_work(self.folder / "work")
                self.warnings = []
                if control is None and rclone is None:
                    yield ctl
                else:
                    with self.remote.connected(rclone):
                        yield ctl
            finally:
                self.remote.control = None
        except CancelledError:
            raise
        except Exception as exc:
            # ``cancel`` said yes, so the vault was not changed. A call
            # that failed just before the cancel was noticed is no news.
            if ctl.close():
                raise CancelledError("cancelled") from exc
            raise
        finally:
            if fd is not None:
                os.close(fd)
            ctl.end()

    @staticmethod
    def _empty_work(work: Path) -> None:
        """Create ``work`` with 0700 if missing and empty it."""
        try:
            info = os.lstat(work)
        except FileNotFoundError:
            os.mkdir(work, 0o700)
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise VaultStateError("work is not a folder")
        for entry in list(os.scandir(work)):
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)

    def _upload_locked(
        self,
        sources: list[Path],
        stored_as: str | None,
        into: str | None,
        again: bool,
        ctl: Control,
        automatic: _Automatic | None = None,
    ) -> Report:
        """Upload inside the lock."""
        ctl.step("reading")
        sources = [_resolve(source) for source in sources]
        newest = self._read_newest_index()
        index = newest.index
        self._refuse_unknown_indexes(newest)
        broken_paths = self._broken_paths(index)
        checked = []
        for source in sources:
            try:
                source_info, base = self._check_source(
                    source, stored_as, into
                )
            except (ValueError, UnsafePathError) as exc:
                if len(sources) == 1:
                    raise
                # Tell which one of them is wrong.
                raise type(exc)(f'"{source}": {exc}') from exc
            checked.append((source, source_info, base))
        if not checked:
            raise ValueError("no source given")
        bases: set[str] = set()
        for _source, _info, base in checked:
            if base in bases:
                raise ValueError(f'two sources have the same name "{base}"')
            bases.add(base)
        candidates: list[tuple[Path, str]] = []
        skipped: list[tuple[str, str]] = []
        failed: list[tuple[str, str]] = []
        for source, source_info, base in checked:
            walked = self._walk(source, source_info, base, ctl)
            candidates += walked[0]
            skipped += walked[1]
            failed += walked[2]
        parent_paths = _all_folders(index)
        kept: list[tuple[Path, str]] = []
        for src_path, stored in candidates:
            other = _clash(stored, index.files, parent_paths)
            if other is None:
                kept.append((src_path, stored))
            else:
                failed.append(
                    (
                        stored,
                        'the vault already has "'
                        + other
                        + '" there; rename one of them, or '
                        "upload it under another name",
                    )
                )
        candidates = kept
        record = self._usable_record()
        broken = set(broken_paths)
        # Files that are looked at for damage, also right before the end.
        checked: list[tuple[Path, str]] = []
        if automatic is not None:
            candidates, unsure = _split_reliable(candidates, ctl)
            skipped += unsure
            if not automatic.many:
                checked = candidates
                _check_changes(checked, index, broken, record, ctl)
            candidates = [
                item for item in candidates if item[1] not in automatic.leave
            ]
            candidates.sort(key=lambda item: item[1] in automatic.last)
        files: list[_LocalFile] = []
        for src_path, stored in candidates:
            ctl.check()
            info = _lstat_or_none(src_path)
            files.append(
                _LocalFile(stored, info.st_size if info else 0, src_path)
            )
        ctl.plan(len(files), sum(file.size for file in files))
        part_ends = time.monotonic() + _PART_SECONDS
        work = self.folder / "work"
        # The files that were handled, by their position in ``files``.
        done: dict[int, _Job] = {}
        problems: dict[int, str] = {}
        unchanged: list[str] = []
        threads = _Threads()
        most = _FILES_AT_ONCE if self.remote.shares_access else 1
        # Objects that the cloud refused, which may be there in part.
        refused: list[str] = []
        in_row = position = 0
        more = stopped = sending_index = False

        def begun() -> None:
            nonlocal sending_index
            sending_index = True

        try:
            with threads:
                while True:
                    while position < len(files) and not stopped:
                        if (
                            automatic is not None
                            and done
                            and time.monotonic() >= part_ends
                        ):
                            more = True
                            break
                        file = files[position]
                        if threads.under_way and _must_wait(
                            file,
                            [job.file for job in threads.under_way],
                            work,
                            max_encrypted_size,
                            most,
                        ):
                            break
                        ctl.check()
                        if not again and _is_unchanged(
                            file.source, index.files.get(file.path),
                            broken, record,
                        ):
                            unchanged.append(file.path)
                            ctl.count_file(file.size)
                        else:
                            threads.start(
                                _new_job(position, file, "encrypting"),
                                self._upload_file,
                            )
                        position += 1
                    if not threads.under_way:
                        break
                    job = threads.next_ready(ctl)
                    if job is None:
                        continue
                    try:
                        job.result()
                    except Exception as exc:
                        if job.object_id:
                            if automatic is None or not self._still_answers(
                                exc
                            ):
                                raise
                            refused.append(job.object_id)
                            in_row += 1
                            stopped = stopped or in_row >= _REFUSED_IN_ROW
                        elif not isinstance(exc, _FILE_ERRORS):
                            raise
                        problems[job.position] = _reason(exc)
                    else:
                        in_row = 0
                        done[job.position] = job
                    ctl.count_file(job.file.size)
            not_whole = self._not_arrived(list(done.values()))
            for job in not_whole:
                del done[job.position]
                problems[job.position] = _WRONG_SIZE
                refused.append(job.object_id)
            if automatic is not None and len(not_whole) >= _REFUSED_IN_ROW:
                # Whoever uploads the parts looks at this before ``more``.
                stopped = True
            sent = [done[number].entry for number in sorted(done)]
            sent_paths = [entry.path for entry in sent]
            failed += [
                (files[number].path, problems[number])
                for number in sorted(problems)
            ]
            if sent:
                # Something may have begun to damage files in the meantime.
                _check_changes(checked, index, broken, record, ctl)
                new_index = self._send_index(
                    newest,
                    index.files | {entry.path: entry for entry in sent},
                    index.folders,
                    record | {
                        job.object_id: job.row
                        for job in done.values() if job.row is not None
                    },
                    ctl,
                    begun,
                )
                self._cleanup_after_upload(
                    index, new_index, sent_paths, ctl,
                    together=automatic is not None,
                )
                self._add_broken_warnings(broken_paths, sent_paths)
            else:
                self._add_broken_warnings(broken_paths, sent_paths)
                ctl.commit()
            self._delete_refused(refused, ctl)
        except BaseException:
            try:
                ctl.clean_up()
            finally:
                if not sending_index and automatic is not None:
                    self._delete_together(threads.object_ids(), ctl)
                elif not sending_index:
                    self._delete_sent(threads.object_ids(), ctl)
            raise
        return Report(
            sent_paths, skipped, failed, unchanged,
            more=more, refused=len(refused), stopped=stopped,
        )

    def _upload_file(self, job: _Job) -> None:
        """Encrypt and send one file, in a thread of its own."""
        local = self.folder / "work" / f"enc-{job.position}.cvlt"
        try:
            started_ns = time.time_ns()
            meta, observed = encrypt_file_observed(
                job.file.source,
                local,
                self.master_key,
                job.file.path,
                on_bytes=job.control.advance,
            )
            job.row = _record_row(observed, started_ns)
            self._send_object(local, meta, job)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(local)

    def _send_object(self, local: Path, meta: Metadata, job: _Job) -> None:
        """Send an encrypted file, in the thread of its job."""
        object_id = file_id(local)
        job.sent_size = os.stat(local).st_size
        job.entry = IndexEntry(
            path=job.file.path,
            object_id=object_id,
            size=meta.size,
            mtime_ns=meta.mtime_ns,
        )
        job.control.step("sending", job.sent_size)
        job.object_id = object_id
        # The sizes of all files are looked at together, at the end.
        self._remote_for(job.control).upload(
            local, f"objects/{object_id}.cvlt", check=False
        )

    def _import_locked(
        self,
        source: "CloudSource",
        files: "Sequence[CloudFile]",
        folders: Iterable[str],
        ctl: Control,
    ) -> Report:
        """Import files inside the lock."""
        ctl.step("reading")
        work = self.folder / "work"
        # The files that were handled, by their position in ``files``.
        done: dict[int, _Job] = {}
        unchanged: dict[int, str] = {}
        failed: dict[int, str] = {}
        seen: set[str] = set()
        threads = _Threads()
        # Objects that the cloud refused, which may be there in part.
        refused: list[str] = []
        refused_in_row = unreadable_in_row = position = 0
        more = stopped = sending_index = False

        def begun() -> None:
            nonlocal sending_index
            sending_index = True

        try:
            with threads:
                if files:
                    threads.submit(source.look_up, files[0], threads.control)
                sizes = threads.submit(
                    self._remote_for(threads.control).sizes, "objects"
                )
                newest = self._read_newest_index()
                index = newest.index
                self._refuse_unknown_indexes(newest)
                while not sizes.done():
                    ctl.check()
                    wait([sizes], 0.1)
                broken_paths = self._broken_paths(index, sizes.result())
                if broken_paths:
                    # The index can be newer than the sizes.
                    broken_paths = self._broken_paths(index)
                record = self._usable_record()
                new_files = dict(index.files)
                known_folders = _all_folders(index)
                new_folders, skipped = _new_folders(
                    folders,
                    known_folders,
                    {*index.files, *(file.path for file in files)},
                )
                known_folders |= _above(new_folders).union(new_folders)
                ctl.plan(
                    len(files), sum(max(file.size, 0) for file in files)
                )
                part_ends = time.monotonic() + _PART_SECONDS
                while True:
                    while position < len(files) and not stopped:
                        file = files[position]
                        path = file.path
                        twice = path in seen
                        # The next part would not know that it was here
                        # before.
                        if (
                            done
                            and not twice
                            and time.monotonic() >= part_ends
                        ):
                            more = True
                            break
                        if threads.under_way and _must_wait(
                            file,
                            [job.file for job in threads.under_way],
                            work,
                        ):
                            break
                        seen.add(path)
                        size = max(file.size, 0)
                        entry = new_files.get(path)
                        if (
                            entry
                            and not twice
                            and path not in broken_paths
                            and _is_imported(file, entry)
                        ):
                            unchanged[position] = path
                            ctl.check()
                            ctl.count_file(size)
                        elif problem := _import_problem(
                            file, twice, broken_paths, new_files,
                            known_folders, work,
                        ):
                            failed[position] = problem
                            ctl.check()
                            ctl.count_file(size)
                        else:
                            threads.start(
                                _new_job(position, file, "fetching"),
                                self._import_file,
                                source,
                            )
                        position += 1
                    if not threads.under_way:
                        break
                    job = threads.next_ready(ctl)
                    if job is None:
                        continue
                    path = job.file.path
                    try:
                        job.result()
                    except (RemoteError, *_FILE_ERRORS) as exc:
                        # The source can have an rclone of its own.
                        if isinstance(exc, RemoteError) and not (
                            source.runs and self._still_answers(exc)
                        ):
                            raise
                        failed[job.position] = _reason(exc)
                        if job.object_id:
                            refused.append(job.object_id)
                            refused_in_row += 1
                        else:
                            unreadable_in_row += 1
                        if (
                            refused_in_row >= _REFUSED_IN_ROW
                            or unreadable_in_row >= _UNREADABLE_IN_ROW
                        ):
                            stopped = True
                    else:
                        refused_in_row = unreadable_in_row = 0
                        done[job.position] = job
                        new_files[path] = job.entry
                        known_folders.update(_parents(path))
                    ctl.count_file(max(job.file.size, 0))
            for job in self._not_arrived(list(done.values())):
                del done[job.position], new_files[job.file.path]
                failed[job.position] = _WRONG_SIZE
                refused.append(job.object_id)
            if done or new_folders:
                new_index = self._send_index(
                    newest, new_files, {*index.folders, *new_folders},
                    record, ctl, begun,
                )
                ctl.start_deleting()
                self._delete_old_indexes(index, new_index, ctl, newest.names)
            else:
                ctl.commit()
            self._delete_refused(refused, ctl)
            self._add_broken_warnings(broken_paths, [])
        except BaseException as exc:
            if sending_index:
                exc.add_note(
                    "the last files may already be in the vault; "
                    "read the list again"
                )
            try:
                ctl.clean_up()
            finally:
                if not sending_index:
                    self._delete_together(threads.object_ids(), ctl)
            raise
        return Report(
            [files[number].path for number in sorted(done)],
            skipped,
            [
                (files[number].path, failed[number])
                for number in sorted(failed)
            ],
            [unchanged[number] for number in sorted(unchanged)],
            folders=new_folders,
            more=more, refused=len(refused), stopped=stopped,
        )

    def _import_file(self, job: _Job, source: "CloudSource") -> None:
        """Fetch, encrypt and send one file, in a thread of its own."""
        file = job.file
        work = self.folder / "work"
        local = work / f"import-{job.position}.cvlt"
        size = max(file.size, 0)
        job.control.check()
        try:
            # The readable copy goes with its folder, always.
            with tempfile.TemporaryDirectory(dir=work) as private:
                readable = Path(private) / "file"
                source.fetch(
                    file, readable, job.control.advance, job.control
                )
                # Small files are fetched before a first report.
                job.control.advance(size)
                size = os.lstat(readable).st_size
                if not _has_space(work, max_encrypted_size(size)):
                    raise OSError(errno.ENOSPC, _NO_SPACE)
                job.control.step("encrypting", size)
                meta, _observed = encrypt_file_observed(
                    readable,
                    local,
                    self.master_key,
                    file.path,
                    on_bytes=job.control.advance,
                )
            self._send_object(local, meta, job)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(local)

    def _remote_for(self, control: Control) -> Remote:
        """Return the target for use in another thread, with its control."""
        remote = copy.copy(self.remote)
        remote.control = control
        return remote

    def _not_arrived(self, jobs: list[_Job]) -> list[_Job]:
        """Return those whose object is not whole in the cloud."""
        if not jobs:
            return []
        sizes = self.remote.sizes("objects")

        def is_whole(job: _Job) -> bool:
            """Return whether the object has the size that was sent."""
            name = f"{job.object_id}.cvlt"
            size = sizes.get(name)
            if size == -1:
                # Several have this name; asking again shows only one.
                return False
            return size == job.sent_size or (
                # The list of a cloud can be a moment behind.
                self.remote.size(f"objects/{name}") == job.sent_size
            )

        return [job for job in jobs if not is_whole(job)]

    def _still_answers(self, exc: BaseException) -> bool:
        """Return whether only one file was refused, not everything."""
        if not isinstance(exc, RemoteError) or isinstance(
            exc, AccessEndedError
        ):
            return False
        try:
            return bool(self.remote.names("index"))
        except AccessEndedError:
            # Better than the first error: the user can sign in again.
            raise
        except RemoteError:
            return False

    def _delete_refused(self, object_ids: list[str], ctl: Control) -> None:
        """Delete what may be left of files that the cloud refused."""
        if object_ids:
            ctl.start_deleting()
            self._delete_together(object_ids, ctl)

    def _delete_together(self, object_ids: list[str], ctl: Control) -> None:
        """Delete the objects of an unfinished upload with one call."""
        left, reason = self._delete_objects(object_ids, ctl)
        if left:
            self.warnings.append(
                f"up to {left} encrypted files of an upload that did not "
                "finish are left in the cloud; they take space but do no "
                f"harm: {reason}"
            )

    def _refuse_unknown_indexes(self, newest: _NewestIndex) -> None:
        """Stop if a newer index is unreadable and not from here."""
        state = _read_state(self.folder / "state.json")
        unfinished = {
            (pair[0], pair[1]) for pair in state["unfinished"]
        }
        for number, unreadable_id in newest.unreadable:
            if (number, unreadable_id) not in unfinished:
                origin = "Another computer may have made it"
                if any(number == pair[0] for pair in unfinished):
                    origin = (
                        "It is probably an interrupted upload of this "
                        "computer, but another one may have made it"
                    )
                raise VaultStateError(
                    f"the index {number:012d}.cvlt in the cloud "
                    f"cannot be read. {origin}. Delete index/"
                    f"{number:012d}.cvlt in the cloud target only "
                    "if it is not needed, then try again"
                )

    def _send_index(
        self,
        newest: _NewestIndex,
        files: dict[str, IndexEntry],
        folders: Iterable[str],
        record: dict[str, tuple[int, int, int, int]],
        ctl: Control,
        begun: Callable[[], None],
    ) -> Index:
        """Make a new index with these files the newest one in the cloud.

        This is the point of no return: ``begun`` is called right before
        the index is sent, because it may arrive whatever happens then.
        ``record`` is saved, without the rows of objects that are gone.
        """
        index = newest.index
        old_id = newest.index_id
        work = self.folder / "work"
        names = self.remote.names("index")
        now = _parse_index_names(names)
        if not now or max(now) != newest.highest:
            raise VaultStateError(
                "the index in the cloud changed meanwhile"
            )
        new_generation = newest.highest + 1
        if new_generation > _GENERATION_MAX:
            raise VaultStateError(
                f"index {newest.highest:012d}.cvlt is the largest "
                "possible index number; delete index/"
                f"{newest.highest:012d}.cvlt in the cloud target only "
                "if it is not needed, then try again"
            )
        new_index = Index(
            vault_id=self.vault_id,
            generation=new_generation,
            files=files,
            history=(
                index.history
                + ((index.generation, old_id),)
            )[-1000:],
            folders=tuple(sorted(folders)),
        )
        local_index = work / f"index-{new_generation:012d}.cvlt"
        try:
            new_id = write_index(
                new_index, local_index, self.master_key, work
            )
            ctl.commit()
            ctl.step("finishing")
            state_before = _read_state(self.folder / "state.json")
            unfinished_with_new: list[list[Any]] = [
                [pair[0], pair[1]]
                for pair in state_before["unfinished"][-999:]
            ]
            if [new_generation, new_id] not in unfinished_with_new:
                unfinished_with_new.append([new_generation, new_id])
            _write_state(
                self.folder,
                index.generation,
                old_id,
                unfinished_with_new,
            )
            begun()
            self.remote.upload(
                local_index, f"index/{new_generation:012d}.cvlt"
            )
            _verify_uploaded(
                self.remote,
                f"index/{new_generation:012d}.cvlt",
                local_index,
                work,
                max_encrypted_size(1024**3),
            )
        finally:
            try:
                os.unlink(local_index)
            except OSError:
                pass
        _write_state(
            self.folder,
            new_generation,
            new_id,
            [
                pair
                for pair in unfinished_with_new
                if pair[0] > new_generation
            ],
        )
        stored_ids = {e.object_id for e in new_index.files.values()}
        kept = {
            oid: row for oid, row in record.items() if oid in stored_ids
        }
        try:
            _write_record(self.folder / _RECORD_NAME, kept)
        except OSError as exc:
            self.warnings.append(
                "the record of uploaded files could not be saved: "
                + _reason(exc)
            )
        return new_index

    def _usable_record(self) -> dict[str, tuple[int, int, int, int]]:
        """Return the record of uploaded files, empty if unusable."""
        try:
            return _read_record(self.folder / _RECORD_NAME)
        except (VaultStateError, OSError, MemoryError) as exc:
            self.warnings.append(
                "the record of uploaded files cannot be used: "
                + _reason(exc)
            )
            return {}

    def _create_folder_locked(self, path: str, ctl: Control) -> Listing:
        """Make an empty folder inside the lock."""
        ctl.step("reading")
        check_folder_path(path)
        newest = self._read_newest_index()
        self._refuse_unknown_indexes(newest)
        index = newest.index
        existing = _all_folders(index)
        if path in existing:
            raise ValueError("this folder is already in the vault")
        wanted = [*_parents(path), path]
        if any(part in index.files for part in wanted):
            raise ValueError("a file in the vault has this name")
        sending_index = False

        def begun() -> None:
            nonlocal sending_index
            sending_index = True

        try:
            new_index = self._send_index(
                newest,
                index.files,
                {*index.folders, *(p for p in wanted if p not in existing)},
                self._usable_record(),
                ctl,
                begun,
            )
        except BaseException as exc:
            if sending_index:
                exc.add_note(
                    "the folder may already be in the vault; "
                    "read the list again"
                )
            raise
        ctl.start_deleting()
        self._delete_old_indexes(index, new_index, ctl)
        return _listing(new_index)

    def _delete_locked(
        self, entries: list[IndexEntry], folders: list[str], ctl: Control
    ) -> Report:
        """Delete files and created folders inside the lock."""
        ctl.step("reading")
        if not entries and not folders:
            raise ValueError("no files given")
        newest = self._read_newest_index()
        self._refuse_unknown_indexes(newest)
        files = dict(newest.index.files)
        # Only what the user saw: not a newer version of a file, which
        # another computer may have uploaded since.
        left_folders = set(newest.index.folders)
        if any(files.get(e.path) != e for e in entries) or not (
            left_folders.issuperset(folders)
        ):
            raise VaultStateError(
                "the files in the vault have changed; nothing was "
                "deleted. Read the list again"
            )
        left_folders.difference_update(folders)
        paths = sorted({entry.path for entry in entries})
        for path in paths:
            del files[path]
        sending_index = False

        def begun() -> None:
            nonlocal sending_index
            sending_index = True

        try:
            new_index = self._send_index(
                newest, files, left_folders,
                self._usable_record(), ctl, begun,
            )
            self._cleanup_after_delete(newest.index, new_index, ctl)
        except BaseException as exc:
            if sending_index:
                exc.add_note(
                    "the files may already be gone from the vault; "
                    "read the list again"
                )
            raise
        return Report(paths, [], [], folders=folders)

    def _cleanup_after_delete(
        self, old_index: Index, new_index: Index, ctl: Control
    ) -> None:
        """Delete the objects that the new index no longer needs."""
        ctl.start_deleting()
        needed = {e.object_id for e in new_index.files.values()}
        left, reason = self._delete_objects(
            [
                e.object_id
                for e in old_index.files.values()
                if e.object_id not in needed
            ],
            ctl,
        )
        if left:
            self.warnings.append(
                f"up to {left} encrypted files of the "
                "deleted ones are left in the cloud; no list names them "
                f"any more: {reason}"
            )
            # The next change deletes the old indexes too.
            return
        self._delete_old_indexes(old_index, new_index, ctl)

    def _delete_objects(
        self, object_ids: Iterable[str], ctl: Control
    ) -> tuple[int, str]:
        """Delete objects with one call of rclone.

        Returns how many may be left, and why.
        """
        names = sorted(f"{object_id}.cvlt" for object_id in object_ids)
        deleted = 0
        reason = ""

        def on_deleted() -> None:
            nonlocal deleted
            deleted += 1
            ctl.cleaned(deleted, len(names))

        ctl.cleaned(0, len(names))
        try:
            if not ctl.clean_up_skipped:
                self.remote.delete_many(
                    "objects", names, self.folder / "work", on_deleted
                )
        except (RemoteError, OSError) as exc:
            reason = _reason(exc)
        if ctl.clean_up_skipped:
            reason = "skipped"
        return (len(names) - deleted if reason else 0), reason

    def _check_source(
        self, source: Path, stored_as: str | None, into: str | None
    ) -> tuple[os.stat_result, str]:
        """Check one source; return its status and its stored name."""
        if stored_as is not None and not isinstance(stored_as, str):
            raise ValueError("stored_as must be a string")
        try:
            source_info = os.lstat(source)
        except FileNotFoundError as exc:
            raise ValueError("source does not exist") from exc
        except OSError as exc:
            raise ValueError("source is not readable") from exc
        if stat.S_ISLNK(source_info.st_mode):
            raise ValueError("source must not be a symbolic link")
        if not (
            stat.S_ISREG(source_info.st_mode)
            or stat.S_ISDIR(source_info.st_mode)
        ):
            raise ValueError("source must be a file or a folder")
        base = source.name if stored_as is None else stored_as
        if into is not None:
            base = f"{into}/{base}"
        if any(_is_temp_name(part) for part in base.split("/")):
            raise ValueError(
                "stored name contains a temporary file name"
            )
        _validate_path(base)
        if _inside(source, self.folder):
            raise ValueError("source is inside the vault folder")
        if self.remote.local_path is not None and _inside(
            source, self.remote.local_path
        ):
            raise ValueError("source is inside the cloud target")
        return source_info, base

    def _delete_sent(self, object_ids: list[str], ctl: Control) -> None:
        """Delete the objects of an upload that did not finish."""
        names = [f"objects/{object_id}.cvlt" for object_id in object_ids]
        left, _reason_text = self._delete_all(names, ctl)
        if left:
            self.warnings.append(
                f"up to {left} encrypted files of this upload are left in "
                "the cloud; they take space but do no harm"
            )

    def _delete_all(
        self, names: list[str], ctl: Control
    ) -> tuple[int, str]:
        """Delete files in the cloud; give up after three failures.

        Returns how many may be left, and the reason of the last failure.
        """
        deleted = 0
        failures = 0
        left = 0
        reason = "skipped"
        for position, name in enumerate(names):
            ctl.cleaned(deleted, len(names))
            if ctl.clean_up_skipped or failures >= 3:
                left += len(names) - position
                break
            try:
                self.remote.delete(name)
            except RemoteError as exc:
                left += 1
                failures += 1
                reason = _reason(exc)
            else:
                deleted += 1
                failures = 0
        ctl.cleaned(deleted, len(names))
        return left, reason

    def _cleanup_after_upload(
        self,
        old_index: Index,
        new_index: Index,
        done: list[str],
        ctl: Control,
        *,
        together: bool = False,
    ) -> None:
        """Delete replaced objects and old indexes, warning on errors.

        ``together`` deletes the objects with one call of rclone.
        """
        ctl.start_deleting()
        new_objects = {e.object_id for e in new_index.files.values()}
        replaced = []
        for stored in done:
            old = old_index.files.get(stored)
            if old is not None and old.object_id not in new_objects:
                replaced.append(old.object_id)
        if together:
            left, reason = self._delete_objects(replaced, ctl)
        else:
            left, reason = self._delete_all(
                [f"objects/{object_id}.cvlt" for object_id in replaced], ctl
            )
        if left:
            self.warnings.append(
                f"failed to delete up to {left} replaced files in the "
                f"cloud; they take space but do no harm: {reason}"
            )
        if left or ctl.clean_up_skipped:
            # The next upload deletes the old indexes too.
            return
        self._delete_old_indexes(old_index, new_index, ctl)

    def _delete_old_indexes(
        self,
        old_index: Index,
        new_index: Index,
        ctl: Control,
        names: Iterable[str] | None = None,
    ) -> None:
        """Delete the indexes older than ``old_index``, with warnings.

        ``names`` are those in the cloud, if they are known already.
        """
        if ctl.clean_up_skipped:
            return
        try:
            if names is None:
                names = self.remote.names("index")
        except RemoteError as exc:
            self.warnings.append(
                f"failed to list indexes for clean-up: {_reason(exc)}"
            )
            return
        old_names = [
            f"index/{number:012d}.cvlt"
            for number in sorted(_parse_index_names(names))
            if number < new_index.generation
            and number != old_index.generation
        ]
        left, reason = self._delete_all(old_names, ctl)
        if left:
            self.warnings.append(
                f"failed to delete up to {left} old indexes: {reason}"
            )

    def _restore_locked(
        self,
        destination: Path,
        paths: list[str] | None,
        overwrite: bool,
        ctl: Control,
    ) -> Report:
        """Restore inside the lock."""
        ctl.step("reading")
        destination = _resolve(destination)
        if _inside(destination, self.folder):
            raise ValueError("destination is inside the vault folder")
        if self.remote.local_path is not None and _inside(
            destination, self.remote.local_path
        ):
            raise ValueError("destination is inside the cloud target")
        index = self._read_newest_index().index
        chosen = choose(_listing(index), paths)
        selected = chosen.files
        made: list[str] = []
        done: list[str] = []
        failed: list[tuple[str, str]] = []
        cleaned: set[Path] = set()
        work = self.folder / "work"
        protected = [self.folder]
        if self.remote.local_path is not None:
            protected.append(self.remote.local_path)
        ctl.plan(len(selected), sum(e.size for e in selected))
        remote_errors = 0
        ended: AccessEndedError | None = None
        try:
            # The deepest ones first, which make those above them too.
            above = _above(chosen.folders)
            good: set[str] = set()
            for folder in sorted(chosen.folders, key=above.__contains__):
                ctl.check()
                if folder in good:
                    continue
                try:
                    _ensure_restore_dirs(
                        destination, f"{folder}/", protected
                    )
                except OSError as exc:
                    failed.append((folder, _reason(exc)))
                    continue
                while folder and folder not in good:
                    good.add(folder)
                    folder = folder.rpartition("/")[0]
            failed.sort()
            made += [path for path in chosen.folders if path in good]
            for position, entry in enumerate(selected):
                ctl.start_file(entry.path, entry.size)
                target = destination / Path(*entry.path.split("/"))
                try:
                    ctl.step(
                        "downloading",
                        encrypted_size(
                            entry.path, entry.size, entry.mtime_ns
                        ),
                    )
                    folders = _ensure_restore_dirs(
                        destination, entry.path, protected
                    )
                    uncleaned = [f for f in folders if f not in cleaned]
                    if uncleaned:
                        _clean_stale_temps(uncleaned)
                        cleaned.update(uncleaned)
                    if not overwrite and os.path.lexists(target):
                        raise FileExistsError(f"target exists: {target}")
                    with _downloaded(
                        self.remote,
                        f"objects/{entry.object_id}.cvlt",
                        work,
                        max_encrypted_size(entry.size),
                    ) as local:
                        if file_id(local) != entry.object_id:
                            raise TamperedError(
                                "downloaded file id mismatch"
                            )
                        ctl.step("decrypting", entry.size)
                        decrypt_file(
                            local,
                            target,
                            self.master_key,
                            overwrite=overwrite,
                            expected_path=entry.path,
                            on_bytes=ctl.advance,
                        )
                except RemoteNotFoundError as exc:
                    failed.append((entry.path, _reason(exc)))
                    remote_errors = 0
                    ctl.finish_file()
                except RemoteError as exc:
                    failed.append((entry.path, _reason(exc)))
                    remote_errors += 1
                    ctl.finish_file()
                    if isinstance(exc, AccessEndedError):
                        ended = exc
                    if remote_errors >= 3:
                        for remaining in selected[position + 1:]:
                            ctl.start_file(remaining.path, remaining.size)
                            failed.append(
                                (
                                    remaining.path,
                                    "not tried after repeated errors",
                                )
                            )
                            ctl.finish_file()
                        break
                except VaultError as exc:
                    failed.append((entry.path, _reason(exc)))
                    remote_errors = 0
                    ctl.finish_file()
                except OSError as exc:
                    failed.append((entry.path, _reason(exc)))
                    remote_errors = 0
                    ctl.finish_file()
                else:
                    done.append(entry.path)
                    remote_errors = 0
                    ended = None
                    ctl.finish_file()
            ctl.commit()
        except Exception as exc:
            if not ctl.close():
                raise
            cancelled = CancelledError("cancelled")
            cancelled.report = Report(done, [], failed, folders=made)
            if isinstance(exc, CancelledError):
                raise cancelled from None
            raise cancelled from exc
        return Report(
            done, [], failed, folders=made, access_ended=ended
        )

    # -- walking ---------------------------------------------------------

    def _walk(
        self,
        source: Path,
        source_info: Any,
        base: str,
        ctl: Control,
    ) -> tuple[
        list[tuple[Path, str]],
        list[tuple[str, str]],
        list[tuple[str, str]],
    ]:
        """Walk ``source`` without following links."""
        skipped: list[tuple[str, str]] = []
        failed: list[tuple[str, str]] = []
        candidates: list[tuple[Path, str]] = []
        if stat.S_ISREG(source_info.st_mode):
            if _is_temp_name(source.name):
                skipped.append((base, "temporary file name"))
            else:
                candidates.append((source, base))
            return candidates, skipped, failed
        vault_info = _stat_or_none(self.folder)
        local_info = None
        if self.remote.local_path is not None:
            local_info = _stat_or_none(self.remote.local_path)
        try:
            root_entries = sorted(
                list(os.scandir(source)), key=lambda e: e.name
            )
        except OSError as exc:
            failed.append((base, _reason(exc)))
            return candidates, skipped, failed
        stack: list[tuple[Path, str, Iterator[Any]]] = [
            (source, base, iter(root_entries))
        ]
        while stack:
            ctl.check()
            _dir, prefix, entries = stack[-1]
            try:
                entry = next(entries)
            except StopIteration:
                stack.pop()
                continue
            stored = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                failed.append((stored, _reason(exc)))
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append((stored, "symbolic link"))
                continue
            if not (
                stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
            ):
                skipped.append((stored, "not a regular file or folder"))
                continue
            if _is_temp_name(entry.name):
                skipped.append((stored, "temporary file name"))
                continue
            if vault_info is not None and _same_identity(info, vault_info):
                skipped.append((stored, "vault folder"))
                continue
            if local_info is not None and _same_identity(info, local_info):
                skipped.append((stored, "cloud target"))
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    sub = sorted(
                        list(os.scandir(entry.path)),
                        key=lambda e: e.name,
                    )
                except OSError as exc:
                    failed.append((stored, _reason(exc)))
                    continue
                stack.append((Path(entry.path), stored, iter(sub)))
                continue
            try:
                _validate_path(stored)
            except UnsafePathError as exc:
                failed.append((stored, _reason(exc)))
                continue
            candidates.append((Path(entry.path), stored))
        return candidates, skipped, failed

    # -- newest index -----------------------------------------------------

    def _read_newest_index(
        self, *, update_state: bool = True
    ) -> _NewestIndex:
        """Return the newest readable index and unreadable numbers."""
        names = self.remote.names("index")
        found = _parse_index_names(names)
        if not found:
            raise VaultStateError("no index in the cloud")
        highest = max(found)
        first_error: BaseException | None = None
        unreadable: list[tuple[int, str | None]] = []
        work = self.folder / "work"
        for number in sorted(found, reverse=True):
            index: Index | None = None
            index_id: str | None = None
            error: BaseException | None = None
            unreadable_id: str | None = None
            try:
                with _downloaded(
                    self.remote,
                    f"index/{number:012d}.cvlt",
                    work,
                    max_encrypted_size(1024**3),
                ) as local:
                    try:
                        index, index_id = read_index(
                            local, self.master_key, work
                        )
                    except (
                        FormatError,
                        TamperedError,
                        UnsafePathError,
                    ) as exc:
                        error = exc
                        try:
                            unreadable_id = file_id(local)
                        except (FormatError, OSError):
                            unreadable_id = None
                    else:
                        if index.generation != number:
                            error = FormatError(
                                "index generation does not match "
                                "its name"
                            )
                            try:
                                unreadable_id = file_id(local)
                            except (FormatError, OSError):
                                unreadable_id = None
            except RemoteError:
                raise
            except (
                FormatError,
                TamperedError,
                UnsafePathError,
            ) as exc:
                error = exc
                unreadable_id = None
            if error is not None:
                if first_error is None:
                    first_error = error
                unreadable.append((number, unreadable_id))
                self.warnings.append(
                    f"unreadable index {number:012d}: {_reason(error)}"
                )
                continue
            if index is None or index_id is None:
                raise VaultStateError("no readable index in the cloud")
            if index.vault_id != self.vault_id:
                raise TamperedError("index belongs to another vault")
            if update_state:
                state = _read_state(self.folder / "state.json")
                if index.generation < state["generation"] or (
                    index.generation == state["generation"]
                    and index_id != state["index_id"]
                ):
                    raise TamperedError(
                        "the cloud holds an older or different version "
                        "of the vault"
                    )
                if index.generation > state["generation"] and (
                    state["generation"],
                    state["index_id"],
                ) not in index.history:
                    raise TamperedError(
                        "the newest version in the cloud does not "
                        "build on the one this computer knows, so "
                        "files uploaded from here may be missing (or "
                        "it was not used for more than 1000 uploads); "
                        "open the vault with its recovery code in a new "
                        "vault folder (init --recover), then upload them "
                        "again"
                    )
                _write_state(
                    self.folder,
                    index.generation,
                    index_id,
                    [
                        pair
                        for pair in state["unfinished"]
                        if pair[0] > index.generation
                    ],
                )
            return _NewestIndex(
                index=index,
                index_id=index_id,
                highest=highest,
                unreadable=tuple(unreadable),
                names=tuple(names),
            )
        if first_error is not None:
            raise first_error
        raise VaultStateError("no readable index in the cloud")

    def _broken_paths(
        self, index: Index, sizes: dict[str, int] | None = None
    ) -> dict[str, str]:
        """Return ``{stored path: reason}`` for broken objects, sorted.

        ``sizes`` are those of the objects, if they are known already.
        """
        if sizes is None:
            sizes = self.remote.sizes("objects")
        broken: dict[str, str] = {}
        for entry in sorted(index.files.values(), key=lambda e: e.path):
            name = f"{entry.object_id}.cvlt"
            if name not in sizes:
                broken[entry.path] = "missing in the cloud"
            elif sizes[name] != encrypted_size(
                entry.path, entry.size, entry.mtime_ns
            ):
                broken[entry.path] = "wrong size in the cloud"
        return broken

    def _warn_broken_objects(self, index: Index) -> None:
        """Warn about stored files whose object is missing or wrong."""
        for path, reason in self._broken_paths(index).items():
            self.warnings.append(f"{reason}: {path}")

    def _add_broken_warnings(
        self, broken_paths: dict[str, str], done: list[str]
    ) -> None:
        """Add broken-object warnings for paths not sent in this run."""
        sent = set(done)
        for path, reason in broken_paths.items():
            if path not in sent:
                self.warnings.append(f"{reason}: {path}")


def _parents(path: str) -> list[str]:
    """Return the folders above ``path``, the highest first."""
    return [
        path[:position]
        for position, char in enumerate(path)
        if char == "/"
    ]


def _above(paths: Iterable[str]) -> set[str]:
    """Return all folders above ``paths``, also fast for deep ones."""
    above: set[str] = set()
    for path in paths:
        while (path := path.rpartition("/")[0]) and path not in above:
            above.add(path)
    return above


def _all_folders(index: Index) -> set[str]:
    """Return every folder, created or only above something."""
    return _above((*index.files, *index.folders)).union(index.folders)


def _clash(
    path: str, files: Collection[str], folders: Collection[str]
) -> str | None:
    """Return what is in the way of a file at ``path``, if anything."""
    for parent in _parents(path):
        if parent in files:
            return parent
    if path not in folders:
        return None
    below = path + "/"
    return min((p for p in files if p.startswith(below)), default=below)


def _check_import_path(path: str) -> None:
    """Refuse a path that could not be restored."""
    check_folder_path(path)
    if len(os.fsencode(path)) > _IMPORT_PATH_MAX:
        raise ValueError("the path is too long")


def _new_folders(
    folders: Iterable[str], known: set[str], files: set[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Return the folders to create, and why others cannot be."""
    new: list[str] = []
    skipped: list[tuple[str, str]] = []
    for path in sorted(set(folders) - known):
        try:
            _check_import_path(path)
        except (ValueError, UnsafePathError) as exc:
            skipped.append((path, _reason(exc)))
            continue
        if files.isdisjoint((*_parents(path), path)):
            new.append(path)
        else:
            skipped.append((path, "a file has this name"))
    return new, skipped


def _is_imported(file: "CloudFile", entry: IndexEntry) -> bool:
    """Return whether the vault has this file of the cloud already."""
    if file.mtime_ns == 0:
        return file.size == entry.size
    return (
        file.size in (-1, entry.size)
        and abs(file.mtime_ns - entry.mtime_ns) < 1_000_000_000
    )


def _has_space(work: Path, size: int) -> bool:
    """Return whether ``size`` more bytes fit on the disk of ``work``."""
    return shutil.disk_usage(work).free >= size + _SPARE_BYTES


def _new_job(
    position: int, file: "CloudFile | _LocalFile", step: str
) -> _Job:
    """Return the job for one file, ready for its thread."""

    def report(progress: Progress) -> None:
        """Keep the newest progress for the thread of the operation."""
        job.latest = progress

    job = _Job(position, file, Control(report))
    size = max(file.size, 0)
    job.control.begin()
    job.control.plan(1, size)
    job.control.start_file(file.path, size)
    job.control.step(step, size)
    return job


def _needed_space(size: int) -> int:
    """Return the space for the readable and the encrypted copy."""
    size = max(size, 0)
    return size + max_encrypted_size(size)


def _must_wait(
    file: "CloudFile | _LocalFile",
    under_way: "Sequence[CloudFile | _LocalFile]",
    work: Path,
    needed: Callable[[int], int] = _needed_space,
    most: int | None = None,
) -> bool:
    """Return whether ``file`` cannot be handled together with these.

    ``needed`` tells the space in ``work`` for a file of a size, ``most``
    how many files may be handled together.
    """
    paths = [other.path for other in under_way]
    sizes = [
        _CONVERTED_BYTES if one.converted else one.size
        for one in (file, *under_way)
    ]
    return (
        len(under_way) >= (most or _FILES_AT_ONCE)
        # A size that the cloud does not tell can be big.
        or any(size < 0 for size in sizes)
        or sum(sizes) > _BYTES_AT_ONCE
        # Only if the other one fails, this one can be stored.
        or _clash(file.path, paths, _above(paths)) is not None
        or not _has_space(work, sum(map(needed, sizes)))
    )


def _import_problem(
    file: "CloudFile",
    twice: bool,
    broken: Collection[str],
    files: Collection[str],
    folders: Collection[str],
    work: Path,
) -> str | None:
    """Return why a file of the cloud cannot be put into the vault."""
    if twice:
        return "the cloud has two files with this name"
    if file.path in broken:
        return (
            "its copy in the vault is damaged; delete it there and import "
            "again"
        )
    if file.path in files:
        return "the vault already has another file with this name"
    try:
        _check_import_path(file.path)
    except (ValueError, UnsafePathError) as exc:
        return _reason(exc)
    other = _clash(file.path, files, folders)
    if other is not None:
        return f'the vault already has "{other}" there; rename one of them'
    # For a moment the readable and the encrypted copy are both there.
    if not _has_space(work, _needed_space(file.size)):
        return _NO_SPACE
    return None


def _listing(index: Index) -> Listing:
    """Return what ``index`` holds."""
    return Listing(
        sorted(index.files.values(), key=lambda e: e.path),
        sorted(index.folders),
    )


def check_folder_path(path: str) -> None:
    """Refuse a path that cannot be a folder of a vault."""
    _validate_path(path)
    parts = path.split("/")
    if any(_is_temp_name(part) for part in parts):
        raise ValueError("the name looks like a temporary file")
    if any(len(os.fsencode(part)) > _NAME_MAX for part in parts):
        # Nothing in it could be restored.
        raise ValueError("the name is too long")


def choose(listing: Listing, paths: list[str] | None) -> Listing:
    """Return what is in ``paths``, which are files or folders."""
    if paths is None:
        return listing
    if not paths:
        raise ValueError("no path given")
    wanted = {p[:-1] if p.endswith("/") else p for p in paths}
    found: set[str] = set()

    def is_chosen(path: str) -> bool:
        """Return whether ``path`` or a folder above it is wanted."""
        matching = wanted.intersection((path, *_parents(path)))
        found.update(matching)
        return bool(matching)

    result = Listing(
        [entry for entry in listing.files if is_chosen(entry.path)],
        [path for path in listing.folders if is_chosen(path)],
    )
    if found != wanted:
        raise ValueError("no such path in the vault")
    return result


def select(
    entries: Iterable[IndexEntry], paths: list[str] | None
) -> list[IndexEntry]:
    """Return those that are in ``paths``, files or folders, sorted."""
    files = sorted(entries, key=lambda e: e.path)
    return choose(Listing(files, []), paths).files


@contextlib.contextmanager
def _controlled(
    target: Remote, control: Control | None
) -> Iterator[Control]:
    """Let ``control`` report and cancel an operation without a vault."""
    ctl = control if control is not None else Control()
    ctl.begin()
    target.control = control
    try:
        with (
            contextlib.nullcontext() if control is None
            else target.connected()
        ):
            yield ctl
    except CancelledError:
        raise
    except Exception as exc:
        if ctl.close():
            raise CancelledError("cancelled") from exc
        raise
    finally:
        target.control = None
        ctl.end()


def _is_old_vault(folder: Path) -> bool:
    """Tell if ``folder`` is a vault; other programs use this name too."""
    for name, kind in (
        ("vault.key", "cloudvault-key"),
        ("config.json", "cloudvault-config"),
    ):
        path = folder / name
        try:
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as file:
                document = json.loads(file.read(64 * 1024))
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(document, dict) and document.get("format") == kind:
            return True
    return False


def usual_folder() -> Path:
    """Return the vault folder that is used without another choice.

    The program had the name CloudVault before; a vault from that time
    stays where it is.
    """
    base = Path.home() / ".local/share"
    new, old = base / "noxkeep", base / "cloudvault"
    if any(
        os.path.lexists(new / name) for name in ("config.json", "vault.key")
    ):
        return new
    return old if _is_old_vault(old) else new


def create_vault(
    folder: Path,
    remote: str,
    passphrase: str,
    *,
    params: KdfParams = KdfParams(),
    control: Control | None = None,
) -> str:
    """Create a new vault; return its recovery code."""
    _passphrase_for_creation(passphrase)
    target = Remote(remote)
    folder = _resolve(folder)
    with _controlled(target, control) as ctl:
        key = _create_locked(folder, target, passphrase, params, ctl)
    return to_recovery_code(key)


def _create_locked(
    folder: Path,
    target: Remote,
    passphrase: str,
    params: KdfParams,
    ctl: Control,
) -> bytes:
    """Create the vault; return its master key."""
    ctl.step("reading")
    _check_overlap(folder, target)
    existed = _check_new_folder(folder)
    if not target.is_empty():
        raise VaultStateError("the cloud target is not empty")
    made: list[Path] = []
    sending_index = False
    try:
        _make_folder_tree(folder, made, existed=existed)
        _check_folder_empty(folder)
        key = create_key_file(
            folder / "vault.key", passphrase, params=params
        )
        made.append(folder / "vault.key")
        _write_config(folder, target.target, vault_id(key))
        made.append(folder / "config.json")
        os.mkdir(folder / "work", 0o700)
        work = folder / "work"
        made.append(work)
        local_index = work / "000000000001.cvlt"
        index_id = write_index(
            Index(vault_id=vault_id(key), generation=1, files={}),
            local_index,
            key,
            work,
        )
        made.append(local_index)
        if not target.is_empty():
            raise VaultStateError("the cloud target is not empty")
        ctl.step("sending")
        sending_index = True
        target.upload(local_index, "index/000000000001.cvlt")
        _verify_uploaded(
            target,
            "index/000000000001.cvlt",
            local_index,
            work,
            max_encrypted_size(1024**3),
        )
        ctl.commit()
        ctl.step("finishing")
        try:
            os.unlink(local_index)
        except OSError:
            pass
        _write_state(folder, 1, index_id, [])
        made.append(folder / "state.json")
    except BaseException as first:
        try:
            ctl.clean_up()
        finally:
            _remove_made(made, folder / "work")
            if sending_index:
                _delete_first_index(target, first)
        raise
    return key


def _delete_first_index(target: Remote, first: BaseException) -> None:
    """Delete the index of a vault that was not finished.

    If that fails, tell the user which file to delete.
    """
    advice = (
        "delete index/000000000001.cvlt in the cloud target before you "
        "try again"
    )
    try:
        target.delete("index/000000000001.cvlt")
    except Exception:
        if isinstance(first, Exception) and not isinstance(
            first, CancelledError
        ):
            reason = str(first) or first.__class__.__name__
            raise VaultStateError(f"{reason}; {advice}") from first
        first.add_note(advice)


def recover_vault(
    folder: Path,
    remote: str,
    recovery_code: str,
    passphrase: str,
    *,
    params: KdfParams = KdfParams(),
    control: Control | None = None,
) -> list[str]:
    """Recover a vault from a recovery code; return warnings."""
    key = from_recovery_code(recovery_code)
    _passphrase_for_creation(passphrase)
    target = Remote(remote)
    folder = _resolve(folder)
    with _controlled(target, control) as ctl:
        return _recover_locked(
            folder, target, key, passphrase, params, ctl
        )


def _recover_locked(
    folder: Path,
    target: Remote,
    key: bytes,
    passphrase: str,
    params: KdfParams,
    ctl: Control,
) -> list[str]:
    """Read the newest index, then make the vault folder."""
    ctl.step("reading")
    _check_overlap(folder, target)
    existed = _check_new_folder(folder)
    temp_dir = tempfile.mkdtemp(prefix="noxkeep-recover-")
    warnings: list[str] = []
    try:
        os.mkdir(Path(temp_dir) / "work", 0o700)
        helper = Vault(Path(temp_dir), target, key)
        try:
            newest = helper._read_newest_index(update_state=False)
        except TamperedError as exc:
            noted = TamperedError(
                "the recovery code does not belong to this vault, "
                "or the data was changed"
            )
            for warning in helper.warnings:
                noted.add_note(warning)
            raise noted from exc
        except BaseException as exc:
            for warning in helper.warnings:
                exc.add_note(warning)
            raise
        index = newest.index
        index_id = newest.index_id
        warnings = list(helper.warnings)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    ctl.commit()
    ctl.step("finishing")
    made: list[Path] = []
    try:
        _make_folder_tree(folder, made, existed=existed)
        _check_folder_empty(folder)
        create_key_file(
            folder / "vault.key",
            passphrase,
            master_key=key,
            params=params,
        )
        made.append(folder / "vault.key")
        _write_config(folder, target.target, vault_id(key))
        made.append(folder / "config.json")
        os.mkdir(folder / "work", 0o700)
        work = folder / "work"
        made.append(work)
        _write_state(folder, index.generation, index_id, [])
        made.append(folder / "state.json")
    except BaseException:
        _remove_made(made, folder / "work")
        raise
    return warnings


def open_vault(folder: Path, passphrase: str) -> Vault:
    """Open an existing vault."""
    folder = _resolve(folder)
    config = _read_config(folder / "config.json")
    try:
        key = load_key_file(folder / "vault.key", passphrase)
    except OSError as exc:
        raise VaultStateError("cannot read the key file") from exc
    if config["vault_id"] != vault_id(key):
        raise VaultStateError("config does not match the key file")
    try:
        target = Remote(config["remote"])
    except ValueError as exc:
        raise VaultStateError("invalid remote in config") from exc
    return Vault(folder, target, key, vault_id_value=config["vault_id"])


# -- JSON files ----------------------------------------------------------


def _write_json_file(path: Path, document: dict[str, Any]) -> None:
    """Write ``document`` as JSON to ``path`` atomically."""
    data = json.dumps(
        document, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    fd: int | None = None
    tmp_name: str | None = None
    try:
        with hold_interrupts():
            fd, tmp_name = tempfile.mkstemp(
                prefix=TEMP_PREFIX, dir=os.path.realpath(path.parent)
            )
        write_all(fd, data)
        fd_to_finish = fd
        fd = None
        finish_temp_file(fd_to_finish, tmp_name, path, overwrite=True)
        tmp_name = None
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _write_config(
    folder: Path, remote: str, vault_id_value: str
) -> None:
    """Write ``config.json`` in ``folder``."""
    _write_json_file(
        folder / "config.json",
        {
            "format": "cloudvault-config",
            "remote": remote,
            "vault_id": vault_id_value,
            "version": 1,
        },
    )


def _write_state(
    folder: Path, generation: int, index_id: str, unfinished: list[Any]
) -> None:
    """Write ``state.json`` in ``folder`` without lowering the generation."""
    if not _is_int(generation) or not 1 <= generation <= _GENERATION_MAX:
        raise VaultStateError("invalid state")
    if not _is_lower_hex32(index_id):
        raise VaultStateError("invalid state")
    if not _is_valid_unfinished(unfinished):
        raise VaultStateError("invalid state")
    state_path = folder / "state.json"
    if os.path.lexists(state_path):
        existing = _read_state(state_path)
        if existing["generation"] > generation:
            raise VaultStateError(
                "state.json already has a higher generation"
            )
    _write_json_file(
        state_path,
        {
            "format": "cloudvault-state",
            "generation": generation,
            "index_id": index_id,
            "unfinished": [
                [gen, oid]
                for gen, oid in sorted(
                    {(pair[0], pair[1]) for pair in unfinished}
                )
            ],
            "version": 1,
        },
    )


def _is_valid_unfinished(value: Any) -> bool:
    """Return whether ``value`` is a valid ``unfinished`` list."""
    if not isinstance(value, list) or len(value) > 1000:
        return False
    seen: set[tuple[int, str]] = set()
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return False
        number, index_id = pair
        if not _is_int(number) or not 1 <= number <= _GENERATION_MAX:
            return False
        if not _is_lower_hex32(index_id):
            return False
        if (number, index_id) in seen:
            return False
        seen.add((number, index_id))
    return True


def _read_json_file(path: Path, max_size: int = _MAX_JSON_SIZE) -> Any:
    """Read a small JSON file, raising ``VaultStateError`` on any problem."""
    try:
        fd = open_regular(path, VaultStateError)
    except OSError as exc:
        raise VaultStateError(f"cannot read {path.name}") from exc
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(8192, max_size + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_size:
                raise VaultStateError(f"{path.name} is too large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return json.loads(
            b"".join(chunks), object_pairs_hook=_reject_duplicates
        )
    except VaultStateError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise VaultStateError(f"invalid {path.name}") from exc


def _read_config(path: Path) -> dict[str, Any]:
    """Read and validate ``config.json``."""
    document = _read_json_file(path)
    if not isinstance(document, dict) or set(document) != {
        "format",
        "remote",
        "vault_id",
        "version",
    }:
        raise VaultStateError("invalid config")
    if (
        document["format"] != "cloudvault-config"
        or not _is_int(document["version"])
        or document["version"] != 1
        or not isinstance(document["remote"], str)
        or not _is_lower_hex32(document["vault_id"])
    ):
        raise VaultStateError("invalid config")
    return document


def vault_target(folder: Path) -> str | None:
    """Return the cloud target of a vault, or None if it is not readable.

    This needs no passphrase, so nobody has checked the answer yet: it is
    only good for showing it.
    """
    try:
        return _read_config(Path(folder) / "config.json")["remote"]
    except (VaultError, OSError):
        return None


def _read_state(path: Path) -> dict[str, Any]:
    """Read and validate ``state.json``."""
    if not os.path.lexists(path):
        raise VaultStateError(
            "state.json is missing in the vault folder. If you have the "
            "recovery code, open the vault with it in a new vault folder. "
            "If making the vault was interrupted before you saw the code, "
            "no file was uploaded yet: make a new vault in another vault "
            "folder and in an empty place in the cloud"
        )
    document = _read_json_file(path)
    if not isinstance(document, dict) or set(document) != {
        "format",
        "generation",
        "index_id",
        "unfinished",
        "version",
    }:
        raise VaultStateError("invalid state")
    if (
        document["format"] != "cloudvault-state"
        or not _is_int(document["version"])
        or document["version"] != 1
        or not _is_int(document["generation"])
        or not 1 <= document["generation"] <= _GENERATION_MAX
        or not _is_lower_hex32(document["index_id"])
        or not _is_valid_unfinished(document["unfinished"])
    ):
        raise VaultStateError("invalid state")
    return document


def _read_record(path: Path) -> dict[str, tuple[int, int, int, int]]:
    """Read and validate ``uploaded.json``, or ``{}`` if it is missing."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise VaultStateError("cannot read uploaded.json") from exc
    document = _read_json_file(path, _MAX_RECORD_SIZE)
    if not isinstance(document, dict) or set(document) != {
        "files",
        "format",
        "version",
    }:
        raise VaultStateError("invalid record of uploaded files")
    if (
        document["format"] != "cloudvault-uploaded"
        or not _is_int(document["version"])
        or document["version"] != 1
        or not isinstance(document["files"], list)
    ):
        raise VaultStateError("invalid record of uploaded files")
    result: dict[str, tuple[int, int, int, int]] = {}
    for row in document["files"]:
        if not isinstance(row, list) or len(row) != 5:
            raise VaultStateError("invalid record of uploaded files")
        object_id, ino, size, mtime_ns, ctime_ns = row
        if (
            not _is_lower_hex32(object_id)
            or object_id in result
            or not _is_int(ino)
            or not _is_int(size)
            or ino < 0
            or size < 0
            or not _is_int(mtime_ns)
            or not _is_int(ctime_ns)
        ):
            raise VaultStateError("invalid record of uploaded files")
        result[object_id] = (ino, size, mtime_ns, ctime_ns)
    return result


def _write_record(
    path: Path, rows: dict[str, tuple[int, int, int, int]]
) -> None:
    """Write ``uploaded.json`` atomically, sorted by object id."""
    _write_json_file(
        path,
        {
            "files": [
                [object_id, *rows[object_id]] for object_id in sorted(rows)
            ],
            "format": "cloudvault-uploaded",
            "version": 1,
        },
    )


def _record_row(
    info: os.stat_result | None, started_ns: int
) -> tuple[int, int, int, int] | None:
    """Return a record row for ``info``, or ``None`` if unreliable."""
    if info is None:
        return None
    if info.st_ctime_ns % _COARSE_CTIME_NS == 0:
        return None
    if started_ns - info.st_ctime_ns < _MIN_CTIME_AGE_NS:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _is_unchanged(
    source: Path,
    entry: IndexEntry | None,
    missing: set[str],
    record: dict[str, tuple[int, int, int, int]],
) -> bool:
    """Return whether ``source`` matches its index entry and record."""
    if entry is None or entry.path in missing:
        return False
    row = record.get(entry.object_id)
    if row is None:
        return False
    try:
        info = os.lstat(source)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != row:
        return False
    return entry.size == info.st_size and entry.mtime_ns == info.st_mtime_ns


def _split_reliable(
    candidates: list[tuple[Path, str]], ctl: Control
) -> tuple[list[tuple[Path, str]], list[tuple[str, str]]]:
    """Take out files that would be sent again by every upload."""
    known: dict[int, bool] = {}
    kept: list[tuple[Path, str]] = []
    skipped: list[tuple[str, str]] = []
    for source, stored in candidates:
        ctl.check()
        try:
            device = os.lstat(source).st_dev
        except OSError:
            # The upload itself tells why.
            kept.append((source, stored))
            continue
        if device not in known:
            known[device] = is_reliable(source.parent)
        if known[device]:
            kept.append((source, stored))
        else:
            skipped.append((stored, "changes cannot be recognised there"))
    return kept, skipped


def _check_changes(
    candidates: list[tuple[Path, str]],
    index: Index,
    missing: set[str],
    record: dict[str, tuple[int, int, int, int]],
    ctl: Control,
) -> None:
    """Raise if so many files changed that they may be damaged."""
    changed = 0
    known = 0
    for source, stored in candidates:
        ctl.check()
        entry = index.files.get(stored)
        if entry is None or stored in missing:
            continue
        info = _lstat_or_none(source)
        if info is None:
            continue  # Deleted in the meantime.
        known += 1
        if _is_unchanged(source, entry, missing, record):
            continue
        if entry.object_id not in record:
            # Not known here, for example on a new computer.
            if (info.st_size, info.st_mtime_ns) == (
                entry.size, entry.mtime_ns
            ):
                continue
        changed += 1
    if changed >= _MANY_LEAST and (
        changed * _MANY_SHARE >= known or changed >= _MANY_ALWAYS
    ):
        raise ManyChangesError(changed, known)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict, rejecting duplicate JSON object fields."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VaultStateError("duplicate field in JSON file")
        result[key] = value
    return result


# -- downloads and comparison --------------------------------------------


@contextlib.contextmanager
def _downloaded(
    remote: Remote, name: str, work: Path, max_size: int
) -> Iterator[Path]:
    """Download ``name`` to a fresh name in ``work``, then remove it."""
    while True:
        candidate = work / f"dl-{os.urandom(8).hex()}.cvlt"
        if not os.path.lexists(candidate):
            break
    remote.download(name, candidate, max_size)
    try:
        yield candidate
    finally:
        try:
            os.unlink(candidate)
        except OSError:
            pass


def _verify_uploaded(
    remote: Remote, name: str, local: Path, work: Path, max_size: int
) -> None:
    """Download ``name`` again and compare it byte for byte."""
    with _downloaded(remote, name, work, max_size) as downloaded:
        if not _same_bytes(local, downloaded):
            raise RemoteError("uploaded file does not match local file")


def _same_bytes(first: Path, second: Path) -> bool:
    """Return whether two regular files have identical bytes."""
    try:
        fd1 = open_regular(first, RemoteError)
    except OSError:
        return False
    try:
        fd2 = open_regular(second, RemoteError)
    except OSError:
        try:
            os.close(fd1)
        except OSError:
            pass
        return False
    try:
        while True:
            a = os.read(fd1, 65536)
            b = os.read(fd2, 65536)
            if a != b:
                return False
            if not a:
                return True
    finally:
        os.close(fd1)
        os.close(fd2)


# -- restore folder helpers -----------------------------------------------


def _make_destination(destination: Path) -> None:
    """Create ``destination`` and missing parents, each with mode 0700."""
    current = Path(destination.anchor)
    for part in destination.parts[1:]:
        current = current / part
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            try:
                info = os.stat(current)
            except OSError:
                raise NotADirectoryError(f"not a folder: {current}")
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(f"not a folder: {current}")


def _ensure_restore_dirs(
    destination: Path,
    stored_path: str,
    protected: list[Path] | tuple[Path, ...] = (),
) -> list[Path]:
    """Create missing folders below ``destination`` with mode 0700."""
    protected_infos = [
        info for info in (_stat_or_none(p) for p in protected) if info
    ]
    # A path that ends with "/" is itself a folder.
    folders: list[Path] = []
    try:
        info = os.stat(destination)
    except FileNotFoundError:
        if os.path.lexists(destination):
            raise NotADirectoryError(f"not a folder: {destination}")
        _make_destination(destination)
        info = os.stat(destination)
    except OSError:
        raise
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(f"not a folder: {destination}")
    if any(_same_identity(info, other) for other in protected_infos):
        raise PermissionError(
            errno.EACCES, "the folder belongs to the vault"
        )
    folders.append(destination)
    current = destination
    for part in stored_path.split("/")[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current, 0o700)
        except OSError:
            raise
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(f"not a folder: {current}")
            if any(
                _same_identity(info, other) for other in protected_infos
            ):
                raise PermissionError(
                    errno.EACCES, "the folder belongs to the vault"
                )
        folders.append(current)
    return folders


def _clean_stale_temps(folders: list[Path]) -> None:
    """Remove old temporary files from ``folders``."""
    now = time.time_ns()
    for folder in folders:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if not _is_temp_name(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and (
                now - info.st_ctime_ns > _DAY_NS
            ):
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass


# -- small helpers --------------------------------------------------------


def _check_new_folder(folder: Path) -> bool:
    """Return whether ``folder`` existed; raise if not missing or empty."""
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise VaultStateError("vault folder exists and is not a folder")
    if list(os.scandir(folder)):
        raise VaultStateError("vault folder already exists and is not empty")
    return True


def _check_folder_empty(folder: Path) -> None:
    """Raise ``VaultStateError`` unless ``folder`` is empty."""
    if list(os.scandir(folder)):
        raise VaultStateError("vault folder already exists and is not empty")


def _make_folder_tree(
    folder: Path, made: list[Path], *, existed: bool
) -> None:
    """Create ``folder`` and missing parents, each with mode 0700.

    Newly created folders are appended to ``made`` in order; a
    ``FileExistsError`` for a parent that is a folder is fine.
    """
    current = Path(folder.anchor)
    for part in folder.parts[1:]:
        current = current / part
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            try:
                info = os.stat(current)
            except OSError:
                raise VaultStateError(
                    "vault folder exists and is not a folder"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise VaultStateError(
                    "vault folder exists and is not a folder"
                )
        else:
            made.append(current)
    if existed:
        os.chmod(folder, 0o700)


def _remove_made(made: list[Path], work: Path) -> None:
    """Remove only the files and folders in ``made``, in reverse order."""
    for path in reversed(made):
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            if path == work:
                try:
                    for entry in list(os.scandir(path)):
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path, ignore_errors=True)
                        else:
                            try:
                                os.unlink(entry.path)
                            except OSError:
                                pass
                except OSError:
                    pass
            try:
                os.rmdir(path)
            except OSError:
                pass
        else:
            try:
                os.unlink(path)
            except OSError:
                pass


def _check_overlap(folder: Path, target: Remote) -> None:
    """Raise ``ValueError`` if folder and a local target overlap."""
    if target.local_path is None:
        return
    if _inside(folder, target.local_path) or _inside(
        target.local_path, folder
    ):
        raise ValueError(
            "vault folder and cloud target must not overlap"
        )


def _inside(path: Path, root: Path) -> bool:
    """Return whether ``path`` is ``root`` or below it."""
    root_real = os.path.realpath(root)
    path_real = os.path.realpath(path)
    root_parts = Path(root_real).parts
    path_parts = Path(path_real).parts
    if len(path_parts) >= len(root_parts) and (
        path_parts[: len(root_parts)] == root_parts
    ):
        return True
    root_info = _stat_or_none(root)
    if root_info is None:
        return False
    current = path_real
    while True:
        try:
            info = os.stat(current)
        except OSError:
            pass
        else:
            if _same_identity(info, root_info):
                return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _parse_index_names(names: list[str]) -> dict[int, str]:
    """Return ``{number: name}`` for valid index names."""
    found: dict[int, str] = {}
    for name in names:
        match = _INDEX_RE.fullmatch(name)
        if match:
            found[int(match.group(1))] = name
    return found


def _is_temp_name(name: str) -> bool:
    """Return whether ``name`` matches the temporary file pattern."""
    return (
        name.startswith(TEMP_PREFIX)
        and len(name) == len(TEMP_PREFIX) + 8
        and _TEMP_CHARS.issuperset(name[len(TEMP_PREFIX):])
    )


def _stat_or_none(path: Path) -> Any:
    """Return ``os.stat(path)``, or ``None`` if it cannot be statted."""
    try:
        return os.stat(path)
    except OSError:
        return None


def _lstat_or_none(path: Path) -> Any:
    """Return ``os.lstat(path)``, or ``None`` if that does not work."""
    try:
        return os.lstat(path)
    except OSError:
        return None


def _same_identity(first: Any, second: Any) -> bool:
    """Return whether two stat results are the same file."""
    return first.st_dev == second.st_dev and first.st_ino == second.st_ino


def _is_int(value: Any) -> bool:
    """Return whether ``value`` is an int but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_lower_hex32(value: Any) -> bool:
    """Return whether ``value`` is 32 lower-case hex digits."""
    return (
        isinstance(value, str)
        and len(value) == 32
        and _HEX_DIGITS.issuperset(value)
    )


def _reason(exc: BaseException) -> str:
    """Return a short reason for ``exc`` for reports and warnings."""
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    text = str(exc)
    return text if text else exc.__class__.__name__
