"""A stand-in for Google, so that the sign-in can be tested offline."""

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
        super().__init__()

    def answer(self, path: str, body: bytes) -> tuple[int, dict]:
        """Return the status and the data for one request."""
        path = urllib.parse.urlsplit(path).path
        self.requests.append(path)
        if path.endswith("/token"):
            form = urllib.parse.parse_qs(body.decode())
            if (
                form.get("client_id") != [CLIENT_ID]
                or form.get("client_secret") != [CLIENT_SECRET]
            ):
                return 401, {
                    "error": "invalid_client",
                    "error_description": "The client secret is invalid.",
                }
            assert form["code"] == ["made-up-code"], form
            return 200, {
                "token_type": "Bearer",
                "access_token": TOKEN,
                "refresh_token": REFRESH,
                "expires_in": 3599,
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
            return 200, {"files": []}
        return 404, {"error": {"code": 404, "message": "none"}}
