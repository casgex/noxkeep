"""A stand-in for Google: the sign-in and a small Google Drive, offline.

There are two accesses, as in the real one: with ``drive.file`` a program
sees and changes only what it made itself, and with ``drive.readonly`` it
sees everything and changes nothing.
"""

import hashlib
import json
import re
import threading
import urllib.parse
from email.message import Message
from typing import Callable

from tests.fake_microsoft import (
    CODE,
    READ_CODE,
    REFRESH,
    TOKEN,
    FakeMicrosoft,
)

CLIENT_ID = "123-made-up.apps.googleusercontent.com"
CLIENT_SECRET = "made-up-client-secret"
READ_TOKEN = "made-up-reading-token"
READ_REFRESH = "made-up-reading-refresh"
FILE, READONLY = "drive.file", "drive.readonly"
_ACCESS = {f"Bearer {TOKEN}": FILE, f"Bearer {READ_TOKEN}": READONLY}
# What Google gives for a code or a refresh token.
_TOKENS = {
    CODE: (TOKEN, REFRESH),
    REFRESH: (TOKEN, REFRESH),
    READ_CODE: (READ_TOKEN, READ_REFRESH),
    READ_REFRESH: (READ_TOKEN, READ_REFRESH),
}
GOOGLE = "application/vnd.google-apps."
_FOLDER = GOOGLE + "folder"
_SHORTCUT = GOOGLE + "shortcut"
_OFFICE = "application/vnd.openxmlformats-officedocument."
_FORMATS = {
    GOOGLE + "document": [
        "application/pdf", "text/plain",
        _OFFICE + "wordprocessingml.document",
    ],
    GOOGLE + "spreadsheet": [
        "text/csv", _OFFICE + "spreadsheetml.sheet",
    ],
    GOOGLE + "presentation": [
        "application/pdf", _OFFICE + "presentationml.presentation",
    ],
    GOOGLE + "drawing": ["image/png", "image/svg+xml"],
    GOOGLE + "script": [GOOGLE + "script+json"],
}


def _error(code: int, reason: str, message: str) -> tuple[int, dict]:
    """Return an answer that refuses a request."""
    return code, {
        "error": {
            "code": code,
            "message": message,
            "errors": [{"reason": reason, "message": message}],
        }
    }


