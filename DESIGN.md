# CloudVault: security design, stage 1 (keys and encrypted files)

Goal: files are encrypted on this computer before they go to a cloud provider. The provider, or anyone who steals its data, cannot read contents, names or folders (what stays visible is listed under Threats). Only standard building blocks from the Python library `cryptography` are used; nothing here invents a cipher.

## Threats

Protected against: a leak or a curious provider; changed, cut, extended, mixed or swapped data inside an encrypted file.
Not protected against:
- Malware on this computer; a stolen key file together with its passphrase; loss of both the passphrase and the recovery code.
- Old copies of the key file: changing the passphrase does not change the master key, so an older copy still opens everything with the older passphrase. A stolen recovery code opens everything by itself and cannot be revoked. After such a leak the only remedy is a new master key and encrypting all files again, which stage 1 does not offer.
- The provider still sees the number of files, when they change, and their rounded-up size (see "Hiding the size"). A rounded size, or the rounded sizes of a whole group of files, can still hint at a known file.
- Deleted files, and old versions put back in place of new ones, are not detected in stage 1 (the encrypted index of stage 2 does that). Two whole files that were swapped are valid files: they are only noticed when `decrypt_file` is given `expected_path`, so callers must give it whenever they know which file they asked for.
- Changes through a memory mapping while a file is being encrypted. Databases and running virtual machines must be closed first.

## Errors (`cloudvault/errors.py`)

`VaultError(Exception)`; subclasses `KeyFileError` (wrong passphrase, damaged or unreadable key file), `RecoveryCodeError`, `FormatError` (not a CloudVault file, unknown version, broken structure), `TamperedError` (authentication failed: wrong key or changed data), `SourceChangedError` (the file changed while it was being encrypted), `UnsafePathError`. Messages never contain keys, passphrases or recovery codes. `ValueError` is used for wrong arguments. `OSError` passes through.

An error raised because of a passphrase that cannot be encoded has neither `__cause__` nor `__context__`, since those would carry the passphrase.

## Replacing files safely (`cloudvault/_files.py`)

- Temporary files are made in the target folder with `tempfile.mkstemp` and the fixed prefix `.cloudvault-tmp-` (mode 0600), so the longest allowed file names work and leftovers can be recognised. A crash can leave one behind, during decryption with readable content. Stage 2 does not upload names that match the prefix followed by exactly 8 characters of `a-z0-9_`, reports every file it skips, and removes such files only when they are regular files, older than a day and not in use. `create_key_file` refuses a file name that starts with the prefix (`ValueError`).
- Order: write everything; set the modification time, if any (a file system that refuses this, EPERM, EINVAL, ENOSYS or EOPNOTSUPP, does not stop the restore); fsync the file; open and fsync the folder (an error here is raised while nothing has changed yet; EINVAL, ENOSYS and EOPNOTSUPP, "this file system cannot do that", are ignored); `os.replace` or `os.link`; fsync the folder again. An `OSError` of this last sync is ignored, because the change has already happened: an `OSError`, `ValueError` or `VaultError` always means that the target is as it was. After an interruption (`KeyboardInterrupt`) the target is either completely the old one or completely the new one, and temporary files are removed.
- Without overwriting: `os.link(temporary, target)`, then remove the temporary name (an error while removing it is ignored). On file systems without hard links (EPERM, EOPNOTSUPP, ENOSYS, EMLINK) reserve the target with O_CREAT | O_EXCL, mode 0600, then `os.replace`; if that fails, remove the reserved target, but only if it is still the same file (device and inode). SIGINT is held back with `signal.pthread_sigmask` during these steps; in a program with several threads another thread can still receive it. A crash exactly in between leaves an empty target, and a file that another program puts there in the tiny moment between the two steps is replaced.
- Opening a source: O_RDONLY | O_NOFOLLOW | O_NONBLOCK, then fstat. A symbolic link (ELOOP), a socket (ENXIO) or anything else that is not a regular file gives the documented error.

## Keys (`cloudvault/keys.py`)

