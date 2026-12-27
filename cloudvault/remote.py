"""Transfer of encrypted files with rclone for CloudVault."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from cloudvault._files import write_all
from cloudvault.errors import RemoteError, RemoteNotFoundError, TamperedError

_NOT_FOUND_CODES = frozenset({3, 4})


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

    def upload(self, local: Path, name: str) -> None:
        """Upload ``local`` to ``name`` and verify its size there."""
        local = Path(local)
        expected = os.stat(local).st_size
        result = self._run(
            "copyto", ["--ignore-times"], [str(local), self._address(name)]
        )
        if result.returncode in _NOT_FOUND_CODES:
            raise RemoteError(
                self._failure_message(
                    "copyto", result.returncode, result.stderr
                )
            )
        actual = self.size(name)
        if actual != expected:
            raise RemoteError("uploaded file has the wrong size")

    def size(self, name: str) -> int | None:
        """Return the size of ``name``, or ``None`` if it does not exist."""
        result = self._run(
            "lsjson", ["--stat"], [self._address(name)]
        )
        if result.returncode in _NOT_FOUND_CODES:
            return None
        try:
            data = json.loads(result.stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise RemoteError("invalid rclone output") from exc
        if (
            not isinstance(data, dict)
            or not _is_int(data.get("Size"))
            or data["Size"] < 0
            or data.get("IsDir") is not False
        ):
            raise RemoteError("invalid rclone output")
        return data["Size"]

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
                if total > max_size:
                    raise TamperedError(
                        "the file in the cloud is larger than expected"
                    )
                write_all(fd, chunk)
            returncode = proc.wait()
            if returncode in _NOT_FOUND_CODES:
                raise RemoteNotFoundError(
                    self._failure_message(
                        "cat",
                        returncode,
                        _stderr_bytes(stderr_file),
                    )
                )
            if returncode != 0:
                raise RemoteError(
                    self._failure_message(
                        "cat",
                        returncode,
                        _stderr_bytes(stderr_file),
                    )
                )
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
            try:
                os.close(fd)
            except OSError:
                pass
            if not succeeded:
                try:
                    os.unlink(local)
                except OSError:
                    pass

    def delete(self, name: str) -> None:
        """Delete ``name``; not finding it is fine."""
        result = self._run("deletefile", [], [self._address(name)])
        if result.returncode in _NOT_FOUND_CODES:
            return

    def names(self, folder: str) -> list[str]:
        """Return the sorted names directly in ``folder``."""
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
        if not isinstance(data, list):
            raise RemoteError("invalid rclone output")
        found: dict[str, int] = {}
        for item in data:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("Name"), str)
                or not _is_int(item.get("Size"))
                or item["Size"] < -1
            ):
                raise RemoteError("invalid rclone output")
            name = item["Name"]
            size = item["Size"]
            if name in found and found[name] != size:
                found[name] = -1
            elif name not in found:
                found[name] = size
        return found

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
        try:
            result = subprocess.run(
                self._command(subcommand, options, args),
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
        except FileNotFoundError as exc:
            raise RemoteError("rclone is not installed") from exc
        if result.returncode not in (0, *_NOT_FOUND_CODES):
            raise RemoteError(
                self._failure_message(
                    subcommand, result.returncode, result.stderr
                )
            )
        return result

    @staticmethod
    def _failure_message(
        subcommand: str, returncode: int, stderr: bytes
    ) -> str:
        """Build an error message from a failed rclone run."""
        message = f"rclone {subcommand} failed with exit code {returncode}"
        decoded = stderr.decode("utf-8", errors="replace")
        for line in reversed(decoded.splitlines()):
            if line.strip():
                return f"{message}: {line.strip()}"
        return message


def _stderr_bytes(stderr_file) -> bytes:
    """Return the contents of a temporary file holding rclone's stderr."""
    stderr_file.seek(0)
    return stderr_file.read()


def _is_int(value: Any) -> bool:
    """Return whether ``value`` is an int but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)
