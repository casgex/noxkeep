"""The encrypted index of a CloudVault vault."""

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault._files import open_regular, write_all
from cloudvault.container import (
    _MAGIC,
    _MTIME_MAX_NS,
    _MTIME_MIN_NS,
    _SIZE_MAX,
    _VERSION,
    _is_int,
    _validate_path,
    decrypt_file,
    encrypt_file,
    read_metadata,
)
from cloudvault.errors import FormatError

_GENERATION_MAX = 999_999_999_999
_MAX_INDEX_SIZE = 1024**3
_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class IndexEntry:
    """One file stored in the vault."""

    path: str
    object_id: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class Index:
    """The encrypted index of a vault."""

    vault_id: str
    generation: int
    files: dict[str, IndexEntry]
    history: tuple[tuple[int, str], ...] = ()


def index_key(master_key: bytes) -> bytes:
    """Derive the 32-byte key used to encrypt the index."""
    if isinstance(master_key, bytearray):
        master_key = bytes(master_key)
    if not isinstance(master_key, bytes) or len(master_key) != 32:
        raise ValueError("master key must be 32 bytes")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"cloudvault v1 index",
    ).derive(master_key)


def to_bytes(index: Index) -> bytes:
    """Serialize and fully validate ``index`` as JSON bytes."""
    if not isinstance(index, Index):
        raise FormatError("invalid index")
    _validate_header(index.vault_id, index.generation)
    _validate_history(index.history, index.generation)
    if not isinstance(index.files, dict):
        raise FormatError("invalid index")
    seen_objects: set[str] = set()
    for path, entry in index.files.items():
        if not isinstance(path, str) or not isinstance(entry, IndexEntry):
            raise FormatError("invalid index")
        if entry.path != path:
            raise FormatError("invalid index")
        _validate_path(entry.path)
        if not _is_lower_hex(entry.object_id):
            raise FormatError("invalid index")
        if entry.object_id in seen_objects:
            raise FormatError("duplicate object in index")
        seen_objects.add(entry.object_id)
        _validate_size_mtime(entry.size, entry.mtime_ns)
    _check_no_folder_conflict(set(index.files))
    files = [
        {
            "mtime_ns": index.files[path].mtime_ns,
            "object": index.files[path].object_id,
            "path": path,
            "size": index.files[path].size,
        }
        for path in sorted(index.files)
    ]
    document = {
        "files": files,
        "format": "cloudvault-index",
        "generation": index.generation,
        "history": [[gen, oid] for gen, oid in index.history],
        "vault_id": index.vault_id,
        "version": 1,
    }
    return json.dumps(
        document,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def from_bytes(data: bytes) -> Index:
    """Parse and fully validate JSON index bytes."""
    if isinstance(data, bytearray):
        data = bytes(data)
    if not isinstance(data, bytes):
        raise FormatError("invalid index")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise FormatError("invalid index") from exc
    try:
        document = json.loads(text, object_pairs_hook=_reject_duplicates)
    except FormatError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise FormatError("invalid index") from exc
    if not isinstance(document, dict) or set(document) != {
        "files",
        "format",
        "generation",
        "history",
        "vault_id",
        "version",
    }:
        raise FormatError("invalid index")
    if document["format"] != "cloudvault-index":
        raise FormatError("invalid index")
    if not _is_int(document["version"]) or document["version"] != 1:
        raise FormatError("invalid index")
    _validate_header(document["vault_id"], document["generation"])
    history = _validate_history(
        document["history"], document["generation"]
    )
    raw_files = document["files"]
    if not isinstance(raw_files, list):
        raise FormatError("invalid index")
    files: dict[str, IndexEntry] = {}
    seen_objects: set[str] = set()
    for raw in raw_files:
        if not isinstance(raw, dict) or set(raw) != {
            "mtime_ns",
            "object",
            "path",
            "size",
        }:
            raise FormatError("invalid index")
        if not isinstance(raw["path"], str):
            raise FormatError("invalid index")
        _validate_path(raw["path"])
        if raw["path"] in files:
            raise FormatError("duplicate path in index")
        if not _is_lower_hex(raw["object"]):
            raise FormatError("invalid index")
        if raw["object"] in seen_objects:
            raise FormatError("duplicate object in index")
        seen_objects.add(raw["object"])
        _validate_size_mtime(raw["size"], raw["mtime_ns"])
        files[raw["path"]] = IndexEntry(
            path=raw["path"],
            object_id=raw["object"],
            size=raw["size"],
            mtime_ns=raw["mtime_ns"],
        )
    _check_no_folder_conflict(set(files))
    return Index(
        vault_id=document["vault_id"],
        generation=document["generation"],
        files=files,
        history=history,
    )


def write_index(
    index: Index, target: Path, master_key: bytes, work: Path
) -> str:
    """Encrypt ``index`` to ``target``; return the file id of ``target``."""
    target = Path(target)
    work = Path(work)
    data = to_bytes(index)
    fd, tmp_name = tempfile.mkstemp(
        prefix="cloudvault-index-", dir=str(work)
    )
    try:
        try:
            write_all(fd, data)
        finally:
            os.close(fd)
        encrypt_file(
            Path(tmp_name),
            target,
            index_key(master_key),
            stored_path="index",
        )
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
    return file_id(target)


def read_index(
    source: Path, master_key: bytes, work: Path
) -> tuple[Index, str]:
    """Decrypt and parse the index at ``source``; return it and its id."""
    source = Path(source)
    work = Path(work)
    key = index_key(master_key)
    metadata = read_metadata(source, key)
    if metadata.size > _MAX_INDEX_SIZE:
        raise FormatError("index is too large")
    tmp_dir = tempfile.mkdtemp(prefix="cloudvault-index-", dir=str(work))
    try:
        decrypted = Path(tmp_dir) / "index"
        decrypt_file(
            source, decrypted, key, expected_path="index"
        )
        fd = open_regular(decrypted, FormatError)
        try:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            os.close(fd)
        return from_bytes(b"".join(chunks)), file_id(source)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def file_id(path: Path) -> str:
    """Return the file id of an encrypted file as hex."""
    fd = open_regular(Path(path), FormatError)
    try:
        chunks: list[bytes] = []
        remaining = 21
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        header = b"".join(chunks)
    finally:
        os.close(fd)
    if len(header) < 21:
        raise FormatError("file too short")
    if header[:4] != _MAGIC or header[4] != _VERSION:
        raise FormatError("bad magic or version")
    return header[5:21].hex()


def _validate_header(vault_id: Any, generation: Any) -> None:
    """Validate the ``vault_id`` and ``generation`` of an index."""
    if not _is_lower_hex(vault_id):
        raise FormatError("invalid index")
    if not _is_int(generation) or not 1 <= generation <= _GENERATION_MAX:
        raise FormatError("invalid index")


def _validate_history(
    value: Any, generation: Any
) -> tuple[tuple[int, str], ...]:
    """Validate ``history`` pairs against ``generation``."""
    if not isinstance(value, (list, tuple)) or len(value) > 1000:
        raise FormatError("invalid index")
    result: list[tuple[int, str]] = []
    previous = 0
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise FormatError("invalid index")
        gen, oid = pair
        if not _is_int(gen) or gen < 1 or gen <= previous:
            raise FormatError("invalid index")
        if not _is_int(generation) or gen >= generation:
            raise FormatError("invalid index")
        if not _is_lower_hex(oid):
            raise FormatError("invalid index")
        previous = gen
        result.append((gen, oid))
    return tuple(result)


def _validate_size_mtime(size: Any, mtime_ns: Any) -> None:
    """Validate a file size and modification time from stage 1 limits."""
    if (
        not _is_int(size)
        or not _is_int(mtime_ns)
        or not 0 <= size < _SIZE_MAX
        or not _MTIME_MIN_NS <= mtime_ns < _MTIME_MAX_NS
    ):
        raise FormatError("invalid index")


def _is_lower_hex(value: Any) -> bool:
    """Return whether ``value`` is 32 lower-case hex digits."""
    return (
        isinstance(value, str)
        and len(value) == 32
        and _HEX_DIGITS.issuperset(value)
    )


def _check_no_folder_conflict(paths: set[str]) -> None:
    """Raise ``FormatError`` if a path is a folder of another path."""
    for path in paths:
        prefix = ""
        for part in path.split("/")[:-1]:
            prefix = part if not prefix else prefix + "/" + part
            if prefix in paths:
                raise FormatError("path is also a folder in index")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict, rejecting duplicate JSON object fields."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise FormatError("duplicate index field")
        result[key] = value
    return result
