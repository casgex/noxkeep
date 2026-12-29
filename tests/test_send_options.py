"""How the running rclone sends files to Google Drive and OneDrive.

The servers are stand-ins; no sign-in page is needed.
"""

import json
import os
import re
import shutil
import unittest
from unittest.mock import patch

from noxkeep.control import Control
from noxkeep.errors import AccessEndedError
from noxkeep.remote import Remote
from noxkeep.source import CloudSource

from tests.fake_google import (
    CLIENT_ID,
    CLIENT_SECRET,
    FakeGoogle,
    _size_and_sum,
)
from tests.fake_microsoft import REFRESH, TOKEN, FakeMicrosoft
from tests.test_vault import VaultTestCase

MIB = 1024**2


class Pieces:
    """Takes a big file in pieces and keeps their sizes."""

    def __init__(self):
        self.pieces = []
        self.total = 0
        super().__init__()

    def take(self, headers, body):
        """Keep a piece; return whether it was the last one."""
        first, last, self.total = map(int, re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)", headers["Content-Range"]
        ).groups())
        assert (first, last) == (
            sum(self.pieces), sum(self.pieces) + len(body) - 1
        )
        self.pieces.append(len(body))
        return last + 1 == self.total


class Google(Pieces, FakeGoogle):
    """A Google Drive that takes big files."""

    def respond(self, method, path, headers, body):
        if "uploadType=resumable" in path:
            return 200, {}, ("Location", "https://www.googleapis.com/piece")
        if path == "/piece":
            if not self.take(headers, body):
                return 308, {}, ("Range", f"bytes=0-{sum(self.pieces) - 1}")
            return 200, {
                "id": "big", "name": "big",
                **_size_and_sum(bytes(self.total)),
                "mimeType": "application/octet-stream",
                "modifiedTime": "2026-01-01T00:00:00.000Z",
            }
        return super().respond(method, path, headers, body)


class Microsoft(Pieces, FakeMicrosoft):
    """A OneDrive that takes big files and can renew the access."""

    renews = False

    def respond(self, method, path, headers, body):
        if path.endswith("/createUploadSession"):
            return 200, {"uploadUrl": "https://graph.microsoft.com/piece"}
        if path == "/piece":
            if not self.take(headers, body):
                return 202, {
                    "nextExpectedRanges": [f"{sum(self.pieces)}-"]
                }
            return 201, {
                "id": "big", "name": "big", "size": self.total, "file": {},
                "parentReference": {"driveId": "drive-1", "id": "root"},
                "fileSystemInfo": {
                    "lastModifiedDateTime": "2026-01-01T00:00:00Z"
                },
            }
        if self.renews and path.endswith("/token"):
            return 200, {
                "token_type": "Bearer", "access_token": "a-newer-token",
                "refresh_token": "a-newer-refresh", "expires_in": 3600,
            }
        return super().respond(method, path, headers, body)


@unittest.skipIf(shutil.which("rclone") is None, "rclone is not installed")
class SendOptionsTestCase(VaultTestCase):
    """Big pieces, with every way to name an account."""

    def setUp(self):
        super().setUp()
        runtime = self.root / "run"
        runtime.mkdir(mode=0o700)
        self.settings = self.root / "rclone.conf"
        self.set(
            RCLONE_CONFIG=self.settings, HOME=self.root,
            XDG_RUNTIME_DIR=runtime,
        )
        self.big = self.root / "big"
        with open(self.big, "wb") as handle:
            handle.truncate(45 * MIB)

    def set(self, **values):
        """Set variables until the end of the test."""
        patcher = patch.dict(
            os.environ, {key: str(value) for key, value in values.items()}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def cloud(self, kind, more="", expiry="2999-01-01T00:00:00Z"):
        """Return a stand-in, known to rclone as the account "mine"."""
        fake = {"drive": Google, "onedrive": Microsoft}[kind]()
        self.addCleanup(fake.close)
        self.set(**fake.env)
        token = json.dumps({
            "access_token": TOKEN, "token_type": "Bearer",
            "refresh_token": REFRESH, "expiry": expiry,
        })
        self.settings.write_text(
            f"[mine]\ntype = {kind}\ntoken = {token}\n"
            f"client_id = {CLIENT_ID}\nclient_secret = {CLIENT_SECRET}\n"
            f"drive_id = drive-1\ndrive_type = personal\n{more}"
        )
        return fake

    def test_pieces(self):
        google, microsoft = [32 * MIB, 13 * MIB], [40 * MIB, 5 * MIB]
        for kind, target, more, pieces in (
            ("drive", "mine:", "", google),
            ("drive", "mine:", "chunk_size = 8M\n", google),
            ("drive", "mine,skip_gdocs=true:", "", google),
            ("onedrive", "mine:", "", microsoft),
            ("onedrive", "mine:", "chunk_size = 10M\n", microsoft),
            # What is in the target itself counts most.
            ("onedrive", "mine,chunk_size=20M:", "",
             [20 * MIB, 20 * MIB, 5 * MIB]),
        ):
            with self.subTest(kind=kind, target=target, more=more):
                fake = self.cloud(kind, more)
                remote = Remote(target)
                remote.control = Control()
                with remote.connected():
                    remote.upload(self.big, "big", check=False)
                self.assertEqual(fake.pieces, pieces)

    def test_the_rclone_of_an_import(self):
        fake = self.cloud("onedrive")
        remote = Remote("mine:")
        remote.control = Control()
        with CloudSource("mine:v").open(Control()) as source:
            with patch("noxkeep.remote._running") as another:
                with remote.connected(source.rclone):
                    remote.upload(self.big, "big", check=False)
        another.assert_not_called()
        self.assertEqual(fake.pieces, [40 * MIB, 5 * MIB])

    def test_an_ended_access_is_recognised(self):
        """With the options, rclone adds a mark to the name."""
        for kind, own in (("drive", "16M"), ("onedrive", "20M")):
            fake = self.cloud(kind, expiry="2020-01-01T00:00:00Z")
            fake.token_error = "invalid_grant"
            for target in ("mine:v", f"mine,chunk_size={own}:v"):
                remote = Remote(target)
                with self.subTest(kind=kind, target=target):
                    with self.assertRaises(AccessEndedError) as caught:
                        with remote.connected():
                            remote.names("index")
                    self.assertEqual(caught.exception.account, "mine")

    def test_a_renewed_access_is_kept_for_the_account(self):
        fake = self.cloud("onedrive", expiry="2020-01-01T00:00:00Z")
        fake.renews = True
        remote = Remote("mine:")
        with remote.connected():
            remote.names("index")
        text = self.settings.read_text()
        self.assertIn("a-newer-refresh", text)
        self.assertEqual(re.findall(r"^\[.*", text, re.M), ["[mine]"])


if __name__ == "__main__":
    unittest.main()
