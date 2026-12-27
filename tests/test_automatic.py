"""Tests for cloudvault.automatic, using temporary folders only."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from cloudvault.automatic import (
    DEFAULT_INTERVAL,
    INTERVALS,
    NAME,
    Settings,
    add,
    check_new,
    load,
    remove,
    save,
)
from cloudvault.errors import VaultStateError

_DAMAGED = "the settings of the automatic uploads are damaged"


class AutomaticTestCase(unittest.TestCase):
    """Shared temporary folders and helpers for automatic tests."""

    def setUp(self) -> None:
        """Make a temporary vault folder."""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.settings_path = self.vault / NAME

    def make_folder(self, *parts: str) -> Path:
        """Make and return a folder below the temporary root."""
        folder = self.root.joinpath(*parts)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write_raw(self, data: bytes) -> None:
        """Write raw bytes as the settings file."""
        self.settings_path.write_bytes(data)

    def write_document(self, document: object) -> None:
        """Write ``document`` as JSON in the settings file."""
        self.write_raw(json.dumps(document).encode("utf-8"))

    def valid_document(self) -> dict[str, object]:
        """Return a valid settings document for the example in the task."""
        return {
            "format": "cloudvault-automatic",
            "version": 1,
            "every": 60,
            "folders": ["/home/me/Documents"],
        }

    def assert_damaged(self, data: bytes) -> None:
        """Assert that loading ``data`` raises the damaged error."""
        self.write_raw(data)
        with self.assertRaises(VaultStateError) as caught:
            load(self.vault)
        self.assertEqual(str(caught.exception), _DAMAGED)

    def assert_damaged_document(self, document: object) -> None:
        """Assert that loading this JSON document is damaged."""
        self.assert_damaged(json.dumps(document).encode("utf-8"))

    def assert_check_error(
        self, folder: Path, settings: Settings, message: str
    ) -> None:
        """Assert that choosing ``folder`` fails with ``message``."""
        with self.assertRaises(ValueError) as caught:
            check_new(folder, settings, self.vault)
        self.assertEqual(str(caught.exception), message)

    def assert_mode(self, path: Path, expected: int) -> None:
        """Assert the permission bits of ``path``."""
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), expected)

    def stored(self, folder: Path) -> Path:
        """Return ``folder`` as ``check_new`` should store it."""
        return Path(os.path.realpath(folder.parent)) / folder.name


class LoadTestCase(AutomaticTestCase):
    """Tests for ``load``."""

    def test_constants(self) -> None:
        """The file name, intervals and default are as specified."""
        self.assertEqual(NAME, "automatic.json")
        self.assertEqual(INTERVALS, (15, 60, 1440))
        self.assertEqual(DEFAULT_INTERVAL, 60)

    def test_load_missing_file_returns_default(self) -> None:
        """No settings file means the default settings."""
        self.assertFalse(self.settings_path.exists())
        self.assertEqual(load(self.vault), Settings())
        self.assertEqual(load(self.vault).folders, ())
        self.assertEqual(load(self.vault).every, 60)

    def test_load_valid_document(self) -> None:
        """A valid document loads, and folders need not exist."""
        self.write_document(self.valid_document())
        self.assertEqual(
            load(self.vault),
            Settings(folders=(Path("/home/me/Documents"),), every=60),
        )

    def test_load_not_json_is_damaged(self) -> None:
        """Text that is not JSON is damaged."""
        self.assert_damaged(b"not json")

    def test_load_top_level_not_object_is_damaged(self) -> None:
        """A JSON value that is not an object is damaged."""
        for document in ([], "text", 42, None):
            with self.subTest(document=document):
                self.assert_damaged_document(document)

    def test_load_duplicate_field_is_damaged(self) -> None:
        """A repeated JSON field is damaged."""
        raw = (
            b'{"format": "cloudvault-automatic", '
            b'"format": "cloudvault-automatic", '
            b'"version": 1, "every": 60, "folders": []}'
        )
        self.assert_damaged(raw)

    def test_load_missing_field_is_damaged(self) -> None:
        """A missing field makes the settings damaged."""
        for key in ("format", "version", "every", "folders"):
            with self.subTest(key=key):
                document = self.valid_document()
                del document[key]
                self.assert_damaged_document(document)

    def test_load_extra_field_is_damaged(self) -> None:
        """An extra field makes the settings damaged."""
        document = self.valid_document()
        document["extra"] = 1
        self.assert_damaged_document(document)

    def test_load_wrong_values_are_damaged(self) -> None:
        """Wrong types and values make the settings damaged."""
        cases = [
            {"format": "other"},
            {"format": 1},
            {"version": 2},
            {"version": True},
            {"version": "1"},
            {"version": 1.0},
            {"every": 30},
            {"every": 0},
            {"every": True},
            {"every": "60"},
            {"every": 60.0},
            {"folders": "/home/me/Documents"},
            {"folders": {"one": "/home/me/Documents"}},
        ]
        for change in cases:
            with self.subTest(change=change):
                document = self.valid_document()
                document.update(change)
                self.assert_damaged_document(document)

    def test_load_bad_folders_are_damaged(self) -> None:
        """Bad folder entries make the settings damaged."""
        cases = [
            [123],
            [None],
            [True],
            ["relative/docs"],
            ["/a/docs/.."],
            ["/a/./docs"],
            ["/a/\ud800"],
            [""],
            ["/a/\x00b"],
            ["/a/docs", "/a/docs"],
            ["/a/docs/", "/a/docs"],
            ["/a/docs", "/b/docs"],
        ]
        for folders in cases:
            with self.subTest(folders=folders):
                document = self.valid_document()
                document["folders"] = folders
                self.assert_damaged_document(document)

    def test_load_settings_file_as_folder_is_damaged(self) -> None:
        """A folder in place of the settings file is damaged."""
        self.settings_path.mkdir()
        with self.assertRaises(VaultStateError) as caught:
            load(self.vault)
        self.assertEqual(str(caught.exception), _DAMAGED)


class SaveTestCase(AutomaticTestCase):
    """Tests for ``save``."""

    def test_save_writes_file_and_loads_back(self) -> None:
        """Saved folders keep their order and interval."""
        first = self.make_folder("first")
        second = self.make_folder("second")
        settings = Settings(folders=(first, second), every=15)
        save(self.vault, settings)
        self.assertEqual(load(self.vault), settings)
        self.assertEqual(
            json.loads(self.settings_path.read_text(encoding="utf-8")),
            {
                "format": "cloudvault-automatic",
                "version": 1,
                "every": 15,
                "folders": [str(first), str(second)],
            },
        )

    def test_save_empty_default_still_writes_file(self) -> None:
        """No folders and the default interval still write a file."""
        save(self.vault, Settings())
        self.assertTrue(self.settings_path.is_file())
        self.assertEqual(load(self.vault), Settings())
        self.assertEqual(
            json.loads(self.settings_path.read_text(encoding="utf-8")),
            {
                "format": "cloudvault-automatic",
                "version": 1,
                "every": 60,
                "folders": [],
            },
        )

    def test_save_file_mode_is_0600(self) -> None:
        """The settings file has mode 0600."""
        save(self.vault, Settings())
        self.assert_mode(self.settings_path, 0o600)

    def test_save_replaces_existing_file(self) -> None:
        """Saving again replaces the old file and keeps mode 0600."""
        first = self.make_folder("first")
        save(self.vault, Settings(folders=(first,), every=15))
        second = self.make_folder("second")
        updated = Settings(folders=(second,), every=1440)
        save(self.vault, updated)
        self.assertEqual(load(self.vault), updated)
        self.assert_mode(self.settings_path, 0o600)

    def test_save_each_interval(self) -> None:
        """Each allowed interval saves and loads back."""
        for interval in INTERVALS:
            with self.subTest(interval=interval):
                save(self.vault, Settings(every=interval))
                self.assertEqual(load(self.vault).every, interval)

    def test_save_and_load_surrogate_name(self) -> None:
        """A name with undecodable bytes survives save and load."""
        raw = os.path.join(os.fsencode(self.root), b"bad-\xff")
        os.mkdir(raw)
        folder = Path(os.fsdecode(raw))
        self.assertIn("\udcff", folder.name)
        save(self.vault, Settings(folders=(folder,), every=1440))
        self.assertIn(b"\\udcff", self.settings_path.read_bytes())
        self.assertEqual(
            load(self.vault),
            Settings(folders=(folder,), every=1440),
        )


class CheckNewTestCase(AutomaticTestCase):
    """Tests for ``check_new``."""

    def test_check_new_accepts_folder(self) -> None:
        """A plain folder is returned in stored form."""
        docs = self.make_folder("docs")
        self.assertEqual(
            check_new(docs, Settings(), self.vault), self.stored(docs)
        )

    def test_check_new_relative_folder(self) -> None:
        """A relative folder is made absolute."""
        docs = self.make_folder("docs")
        old = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(
                check_new(Path("docs"), Settings(), self.vault),
                self.stored(docs),
            )
        finally:
            os.chdir(old)

    def test_check_new_resolves_symlinked_parent(self) -> None:
        """Only the parent is resolved; the last part is kept as given."""
        real = self.make_folder("real")
        docs = real / "docs"
        docs.mkdir()
        alias = self.root / "alias"
        os.symlink(real, alias)
        self.assertEqual(
            check_new(alias / "docs", Settings(), self.vault),
            Path(os.path.realpath(real)) / "docs",
        )

    def test_check_new_missing_folder(self) -> None:
        """A missing folder is not a folder."""
        self.assert_check_error(
            self.root / "missing", Settings(), "this is not a folder"
        )

    def test_check_new_file(self) -> None:
        """A file is not a folder."""
        path = self.root / "file.txt"
        path.write_text("data", encoding="utf-8")
        self.assert_check_error(
            path, Settings(), "this is not a folder"
        )

    def test_check_new_symlink_to_folder(self) -> None:
        """A symbolic link is not a folder."""
        docs = self.make_folder("docs")
        link = self.root / "link"
        os.symlink(docs, link)
        self.assert_check_error(
            link, Settings(), "this is not a folder"
        )

    def test_check_new_dangling_symlink(self) -> None:
        """A dangling symbolic link is not a folder."""
        link = self.root / "link"
        os.symlink(self.root / "gone", link)
        self.assert_check_error(
            link, Settings(), "this is not a folder"
        )

    def test_check_new_vault_folder(self) -> None:
        """The vault folder itself belongs to the vault."""
        self.assert_check_error(
            self.vault, Settings(), "this folder belongs to the vault"
        )

    def test_check_new_inside_vault(self) -> None:
        """A folder inside the vault belongs to the vault."""
        inside = self.vault / "inside"
        inside.mkdir()
        self.assert_check_error(
            inside, Settings(), "this folder belongs to the vault"
        )

    def test_check_new_folder_containing_vault_is_allowed(self) -> None:
        """A folder that contains the vault folder is allowed."""
        self.assertEqual(
            check_new(self.root, Settings(), self.vault),
            Path(os.path.realpath(self.root)),
        )

    def test_check_new_already_on_list(self) -> None:
        """The same folder is already on the list."""
        docs = self.make_folder("docs")
        self.assert_check_error(
            docs, Settings(folders=(docs,)),
            "this folder is already on the list",
        )

    def test_check_new_already_on_list_by_inode(self) -> None:
        """The same folder by device and inode is already on the list."""
        real = self.make_folder("real")
        docs = real / "docs"
        docs.mkdir()
        alias = self.root / "alias"
        os.symlink(real, alias)
        self.assert_check_error(
            alias / "docs", Settings(folders=(docs,)),
            "this folder is already on the list",
        )

    def test_check_new_inside_listed_folder(self) -> None:
        """A folder inside a listed folder is refused."""
        parent = self.make_folder("parent")
        child = parent / "child"
        child.mkdir()
        self.assert_check_error(
            child, Settings(folders=(parent,)),
            'this folder is inside "parent", '
            "which is already on the list",
        )

    def test_check_new_contains_listed_folder(self) -> None:
        """A folder containing a listed folder is refused."""
        parent = self.make_folder("parent")
        child = parent / "child"
        child.mkdir()
        self.assert_check_error(
            parent, Settings(folders=(child,)),
            'this folder contains "child", '
            "which is already on the list",
        )

    def test_check_new_same_last_name(self) -> None:
        """A folder with the same last name as a listed one is refused."""
        listed = self.make_folder("one", "docs")
        candidate = self.make_folder("two", "docs")
        self.assert_check_error(
            candidate, Settings(folders=(listed,)),
            'another folder on the list is called "docs" too',
        )

    def test_check_new_whole_disk(self) -> None:
        """The whole disk cannot be chosen."""
        self.assert_check_error(
            Path("/"), Settings(), "the whole disk cannot be chosen"
        )

    def test_check_new_missing_listed_folder_does_not_stop(self) -> None:
        """A listed folder that no longer exists does not stop a check."""
        docs = self.make_folder("docs")
        settings = Settings(folders=(self.root / "gone",))
        self.assertEqual(
            check_new(docs, settings, self.vault), self.stored(docs)
        )

    def test_check_new_missing_listed_folder_same_name(self) -> None:
        """A missing listed folder still blocks the same last name."""
        candidate = self.make_folder("other", "docs")
        settings = Settings(folders=(self.root / "gone" / "docs",))
        self.assert_check_error(
            candidate, settings,
            'another folder on the list is called "docs" too',
        )


class AddRemoveTestCase(AutomaticTestCase):
    """Tests for ``add`` and ``remove``."""

    def test_add_appends_and_keeps_interval(self) -> None:
        """Adding keeps the interval and does not change the original."""
        first = self.make_folder("first")
        second = self.make_folder("second")
        base = Settings(every=15)
        with_first = add(base, first)
        with_both = add(with_first, second)
        self.assertEqual(base, Settings(every=15))
        self.assertEqual(
            with_first, Settings(folders=(first,), every=15)
        )
        self.assertEqual(
            with_both, Settings(folders=(first, second), every=15)
        )
        self.assertIsNot(with_first, base)

    def test_remove_existing(self) -> None:
        """Removing takes a folder out and keeps the interval."""
        first = self.make_folder("first")
        second = self.make_folder("second")
        base = Settings(folders=(first, second), every=1440)
        result = remove(base, first)
        self.assertEqual(
            result, Settings(folders=(second,), every=1440)
        )
        self.assertEqual(
            base, Settings(folders=(first, second), every=1440)
        )

    def test_remove_unknown_changes_nothing(self) -> None:
        """Removing an unknown folder changes nothing."""
        first = self.make_folder("first")
        base = Settings(folders=(first,), every=15)
        result = remove(base, self.root / "unknown")
        self.assertEqual(result, base)
        self.assertIsNot(result, base)

    def test_remove_from_empty(self) -> None:
        """Removing from empty settings stays empty."""
        self.assertEqual(remove(Settings(), self.root / "docs"), Settings())


if __name__ == "__main__":
    unittest.main()