- Master key: 32 bytes from `os.urandom`. It never leaves the computer unencrypted.
- Key file: JSON, mode 0600, created with O_EXCL so that an existing one is never overwritten:
  `{"format": "cloudvault-key", "version": 1, "vault_id": <32 hex>, "kdf": {"name": "argon2id", "salt": <32 hex>, "memory_kib": int, "iterations": int, "lanes": int}, "nonce": <24 hex>, "wrapped_key": <96 hex>}`
- Wrapping: `kek = Argon2id(passphrase in Unicode NFC as UTF-8, salt = 16 random bytes, length 32)`, then AES-256-GCM with a random 12-byte nonce. Additional data is the JSON of all fields except `nonce` and `wrapped_key`, with `sort_keys=True, separators=(",", ":")`, as UTF-8.
- Default cost: memory 262144 KiB, 3 iterations, 4 lanes. When loading, before any Argon2 work: every field has the right type and length, memory between 8 * lanes and 1048576 KiB, iterations 1 to 20, lanes 1 to 16; otherwise `KeyFileError`. A key file larger than 64 KiB is refused. A key file that is a symbolic link, a folder, a pipe or anything else that is not a regular file gives `KeyFileError` without blocking; a missing one stays `FileNotFoundError`. After creating a key file, its folder is synced too (EINVAL, ENOSYS and EOPNOTSUPP are ignored). A crash while creating can leave an incomplete key file; its key was never handed out, so it may be deleted. A failed authentication gives the message "wrong passphrase or damaged key file".
- `vault_id = HKDF-SHA256(master key, salt = none, info = b"cloudvault v1 vault id", 16 bytes)` as hex, so a key file restored from the recovery code belongs to the same vault. It reveals nothing about the key. Loading does not compare it.
- A new passphrase has at least 12 characters after normalisation, else `ValueError`. Loading does not check the length.
- Changing the passphrase: load with the old one, wrap the same master key again with a new salt and nonce, keep `vault_id`, replace the file atomically (see "Replacing files safely"). If an error is raised, the old file is as it was and no temporary file remains. After an interrupted change, try the new passphrase first, then the old one.
- Recovery code: the master key itself, readable, so it works even when the key file is lost. `payload = key (32 bytes) + SHA-256(b"cloudvault recovery v1" + key)[:3]`, Base32 without padding (56 characters), upper case, in 14 groups of 4 joined by "-". When reading: case is ignored, every kind of white space (`str.isspace`), "-", the dashes U+2010 to U+2015, U+2212, the soft hyphen U+00AD and the invisible characters U+200B to U+200D, U+2060 and U+FEFF are removed, "0" is read as "O", "1" as "I", "8" as "B"; wrong length, other characters or a wrong checksum give `RecoveryCodeError`.

API:
- `KdfParams(memory_kib=262144, iterations=3, lanes=4)`: frozen dataclass
- `generate_master_key() -> bytes`
- `create_key_file(path: Path, passphrase: str, *, master_key: bytes | None = None, params: KdfParams = KdfParams()) -> bytes`: returns the master key; `FileExistsError` if the path exists. `master_key` is given when restoring from a recovery code and must be 32 bytes, else `ValueError`.
- `load_key_file(path: Path, passphrase: str) -> bytes`
- `change_passphrase(path: Path, old: str, new: str, *, params: KdfParams = KdfParams()) -> None`
- `to_recovery_code(master_key: bytes) -> str`, `from_recovery_code(code: str) -> bytes`

## Encrypted file, version 1 (`cloudvault/container.py`)

All numbers are big-endian. Every encryption, also of the same file again, creates a new file id and a new file key.

| Part | Bytes | Content |
|---|---|---|
| magic | 4 | `CVLT` |
| version | 1 | `0x01` |
| file id | 16 | random |
| key nonce | 12 | random |
| wrapped file key | 48 | AES-256-GCM(wrap key, key nonce, file key, additional data = magic + version + file id) |
| metadata nonce | 12 | random |
| metadata length | 4 | length of the next part, 272 to 65552 |
| metadata | see left | AES-256-GCM(metadata key, metadata nonce, padded JSON, additional data = all bytes before the metadata nonce + the 4 length bytes) |
| chunks | rest | see below |

