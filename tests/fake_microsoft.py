"""A stand-in for Microsoft, so that the sign-in can be tested offline.

rclone reaches it through the usual proxy variables and trusts it only
because the tests say so. It answers just what rclone asks for.
"""

import datetime
import http.client
import json
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HOSTS = ("login.microsoftonline.com", "graph.microsoft.com")
TOKEN = "made-up-access-token"
REFRESH = "made-up-refresh-token"
CODE = "made-up-code"
# For an access to Google Drive that sees everything but only reads.
READ_CODE = "made-up-reading-code"
# A small vault in the cloud: the id, name and folder of each entry.
VAULT = [
    ("f1", "noxkeep", "root"),
    ("f2", "index", "f1"),
    ("f3", "000000000001.cvlt", "f2"),
]


def _certificate(folder: Path, hosts: tuple[str, ...]) -> Path:
    """Write a new certificate with its key, valid for one day."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - day)
        .not_valid_after(now + day)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(True, None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = folder / "test-certificate"
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


class FakeMicrosoft:
    """The two servers of Microsoft that rclone talks to."""

    hosts = HOSTS

    def __init__(self) -> None:
        """Start listening."""
        self.drives = [("drive-1", "OneDrive")]
        self.token_error = ""
        self.unusable: list[str] = []
        # Whether the access was taken back before it ran out.
        self.taken_back = False
        self.vault: list[tuple[str, str, str]] = []
        # What is in a file, by its id.
        self.content: dict[str, bytes] = {}
        self.requests: list[str] = []
        self._temp = tempfile.TemporaryDirectory()
        self._cert = _certificate(Path(self._temp.name), self.hosts)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self._cert)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            """Answers as a proxy first, then as Microsoft."""

            protocol_version = "HTTP/1.1"

            def do_CONNECT(self) -> None:
                """Play the server that rclone wants to reach."""
                if self.path.removesuffix(":443") not in fake.hosts:
                    fake.requests.append(f"UNEXPECTED {self.path}")
                    self.send_error(403)
                    return
                self.send_response(200)
                self.end_headers()
                self.connection = context.wrap_socket(
                    self.connection, server_side=True
                )
                self.rfile = self.connection.makefile("rb")
                self.wfile = self.connection.makefile("wb", 0)
                self.close_connection = False

            def finish(self) -> None:
                """Close the encrypted connection too."""
                super().finish()
                self.connection.close()

            def do_GET(self) -> None:
                """Answer a question about the account."""
                self._answer(b"")

            def do_POST(self) -> None:
                """Exchange the code for a token."""
                if self.headers.get("Transfer-Encoding") != "chunked":
                    size = int(self.headers.get("Content-Length", 0))
                    self._answer(self.rfile.read(size))
                    return
                body = b""
                while size := int(self.rfile.readline(), 16):
                    body += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
                self._answer(body)

            do_PATCH = do_PUT = do_DELETE = do_POST

            def _answer(self, body: bytes) -> None:
                status, data, *more = fake.respond(
                    self.command, self.path, self.headers, body
                )
                text = data
                if not isinstance(data, bytes):
                    text = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(text)))
                for name, value in more:
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(text)
                except OSError:
                    # rclone was stopped in the middle.
                    self.close_connection = True

            def log_message(self, *_args) -> None:
                """Stay quiet."""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever)
        self._thread.start()

    @property
    def env(self) -> dict[str, str]:
        """Return the variables that lead rclone here."""
        proxy = f"http://127.0.0.1:{self._server.server_port}"
        return {
            "HTTPS_PROXY": proxy,
            "HTTP_PROXY": proxy,
            "NO_PROXY": "",
            "SSL_CERT_FILE": str(self._cert),
        }

    def close(self) -> None:
        """Stop listening."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self._temp.cleanup()

    def respond(
        self, _method: str, path: str, _headers: Message, body: bytes
    ) -> tuple[int, dict | bytes]:
        """Return the status and the data for one request."""
        return self.answer(path, body)

    def answer(self, path: str, body: bytes) -> tuple[int, dict | bytes]:
        """Return the status and the data for one request."""
        path = urllib.parse.urlsplit(path).path
        self.requests.append(path)
        if path.endswith("/token"):
            if self.token_error:
                return 400, {"error": self.token_error}
            form = urllib.parse.parse_qs(body.decode())
            if form["grant_type"] == ["refresh_token"]:
                # An access from before the test, which has ended.
                return 400, {"error": "invalid_grant"}
            assert form["code"] == ["made-up-code"], form
            return 200, {
                "token_type": "Bearer",
                "access_token": TOKEN,
                "refresh_token": REFRESH,
                "expires_in": 3600,
            }
        if self.taken_back:
            code = "InvalidAuthenticationToken"
            return 401, {"error": {"code": code, "message": "Expired."}}
        all_drives = [
            {"id": number, "name": name, "driveType": "personal"}
            for number, name in self.drives
        ]
        if path == "/v1.0/me/drives":
            return 200, {"value": all_drives}
        if path == "/v1.0/me/drive" and all_drives:
            return 200, all_drives[0]
        for number, _name in self.drives:
            if number in self.unusable:
                continue
            for entry in self.vault:
                file, name, folder = entry
                items = f"/v1.0/drives/{number}/items/{folder}"
                if path == f"/v1.0/drives/{number}/items/{file}/content":
                    return 200, self.content[file]
                if path == f"{items}:/{name}:":
                    return 200, self._item(entry)
                for above, parent, top in self.vault:
                    # A path can also begin one folder higher.
                    items_above = f"/v1.0/drives/{number}/items/{top}"
                    if folder == above and path == (
                        f"{items_above}:/{parent}/{name}:"
                    ):
                        return 200, self._item(entry)
                if path == f"{items}/children":
                    return 200, {
                        "value": [
                            self._item(other)
                            for other in self.vault
                            if other[2] == folder
                        ]
                    }
            if path == f"/v1.0/drives/{number}/root":
                return 200, {
                    "id": "root",
                    "name": "root",
                    "webUrl": "https://example.invalid/",
                    "parentReference": {
                        "driveId": number, "driveType": "personal"
                    },
                }
        return 404, {"error": {"code": "itemNotFound", "message": "none"}}

    def _item(self, entry: tuple[str, str, str]) -> dict:
        """Describe one entry of the vault."""
        number, name, folder = entry
        kind = {"file": {}} if "." in name else {"folder": {"childCount": 1}}
        return {
            "id": number,
            "name": name,
            "size": len(self.content.get(number, b"")),
            "parentReference": {"driveId": "drive-1", "id": folder},
            **kind,
        }


