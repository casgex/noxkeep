"""Tests for the start menu entry and the options that change it."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

from noxkeep.gui import menu

APP = QApplication.instance() or QApplication([])
PROJECT = Path(__file__).resolve().parents[1]
ICON = PROJECT / "noxkeep/gui/noxkeep.svg"
BAD_CHARS = ['"', "`", "$", "\\", "%", "=", "\n", "\t", "\x01"]


def lines_of(text):
    """Return the lines of text."""
    return text.splitlines()


class TestMenu(unittest.TestCase):
    """Tests for the desktop menu entry."""

    def setUp(self):
        """Use a temporary data folder and a fixed executable."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.home = base / "home"
        self.data.mkdir()
        self.home.mkdir()
        patcher = mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": str(self.data)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            sys, "executable", "/opt/cloud vault/bin/python"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry_path(self):
        """Return the expected entry path in the data folder."""
        return self.data / "applications" / "noxkeep.desktop"

    def write_file(self, path, data):
        """Write bytes to path, creating parent folders."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_entry_path_uses_absolute_xdg_data_home(self):
        """entry_path uses an absolute XDG_DATA_HOME."""
        self.assertEqual(self.entry_path(), menu.entry_path())

    def test_entry_path_falls_back_when_xdg_unset(self):
        """entry_path falls back to the home folder when unset."""
        with mock.patch.dict(os.environ) as env:
            env.pop("XDG_DATA_HOME", None)
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".local/share/applications"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.entry_path())

    def test_entry_path_falls_back_when_xdg_empty(self):
        """entry_path falls back to the home folder when empty."""
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": ""}):
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".local/share/applications"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.entry_path())

    def test_entry_path_falls_back_when_xdg_relative(self):
        """entry_path falls back when XDG_DATA_HOME is relative."""
        with mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": "relative/data"}
        ):
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".local/share/applications"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.entry_path())

    def test_entry_text_header_and_required_lines(self):
        """entry_text has the header, trailing newline and lines."""
        text = menu.entry_text()
        self.assertTrue(text.startswith("[Desktop Entry]\n"))
        self.assertTrue(text.endswith("\n"))
        lines = lines_of(text)
        self.assertEqual("[Desktop Entry]", lines[0])
        for line in [
            "Type=Application",
            "Name=Noxkeep",
            "Terminal=false",
            "X-Noxkeep-Entry=true",
            'TryExec=/opt/cloud vault/bin/python',
            'Exec="/opt/cloud vault/bin/python" -s -m '
            "noxkeep.gui",
            f"Path={PROJECT}",
        ]:
            self.assertIn(line, lines)
        icons = [l for l in lines if l.startswith("Icon=")]
        self.assertEqual(1, len(icons))
        icon = Path(icons[0].split("=", 1)[1])
        self.assertTrue(str(icon).endswith(".svg"))
        self.assertTrue(icon.is_file())
        self.assertNotIn("--vault", text)

    def test_entry_text_with_absolute_vault(self):
        """An absolute vault is appended to the Exec line."""
        vault = Path("/mnt/vault data/my vault")
        lines = lines_of(menu.entry_text(vault))
        exec_lines = [l for l in lines if l.startswith("Exec=")]
        self.assertEqual(1, len(exec_lines))
        self.assertTrue(
            exec_lines[0].endswith('--vault "/mnt/vault data/my vault"')
        )

    def test_entry_text_with_relative_vault_is_made_absolute(self):
        """A relative vault is made absolute from the cwd."""
        cwd = Path(self.tmp.name) / "cwd"
        cwd.mkdir()
        old = os.getcwd()
        os.chdir(cwd)
        self.addCleanup(os.chdir, old)
        lines = lines_of(menu.entry_text(Path("rel vault/v.db")))
        exec_lines = [l for l in lines if l.startswith("Exec=")]
        expected = cwd / "rel vault/v.db"
        self.assertTrue(exec_lines[0].endswith(f'--vault "{expected}"'))

    def test_entry_text_refuses_bad_characters_in_vault(self):
        """Bad characters in the vault raise MenuError."""
        cases = []
        for char in BAD_CHARS:
            cases.append(f"bad{char}vault")
        cases.append("bad ")
        for case in cases:
            with self.subTest(vault=repr(case)):
                with self.assertRaises(menu.MenuError):
                    menu.entry_text(Path(case))

    def test_entry_text_refuses_bad_characters_in_executable(self):
        """Bad characters in sys.executable raise MenuError."""
        cases = []
        for char in BAD_CHARS:
            cases.append(f"/opt/bad{char}python")
        cases += [" /opt/python", "/opt/python ", "relative/python"]
        for case in cases:
            with self.subTest(executable=repr(case)):
                with mock.patch.object(sys, "executable", case):
                    with self.assertRaises(menu.MenuError):
                        menu.entry_text()

    def test_entry_text_refuses_empty_executable(self):
        """An empty sys.executable raises MenuError."""
        with mock.patch.object(sys, "executable", ""):
            with self.assertRaises(menu.MenuError):
                menu.entry_text()

    def test_entry_text_allows_spaces_umlauts_and_punctuation(self):
        """Spaces, umlauts and allowed punctuation are fine."""
        vault = Path("/mnt/üñï vault (1) & co; x#y")
        text = menu.entry_text(vault)
        self.assertIn(
            f'--vault "{vault}"', text
        )

    def test_add_entry_writes_creates_folders_and_returns_path(self):
        """add_entry writes UTF-8 text and creates folders."""
        result = menu.add_entry()
        self.assertEqual(self.entry_path(), result)
        self.assertEqual(
            menu.entry_text().encode("utf-8"),
            result.read_bytes(),
        )

    def test_add_entry_with_vault_writes_vault_flag(self):
        """add_entry stores the vault in the written file."""
        result = menu.add_entry(Path("/mnt/my vault"))
        self.assertIn(
            '--vault "/mnt/my vault"', result.read_text("utf-8")
        )

    def test_add_entry_replaces_own_entry(self):
        """An existing Noxkeep entry is replaced."""
        path = self.write_file(
            self.entry_path(),
            "old\nX-Noxkeep-Entry=true\n".encode("utf-8"),
        )
        result = menu.add_entry()
        self.assertEqual(path, result)
        self.assertEqual(
            menu.entry_text(), result.read_text("utf-8")
        )

    def test_add_entry_refuses_foreign_file_and_keeps_it(self):
        """A foreign file raises MenuError and stays unchanged."""
        original = b"foreign\n#X-Noxkeep-Entry=true\n"
        path = self.write_file(self.entry_path(), original)
        with self.assertRaises(menu.MenuError):
            menu.add_entry()
        self.assertEqual(original, path.read_bytes())

    def test_add_entry_oserror_becomes_menu_error_no_extra_files(self):
        """A blocked applications folder raises MenuError cleanly."""
        (self.data / "applications").write_bytes(b"blocked")
        with self.assertRaises(menu.MenuError):
            menu.add_entry()
        self.assertEqual(
            ["applications"],
            sorted(p.name for p in self.data.iterdir()),
        )

    def test_failure_while_writing_keeps_the_old_entry(self):
        """A full disk leaves the old entry and no other files."""
        path = menu.add_entry()
        before = path.read_bytes()
        for name in ("os.write", "os.fsync", "os.replace"):
            with self.subTest(name):
                with (
                    mock.patch(name, side_effect=OSError(28, "disk full")),
                    self.assertRaises(menu.MenuError),
                ):
                    menu.add_entry(Path("/tmp/other"))
                self.assertEqual([path], list(path.parent.iterdir()))
                self.assertEqual(before, path.read_bytes())

    def test_add_entry_leaves_no_other_files(self):
        """Only the entry file exists after a successful add."""
        menu.add_entry()
        folder = self.entry_path().parent
        self.assertEqual(
            ["noxkeep.desktop"],
            sorted(p.name for p in folder.iterdir()),
        )

    def test_remove_entry_removes_own_entry(self):
        """remove_entry removes our entry and returns True."""
        menu.add_entry()
        self.assertTrue(menu.remove_entry())
        self.assertFalse(self.entry_path().exists())

    def test_remove_entry_returns_false_when_absent(self):
        """remove_entry returns False when there is no entry."""
        self.assertFalse(menu.remove_entry())

    def test_remove_entry_refuses_foreign_file_and_keeps_it(self):
        """remove_entry keeps a foreign file and raises."""
        original = b"foreign\n"
        path = self.write_file(self.entry_path(), original)
        with self.assertRaises(menu.MenuError):
            menu.remove_entry()
        self.assertEqual(original, path.read_bytes())


class TestLogin(unittest.TestCase):
    """Tests for the login entry in the autostart folder."""

    def setUp(self):
        """Use temporary folders for config, data and home."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.config = base / "config"
        self.data = base / "data"
        self.home = base / "home"
        for folder in (self.config, self.data, self.home):
            folder.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config),
                "XDG_DATA_HOME": str(self.data),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            Path, "home", return_value=self.home
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            sys, "executable", "/opt/cloud vault/bin/python"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def login_path(self):
        """Return the expected login path in the config folder."""
        return self.config / "autostart" / "noxkeep.desktop"

    def write_file(self, path, data):
        """Write bytes to path, creating parent folders."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_login_path_uses_absolute_xdg_config_home(self):
        """login_path uses an absolute XDG_CONFIG_HOME."""
        self.assertEqual(self.login_path(), menu.login_path())

    def test_login_path_falls_back_when_xdg_unset(self):
        """login_path falls back to the home folder when unset."""
        with mock.patch.dict(os.environ) as env:
            env.pop("XDG_CONFIG_HOME", None)
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".config/autostart"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.login_path())

    def test_login_path_falls_back_when_xdg_empty(self):
        """login_path falls back to the home folder when empty."""
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".config/autostart"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.login_path())

    def test_login_path_falls_back_when_xdg_relative(self):
        """login_path falls back when XDG_CONFIG_HOME is relative."""
        with mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": "relative/config"}
        ):
            with mock.patch.object(
                Path, "home", return_value=self.home
            ):
                expected = (
                    self.home / ".config/autostart"
                    / "noxkeep.desktop"
                )
                self.assertEqual(expected, menu.login_path())

    def test_add_login_writes_creates_folders_and_returns_path(self):
        """add_login writes UTF-8 text and creates folders."""
        result = menu.add_login()
        self.assertEqual(self.login_path(), result)
        self.assertEqual(
            menu.entry_text().encode("utf-8"),
            result.read_bytes(),
        )

    def test_add_login_with_vault_writes_vault_flag(self):
        """add_login stores the vault in the written file."""
        result = menu.add_login(Path("/mnt/my vault"))
        self.assertIn(
            '--vault "/mnt/my vault"', result.read_text("utf-8")
        )

    def test_add_login_replaces_own_entry(self):
        """An existing Noxkeep entry is replaced."""
        path = self.write_file(
            self.login_path(),
            "old\nX-Noxkeep-Entry=true\n".encode("utf-8"),
        )
        result = menu.add_login()
        self.assertEqual(path, result)
        self.assertEqual(
            menu.entry_text(), result.read_text("utf-8")
        )

    def test_add_login_refuses_foreign_file_and_keeps_it(self):
        """A foreign file raises MenuError and stays unchanged."""
        original = b"foreign\n#X-Noxkeep-Entry=true\n"
        path = self.write_file(self.login_path(), original)
        with self.assertRaises(menu.MenuError):
            menu.add_login()
        self.assertEqual(original, path.read_bytes())

    def test_add_login_oserror_becomes_menu_error_no_extra_files(self):
        """A blocked autostart folder raises MenuError cleanly."""
        (self.config / "autostart").write_bytes(b"blocked")
        with self.assertRaises(menu.MenuError):
            menu.add_login()
        self.assertEqual(
            ["autostart"],
            sorted(p.name for p in self.config.iterdir()),
        )

    def test_add_login_leaves_no_other_files(self):
        """Only the login entry exists after a successful add."""
        menu.add_login()
        folder = self.login_path().parent
        self.assertEqual(
            ["noxkeep.desktop"],
            sorted(p.name for p in folder.iterdir()),
        )

    def test_remove_login_removes_own_entry(self):
        """remove_login removes our entry and returns True."""
        menu.add_login()
        self.assertTrue(menu.remove_login())
        self.assertFalse(self.login_path().exists())

    def test_remove_login_returns_false_when_absent(self):
        """remove_login returns False when there is no entry."""
        self.assertFalse(menu.remove_login())

    def test_remove_login_refuses_foreign_file_and_keeps_it(self):
        """remove_login keeps a foreign file and raises."""
        original = b"foreign\n"
        path = self.write_file(self.login_path(), original)
        with self.assertRaises(menu.MenuError):
            menu.remove_login()
        self.assertEqual(original, path.read_bytes())

    def test_has_login_true_after_add(self):
        """has_login is True for the entry just written."""
        menu.add_login()
        self.assertTrue(menu.has_login())

    def test_has_login_true_with_vault(self):
        """has_login is True for the entry of this vault."""
        menu.add_login(Path("/mnt/my vault"))
        self.assertTrue(menu.has_login(Path("/mnt/my vault")))

    def test_has_login_false_for_another_vault(self):
        """has_login is False for a different vault."""
        menu.add_login(Path("/mnt/one"))
        self.assertFalse(menu.has_login(Path("/mnt/two")))
        self.assertTrue(menu.has_login(Path("/mnt/one")))

    def test_has_login_false_for_changed_content(self):
        """has_login is False when the content differs."""
        path = self.write_file(
            self.login_path(),
            menu.entry_text().encode("utf-8") + b"extra\n",
        )
        self.assertFalse(menu.has_login())
        path.write_bytes(b"foreign\n")
        self.assertFalse(menu.has_login())

    def test_has_login_false_for_link(self):
        """has_login is False for a link to the right content."""
        target = self.write_file(
            self.home / "target.desktop",
            menu.entry_text().encode("utf-8"),
        )
        self.login_path().parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, self.login_path())
        self.assertFalse(menu.has_login())

    def test_has_login_false_for_folder(self):
        """has_login is False when the path is a folder."""
        self.login_path().parent.mkdir(parents=True, exist_ok=True)
        self.login_path().mkdir()
        self.assertFalse(menu.has_login())

    def test_has_login_false_when_missing(self):
        """has_login is False when there is no file."""
        self.assertFalse(menu.has_login())

    def test_has_login_false_when_unreadable(self):
        """has_login is False and does not raise when unreadable."""
        path = menu.add_login()
        path.chmod(0o000)
        try:
            self.assertFalse(menu.has_login())
        finally:
            path.chmod(0o644)

    def test_has_login_false_for_refused_vault(self):
        """A refused vault character gives False, not an error."""
        cases = [f"bad{char}vault" for char in BAD_CHARS]
        cases.append("bad ")
        for case in cases:
            with self.subTest(vault=repr(case)):
                self.assertFalse(menu.has_login(Path(case)))


class CommandTests(unittest.TestCase):
    """The options of the program, each in a process of its own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.entry = self.root / "data/applications/noxkeep.desktop"
        self.note = self.root / "note"
        # Nothing may reach the desktop of the person who runs the tests.
        fake = self.root / "bin" / "notify-send"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{self.note}"\n')
        fake.chmod(0o755)

    def run_window(self, *args, **env):
        return subprocess.run(
            [sys.executable, "-B", "-m", "noxkeep.gui", *args],
            cwd=PROJECT,
            env={
                **os.environ,
                "HOME": str(self.root),
                "XDG_DATA_HOME": str(self.root / "data"),
                "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_RUNTIME_DIR": str(self.root / "run"),
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                # Fails if a window is opened by mistake.
                "QT_QPA_PLATFORM": "none-such",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_add_and_remove(self):
        done = self.run_window("--add-to-menu", "--vault", "/tmp/a b")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn(str(self.entry), done.stdout)
        self.assertIn('--vault "/tmp/a b"\n', self.entry.read_text())
        done = self.run_window("--remove-from-menu")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("no longer", done.stdout)
        self.assertFalse(self.entry.exists())
        done = self.run_window("--remove-from-menu")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("was not", done.stdout)

    def test_default_vault_is_not_written_down(self):
        self.assertEqual(self.run_window("--add-to-menu").returncode, 0)
        self.assertNotIn("--vault", self.entry.read_text())

    def test_refused(self):
        done = self.run_window("--add-to-menu", "--vault", "/tmp/a$b")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertTrue(done.stderr.startswith("error: "))
        self.assertNotIn("Traceback", done.stderr)
        self.assertFalse(self.entry.exists())

    def test_not_both(self):
        done = self.run_window("--add-to-menu", "--remove-from-menu")
        self.assertEqual(done.returncode, 2)
        self.assertFalse(self.entry.exists())

    def test_missing_package_is_shown_on_the_desktop(self):
        for package, name, word in (
            ("PySide6", "PySide6", "PySide6"),
            ("cryptography", "cryptography", "cryptography"),
            ("cryptography", "_cffi_backend", "cryptography"),
            # What Python reports for a library that cannot be loaded.
            ("PySide6", "QtCore", "A Python package"),
            ("PySide6", None, "A Python package"),
        ):
            with self.subTest(name=name):
                folder = self.root / f"{package}-{name}"
                (folder / package).mkdir(parents=True)
                (folder / package / "__init__.py").write_text(
                    f"raise ImportError('gone', name={name!r})\n"
                )
                self.note.unlink(missing_ok=True)
                done = self.run_window(PYTHONPATH=str(folder))
                self.assertEqual(done.returncode, 1)
                last = done.stderr.splitlines()[-1]
                self.assertTrue(last.startswith("error: "))
                self.assertIn(word, last)
                self.assertIn(word, self.note.read_text())

    def test_missing_package_without_notify_send(self):
        folder = self.root / "broken"
        (folder / "PySide6").mkdir(parents=True)
        (folder / "PySide6" / "__init__.py").write_text(
            "raise ImportError('gone', name='PySide6')\n"
        )
        done = self.run_window(PYTHONPATH=str(folder), PATH=str(folder))
        self.assertEqual(done.returncode, 1)
        self.assertTrue(done.stderr.startswith("error: PySide6"))
        self.assertNotIn("Traceback", done.stderr)

    def test_another_program_shows_the_message(self):
        """notify-send can be missing, or fail without a service."""
        folder = self.root / "broken"
        (folder / "PySide6").mkdir(parents=True)
        (folder / "PySide6" / "__init__.py").write_text(
            "raise ImportError('gone', name='PySide6')\n"
        )
        notify = self.root / "bin" / "notify-send"
        for name in ("kdialog", "zenity"):
            with self.subTest(name):
                tools = self.root / f"only-{name}"
                tools.mkdir()
                (tools / name).write_text(notify.read_text())
                (tools / name).chmod(0o755)
                (tools / "notify-send").write_text("#!/bin/sh\nexit 1\n")
                (tools / "notify-send").chmod(0o755)
                self.note.unlink(missing_ok=True)
                done = self.run_window(
                    PYTHONPATH=str(folder), PATH=str(tools)
                )
                self.assertEqual(done.returncode, 1)
                end = time.monotonic() + 10
                while not self.note.exists() or not self.note.read_text():
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.02)
                self.assertIn("PySide6", self.note.read_text())

    def test_window_and_entry_use_the_same_name(self):
        """Otherwise the desktop shows the window without the icon."""
        source = (PROJECT / "noxkeep/gui/app.py").read_text()
        self.assertIn(
            f'setDesktopFileName("{menu.entry_path().stem}")', source
        )

    def test_icon_can_be_drawn(self):
        self.assertFalse(QPixmap(str(ICON)).isNull())


OLD_ENTRY = b"[Desktop Entry]\nName=CloudVault\nX-CloudVault-Entry=true\n"
FOREIGN_ENTRY = b"[Desktop Entry]\nName=CloudVault\n"


class OldNameTestCase(unittest.TestCase):
    """Entries from the time when the program was called CloudVault."""

    def setUp(self):
        """Use private data and config folders."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        patcher = mock.patch.dict(
            os.environ,
            {"XDG_DATA_HOME": str(base), "XDG_CONFIG_HOME": str(base)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.kinds = (
            (menu.entry_path(), menu.add_entry, menu.remove_entry),
            (menu.login_path(), menu.add_login, menu.remove_login),
        )

    def old(self, path, data=OLD_ENTRY):
        """Write an entry with the old name next to path."""
        path.parent.mkdir(exist_ok=True)
        old = path.with_name("cloudvault.desktop")
        old.write_bytes(data)
        return old

    def test_adding_replaces_the_old_entry(self):
        """Only the entry with the new name is left."""
        for path, add, _ in self.kinds:
            with self.subTest(path.parent.name):
                old = self.old(path)
                add()
                self.assertTrue(path.exists())
                self.assertFalse(old.exists())

    def test_removing_removes_the_old_entry(self):
        """It counts as removed, with and without a new entry."""
        for path, add, remove in self.kinds:
            with self.subTest(path.parent.name):
                old = self.old(path)
                self.assertTrue(remove())
                self.assertFalse(old.exists())
                add()
                old = self.old(path)
                self.assertTrue(remove())
                self.assertEqual(list(path.parent.iterdir()), [])
                self.assertFalse(remove())

    def test_entry_of_another_program_stays(self):
        """Another program with the old name keeps its entry."""
        for path, add, remove in self.kinds:
            with self.subTest(path.parent.name):
                old = self.old(path, FOREIGN_ENTRY)
                add()
                self.assertTrue(remove())
                self.assertFalse(remove())
                self.assertEqual(old.read_bytes(), FOREIGN_ENTRY)

    def test_old_login_counts_as_another_one(self):
        """The window asks before it replaces the old login entry."""
        self.old(menu.login_path(), FOREIGN_ENTRY)
        self.assertFalse(menu.has_other_login())
        self.old(menu.login_path())
        self.assertTrue(menu.has_other_login())
        self.assertFalse(menu.has_login())
        menu.add_login()
        self.assertFalse(menu.has_other_login())
        self.assertTrue(menu.has_login())


if __name__ == "__main__":
    unittest.main()