- File key: 32 random bytes.
- `wrap key = HKDF-SHA256(master key, salt = file id, info = b"cloudvault v1 wrap", 32 bytes)`
- `metadata key = HKDF-SHA256(file key, salt = none, info = b"cloudvault v1 metadata", 32 bytes)`
- `content key = HKDF-SHA256(file key, salt = none, info = b"cloudvault v1 content", 32 bytes)`
- Metadata JSON (ASCII): `{"mtime_ns": int, "path": str, "size": int}`, followed by spaces. The length is the next multiple of 256 bytes from the length the JSON would have if `size` and `mtime_ns` had their longest allowed values (19 and 29 characters), so it depends on the path only and says little about its length. At most 65536 bytes.
- Chunks: the padded content (see "Hiding the size") in pieces of 1048576 bytes, each encrypted with AES-256-GCM under the content key. Nonce = chunk number as 11 bytes (from 0) + 1 byte that is `0x01` for the last chunk and `0x00` for the others. Additional data = the 81 bytes before the metadata nonce. Only the last chunk may be shorter. No chunk is ever empty, because the padded content has at least 4096 bytes. This is the STREAM construction: a missing, added, repeated or moved chunk is noticed.
- Hiding the size: the content is followed by zero bytes up to `padded_size(size)`. With `n = max(size, 4096)`, `e = n.bit_length() - 1`, `s = e.bit_length()`, `step = 2 ** (e - s)`, the padded size is `n` rounded up to the next multiple of `step` (the Padme scheme). It adds at most about 6 % to files over 4096 bytes and at most 3.2 % from 1 MiB on. Examples: 0 and 4096 give 4096, 4097 gives 4352, 1048577 gives 1081344.
- When reading, the length of all decrypted chunks together must equal `padded_size(size)` and every byte after the first `size` bytes must be zero, else `TamperedError`. Only the first `size` bytes are written.
- When encrypting, exactly `size` bytes are read, then one more read must find the end of the file; anything else is a `SourceChangedError`. A file that keeps growing therefore cannot keep the encryption running.
- Allowed when reading: `0 <= size < 2**63` and `-(2**63) * 10**9 <= mtime_ns < 2**63 * 10**9` (every time a Linux file system can report), else `FormatError`. Permissions such as the executable bit are not stored; restored files have mode 0600.
- Path: relative, with "/" between parts, at most 4096 characters; not empty, no NUL, no part that is empty, "." or "..", else `UnsafePathError`. Checked when encrypting and again when reading. Names that are not valid UTF-8 (surrogate escapes) survive the round trip.
- A structure that is too short or has a wrong magic, version or metadata length gives `FormatError`. Everything that fails authentication, including a file cut inside or between chunks, gives `TamperedError`.

Writing: output goes to a temporary file (mode 0600) in the target folder and gets its final name only when everything has been written, checked and synced to disk. On any error the temporary file is removed and the target is as it was. Unchecked plaintext never appears under the final name. Memory use does not depend on the file size.

API:
- `Metadata(path: str, size: int, mtime_ns: int)`: frozen dataclass
- `encrypt_file(source: Path, target: Path, master_key: bytes, stored_path: str) -> Metadata`: reads a regular file only (`ValueError` for anything else, symbolic links included, without blocking on a pipe); size and time come from the open file; if the number of bytes read, the size, the modification time or the change time (`st_ctime_ns`) differ at the end: `SourceChangedError`. On file systems with coarse times (USB sticks) a change right after another one could go unnoticed, so if `st_ctime_ns` is a whole second and less than 2 seconds old, first wait until it is 2 seconds old (never longer than 2 seconds) and read the values again. An existing target is replaced. Source and target being the same file is a `ValueError`, here and in `decrypt_file`.
- `read_metadata(source: Path, master_key: bytes) -> Metadata`: does not read the chunks. For this and `decrypt_file`, a source that is a symbolic link or not a regular file gives `FormatError` without blocking; a missing one stays `FileNotFoundError`.
- `decrypt_file(source: Path, target: Path, master_key: bytes, *, overwrite: bool = False, expected_path: str | None = None) -> Metadata`: if `expected_path` is given and differs from the stored path, `TamperedError` before anything is written. Without `overwrite`, an existing target gives `FileExistsError` and stays unchanged, also when it appears while decrypting. Sets the modification time from the metadata. The stored path is only returned, never used to choose where to write.
- A master key that is not 32 bytes gives `ValueError`.
