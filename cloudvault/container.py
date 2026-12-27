"""Encrypted files (version 1) for CloudVault."""

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault._files import (
    TEMP_PREFIX,
    finish_temp_file,
    hold_interrupts,
    open_regular,
    write_all,
)
from cloudvault.errors import (
    FormatError,
    SourceChangedError,
    TamperedError,
    UnsafePathError,
)

_MAGIC = b"CVLT"
_VERSION = 0x01
_CHUNK_SIZE = 1048576
_METADATA_MIN = 272
_METADATA_MAX = 65552
_METADATA_BLOCK = 256
_METADATA_MAX_PLAIN = 65536
_PATH_MAX = 4096
_SIZE_MAX = 2**63  # exclusive
_MTIME_MIN_NS = -(2**63) * 10**9
_MTIME_MAX_NS = 2**63 * 10**9  # exclusive


@dataclass(frozen=True)
class Metadata:
    """Metadata stored in an encrypted file."""

    path: str
    size: int
    mtime_ns: int


def padded_size(size: int) -> int:
    """Return the size of ``size`` bytes after hiding the size.

    With ``n = max(size, 4096)``, ``e = n.bit_length() - 1`` and
    ``s = e.bit_length()``, the result is ``n`` rounded up to a
    multiple of ``2 ** (e - s)`` (the Padme scheme).
    """
    n = max(size, 4096)
    e = n.bit_length() - 1
    s = e.bit_length()
    step = 2 ** (e - s)
    return ((n + step - 1) // step) * step


def max_encrypted_size(size: int) -> int:
    """Return the largest size of an encrypted file with ``size`` bytes
    of content."""
    padded = padded_size(size)
    num_chunks = (padded + _CHUNK_SIZE - 1) // _CHUNK_SIZE
    return 97 + _METADATA_MAX + padded + 16 * num_chunks


def encrypted_size(path: str, size: int, mtime_ns: int) -> int:
    """Return the exact size of the encrypted file for ``path``."""
    padded = padded_size(size)
    num_chunks = (padded + _CHUNK_SIZE - 1) // _CHUNK_SIZE
    return (
        97
        + len(_padded_metadata_bytes(path, size, mtime_ns))
        + 16
        + padded
        + 16 * num_chunks
    )


def _wait_for_coarse_ctime(fd: int):
    """Return ``os.fstat(fd)``, waiting out a recent whole-second ctime.

    On file systems with coarse (whole-second) change times, wait until
    the current ``st_ctime_ns`` is at least 2 seconds old, so a later
    change is visible. Returns without waiting if the ctime is not a
    whole second, is at least 2 seconds old, or is more than 2 seconds
    in the future. Otherwise sleeps ``min(2 seconds - age, 2 seconds)``
    (so a ctime up to 2 seconds in the future waits 2 seconds), then
    re-stats and raises ``SourceChangedError`` if ``st_ctime_ns``,
    ``st_mtime_ns`` or ``st_size`` changed during the wait.
    """
    info = os.fstat(fd)
    ctime_ns = info.st_ctime_ns
    if ctime_ns % 1_000_000_000:
        return info
    age_ns = time.time_ns() - ctime_ns
    if age_ns >= 2_000_000_000 or age_ns < -2_000_000_000:
        return info
    wait_ns = min(2_000_000_000 - age_ns, 2_000_000_000)
    time.sleep(wait_ns / 1_000_000_000)
    new_info = os.fstat(fd)
    if (
        new_info.st_ctime_ns != info.st_ctime_ns
        or new_info.st_mtime_ns != info.st_mtime_ns
        or new_info.st_size != info.st_size
    ):
        raise SourceChangedError("source changed while encrypting")
    return new_info


_RELIABLE_FILE_SYSTEMS = frozenset({"btrfs", "ext4", "xfs", "f2fs"})


def encrypt_file(
    source: Path, target: Path, master_key: bytes, stored_path: str
) -> Metadata:
    """Encrypt ``source`` to ``target`` and return its metadata."""
    return _encrypt(source, target, master_key, stored_path, observe=False)[0]


def encrypt_file_observed(
    source: Path,
    target: Path,
    master_key: bytes,
    stored_path: str,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> tuple[Metadata, os.stat_result | None]:
    """Encrypt and return metadata and the initial stat, if reliable."""
    return _encrypt(
        source,
        target,
        master_key,
        stored_path,
        observe=True,
        on_bytes=on_bytes,
    )


def _encrypt(
    source: Path,
    target: Path,
    master_key: bytes,
    stored_path: str,
    *,
    observe: bool,
    on_bytes: Callable[[int], None] | None = None,
) -> tuple[Metadata, os.stat_result | None]:
    """Encrypt ``source`` to ``target``; return metadata and, when
    ``observe`` is set and the change time is reliable, its stat."""
    master_key = _validate_master_key(master_key)
    if not isinstance(stored_path, str):
        raise ValueError("stored path must be a string")
    _validate_path(stored_path)
    source = Path(source)
    target = Path(target)
    fd = open_regular(source, ValueError)
    tmp_name: str | None = None
    tmp_fd: int | None = None
    try:
        reliable = observe and _settle(fd)
        info = _wait_for_coarse_ctime(fd)
        _check_not_same_file(info, target)
        initial_size = info.st_size
        initial_mtime_ns = info.st_mtime_ns
        initial_ctime_ns = info.st_ctime_ns
        header, content_key = _build_header(
            master_key,
            _padded_metadata_bytes(stored_path, initial_size, initial_mtime_ns),
        )
        with hold_interrupts():
            tmp_fd, tmp_name = tempfile.mkstemp(
                prefix=TEMP_PREFIX, dir=os.path.realpath(target.parent)
            )
        write_all(tmp_fd, header)
        total = _write_encrypted_chunks(
            fd, tmp_fd, content_key, header[:81], initial_size, on_bytes
        )
        after = os.fstat(fd)
        if (
            total != initial_size
            or after.st_size != initial_size
            or after.st_mtime_ns != initial_mtime_ns
            or after.st_ctime_ns != initial_ctime_ns
        ):
            raise SourceChangedError("source changed while encrypting")
        fd_to_finish = tmp_fd
        tmp_fd = None
        finish_temp_file(fd_to_finish, tmp_name, target, overwrite=True)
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
    finally:
        os.close(fd)
    return (
        Metadata(
            path=stored_path, size=initial_size, mtime_ns=initial_mtime_ns
        ),
        info if reliable else None,
    )


def _settle(fd: int) -> bool:
    """Sync ``fd`` if its file system has reliable change times.

    After ``fsync`` the next write through a memory mapping changes
    the change time again, so a stat taken afterwards can be trusted
    only if the sync succeeded on a reliable file system.
    """
    if _file_system(fd) not in _RELIABLE_FILE_SYSTEMS:
        return False
    try:
        os.fsync(fd)
    except OSError:
        return False
    return True


def is_reliable(folder: Path) -> bool:
    """Return whether changes of files in ``folder`` can be recognised."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return _file_system(fd) in _RELIABLE_FILE_SYSTEMS
    finally:
        os.close(fd)


def _file_system(fd: int) -> str | None:
    """Return the type of the mount holding the open file ``fd``."""
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as handle:
            fdinfo = handle.read()
        with open("/proc/self/mountinfo", "rb") as handle:
            mountinfo = handle.read()
    except OSError:
        return None
    for line in fdinfo.split(b"\n"):
        if line.startswith(b"mnt_id:"):
            return _mount_type(mountinfo, line[7:].strip())
    return None


def _mount_type(mountinfo: bytes, mount_id: bytes) -> str | None:
    """Return the file system type of ``mount_id`` in ``mountinfo``.

    Works on bytes and splits only at newline and space: the kernel
    escapes these two in mount names, but no other separators.
    """
    for line in mountinfo.split(b"\n"):
        mount, separator, source = line.partition(b" - ")
        if separator and mount.split(b" ")[0] == mount_id:
            return os.fsdecode(source.split(b" ")[0])
    return None


def read_metadata(source: Path, master_key: bytes) -> Metadata:
    """Return the metadata of an encrypted file without reading chunks."""
    master_key = _validate_master_key(master_key)
    fd = open_regular(Path(source), FormatError)
    try:
        metadata, _content_key, _header_before = _read_header_and_metadata(
            fd, master_key
        )
    finally:
        os.close(fd)
    return metadata


def decrypt_file(
    source: Path,
    target: Path,
    master_key: bytes,
    *,
    overwrite: bool = False,
    expected_path: str | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> Metadata:
    """Decrypt ``source`` to ``target`` and return its metadata."""
    master_key = _validate_master_key(master_key)
    source = Path(source)
    target = Path(target)
    fd = open_regular(source, FormatError)
    tmp_name: str | None = None
    tmp_fd: int | None = None
    try:
        _check_not_same_file(os.fstat(fd), target)
        if not overwrite and os.path.lexists(target):
            raise FileExistsError(f"target exists: {target}")
        metadata, content_key, header_before = _read_header_and_metadata(
            fd, master_key
        )
        if expected_path is not None and expected_path != metadata.path:
            raise TamperedError("expected path mismatch")
        with hold_interrupts():
            tmp_fd, tmp_name = tempfile.mkstemp(
                prefix=TEMP_PREFIX, dir=os.path.realpath(target.parent)
            )
        _write_decrypted_chunks(
            fd,
            tmp_fd,
            content_key,
            header_before,
            metadata.size,
            on_bytes,
        )
        fd_to_finish = tmp_fd
        tmp_fd = None
        finish_temp_file(
            fd_to_finish,
            tmp_name,
            target,
            overwrite=overwrite,
            mtime_ns=metadata.mtime_ns,
        )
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
    finally:
        os.close(fd)
    return metadata


def _check_not_same_file(info: Any, target: Path) -> None:
    """Raise ``ValueError`` if ``target`` is the already-open file."""
    try:
        target_info = os.stat(target)
    except FileNotFoundError:
        return
    if target_info.st_dev == info.st_dev and target_info.st_ino == info.st_ino:
        raise ValueError("source and target are the same file")


def _validate_master_key(master_key: Any) -> bytes:
    """Return ``master_key`` as bytes, requiring exactly 32 bytes."""
    if isinstance(master_key, bytearray):
        master_key = bytes(master_key)
    if not isinstance(master_key, bytes) or len(master_key) != 32:
        raise ValueError("master key must be 32 bytes")
    return master_key


def _is_int(value: Any) -> bool:
    """Return whether ``value`` is an int but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_path(path: str) -> None:
    """Raise ``UnsafePathError`` unless ``path`` is a safe relative path."""
    if (
        len(path) == 0
        or len(path) > _PATH_MAX
        or "\x00" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
        or any(
            0xD800 <= (code := ord(ch)) <= 0xDFFF
            and not 0xDC80 <= code <= 0xDCFF
            for ch in path
        )
    ):
        raise UnsafePathError("unsafe stored path")


def _derive_key(key: bytes, *, salt: bytes | None, info: bytes) -> bytes:
    """Derive a 32-byte key with HKDF-SHA256."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=info
    ).derive(key)


def _read_exact_or_eof(fd: int, size: int) -> bytes:
    """Read exactly ``size`` bytes, or fewer at end of file."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _padded_metadata_bytes(path: str, size: int, mtime_ns: int) -> bytes:
    """Return the JSON metadata padded with spaces to a 256-byte multiple."""
    raw = json.dumps(
        {"mtime_ns": mtime_ns, "path": path, "size": size},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    longest_len = len(raw) + (19 - len(str(size))) + (29 - len(str(mtime_ns)))
    padded_len = (
        (longest_len + _METADATA_BLOCK - 1) // _METADATA_BLOCK
    ) * _METADATA_BLOCK
    if padded_len > _METADATA_MAX_PLAIN:
        raise ValueError("metadata too large")
    return raw + b" " * (padded_len - len(raw))


def _build_header(master_key: bytes, padded: bytes) -> tuple[bytes, bytes]:
    """Return the header and content key for ``padded`` metadata."""
    file_id = os.urandom(16)
    file_key = os.urandom(32)
    key_nonce = os.urandom(12)
    metadata_nonce = os.urandom(12)
    wrap_key = _derive_key(master_key, salt=file_id, info=b"cloudvault v1 wrap")
    wrapped = AESGCM(wrap_key).encrypt(
        key_nonce, file_key, _MAGIC + bytes((_VERSION,)) + file_id
    )
    header_before = _MAGIC + bytes((_VERSION,)) + file_id + key_nonce + wrapped
    metadata_key = _derive_key(
        file_key, salt=None, info=b"cloudvault v1 metadata"
    )
    content_key = _derive_key(file_key, salt=None, info=b"cloudvault v1 content")
    length_bytes = (len(padded) + 16).to_bytes(4, "big")
    ciphertext = AESGCM(metadata_key).encrypt(
        metadata_nonce, padded, header_before + length_bytes
    )
    return header_before + metadata_nonce + length_bytes + ciphertext, content_key


def _write_encrypted_chunks(
    source_fd: int,
    output_fd: int,
    content_key: bytes,
    header_before: bytes,
    size: int,
    on_bytes: Callable[[int], None] | None = None,
) -> int:
    """Encrypt exactly ``size`` bytes, padded with zeros; return bytes read.

    The padded size, and so the number of chunks and which one is last,
    is known in advance. After the ``size`` bytes, one more read must
    find the end of the file. Only one chunk of padding is built at a
    time, so memory use does not depend on the file size.
    """
    padded = padded_size(size)
    total = 0
    remaining_content = size
    remaining_padded = padded
    extra_checked = False
    index = 0
    while remaining_padded > 0:
        take = min(_CHUNK_SIZE, remaining_padded)
        from_source = min(take, remaining_content)
        data = b""
        if from_source:
            data = _read_exact_or_eof(source_fd, from_source)
            if len(data) != from_source:
                raise SourceChangedError("source changed while encrypting")
            total += len(data)
            remaining_content -= len(data)
        if remaining_content == 0 and not extra_checked:
            extra_checked = True
            if os.read(source_fd, 1):
                raise SourceChangedError("source changed while encrypting")
        padding = take - len(data)
        plain = data + b"\x00" * padding if padding else data
        is_last = remaining_padded - take == 0
        nonce = index.to_bytes(11, "big") + bytes((1 if is_last else 0,))
        write_all(
            output_fd,
            AESGCM(content_key).encrypt(nonce, plain, header_before),
        )
        remaining_padded -= take
        index += 1
        if on_bytes is not None:
            on_bytes(total)
    return total


def _write_decrypted_chunks(
    source_fd: int,
    output_fd: int,
    content_key: bytes,
    header_before: bytes,
    expected_size: int,
    on_bytes: Callable[[int], None] | None = None,
) -> int:
    """Decrypt all chunks, writing only the first ``expected_size`` bytes.

    The decrypted chunks together must be exactly
    ``padded_size(expected_size)`` bytes and every byte after the first
    ``expected_size`` bytes must be zero; return the padded length.
    """
    padded = padded_size(expected_size)
    num_chunks = (padded + _CHUNK_SIZE - 1) // _CHUNK_SIZE
    total = 0
    remaining_padded = padded
    for index in range(num_chunks):
        take = min(_CHUNK_SIZE, remaining_padded)
        current = _read_exact_or_eof(source_fd, take + 16)
        if len(current) != take + 16 or len(current) < 16:
            raise TamperedError("authentication failed")
        is_last = index == num_chunks - 1
        nonce = index.to_bytes(11, "big") + bytes((1 if is_last else 0,))
        try:
            plain = AESGCM(content_key).decrypt(nonce, current, header_before)
        except InvalidTag as exc:
            raise TamperedError("authentication failed") from exc
        if len(plain) == 0:
            raise TamperedError("empty chunk")
        if len(plain) != take:
            raise TamperedError("bad chunk length")
        if total < expected_size:
            keep = min(len(plain), expected_size - total)
            if any(plain[keep:]):
                raise TamperedError("non-zero padding")
            write_all(output_fd, plain[:keep])
        elif any(plain):
            raise TamperedError("non-zero padding")
        total += len(plain)
        remaining_padded -= take
        if on_bytes is not None:
            on_bytes(min(total, expected_size))
    if total != padded:
        raise TamperedError("content length mismatch")
    if os.read(source_fd, 1):
        raise TamperedError("trailing data")
    return total


def _read_header_and_metadata(
    fd: int, master_key: bytes
) -> tuple[Metadata, bytes, bytes]:
    """Parse header and metadata; return metadata, content key, prefix."""
    header = _read_exact_or_eof(fd, 81)
    if len(header) != 81:
        raise FormatError("file too short")
    if header[:4] != _MAGIC or header[4] != _VERSION:
        raise FormatError("bad magic or version")
    trailer = _read_exact_or_eof(fd, 16)
    if len(trailer) != 16:
        raise FormatError("file too short")
    metadata_nonce = trailer[:12]
    length_bytes = trailer[12:16]
    length = int.from_bytes(length_bytes, "big")
    if not _METADATA_MIN <= length <= _METADATA_MAX:
        raise FormatError("bad metadata length")
    ciphertext = _read_exact_or_eof(fd, length)
    if len(ciphertext) != length:
        raise FormatError("file too short")
    file_key = _unwrap_file_key(header, master_key)
    metadata_key = _derive_key(file_key, salt=None, info=b"cloudvault v1 metadata")
    try:
        plain = AESGCM(metadata_key).decrypt(
            metadata_nonce, ciphertext, header + length_bytes
        )
    except InvalidTag as exc:
        raise TamperedError("authentication failed") from exc
    metadata = _parse_metadata(plain)
    content_key = _derive_key(
        file_key, salt=None, info=b"cloudvault v1 content"
    )
    return metadata, content_key, header


def _unwrap_file_key(header: bytes, master_key: bytes) -> bytes:
    """Unwrap the file key from an 81-byte header."""
    file_id = header[5:21]
    key_nonce = header[21:33]
    wrapped = header[33:81]
    wrap_key = _derive_key(master_key, salt=file_id, info=b"cloudvault v1 wrap")
    try:
        return AESGCM(wrap_key).decrypt(key_nonce, wrapped, header[:21])
    except InvalidTag as exc:
        raise TamperedError("authentication failed") from exc


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict, rejecting duplicate JSON object fields."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise FormatError("duplicate metadata field")
        result[key] = value
    return result


def _parse_metadata(plain: bytes) -> Metadata:
    """Validate authenticated metadata plaintext and return ``Metadata``."""
    if len(plain) % _METADATA_BLOCK != 0:
        raise FormatError("bad metadata padding")
    try:
        data = json.loads(plain, object_pairs_hook=_reject_duplicates)
    except FormatError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise FormatError("invalid metadata") from exc
    if not isinstance(data, dict) or set(data) != {"mtime_ns", "path", "size"}:
        raise FormatError("invalid metadata")
    if (
        not _is_int(data["mtime_ns"])
        or not _is_int(data["size"])
        or not isinstance(data["path"], str)
        or not _MTIME_MIN_NS <= data["mtime_ns"] < _MTIME_MAX_NS
        or not 0 <= data["size"] < _SIZE_MAX
    ):
        raise FormatError("invalid metadata")
    _validate_path(data["path"])
    return Metadata(
        path=data["path"], size=data["size"], mtime_ns=data["mtime_ns"]
    )
