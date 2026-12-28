"""The menu and login entries: ``.desktop`` files of this user."""

import os
import stat
import sys
import tempfile
from pathlib import Path

from noxkeep._files import TEMP_PREFIX, finish_temp_file, write_all
from noxkeep._text import escape_text
from noxkeep.errors import VaultError

# The desktop uses the name of this file to find the window it belongs to;
# ``app.main`` sets the same name.
_FILE_NAME = "noxkeep.desktop"
_MARK = "X-Noxkeep-Entry=true"
# The program had another name before. Its entries start nothing any more.
_OLD_FILE_NAME = "cloudvault.desktop"
_OLD_MARK = "X-CloudVault-Entry=true"
# These have a meaning of their own in such a file, and desktops do not
# agree on how to escape them.
_REFUSED = frozenset("\"`$\\%=")
_ICON = Path(__file__).absolute().with_name("noxkeep.svg")
_PROJECT = Path(__file__).absolute().parents[2]


class MenuError(VaultError):
    """The menu entry cannot be written or removed."""


def entry_path() -> Path:
    """Return the place of the menu entry."""
    data = os.environ.get("XDG_DATA_HOME", "")
    base = Path(data) if data.startswith("/") else Path.home() / ".local/share"
    return base / "applications" / _FILE_NAME


def login_path() -> Path:
    """Return the place of the login entry."""
    config = os.environ.get("XDG_CONFIG_HOME", "")
    base = (
        Path(config)
        if config.startswith("/")
        else Path.home() / ".config"
    )
    return base / "autostart" / _FILE_NAME


def _checked(path: str | Path) -> str:
    text = str(path)
    if (
        not text.startswith("/")
        or text != text.strip()
        or not text.isprintable()
        or _REFUSED & set(text)
    ):
        raise MenuError(
            "a menu entry cannot hold this path, because of a special "
            f"character in it: {escape_text(text)}"
        )
    return text


def entry_text(vault: Path | None = None) -> str:
    """Return the content of the entry that starts this copy of Noxkeep.

    ``python -m`` looks for the package in the current folder first, so
    the entry must start in the project folder.
    """
    python = _checked(sys.executable)
    command = f'"{python}" -s -m noxkeep.gui'
    if vault is not None:
        command += f' --vault "{_checked(vault.absolute())}"'
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=Noxkeep",
            "GenericName=Encrypted Backup",
            "Comment=Encrypt files before they go to the cloud",
            f"Icon={_checked(_ICON)}",
            f"TryExec={python}",
            f"Exec={command}",
            f"Path={_checked(_PROJECT)}",
            "Terminal=false",
            "StartupNotify=true",
            "SingleMainWindow=true",
            "Categories=Utility;Archiving;",
            "Keywords=backup;encrypt;cloud;vault;restore;",
            _MARK,
            "",
        ]
    )


def _is_ours(path: Path, mark: str = _MARK) -> bool:
    """Tell if ``path`` is an entry made here; it must exist."""
    return mark.encode() in path.read_bytes().splitlines()


def _remove_old(path: Path) -> bool:
    """Remove the entry with the old name of the program next to ``path``.

    One that belongs to another program stays.
    """
    old = path.with_name(_OLD_FILE_NAME)
    try:
        if not _is_ours(old, _OLD_MARK):
            return False
    except OSError:
        return False
    old.unlink()
    return True


def _add_file(path: Path, vault: Path | None, kind: str) -> Path:
    """Write the entry at ``path``, or renew it, and return its place."""
    text = entry_text(vault)
    try:
        if os.path.lexists(path) and not _is_ours(path):
            raise MenuError(
                "another program already has a "
                f"{kind} with this name: "
                f"{escape_text(str(path))}"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=path.parent)
        try:
            write_all(fd, text.encode())
        except BaseException:
            os.close(fd)
            os.unlink(name)
            raise
        finish_temp_file(fd, name, path)
        _remove_old(path)
    except OSError as exc:
        raise MenuError(f"cannot write the {kind}: {exc.strerror}") from exc
    return path


def add_entry(vault: Path | None = None) -> Path:
    """Write the menu entry, or renew it, and return its place."""
    return _add_file(entry_path(), vault, "menu entry")


def add_login(vault: Path | None = None) -> Path:
    """Write the login entry, or renew it, and return its place."""
    return _add_file(login_path(), vault, "login entry")


def _remove_file(path: Path, kind: str) -> bool:
    """Remove the entry at ``path``; return False if there was none."""
    try:
        removed = _remove_old(path)
        if not os.path.lexists(path):
            return removed
        if not _is_ours(path):
            raise MenuError(
                f"this {kind} belongs to another program: "
                f"{escape_text(str(path))}"
            )
        path.unlink()
    except OSError as exc:
        raise MenuError(f"cannot remove the {kind}: {exc.strerror}") from exc
    return True


def remove_entry() -> bool:
    """Remove the menu entry; return False if there was none."""
    return _remove_file(entry_path(), "menu entry")


def remove_login() -> bool:
    """Remove the login entry; return False if there was none."""
    return _remove_file(login_path(), "login entry")


def _login_content(path: Path) -> bytes | None:
    """Return the file at ``path``, ``None`` if there is no usual one."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
            return None
        return path.read_bytes()
    except OSError:
        return None


def has_login(vault: Path | None = None) -> bool:
    """Return whether exactly this copy starts at login with ``vault``."""
    try:
        return _login_content(login_path()) == entry_text(vault).encode()
    except (MenuError, OSError):
        return False


def has_other_login(vault: Path | None = None) -> bool:
    """Return whether Noxkeep starts at login, but not like this."""
    path = login_path()
    old = _login_content(path.with_name(_OLD_FILE_NAME)) or b""
    if _OLD_MARK.encode() in old.splitlines():
        return True
    content = _login_content(path) or b""
    return _MARK.encode() in content.splitlines() and not has_login(vault)