class _Stop(urllib.request.HTTPRedirectHandler):
    """Do not follow the way to the real sign-in page."""

    def redirect_request(self, *_args):
        """Refuse."""
        return None


def play_browser(
    url: str, *, refuse: bool = False, state: str = "", error: str = ""
) -> tuple[str, str]:
    """Do what the browser does; return the sign-in address and the page.

    ``state`` replaces the right one, as another page would do, and
    ``error`` is what such a page can send.
    """
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _Stop
    )
    try:
        opener.open(url, timeout=10)
    except urllib.error.HTTPError as exc:
        address = exc.headers["Location"]
        exc.close()
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(address).query)
    answer = {"state": state or query["state"][0]}
    if error:
        answer["error"] = error
        answer["error_description"] = "Call +00 000 now"
    elif refuse:
        answer["error"] = "access_denied"
        answer["error_description"] = "<b>The user said no</b>"
    else:
        # Google gives an access for what the address asks for.
        reads = "drive.readonly" in query["scope"][0]
        answer["code"] = READ_CODE if reads else CODE
    # The sign-in page sends the browser back to rclone.
    back = "http://127.0.0.1:53682/?" + urllib.parse.urlencode(answer)
    try:
        with opener.open(back, timeout=10) as reply:
            return address, reply.read().decode()
    except urllib.error.HTTPError as exc:
        with exc:
            return address, exc.read().decode()
    except http.client.RemoteDisconnected:
        # rclone ends its server at once, sometimes before the page is sent.
        return address, ""
