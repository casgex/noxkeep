"""Command-line interface for CloudVault."""

import argparse
import contextlib
import getpass
import io
import os
import signal
import sys
import termios
import threading
from pathlib import Path

from cloudvault._text import count_all as _count_all
from cloudvault._text import delete_question as _delete_question
from cloudvault._text import escape_text as _escape_text
from cloudvault._text import format_time as _format_time
from cloudvault.errors import VaultError
from cloudvault.keys import (
    WORD_COUNT,
    count_words,
    from_recovery_code,
    read_words,
    recovery_lines,
)
from cloudvault.vault import choose, create_vault, open_vault, recover_vault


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
    for path in report.folders:
        _write_line(stream_stdout, f"{verb}: {_escape_text(path)}/")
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
    with _hidden_input() as ask:
        recovery_code = _ask_recovery_code(ask) if args.recover else None
        first = ask("New passphrase: ")
        second = ask("Repeat passphrase: ")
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
        for line in recovery_lines(code):
            _write_line(sys.stdout, line)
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
        "This is your recovery code. Write the 25 words on paper, in this "
        "order, and keep them secret. They open everything, and they are "
        "not shown again.",
    )
    return 0


def _open_terminal() -> io.TextIOWrapper | None:
    """Open the terminal this program runs in, if there is one."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        return None
    return io.TextIOWrapper(io.FileIO(fd, "w+"))


@contextlib.contextmanager
def _hidden_input():
    """Yield a function that asks for a line and does not show it.

    ``getpass`` is not made for several lines: it throws away those that
    were pasted ahead, and shows what arrives between two prompts.
    """
    terminal = _open_terminal()
    if terminal is None:
        yield lambda prompt, more=False: getpass.getpass(prompt)
        return
    with terminal:
        try:
            before = termios.tcgetattr(terminal)
        except termios.error as exc:
            raise OSError("cannot hide what is typed") from exc
        hidden = list(before)
        hidden[3] &= ~termios.ECHO

        def hide() -> None:
            """Hide what is typed."""
            try:
                termios.tcsetattr(terminal, termios.TCSANOW, hidden)
            except termios.error as exc:
                raise OSError("cannot hide what is typed") from exc

        def go_on(_signum: int, _frame: object) -> None:
            """Hide it again; a shell undoes it at Ctrl+Z."""
            with contextlib.suppress(OSError):  # It may be closed.
                hide()

        def ask(prompt: str, more: bool = False) -> str:
            """Ask for a line; ``more`` also takes one pasted ahead."""
            hide()
            if not more:
                with contextlib.suppress(termios.error):
                    termios.tcflush(terminal, termios.TCIFLUSH)
            terminal.write(prompt)
            terminal.flush()
            line = terminal.readline()
            terminal.write("\n")
            terminal.flush()
            if not line:
                raise EOFError
            return line.removesuffix("\n")

        in_main = threading.current_thread() is threading.main_thread()
        if in_main:
            previous = signal.signal(signal.SIGCONT, go_on)
        try:
            yield ask
        finally:
            if in_main:
                signal.signal(signal.SIGCONT, previous)
            with contextlib.suppress(termios.error):  # It may be closed.
                termios.tcsetattr(terminal, termios.TCSAFLUSH, before)


def _ask_recovery_code(ask) -> str:
    """Ask for the recovery code; the words can be on several lines."""
    code = ask("Recovery code: ")
    if read_words(code):
        while (count := count_words(code)) < WORD_COUNT:
            line = ask(f"More words ({count} of {WORD_COUNT}): ", more=True)
            if not line.strip():
                break
            code += f" {line}"
    from_recovery_code(code)  # Tell a mistake before the next questions.
    return code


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
        listing = vault.list_all()
    entries = listing.files
    for entry in entries:
        _write_line(
            sys.stdout,
            f"{entry.size:>10} {_format_time(entry.mtime_ns)} "
            f"{_escape_text(entry.path)}",
        )
    for path in listing.empty_folders():
        _write_line(
            sys.stdout, f"{'empty':>10} {'':16} {_escape_text(path)}/"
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


def _run_create_folder(args: argparse.Namespace) -> int:
    """Run the ``create-folder`` command."""
    passphrase = getpass.getpass("Passphrase: ")
    vault = open_vault(_vault_folder(args), passphrase)
    with _print_warnings_on_error(vault):
        path = args.path.removesuffix("/")
        vault.create_folder(path)
    _write_line(sys.stdout, f"created: {_escape_text(path)}/")
    for warning in vault.warnings:
        _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
    return 0


def _confirmed(question: str) -> bool:
    """Ask on the error output; only a clear yes counts."""
    if sys.stdin is None:
        return False
    if sys.stdin.isatty():
        # What was typed before the question is no answer to it.
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    # Not on stdout, which may go to a file.
    sys.stderr.write(f"{question} [y/N] ")
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _run_delete(args: argparse.Namespace) -> int:
    """Run the ``delete`` command."""
    passphrase = getpass.getpass("Passphrase: ")
    vault = open_vault(_vault_folder(args), passphrase)
    with _print_warnings_on_error(vault):
        chosen = choose(vault.list_all(), args.path)
        for warning in vault.warnings:
            _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
        vault.warnings = []
        empty = len(chosen.empty_folders())
        question = _delete_question(chosen.files, empty_folders=empty)
        if not _confirmed(question):
            return _report_error("nothing was deleted")
        report = vault.delete(chosen.files, chosen.folders)
    for path in report.done:
        _write_line(sys.stdout, f"deleted: {_escape_text(path)}")
    for path in report.folders:
        _write_line(sys.stdout, f"deleted: {_escape_text(path)}/")
    number = _count_all(len(report.done), empty)
    _write_line(sys.stdout, f"{number} deleted")
    for warning in vault.warnings:
        _write_line(sys.stderr, f"warning: {_escape_text(warning)}")
    return 0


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

    folder_parser = subparsers.add_parser(
        "create-folder", help="make an empty folder in the vault"
    )
    folder_parser.add_argument(
        "path", metavar="PATH", help="folder in the vault, such as a/b"
    )

    delete_parser = subparsers.add_parser(
        "delete", help="delete files from the vault for ever"
    )
    delete_parser.add_argument(
        "path",
        metavar="PATH",
        nargs="+",
        help="file or folder in the vault to delete",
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
    if args.command == "create-folder":
        return _run_create_folder(args)
    if args.command == "delete":
        return _run_delete(args)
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
