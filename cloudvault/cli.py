"""Command-line interface for CloudVault."""

import argparse
import contextlib
import datetime
import getpass
import os
import signal
import sys
import threading
from pathlib import Path

from cloudvault.errors import VaultError
from cloudvault.vault import create_vault, open_vault, recover_vault


class _SignalStop(BaseException):
    """Raised when SIGTERM or SIGHUP arrives while a command runs."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = int(signum)


def _signal_handler(signum: int, frame: object) -> None:
    """Turn SIGTERM and SIGHUP into a ``_SignalStop`` exception."""
    raise _SignalStop(signum)


@contextlib.contextmanager
def _install_signal_handlers():
    """Install the signal handler while a command runs, then restore."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous: dict[int, object] = {}
    installed: list[int] = []
    try:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            try:
                current = signal.getsignal(signum)
            except (ValueError, OSError):
                continue
            if current == signal.SIG_IGN:
                continue
            previous[signum] = current
            try:
                signal.signal(signum, _signal_handler)
            except (ValueError, OSError):
                continue
            installed.append(signum)
        yield
    finally:
        for signum in reversed(installed):
            try:
                signal.signal(signum, previous[signum])
            except (ValueError, OSError):
                pass


def _escape_text(text: str) -> str:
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


def _write_line(stream: object, text: str) -> None:
    """Write one line to ``stream``, tolerating its encoding."""
    line = text + "\n"
    try:
        stream.write(line)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        data = line.encode(encoding, errors="backslashreplace")
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(data)
        else:
            stream.write(data.decode("ascii"))
    stream.flush()


def _silence_stdout() -> None:
    """Redirect stdout to ``/dev/null`` so shutdown cannot fail on it."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, sys.stdout.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError):
        pass


def _print_notes(exc: BaseException) -> None:
    """Print the notes of ``exc`` as warnings on stderr."""
    for note in getattr(exc, "__notes__", []):
        try:
            _write_line(sys.stderr, f"warning: {_escape_text(note)}")
        except OSError:
            pass


def _report_error(message: str) -> int:
    """Print one error line on stderr and return exit code 1."""
    try:
        _write_line(sys.stderr, f"error: {_escape_text(message)}")
    except BrokenPipeError:
        _silence_stdout()
    return 1


@contextlib.contextmanager
def _print_warnings_on_error(vault):
    """Print ``vault.warnings`` if the body raises, then re-raise."""
    try:
        yield
    except BaseException:
        for warning in vault.warnings:
            try:
                _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
            except OSError:
                pass
        raise


def _vault_folder(args: argparse.Namespace) -> Path:
    """Return the vault folder for ``args``."""
    if args.vault:
        return Path(args.vault)
    return Path.home() / ".local/share/cloudvault"


def _format_time(mtime_ns: int) -> str:
    """Return the local time of ``mtime_ns``, or ``?`` if it cannot show."""
    try:
        moment = datetime.datetime.fromtimestamp(mtime_ns // 1_000_000_000)
    except (OverflowError, ValueError, OSError):
        return "?"
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
        f"{moment.hour:02d}:{moment.minute:02d}"
    )


def _print_report(
    stream_stdout: object,
    verb: str,
    report: object,
    warnings: list[str],
    unchanged: list[str] | None = None,
) -> int:
    """Print a report and its warnings; return 1 if any file failed."""
    done = report.done
    skipped = report.skipped
    failed = report.failed
    for path in done:
        _write_line(stream_stdout, f"{verb}: {_escape_text(path)}")
    for path, reason in skipped:
        _write_line(
            sys.stderr,
            f"skipped: {_escape_text(path)}: {_escape_text(reason)}",
        )
    for path, reason in failed:
        _write_line(
            sys.stderr,
            f"failed: {_escape_text(path)}: {_escape_text(reason)}",
        )
    for warning in warnings:
        _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
    if unchanged is not None:
        _write_line(
            stream_stdout,
            f"{len(done)} {verb}, {len(unchanged)} unchanged, "
            f"{len(skipped)} skipped, {len(failed)} failed",
        )
    else:
        _write_line(
            stream_stdout,
            f"{len(done)} {verb}, {len(skipped)} skipped, "
            f"{len(failed)} failed",
        )
    return 1 if failed else 0


def _run_init(args: argparse.Namespace) -> int:
    """Run the ``init`` command."""
    folder = _vault_folder(args)
    if args.recover:
        recovery_code = getpass.getpass("Recovery code: ")
    else:
        recovery_code = None
    first = getpass.getpass("New passphrase: ")
    second = getpass.getpass("Repeat passphrase: ")
    if first != second:
        return _report_error("passphrases do not match")
    if args.recover:
        warnings = recover_vault(
            folder, args.remote, recovery_code, first
        )
        _write_line(sys.stdout, "vault opened")
        for warning in warnings:
            _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
        return 0
    code = create_vault(folder, args.remote, first)
    try:
        _write_line(sys.stdout, "vault created")
        _write_line(sys.stdout, _escape_text(code))
    except _SignalStop as exc:
        _report_recovery_code_not_shown()
        return 128 + exc.signum
    except KeyboardInterrupt:
        _report_recovery_code_not_shown()
        return 130
    except OSError:
        _silence_stdout()
        _report_recovery_code_not_shown()
        return 1
    _write_line(
        sys.stdout,
        "Write this code on paper and keep it secret. It opens "
        "everything, and it is not shown again.",
    )
    return 0


def _report_recovery_code_not_shown() -> None:
    """Report that a created vault's recovery code could not be shown."""
    try:
        _write_line(
            sys.stderr,
            "error: the vault was created, but the recovery code could "
            "not be shown. Delete the vault folder and the files in the "
            "cloud target, then run init again.",
        )
    except OSError:
        pass


