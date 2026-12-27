"""The start menu entry: one ``.desktop`` file of this user."""

import os
import sys
import tempfile
from pathlib import Path

from cloudvault._files import TEMP_PREFIX, finish_temp_file, write_all
from cloudvault._text import escape_text
from cloudvault.errors import VaultError

# The desktop uses the name of this file to find the window it belongs to;
# ``app.main`` sets the same name.
_FILE_NAME = "cloudvault.desktop"
_MARK = "X-CloudVault-Entry=true"
# These have a meaning of their own in such a file, and desktops do not
# agree on how to escape them.
_REFUSED = frozenset("\"`$\\%=")
_ICON = Path(__file__).absolute().with_name("cloudvault.svg")
_PROJECT = Path(__file__).absolute().parents[2]


class MenuError(VaultError):
    """The menu entry cannot be written or removed."""


def entry_path() -> Path:
    """Return the place of the menu entry."""
    data = os.environ.get("XDG_DATA_HOME", "")
    base = Path(data) if data.startswith("/") else Path.home() / ".local/share"
    return base / "applications" / _FILE_NAME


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
    """Return the content of the entry that starts this copy of CloudVault.

    ``python -m`` looks for the package in the current folder first, so
    the entry must start in the project folder.
    """
    python = _checked(sys.executable)
    command = f'"{python}" -s -m cloudvault.gui'
    if vault is not None:
        command += f' --vault "{_checked(vault.absolute())}"'
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=CloudVault",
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


def _is_ours(path: Path) -> bool:
    """Tell if ``path`` is an entry made here; it must exist."""
    return _MARK.encode() in path.read_bytes().splitlines()


def add_entry(vault: Path | None = None) -> Path:
    """Write the menu entry, or renew it, and return its place."""
    path = entry_path()
    text = entry_text(vault)
    try:
        if os.path.lexists(path) and not _is_ours(path):
            raise MenuError(
                "another program already has a menu entry with this name: "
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
    except OSError as exc:
        raise MenuError(
            f"cannot write the menu entry: {exc.strerror}"
        ) from exc
    return path


def remove_entry() -> bool:
    """Remove the menu entry; return False if there was none."""
    path = entry_path()
    try:
        if not os.path.lexists(path):
            return False
        if not _is_ours(path):
            raise MenuError(
                "this menu entry belongs to another program: "
                f"{escape_text(str(path))}"
            )
        path.unlink()
    except OSError as exc:
        raise MenuError(
            f"cannot remove the menu entry: {exc.strerror}"
        ) from exc
    return True
