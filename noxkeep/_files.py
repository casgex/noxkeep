"""Shared low-level file helpers for Noxkeep."""

import contextlib
import errno
import os
import signal
import stat
from pathlib import Path

from noxkeep.errors import KeyFileError

TEMP_PREFIX = ".cloudvault-tmp-"
# An import leaves this much of the disk free.
_SPARE_BYTES = 100 * 1024**2
_NO_SPACE = "not enough free space on this computer"

_UTIME_IGNORED_ERRNOS = frozenset(
    {errno.EPERM, errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}
)

_UNSUPPORTED_ERRNOS = frozenset({errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP})
_NO_HARDLINK_ERRNOS = frozenset(
    {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK}
)


@contextlib.contextmanager
def hold_interrupts():
    """Block SIGINT, SIGTERM and SIGHUP for the body, restoring the old
    mask on exit."""
    held = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(
            signal.SIG_BLOCK,
            {signal.SIGINT, signal.SIGTERM, signal.SIGHUP},
        )
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)


def open_regular(path, error):
    """Open ``path`` read-only, rejecting links and non-regular files.

    ``error`` is the exception class raised for ELOOP, ENXIO and
    non-regular files. Other ``OSError`` exceptions (including
    ``FileNotFoundError``) pass through. The descriptor is closed
    exactly once if it cannot be returned.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            message = (
                "invalid key file"
                if error is KeyFileError
                else "source must be a regular file"
            )
            raise error(message) from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            message = (
                "invalid key file"
                if error is KeyFileError
                else "source must be a regular file"
            )
            raise error(message)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_all(fd: int, data: bytes) -> None:
    """Write all of ``data`` to ``fd``."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def finish_temp_file(fd, tmp_name, target, overwrite=True, mtime_ns=None):
    """Finish a temporary file by giving it its final name.

    Takes ownership of ``fd``: it is closed exactly once, and on
    failure the temporary file is removed. If ``mtime_ns`` is given,
    the time is set on the open descriptor before the file is synced.
    The file is then synced, the folder is synced (unsupported
    filesystems ignored), the file is replaced or linked into place,
    and the folder is synced again, ignoring errors from that last
    sync.
    """
    tmp_name = Path(tmp_name)
    target = Path(target)
    succeeded = False
    try:
        try:
            if mtime_ns is not None:
                try:
                    os.utime(fd, ns=(mtime_ns, mtime_ns))
                except OSError as exc:
                    if exc.errno not in _UTIME_IGNORED_ERRNOS:
                        raise
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(target.parent, ignore_unsupported=True)
        if overwrite:
            os.replace(tmp_name, target)
        else:
            try:
                os.link(tmp_name, target)
            except OSError as exc:
                if exc.errno not in _NO_HARDLINK_ERRNOS:
                    raise
                with hold_interrupts():
                    _reserve_and_replace(tmp_name, target)
            else:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        succeeded = True
    except BaseException:
        if not succeeded:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise
    _fsync_directory(target.parent, ignore_all=True)


def _reserve_and_replace(tmp_name: Path, target: Path) -> None:
    """Replace ``target`` after reserving it with ``O_EXCL``."""
    reserved = False
    reserved_dev = None
    reserved_ino = None
    try:
        reserved_fd = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        reserved = True
        try:
            reserved_info = os.fstat(reserved_fd)
            reserved_dev = reserved_info.st_dev
            reserved_ino = reserved_info.st_ino
        finally:
            os.close(reserved_fd)
        os.replace(tmp_name, target)
    except BaseException:
        if reserved and reserved_dev is not None:
            try:
                current = os.lstat(target)
                if (
                    current.st_dev == reserved_dev
                    and current.st_ino == reserved_ino
                ):
                    os.unlink(target)
            except OSError:
                pass
        raise


def _fsync_directory(directory, *, ignore_unsupported=False, ignore_all=False):
    """Fsync ``directory`` so a name change in it is durable."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if ignore_all or (
            ignore_unsupported and exc.errno in _UNSUPPORTED_ERRNOS
        ):
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if ignore_all or (
            ignore_unsupported and exc.errno in _UNSUPPORTED_ERRNOS
        ):
            return
        raise
    finally:
        os.close(fd)