def _run_upload(args: argparse.Namespace) -> int:
    """Run the ``upload`` command."""
    passphrase = getpass.getpass("Passphrase: ")
    vault = open_vault(_vault_folder(args), passphrase)
    with _print_warnings_on_error(vault):
        report = vault.upload(
            Path(args.source), stored_as=args.stored_as, again=args.again
        )
    return _print_report(
        sys.stdout, "uploaded", report, vault.warnings, report.unchanged
    )


def _run_list(args: argparse.Namespace) -> int:
    """Run the ``list`` command."""
    passphrase = getpass.getpass("Passphrase: ")
    vault = open_vault(_vault_folder(args), passphrase)
    with _print_warnings_on_error(vault):
        entries = vault.list_files()
    for entry in entries:
        _write_line(
            sys.stdout,
            f"{entry.size:>10} {_format_time(entry.mtime_ns)} "
            f"{_escape_text(entry.path)}",
        )
    _write_line(sys.stdout, f"{len(entries)} files")
    for warning in vault.warnings:
        _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
    return 0


def _run_restore(args: argparse.Namespace) -> int:
    """Run the ``restore`` command."""
    passphrase = getpass.getpass("Passphrase: ")
    vault = open_vault(_vault_folder(args), passphrase)
    with _print_warnings_on_error(vault):
        report = vault.restore(
            Path(args.to),
            path=None if args.all else args.path,
            overwrite=args.overwrite,
        )
    return _print_report(sys.stdout, "restored", report, vault.warnings)


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the command line."""
    parser = argparse.ArgumentParser(
        prog="cloudvault", description="CloudVault encrypted backup."
    )
    parser.add_argument(
        "--vault",
        metavar="FOLDER",
        default=None,
        help="vault folder (default: ~/.local/share/cloudvault)",
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, help="command to run"
    )

    init_parser = subparsers.add_parser(
        "init", help="create a new vault or open it with a recovery code"
    )
    init_parser.add_argument(
        "--remote",
        metavar="TARGET",
        required=True,
        help="rclone target, such as gdrive:backup",
    )
    init_parser.add_argument(
        "--recover",
        action="store_true",
        help="open the vault with a recovery code instead of creating it",
    )

    upload_parser = subparsers.add_parser(
        "upload", help="encrypt and upload a file or folder"
    )
    upload_parser.add_argument(
        "source", metavar="SOURCE", help="file or folder to upload"
    )
    upload_parser.add_argument(
        "--as",
        dest="stored_as",
        metavar="NAME",
        default=None,
        help="name to store the source under",
    )
    upload_parser.add_argument(
        "--again",
        action="store_true",
        help="send all files again, also unchanged ones",
    )

    subparsers.add_parser("list", help="list files in the vault")

    restore_parser = subparsers.add_parser(
        "restore", help="download files from the vault"
    )
    restore_parser.add_argument(
        "path",
        metavar="PATH",
        nargs="?",
        default=None,
        help="file or folder in the vault to restore",
    )
    restore_parser.add_argument(
        "--all",
        action="store_true",
        help="restore every file in the vault",
    )
    restore_parser.add_argument(
        "--to",
        metavar="FOLDER",
        required=True,
        help="folder to restore files into",
    )
    restore_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace files that already exist",
    )
    return parser


def _run(args: argparse.Namespace) -> int:
    """Dispatch a parsed command and return its exit code."""
    if args.command == "init":
        return _run_init(args)
    if args.command == "upload":
        return _run_upload(args)
    if args.command == "list":
        return _run_list(args)
    if args.command == "restore":
        return _run_restore(args)
    return 2


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "restore" and bool(args.path) == bool(args.all):
            parser.error(
                "restore needs exactly one of PATH and --all"
            )
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 0 if exc.code is None else 2
    try:
        with _install_signal_handlers():
            return _run(args)
    except _SignalStop as exc:
        _print_notes(exc)
        return 128 + exc.signum
    except KeyboardInterrupt as exc:
        _print_notes(exc)
        _report_error("interrupted")
        return 130
    except BrokenPipeError as exc:
        _print_notes(exc)
        _silence_stdout()
        return 1
    except EOFError as exc:
        _print_notes(exc)
        return _report_error("no passphrase given")
    except MemoryError as exc:
        _print_notes(exc)
        return _report_error("not enough memory")
    except (VaultError, OSError, ValueError) as exc:
        _print_notes(exc)
        message = str(exc)
        if not message:
            message = type(exc).__name__
        return _report_error(message)
