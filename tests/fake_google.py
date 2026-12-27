"""A stand-in for Google, so that the sign-in can be tested offline."""

import hashlib
import urllib.parse

from tests.fake_microsoft import REFRESH, TOKEN, FakeMicrosoft

CLIENT_ID = "123-made-up.apps.googleusercontent.com"
CLIENT_SECRET = "made-up-client-secret"


class FakeGoogle(FakeMicrosoft):
    """The servers of Google that rclone talks to."""

    hosts = ("oauth2.googleapis.com", "www.googleapis.com")

    def __init__(self) -> None:
        """Start listening."""
        # Why the Drive API refuses, or "".
        self.refusal = ""
        # rclone has an ID of its own for accounts without one.
        self.any_client = False
        super().__init__()

    def answer(self, path: str, body: bytes) -> tuple[int, dict | bytes]:
        """Return the status and the data for one request."""
        path, query = urllib.parse.urlsplit(path)[2:4]
        self.requests.append(path)
        if path.endswith("/token"):
            form = urllib.parse.parse_qs(body.decode())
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
                # An access from before the test, which has ended.
                return 400, {"error": "invalid_grant"}
            assert form["code"] == ["made-up-code"], form
            return 200, {
                "token_type": "Bearer",
                "access_token": TOKEN,
                "refresh_token": REFRESH,
                "expires_in": 3599,
            }
        if self.taken_back:
            reason = {"reason": "authError", "message": "Invalid Credentials"}
            return 401, {
                "error": {
                    "code": 401,
                    "message": "Invalid Credentials",
                    "errors": [reason],
                }
            }
        if self.refusal:
            return 403, {
                "error": {
                    "code": 403,
                    "message": "Refused for project 12345.",
                    "errors": [{"reason": self.refusal, "message": "No."}],
                }
            }
        if path == "/drive/v3/files/root":
            return 200, {"id": "root-id"}
        if path == "/drive/v3/files":
            wanted = urllib.parse.parse_qs(query)["q"][0]
            return 200, {
                "files": [
                    self._item(entry)
                    for entry in self.vault
                    if f"'{entry[2].replace('root', 'root-id')}' in" in wanted
                    and ("name=" not in wanted or f"'{entry[1]}'" in wanted)
                ]
            }
        file = path.removeprefix("/drive/v3/files/")
        if file in self.content and "alt=media" in query:
            return 200, self.content[file]
        return 404, {"error": {"code": 404, "message": "none"}}

    def _item(self, entry: tuple[str, str, str]) -> dict:
        """Describe one entry of the vault."""
        number, name, folder = entry
        is_file = "." in name
        kind = "octet-stream" if is_file else "vnd.google-apps.folder"
        content = self.content.get(number, b"")
        checksum = hashlib.md5(content, usedforsecurity=False).hexdigest()
        return {
            **({"md5Checksum": checksum} if is_file else {}),
            "id": number,
            "name": name,
            "size": str(len(content)),
            "mimeType": f"application/{kind}",
            "parents": [folder.replace("root", "root-id")],
            "modifiedTime": "2026-01-01T00:00:00.000Z",
        }