class FakeGoogle(FakeMicrosoft):
    """The servers of Google that rclone talks to."""

    hosts = (
        "oauth2.googleapis.com", "www.googleapis.com", "docs.google.com"
    )

    def __init__(self) -> None:
        """Start listening.

        ``vault`` and ``content`` have what the program made itself.
        """
        # Why the Drive API refuses, or "".
        self.refusal = ""
        # rclone has an ID of its own for accounts without one.
        self.any_client = False
        # Whether the user reads with another account, without the vault.
        self.foreign = False
        # Accesses that the user took back.
        self.ended: set[str] = set()
        # What the user has in the Drive, by its id.
        self.others: dict[str, dict] = {}
        # The method, path and access of each request; "" is no access.
        self.log: list[tuple[str, str, str]] = []
        # Called with the id before the content of a file is sent.
        self.before_content: Callable[[str], None] = lambda number: None
        self._made = 0
        self._lock = threading.Lock()
        super().__init__()

    def put(
        self,
        name: str,
        content: bytes = b"",
        folder: str = "root",
        kind: str = "application/octet-stream",
        **more: object,
    ) -> str:
        """Add a file of the user; return its id. Later ones are higher."""
        self._made += 1
        number = f"made-up-id-of-the-user-{self._made:04d}"
        self.others[number] = {
            "name": name, "mimeType": kind, "content": content,
            "parents": ["root-id" if folder == "root" else folder], **more,
        }
        return number

    def put_folder(self, name: str, folder: str = "root") -> str:
        """Add a folder of the user; return its id."""
        return self.put(name, folder=folder, kind=_FOLDER)

    def put_document(
        self, kind: str, name: str, content: bytes = b"",
        folder: str = "root",
    ) -> str:
        """Add a document of Google, such as a "spreadsheet"."""
        return self.put(name, content, folder, GOOGLE + kind)

    def put_shortcut(
        self, name: str, target: str, folder: str = "root"
    ) -> str:
        """Add a shortcut to the entry ``target``."""
        kind = self.others[target]["mimeType"]
        return self.put(
            name, folder=folder, kind=_SHORTCUT,
            shortcutDetails={"targetId": target, "targetMimeType": kind},
        )

    def respond(
        self, method: str, path: str, headers: Message, body: bytes
    ) -> tuple[int, dict | bytes]:
        """Return the status and the data for one request."""
        path, query_text = urllib.parse.urlsplit(path)[2:4]
        query = urllib.parse.parse_qs(query_text)
        access = _ACCESS.get(headers.get("Authorization", ""), "")
        self.requests.append(path)
        self.log.append((method, path, access))
        if path.endswith("/token"):
            return self._token(urllib.parse.parse_qs(body.decode()))
        if path == "/revoke":
            return 200, {}
        if self.taken_back or not access or access in self.ended:
            return _error(401, "authError", "Invalid Credentials")
        if self.refusal:
            return _error(403, self.refusal, "Refused for project 12345.")
        if method != "GET":
            if access == READONLY:
                return _error(
                    403, "insufficientPermissions",
                    "Request had insufficient authentication scopes.",
                )
            with self._lock:
                return self._change(method, path, query, headers, body)
        number = path.removeprefix("/drive/v3/files/")
        if path == "/export":
            number = query["id"][0]
        if path == "/export" or query.get("alt") == ["media"]:
            item = self._items(access).get(number)
            if item is None or (path == "/export") != (
                "exportLinks" in item
            ):
                return _error(404, "notFound", f"File not found: {number}.")
            self.before_content(number)
            if number in self.others:
                return 200, self.others[number]["content"]
            return 200, self.content[number]
        return self._look(path, number, query, access)

    def _token(self, form: dict[str, list[str]]) -> tuple[int, dict]:
        """Give a token for a code or a refresh token."""
        if self.token_error:
            return 400, {"error": self.token_error}
        if not self.any_client and (
            form.get("client_id") != [CLIENT_ID]
            or form.get("client_secret") != [CLIENT_SECRET]
        ):
            return 401, {
                "error": "invalid_client",
                "error_description": "The client secret is invalid.",
            }
        if form["grant_type"] == ["refresh_token"]:
            [given] = form["refresh_token"]
            token = _TOKENS.get(given, ("",))[0]
            if not token or _ACCESS[f"Bearer {token}"] in self.ended:
                # An access from before the test, or one that has ended.
                return 400, {"error": "invalid_grant"}
        else:
            [given] = form["code"]
            assert given in (CODE, READ_CODE), form
        token, refresh = _TOKENS[given]
        return 200, {
            "token_type": "Bearer",
            "access_token": token,
            "refresh_token": refresh,
            "expires_in": 3599,
        }

    def _look(
        self, path: str, number: str, query: dict[str, list[str]],
        access: str,
    ) -> tuple[int, dict]:
        """Answer a question about the Drive."""
        if path == "/drive/v3/about":
            return 200, {
                "exportFormats": _FORMATS,
                "importFormats": {},
                "storageQuota": {
                    "limit": "1000000", "usage": "400000",
                    "usageInDrive": "300000", "usageInDriveTrash": "0",
                },
            }
        if path == "/drive/v3/files/root":
            return 200, {"id": "root-id"}
        items = self._items(access)
        if path == "/drive/v3/files":
            return 200, {
                "files": [
                    item for item in items.values()
                    if _is_wanted(item, query["q"][0])
                ]
            }
        if number in items:
            return 200, items[number]
        return _error(404, "notFound", f"File not found: {number}.")

    def _change(
        self, method: str, path: str, query: dict[str, list[str]],
        headers: Message, body: bytes,
    ) -> tuple[int, dict]:
        """Make a folder or a small file, or move one to the trash."""
        content = b""
        if path == "/upload/drive/v3/files" and method == "POST":
            assert query["uploadType"] == ["multipart"], query
            mark = headers.get_param("boundary", header="Content-Type")
            _none, first, second, _end = body.split(b"--" + mark.encode())
            body = first.split(b"\r\n\r\n", 1)[1]
            content = second.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        elif path == "/drive/v3/files" and method == "POST":
            assert json.loads(body)["mimeType"] == _FOLDER, body
        else:
            number = path.removeprefix("/drive/v3/files/")
            assert (method, json.loads(body)) == ("PATCH", {"trashed": True})
            if number not in self._items(FILE):
                return _error(404, "notFound", f"File not found: {number}.")
            self.vault = [one for one in self.vault if one[0] != number]
            return 200, {}
        wanted = json.loads(body)
        self._made += 1
        number = f"made-up-id-of-the-program-{self._made:04d}"
        [folder] = wanted["parents"]
        self.vault = [*self.vault, (number, wanted["name"], folder)]
        self.content[number] = content
        return 200, self._items(FILE)[number]

    def _items(self, access: str) -> dict[str, dict]:
        """Describe all entries that ``access`` can see, by their id."""
        found = {}
        if access == FILE or not self.foreign:
            found = {entry[0]: self._item(entry) for entry in self.vault}
        if access == READONLY:
            for number, entry in self.others.items():
                kind = entry["mimeType"]
                item = {
                    "modifiedTime": "2026-01-01T00:00:00.000Z",
                    **entry, "id": number,
                }
                content = item.pop("content")
                if kind in _FORMATS:
                    item["exportLinks"] = {
                        one: f"https://docs.google.com/export?id={number}"
                        for one in _FORMATS[kind]
                    }
                elif not kind.startswith(GOOGLE):
                    item.update(_size_and_sum(content))
                found[number] = item
        return found

    def _item(self, entry: tuple[str, str, str]) -> dict:
        """Describe one entry of the vault."""
        number, name, folder = entry
        is_file = "." in name
        content = self.content.get(number, b"")
        return {
            **(_size_and_sum(content) if is_file else {}),
            "id": number,
            "name": name,
            "mimeType": "application/octet-stream" if is_file else _FOLDER,
            "parents": ["root-id" if folder == "root" else folder],
            "modifiedTime": "2026-01-01T00:00:00.000Z",
        }


def _size_and_sum(content: bytes) -> dict[str, str]:
    """Return what Google tells about the content of a file."""
    checksum = hashlib.md5(content, usedforsecurity=False).hexdigest()
    return {"size": str(len(content)), "md5Checksum": checksum}


def _is_wanted(item: dict, query: str) -> bool:
    """Return whether an entry is in the answer to a query of rclone."""
    parents = re.findall(r"'([^']*)' in parents", query)
    names = [
        re.sub(r"\\(.)", r"\1", name).casefold()
        for name in re.findall(r"name='((?:[^'\\]|\\.)*)'", query)
    ]
    kinds = re.findall(r"mimeType='([^']*)'", query)
    return (
        item["parents"][0] in parents
        and (not names or item["name"].casefold() in names)
        and (not kinds or item["mimeType"] in kinds)
        and f"mimeType!='{item['mimeType']}'" not in query
    )
