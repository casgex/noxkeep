"""Master keys, key files and recovery codes."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault._files import (
    TEMP_PREFIX,
    _fsync_directory,
    finish_temp_file,
    hold_interrupts,
    open_regular,
    write_all,
)
from cloudvault._words import WORDS
from cloudvault.errors import KeyFileError, RecoveryCodeError

_MAX_KEY_FILE_SIZE = 64 * 1024
_RECOVERY_PREFIX = b"cloudvault recovery v1"
_HEX_DIGITS = frozenset("0123456789abcdef")
_RECOVERY_TRANSLATION = str.maketrans({"0": "O", "1": "I", "8": "B"})
_BASE32_DIGITS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
WORD_COUNT = 25
_WORD_BITS = 11
_CHECK_BITS = WORD_COUNT * _WORD_BITS - 256
_WORDS_PREFIX = b"cloudvault recovery words v1"
# Four letters are enough to tell the words apart.
_BY_START = {word[:4]: number for number, word in enumerate(WORDS)}
# Between words: numbers, white space, and signs that lists have.
_WORD_BREAK_RE = re.compile(r"[\s\d.,;:()\-\u2010-\u2015\u2212]+")
_INVISIBLE_RE = re.compile("[\u00ad\u200b-\u200d\u2060\ufeff]")


@dataclass(frozen=True)
class KdfParams:
    """Argon2id cost parameters for wrapping the master key."""

    memory_kib: int = 262144
    iterations: int = 3
    lanes: int = 4


def generate_master_key() -> bytes:
    """Return a new random 32-byte master key."""
    return os.urandom(32)


def create_key_file(
    path: Path,
    passphrase: str,
    *,
    master_key: bytes | None = None,
    params: KdfParams = KdfParams(),
) -> bytes:
    """Create a new key file with ``O_EXCL`` and return the master key."""
    path = Path(path)
    if path.name.startswith(TEMP_PREFIX):
        raise ValueError("invalid key file name")
    passphrase_bytes = _passphrase_for_creation(passphrase)
    _validate_params_for_creation(params)
    if master_key is None:
        key = generate_master_key()
    else:
        key = _validate_master_key(master_key)
    vault_id_hex = vault_id(key)
    data = _build_key_file_bytes(key, passphrase_bytes, vault_id_hex, params)
    _write_exclusive(path, data)
    return key


def load_key_file(path: Path, passphrase: str) -> bytes:
    """Load and unwrap the master key from a key file."""
    key, _vault_id = _load_key_file(Path(path), passphrase)
    return key


def change_passphrase(
    path: Path,
    old: str,
    new: str,
    *,
    params: KdfParams = KdfParams(),
) -> None:
    """Re-wrap the same master key under a new passphrase, atomically."""
    path = Path(path)
    new_bytes = _passphrase_for_creation(new)
    _validate_params_for_creation(params)
    key, vault_id = _load_key_file(path, old)
    data = _build_key_file_bytes(key, new_bytes, vault_id, params)
    tmp_fd: int | None = None
    tmp_name: str | None = None
    try:
        with hold_interrupts():
            tmp_fd, tmp_name = tempfile.mkstemp(
                prefix=TEMP_PREFIX, dir=os.path.realpath(path.parent)
            )
        write_all(tmp_fd, data)
        fd_to_finish = tmp_fd
        tmp_fd = None
        finish_temp_file(fd_to_finish, tmp_name, path, overwrite=True)
    except BaseException:
        if tmp_fd is not None:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _word_checksum(key: bytes) -> int:
    """Return the number that finds mistakes in the words of ``key``."""
    digest = hashlib.sha256(_WORDS_PREFIX + key).digest()
    return int.from_bytes(digest, "big") >> (256 - _CHECK_BITS)


def to_recovery_code(master_key: bytes) -> str:
    """Encode a master key as a recovery code of 25 words."""
    key = _validate_master_key(master_key)
    number = int.from_bytes(key, "big") << _CHECK_BITS | _word_checksum(key)
    return " ".join(
        WORDS[number >> shift * _WORD_BITS & (1 << _WORD_BITS) - 1]
        for shift in reversed(range(WORD_COUNT))
    )


def recovery_lines(code: str) -> list[str]:
    """Return the words of ``code`` with their numbers, five in a line."""
    cells = [
        f"{number:>2} {word:<8}"
        for number, word in enumerate(code.split(), 1)
    ]
    return [
        "  ".join(cells[start : start + 5]).rstrip()
        for start in range(0, len(cells), 5)
    ]


def word_number(text: str) -> int | None:
    """Return the place of a typed word in the list, or ``None``.

    Four letters are enough, but what was typed must not be wrong.
    """
    text = text.strip().lower()
    number = _BY_START.get(text[:4])
    if number is None or not WORDS[number].startswith(text):
        return None
    return number


def _parts(text: str) -> list[str]:
    """Split what was typed into its words or groups."""
    parts = _WORD_BREAK_RE.split(_INVISIBLE_RE.sub("", text))
    return [part for part in parts if part]


def count_words(text: str) -> int:
    """Return how many words ``text`` has, on the list or not."""
    return len(_parts(text))


def read_words(text: str) -> list[int | None]:
    """Return what :func:`word_number` finds for each word in ``text``.

    The list is empty if ``text`` does not look like words, but like a
    code from before there were words, or like something else.
    """
    numbers = [word_number(part) for part in _parts(text)]
    known = sum(number is not None for number in numbers)
    return numbers if known * 2 > len(numbers) else []


def _from_words(numbers: list[int | None]) -> bytes:
    """Decode the words of a recovery code."""
    if None in numbers:
        raise RecoveryCodeError(
            f"word {numbers.index(None) + 1} of the recovery code is not "
            "on the list of words"
        )
    if len(numbers) != WORD_COUNT:
        raise RecoveryCodeError(
            f"the recovery code has {WORD_COUNT} words, not {len(numbers)}"
        )
    value = 0
    for number in numbers:
        value = value << _WORD_BITS | number
    key = (value >> _CHECK_BITS).to_bytes(32, "big")
    if value & (1 << _CHECK_BITS) - 1 != _word_checksum(key):
        raise RecoveryCodeError(
            "a word of the recovery code is wrong or in the wrong place"
        )
    return key


def _is_recovery_separator(ch: str) -> bool:
    """Return whether ``ch`` is removed when reading a recovery code."""
    code = ord(ch)
    return (
        ch.isspace()
        or ch == "-"
        or 0x2010 <= code <= 0x2015
        or code in (0x2212, 0x00AD, 0x2060, 0xFEFF)
        or 0x200B <= code <= 0x200D
    )


def from_recovery_code(code: str) -> bytes:
    """Decode a recovery code, ignoring case and separators.

    Codes from before there were words have 14 groups of 4 characters.
    """
    if not isinstance(code, str):
        raise RecoveryCodeError("invalid recovery code")
    if numbers := read_words(code):
        return _from_words(numbers)
    cleaned = "".join(
        ch for ch in code if not _is_recovery_separator(ch)
    )
    cleaned = cleaned.upper().translate(_RECOVERY_TRANSLATION)
    if len(cleaned) != 56 or not _BASE32_DIGITS.issuperset(cleaned):
        raise RecoveryCodeError("invalid recovery code")
    try:
        payload = base64.b32decode(cleaned)
    except (binascii.Error, ValueError) as exc:
        raise RecoveryCodeError("invalid recovery code") from exc
    if len(payload) != 35:
        raise RecoveryCodeError("invalid recovery code")
    key, checksum = payload[:32], payload[32:]
    expected = hashlib.sha256(_RECOVERY_PREFIX + key).digest()[:3]
    if not hmac.compare_digest(checksum, expected):
        raise RecoveryCodeError("invalid recovery code")
    return key


def _validate_master_key(master_key: Any) -> bytes:
    """Return ``master_key`` as bytes, requiring exactly 32 bytes."""
    if isinstance(master_key, bytearray):
        master_key = bytes(master_key)
    if not isinstance(master_key, bytes) or len(master_key) != 32:
        raise ValueError("master key must be 32 bytes")
    return master_key


def vault_id(master_key: bytes) -> str:
    """Return the HKDF vault id for ``master_key`` as hex."""
    key = _validate_master_key(master_key)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=None,
        info=b"cloudvault v1 vault id",
    ).derive(key).hex()


def _passphrase_for_creation(passphrase: str) -> bytes:
    """Validate a new passphrase and return its NFC UTF-8 encoding."""
    if not isinstance(passphrase, str):
        raise ValueError("passphrase must be a string")
    normalized = unicodedata.normalize("NFC", passphrase)
    if len(normalized) < 12:
        raise ValueError("passphrase must be at least 12 characters")
    try:
        return normalized.encode("utf-8")
    except UnicodeEncodeError:
        pass
    raise ValueError("passphrase must be encodable as UTF-8")


def _passphrase_for_loading(passphrase: str) -> bytes:
    """Return the NFC UTF-8 encoding of a passphrase for loading."""
    if not isinstance(passphrase, str):
        raise KeyFileError("invalid key file")
    normalized = unicodedata.normalize("NFC", passphrase)
    try:
        return normalized.encode("utf-8")
    except UnicodeEncodeError:
        pass
    raise KeyFileError("invalid key file")


def _is_int(value: Any) -> bool:
    """Return whether ``value`` is an int but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _params_in_range(memory_kib: int, iterations: int, lanes: int) -> bool:
    """Return whether Argon2id parameters are within the allowed ranges."""
    return (
        1 <= lanes <= 16
        and 1 <= iterations <= 20
        and 8 * lanes <= memory_kib <= 1048576
    )


