"""Vaults from the time when the program was called CloudVault.

``old_vault.json`` holds the files of a small vault that was made with the
last version of that name. It has no real data, and nothing else uses its
passphrase and its recovery code.
"""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from noxkeep.errors import RecoveryCodeError
from noxkeep.keys import KdfParams, from_recovery_code, to_recovery_code
from noxkeep.vault import open_vault, recover_vault, usual_folder

PASSPHRASE = "old test passphrase"
CODE = (
    "smooth ring taxi idle wheat sorry region pipe stem grant radar stereo "
    "timber return lawsuit fever velvet entire employ fatigue bubble top "
    "stock spike runway"
)
FILES = {
    "docs/hello.txt": "Hello from the old version.\n",
    "docs/grüezi.txt": "Grüezi\n",
}


class OldVaultTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "rclone.conf").touch()
        patcher = patch.dict(
            os.environ, {"RCLONE_CONFIG": str(self.root / "rclone.conf")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        stored = json.loads(
            Path(__file__).with_name("old_vault.json").read_text()
        )
        for name, data in stored.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(data))
        self.cloud = self.root / "cloud"
        config = self.root / "vault/config.json"
        document = json.loads(config.read_text())
        document["remote"] = str(self.cloud)
        config.write_text(json.dumps(document))

    def check_content(self, vault):
        listing = vault.list_all()
        self.assertEqual({file.path for file in listing.files}, set(FILES))
        self.assertIn("empty/inside", listing.empty_folders())
        target = self.root / "restored"
        report = vault.restore(target)
        self.assertEqual(report.failed, [])
        for name, text in FILES.items():
            self.assertEqual((target / name).read_text(), text)

    def test_open_with_the_passphrase(self):
        self.check_content(open_vault(self.root / "vault", PASSPHRASE))

    def test_open_with_the_recovery_code(self):
        folder = self.root / "new"
        recover_vault(
            folder, str(self.cloud), CODE, "another passphrase",
            params=KdfParams(memory_kib=64, iterations=1, lanes=1),
        )
        self.check_content(open_vault(folder, "another passphrase"))

    def test_upload_into_it(self):
        source = self.root / "new.txt"
        source.write_text("new")
        report = open_vault(self.root / "vault", PASSPHRASE).upload(source)
        self.assertEqual(report.done, ["new.txt"])
        listing = open_vault(self.root / "vault", PASSPHRASE).list_all()
        self.assertEqual(
            {file.path for file in listing.files}, {*FILES, "new.txt"}
        )

    def test_recovery_code_is_the_same(self):
        self.assertEqual(to_recovery_code(from_recovery_code(CODE)), CODE)
        words = CODE.split()
        words[0], words[1] = words[1], words[0]
        with self.assertRaises(RecoveryCodeError):
            from_recovery_code(" ".join(words))


class UsualFolderTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(Path, "home", return_value=Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.new = Path(tmp.name) / ".local/share/noxkeep"
        self.old = Path(tmp.name) / ".local/share/cloudvault"

    def put(self, folder, name="vault.key", kind="cloudvault-key"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps({"format": kind}))

    def test_new_name_without_a_vault(self):
        self.assertEqual(usual_folder(), self.new)

    def test_old_vault_is_found(self):
        self.put(self.old)
        self.assertEqual(usual_folder(), self.old)

    def test_old_vault_is_found_next_to_an_empty_new_folder(self):
        self.put(self.old)
        self.new.mkdir()
        self.assertEqual(usual_folder(), self.old)

    def test_new_vault_comes_first(self):
        for name in ("vault.key", "config.json"):
            with self.subTest(name):
                self.put(self.old)
                self.put(self.new, name)
                self.assertEqual(usual_folder(), self.new)
                (self.new / name).unlink()

    def test_folder_of_another_program_is_not_used(self):
        # Other programs have the name CloudVault too.
        self.put(self.old, "config.json", "other")
        for data in (
            b"", b"[]", b"[" * 60000, b"\xff", b'{"format": "other"}',
            b'{"format": ["cloudvault-key"]}',
        ):
            with self.subTest(data[:30]):
                (self.old / "vault.key").write_bytes(data)
                self.assertEqual(usual_folder(), self.new)

    def test_odd_files_do_not_stop_the_search(self):
        self.old.mkdir(parents=True)
        os.mkfifo(self.old / "vault.key")
        (self.old / "config.json").mkdir()
        self.assertEqual(usual_folder(), self.new)

    def test_old_vault_with_one_damaged_file_is_found(self):
        self.put(self.old, "config.json", "cloudvault-config")
        (self.old / "vault.key").write_bytes(b"damaged")
        self.assertEqual(usual_folder(), self.old)