def _validate_params_for_creation(params: KdfParams) -> None:
    """Validate parameters for creating a key file, else ``ValueError``."""
    if not isinstance(params, KdfParams):
        raise ValueError("invalid KDF parameters")
    if not (
        _is_int(params.memory_kib)
        and _is_int(params.iterations)
        and _is_int(params.lanes)
    ):
        raise ValueError("invalid KDF parameters")
    if not _params_in_range(params.memory_kib, params.iterations, params.lanes):
        raise ValueError("invalid KDF parameters")


def _derive_kek(
    passphrase_bytes: bytes, salt: bytes, params: KdfParams
) -> bytes:
    """Derive a wrapping key with Argon2id."""
    return Argon2id(
        salt=salt,
        length=32,
        iterations=params.iterations,
        lanes=params.lanes,
        memory_cost=params.memory_kib,
    ).derive(passphrase_bytes)


def _additional_data(fields: dict[str, Any]) -> bytes:
    """Return the canonical JSON used as AES-GCM additional data."""
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _build_key_file_bytes(
    master_key: bytes,
    passphrase_bytes: bytes,
    vault_id: str,
    params: KdfParams,
) -> bytes:
    """Wrap ``master_key`` and serialise the complete key file."""
    salt = os.urandom(16)
    nonce = os.urandom(12)
    fields: dict[str, Any] = {
        "format": "cloudvault-key",
        "version": 1,
        "vault_id": vault_id,
        "kdf": {
            "name": "argon2id",
            "salt": salt.hex(),
            "memory_kib": params.memory_kib,
            "iterations": params.iterations,
            "lanes": params.lanes,
        },
    }
    kek = _derive_kek(passphrase_bytes, salt, params)
    wrapped = AESGCM(kek).encrypt(nonce, master_key, _additional_data(fields))
    document = {**fields, "nonce": nonce.hex(), "wrapped_key": wrapped.hex()}
    return (
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        + b"\n"
    )


def _write_exclusive(path: Path, data: bytes) -> None:
    """Write ``data`` with ``O_EXCL`` and mode 0600, cleaning up on failure."""
    fd: int | None = None
    created = False
    try:
        with hold_interrupts():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        try:
            write_all(fd, data)
            os.fsync(fd)
        finally:
            try:
                os.close(fd)
            finally:
                fd = None
        _fsync_directory(path.parent, ignore_unsupported=True)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


def _read_key_file(path: Path) -> bytes:
    """Read a key file, rejecting non-regular files without blocking."""
    fd = open_regular(path, KeyFileError)
    try:
        info = os.fstat(fd)
        if info.st_size > _MAX_KEY_FILE_SIZE:
            raise KeyFileError("invalid key file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(8192, _MAX_KEY_FILE_SIZE + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_KEY_FILE_SIZE:
                raise KeyFileError("invalid key file")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict, rejecting duplicate JSON object fields."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise KeyFileError("invalid key file")
        result[key] = value
    return result


def _is_lower_hex(value: Any, length: int) -> bool:
    """Return whether ``value`` is lower-case hex of exactly ``length``."""
    return (
        isinstance(value, str)
        and len(value) == length
        and _HEX_DIGITS.issuperset(value)
    )


def _parse_key_file(data: bytes) -> dict[str, Any]:
    """Parse and fully validate a key file before any Argon2 work."""
    try:
        document = json.loads(data, object_pairs_hook=_reject_duplicates)
    except KeyFileError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise KeyFileError("invalid key file") from exc
    if not isinstance(document, dict) or set(document) != {
        "format",
        "version",
        "vault_id",
        "kdf",
        "nonce",
        "wrapped_key",
    }:
        raise KeyFileError("invalid key file")
    kdf = document["kdf"]
    if (
        document["format"] != "cloudvault-key"
        or not _is_int(document["version"])
        or document["version"] != 1
        or not _is_lower_hex(document["vault_id"], 32)
        or not _is_lower_hex(document["nonce"], 24)
        or not _is_lower_hex(document["wrapped_key"], 96)
        or not isinstance(kdf, dict)
        or set(kdf) != {"name", "salt", "memory_kib", "iterations", "lanes"}
        or kdf["name"] != "argon2id"
        or not _is_lower_hex(kdf["salt"], 32)
        or not _is_int(kdf["memory_kib"])
        or not _is_int(kdf["iterations"])
        or not _is_int(kdf["lanes"])
        or not _params_in_range(
            kdf["memory_kib"], kdf["iterations"], kdf["lanes"]
        )
    ):
        raise KeyFileError("invalid key file")
    return document


def _load_key_file(path: Path, passphrase: str) -> tuple[bytes, str]:
    """Return the master key and ``vault_id`` from a key file."""
    parsed = _parse_key_file(_read_key_file(path))
    passphrase_bytes = _passphrase_for_loading(passphrase)
    kdf = parsed["kdf"]
    params = KdfParams(
        memory_kib=kdf["memory_kib"],
        iterations=kdf["iterations"],
        lanes=kdf["lanes"],
    )
    kek = _derive_kek(
        passphrase_bytes, bytes.fromhex(kdf["salt"]), params
    )
    fields = {k: parsed[k] for k in ("format", "version", "vault_id", "kdf")}
    try:
        master_key = AESGCM(kek).decrypt(
            bytes.fromhex(parsed["nonce"]),
            bytes.fromhex(parsed["wrapped_key"]),
            _additional_data(fields),
        )
    except InvalidTag as exc:
        raise KeyFileError("wrong passphrase or damaged key file") from exc
    if len(master_key) != 32:
        raise KeyFileError("invalid key file")
    return master_key, parsed["vault_id"]
