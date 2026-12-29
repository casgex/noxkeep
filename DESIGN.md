# Noxkeep: security design

Stage 1 is keys and encrypted files. Stage 2 is the encrypted index, the transfer with rclone and the commands.

Goal: files are encrypted on this computer before they go to a cloud provider. The provider, or anyone who steals its data, cannot read contents, names or folders (what stays visible is listed under Threats). Only standard building blocks from the Python library `cryptography` are used; nothing here invents a cipher.

## Threats

Protected against: a leak or a curious provider; changed, cut, extended, mixed or swapped data inside an encrypted file.
Not protected against:

- Malware on this computer; a stolen key file together with its passphrase; loss of both the passphrase and the recovery code.
- Old copies of the key file: changing the passphrase does not change the master key, so an older copy still opens everything with the older passphrase. A stolen recovery code opens everything by itself and cannot be revoked. After such a leak the only remedy is a new master key and encrypting all files again, in a new vault.
- The provider still sees the number of files, when they change, and their rounded-up size (see "Hiding the size"). A rounded size, or the rounded sizes of a whole group of files, can still hint at a known file.
- Because unchanged files are left out, the provider sees which objects are replaced at each upload. It can link the versions of one file and learn how often it changes, but not its name or content.
- `uploaded.json` holds no names, but it links each object name to the exact size and times of the file. Together with the listing of the cloud it undoes the hiding of the size, so the vault folder must not be synchronised or shared.
- Deleted files, and old versions put back in place of new ones, are not detected by the encrypted file format alone; the encrypted index of stage 2 does that, compared with the newest state this computer has seen. Two whole files that were swapped are valid files: they are only noticed when `decrypt_file` is given `expected_path`, so callers must give it whenever they know which file they asked for.
- Changes through a memory mapping while a file is being encrypted. Databases and running virtual machines must be closed first.

## The old name

Noxkeep was called CloudVault before. The old name stays for ever in what vaults are made of, because changing it would make every existing vault and recovery code useless: the labels for making keys (`cloudvault v1 …`, `cloudvault recovery …`), the `format` of the JSON files (`cloudvault-key` and others), the four bytes `CVLT`, and the prefix of temporary files. New vaults use them too, so there is only one format. `tests/test_old_name.py` opens a vault made before the change.

A vault in the old usual folder is used from there, see "Layout". The form to open a vault with its recovery code offers both names of the folder in the cloud.

## Errors (`noxkeep/errors.py`)

`VaultError(Exception)`; subclasses `KeyFileError` (wrong passphrase, damaged or unreadable key file), `RecoveryCodeError`, `FormatError` (not a Noxkeep file, unknown version, broken structure), `TamperedError` (authentication failed: wrong key or changed data), `SourceChangedError` (the file changed while it was being encrypted), `UnsafePathError`. Messages never contain keys, passphrases or recovery codes. `ValueError` is used for wrong arguments. `OSError` passes through.

An error raised because of a passphrase that cannot be encoded has neither `__cause__` nor `__context__`, since those would carry the passphrase.

## Replacing files safely (`noxkeep/_files.py`)

- Temporary files are made in the target folder with `tempfile.mkstemp` and the fixed prefix `.cloudvault-tmp-` (mode 0600), so the longest allowed file names work and leftovers can be recognised. A crash can leave one behind, during decryption with readable content. The folder is given to `mkstemp` as a real path (`os.path.realpath`), because `mkstemp` would otherwise remove `..` as text and could choose another folder. SIGINT, SIGTERM and SIGHUP are held back while the file is made and its name is noted. Stage 2 does not upload names that match the prefix followed by exactly 8 characters of `a-z0-9_`, reports every file it skips, and when restoring removes such files only when they are regular files that have not changed for a day. `create_key_file` refuses a file name that starts with the prefix (`ValueError`).
- Order: write everything; set the modification time, if any (a file system that refuses this, EPERM, EINVAL, ENOSYS or EOPNOTSUPP, does not stop the restore); fsync the file; open and fsync the folder (an error here is raised while nothing has changed yet; EINVAL, ENOSYS and EOPNOTSUPP, "this file system cannot do that", are ignored); `os.replace` or `os.link`; fsync the folder again. An `OSError` of this last sync is ignored, because the change has already happened: an `OSError`, `ValueError` or `VaultError` always means that the target is as it was. After an interruption (`KeyboardInterrupt`) the target is either completely the old one or completely the new one, and temporary files are removed.
- Without overwriting: `os.link(temporary, target)`, then remove the temporary name (an error while removing it is ignored). On file systems without hard links (EPERM, EOPNOTSUPP, ENOSYS, EMLINK) reserve the target with O_CREAT | O_EXCL, mode 0600, then `os.replace`; if that fails, remove the reserved target, but only if it is still the same file (device and inode). SIGINT, SIGTERM and SIGHUP are held back with `signal.pthread_sigmask` during these steps; in a program with several threads another thread can still receive it. A crash exactly in between leaves an empty target, and a file that another program puts there in the tiny moment between the two steps is replaced.
- Opening a source: O_RDONLY | O_NOFOLLOW | O_NONBLOCK, then fstat. A symbolic link (ELOOP), a socket (ENXIO) or anything else that is not a regular file gives the documented error.

## Keys (`noxkeep/keys.py`)

- Master key: 32 bytes from `os.urandom`. It never leaves the computer unencrypted.
- Key file: JSON, mode 0600, created with O_EXCL so that an existing one is never overwritten:
  `{"format": "cloudvault-key", "version": 1, "vault_id": <32 hex>, "kdf": {"name": "argon2id", "salt": <32 hex>, "memory_kib": int, "iterations": int, "lanes": int}, "nonce": <24 hex>, "wrapped_key": <96 hex>}`
- Wrapping: `kek = Argon2id(passphrase in Unicode NFC as UTF-8, salt = 16 random bytes, length 32)`, then AES-256-GCM with a random 12-byte nonce. Additional data is the JSON of all fields except `nonce` and `wrapped_key`, with `sort_keys=True, separators=(",", ":")`, as UTF-8.
- Default cost: memory 262144 KiB, 3 iterations, 4 lanes. When loading, before any Argon2 work: every field has the right type and length, memory between 8 * lanes and 1048576 KiB, iterations 1 to 20, lanes 1 to 16; otherwise `KeyFileError`. A key file larger than 64 KiB is refused. A key file that is a symbolic link, a folder, a pipe or anything else that is not a regular file gives `KeyFileError` without blocking; a missing one stays `FileNotFoundError`. After creating a key file, its folder is synced too (EINVAL, ENOSYS and EOPNOTSUPP are ignored). After an error or an interruption no key file is left. A crash while creating can leave an incomplete key file; its key was never handed out, so it may be deleted. A failed authentication gives the message "wrong passphrase or damaged key file".
- `vault_id = HKDF-SHA256(master key, salt = none, info = b"cloudvault v1 vault id", 16 bytes)` as hex, so a key file restored from the recovery code belongs to the same vault. It reveals nothing about the key. Loading does not compare it.
- A new passphrase has at least 12 characters after normalisation, else `ValueError`. Loading does not check the length.
- Changing the passphrase: load with the old one, wrap the same master key again with a new salt and nonce, keep `vault_id`, replace the file atomically (see "Replacing files safely"). If an error is raised, the old file is as it was and no temporary file remains. After an interrupted change, try the new passphrase first, then the old one.
- Recovery code: the master key itself, readable, so it works even when the key file is lost. It is 25 words of the English list of BIP39 (2048 words, `_words.py`), 11 bits each: the 256 bits of the key, then the first 19 bits of `SHA-256(b"cloudvault recovery words v1" + key)`, big-endian. A wrong or moved word is found except for one case in about 500,000; recovery also checks the key with the index in the cloud. Wallets use 12 to 24 words, so this is not a valid phrase for one. The list must never change. When reading: case is ignored; a word may be cut after at least four letters, which are different for all words; white space, digits and the signs `. , ; : ( ) -` and other dashes are between words; the invisible characters named below are removed. `RecoveryCodeError` tells the place of a word that is not on the list, the wrong number of words, or a wrong checksum, never a word. `read_words` decides if a text is meant as words: more than half of its parts must be on the list.
- Recovery code before there were words, still accepted for ever: `payload = key (32 bytes) + SHA-256(b"cloudvault recovery v1" + key)[:3]`, Base32 without padding (56 characters), upper case, in 14 groups of 4 joined by "-". When reading: case is ignored, every kind of white space (`str.isspace`), "-", the dashes U+2010 to U+2015, U+2212, the soft hyphen U+00AD and the invisible characters U+200B to U+200D, U+2060 and U+FEFF are removed, "0" is read as "O", "1" as "I", "8" as "B"; wrong length, other characters or a wrong checksum give `RecoveryCodeError`.

API:
- `KdfParams(memory_kib=262144, iterations=3, lanes=4)`: frozen dataclass
- `generate_master_key() -> bytes`
- `create_key_file(path: Path, passphrase: str, *, master_key: bytes | None = None, params: KdfParams = KdfParams()) -> bytes`: returns the master key; `FileExistsError` if the path exists. `master_key` is given when restoring from a recovery code and must be 32 bytes, else `ValueError`.
- `load_key_file(path: Path, passphrase: str) -> bytes`
- `change_passphrase(path: Path, old: str, new: str, *, params: KdfParams = KdfParams()) -> None`
- `vault_id(master_key: bytes) -> str`
- `to_recovery_code(master_key: bytes) -> str`, `from_recovery_code(code: str) -> bytes`

## Encrypted file, version 1 (`noxkeep/container.py`)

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
- Path: relative, with "/" between parts, at most 4096 characters; not empty, no NUL, no part that is empty, "." or "..", else `UnsafePathError`. Checked when encrypting and again when reading. Names that are not valid UTF-8 (surrogate escapes U+DC80 to U+DCFF) survive the round trip; other surrogates give `UnsafePathError`, because no file name can contain them.
- A structure that is too short or has a wrong magic, version or metadata length gives `FormatError`. Everything that fails authentication, including a file cut inside or between chunks, gives `TamperedError`.

Writing: output goes to a temporary file (mode 0600) in the target folder and gets its final name only when everything has been written, checked and synced to disk. On any error the temporary file is removed and the target is as it was. Unchecked plaintext never appears under the final name. Memory use does not depend on the file size.

API:
- `Metadata(path: str, size: int, mtime_ns: int)`: frozen dataclass
- `encrypt_file(source: Path, target: Path, master_key: bytes, stored_path: str) -> Metadata`: reads a regular file only (`ValueError` for anything else, symbolic links included, without blocking on a pipe); size and time come from the open file; if the number of bytes read, the size, the modification time or the change time (`st_ctime_ns`) differ at the end: `SourceChangedError`. On file systems with coarse times (such as FAT) a change right after another one could go unnoticed. So if `st_ctime_ns` is a whole second, less than 2 seconds old and at most 2 seconds in the future (a file server whose clock is ahead), wait until it is 2 seconds old, but never longer than 2 seconds, and read the values again; if the size or a time changed meanwhile, the file is being written: `SourceChangedError`. This cannot see everything: two changes within the same time step of a file system that does not use whole seconds (exFAT, for example) can go unnoticed. An existing target is replaced. Source and target being the same file is a `ValueError`, here and in `decrypt_file`.
- `read_metadata(source: Path, master_key: bytes) -> Metadata`: does not read the chunks. For this and `decrypt_file`, a source that is a symbolic link or not a regular file gives `FormatError` without blocking; a missing one stays `FileNotFoundError`.
- `decrypt_file(source: Path, target: Path, master_key: bytes, *, overwrite: bool = False, expected_path: str | None = None) -> Metadata`: if `expected_path` is given and differs from the stored path, `TamperedError` before anything is written. Without `overwrite`, an existing target gives `FileExistsError` and stays unchanged, also when it appears while decrypting. Sets the modification time from the metadata. The stored path is only returned, never used to choose where to write.
- A master key that is not 32 bytes gives `ValueError`.

## Stage 2: index, transfer and commands

### Errors added to `noxkeep/errors.py`

- `RemoteError(VaultError)`: rclone is missing, failed, or did not do what it reported.
- `RemoteNotFoundError(RemoteError)`: the requested file does not exist in the cloud.
- `AccessEndedError(RemoteError)`: the sign-in to a cloud account has ended; `account` is its name in rclone.
- `VaultBusyError(VaultStateError)`: another operation has the lock of the vault.
- `ManyChangesError(VaultError)`: an automatic upload found too many changed files; `changed` and `known` are the numbers.
- `VaultStateError(VaultError)`: the vault folder is missing, incomplete, damaged, already exists or is in use, or the vault was changed by another computer.
- `CancelledError(Exception)`: the user cancelled. Not a `VaultError`, so it is never taken for the failure of one file. `report` is a `Report` of the files already restored, only for a restore, else `None`.

### Layout

Vault folder on this computer (mode 0700, files 0600; default `~/.local/share/noxkeep`, or `~/.local/share/cloudvault` if there is no vault in the first one and the `vault.key` or `config.json` in the second one has the right `format`):

| Name | Content |
|---|---|
| `vault.key` | key file of stage 1 |
| `config.json` | `{"format":"cloudvault-config","version":1,"remote":str,"vault_id":<32 hex>}` |
| `state.json` | `{"format":"cloudvault-state","version":1,"generation":int,"index_id":<32 hex>,"unfinished":[[int, <32 hex>], ...]}`: the newest index this computer has seen, and number and id of the indexes it began to send without finishing (the newest 1000). A lower generation is never written over a higher one |
| `uploaded.json` | the record of uploaded files, see "Leaving out unchanged files"; missing until the first upload |
| `automatic.json` | `{"format":"cloudvault-automatic","version":1,"every":int,"folders":[str, ...]}`: the folders for automatic uploads and the minutes between two rounds (15, 60 or 1440); missing until the first choice |
| `closing-explained` | empty; there after the window said once that uploads go on when it is closed |
| `lock` | locked with `fcntl.flock` (exclusive, not waiting) during every operation; if taken: `VaultStateError`. Made by the first operation |
| `work/` | encrypted files on their way and, for a moment, the readable index. Emptied at the start of every operation, which is safe because the lock is held |

In the cloud, below the chosen rclone target:

| Name | Content |
|---|---|
| `objects/<file id>.cvlt` | one encrypted file (stage 1 format); the name is its own random 16-byte file id as 32 lower-case hex digits |
| `index/<generation>.cvlt` | the encrypted index; the generation is written with exactly 12 decimal digits |

The key file, `config.json`, `state.json`, `uploaded.json` and `automatic.json` are never sent.

### Transfer (`noxkeep/remote.py`)

- `Remote(target: str)`. `target` is an rclone target such as `gdrive:backup` or a local folder. Empty, containing NUL or starting with "-" is a `ValueError`. A target that starts with `:local` is a `ValueError` that asks for the plain path. A target that starts with "/" or contains no ":" is a local folder and is made absolute with `os.path.abspath`; the attribute `local_path` is then that `Path`, otherwise `None`. The attribute `target` is the resulting string.
- Address of a name: the target, then "/" unless the target already ends with "/" or ":", then the name.
- rclone is started with a list of arguments, never through a shell: `["rclone", <subcommand>, "--ask-password=false", "--progress=false", <options>, "--", <arguments>]`, stdin is `DEVNULL`, output captured. The environment is passed on unchanged, so the user's rclone settings apply. A missing program gives `RemoteError("rclone is not installed")`.
- Exit code 3 or 4 means "not found". Every other code except 0 is a `RemoteError` whose message has the subcommand, the exit code and the last non-empty line of the error output (decoded with `errors="replace"`), at most 500 characters. A failure is never read as "empty" or "not found".
- `upload(local: Path, name: str) -> None`: `copyto --ignore-times` (without it rclone may skip a file that has the same size). Exit codes 3 and 4 are a plain `RemoteError` here. Afterwards `size(name)` must equal the local size, else `RemoteError`: rclone settings such as a dry run or a filter can make it report success without sending anything.
- `size(name: str) -> int | None`: `lsjson --stat`; `None` if not found. Output that is not a JSON object with an integer `Size` of 0 or more and `IsDir` false is a `RemoteError`.
- `download(name: str, local: Path, max_size: int) -> None`: `cat`, started with `subprocess.Popen`; its output is written to `local`, which is made with O_EXCL | O_NOFOLLOW and mode 0600 (`FileExistsError` if it exists). Not found gives `RemoteNotFoundError`. More than `max_size` bytes: rclone is stopped, `TamperedError`. After any error or interruption rclone no longer runs and `local` is removed. So the provider can neither fill the disk nor put a folder or a link in place of a file.
- `delete(name: str) -> None`: `deletefile`; not found is fine.
- `delete_many(folder: str, names: list[str], work: Path, on_deleted: Callable[[], None]) -> None`: `delete --files-from-raw` with a list in `work`, so many files need one call; a call for each file would take hours for a big folder. The names are no patterns. No names means no call at all. An empty name or one with a line break is a `ValueError`. Names that are not there are fine. Settings of the user such as `RCLONE_VERBOSE`, `RCLONE_MAX_DELETE` or `RCLONE_LOG_FILE` are switched off for this call, because they would stop it or hide its messages after the new index is already there. `--use-json-log --log-level=INFO` tells each deleted file, only for display and the number in a warning; success is decided by the exit code.
- `names(folder: str) -> list[str]`: `lsf --files-only`, the names directly in that folder, sorted; a missing folder gives `[]`.
- `sizes(folder: str) -> dict[str, int]`: `lsjson --files-only`, the size of every file directly in that folder; a missing folder gives `{}`. -1 means unknown, also when a name occurs twice with different sizes (Google Drive allows this). Other output than expected is a `RemoteError`.
- `is_empty() -> bool`: `lsf` of the target itself gives no output or "not found", or lists nothing but the folders `index` and `objects`, and both are empty (a failed `init` can leave these behind).
- `control`: the `Control` of the running operation, or `None`. See "Progress and Cancel".

### Index (`noxkeep/index.py`)

- `IndexEntry(path: str, object_id: str, size: int, mtime_ns: int)`: frozen dataclass.
- `Index(vault_id: str, generation: int, files: dict[str, IndexEntry], history: tuple[tuple[int, str], ...] = (), folders: tuple[str, ...] = ())`: frozen dataclass. The keys of `files` are the paths. `folders` are the paths of folders that the user made; all others exist only because a file is in them. `history` has the generation and index id of the versions this one builds on, oldest first, at most the newest 1000.
- `index_key(master_key: bytes) -> bytes = HKDF-SHA256(master key, salt = none, info = b"cloudvault v1 index", 32 bytes)`. The index is encrypted with the stage 1 format, but with this key in place of the master key, so an ordinary encrypted file can never be passed off as an index or the other way round. The stored path is `index`.
- JSON, ASCII, `sort_keys=True, separators=(",", ":")`: `{"format":"cloudvault-index","version":1,"vault_id":<32 hex>,"generation":int,"history":[[int,<32 hex>], ...],"files":[{"path":str,"object":<32 hex>,"size":int,"mtime_ns":int}, ...]}`, files sorted by path. Only if there are `folders`, `version` is 2 and there is one more field `"folders":[str, ...]`, sorted and not empty. So a vault without them stays readable for a Noxkeep that does not know version 2; that one takes a version 2 index for unreadable.
- `to_bytes(index: Index) -> bytes` and `from_bytes(data: bytes) -> Index`. Both check everything and raise `FormatError`: exact set of fields, no duplicate JSON fields, exact types (a bool is not an int), generation 1 to 999999999999, `vault_id` and `object` 32 lower-case hex digits, sizes and times within the limits of stage 1, `history` with at most 1000 pairs, strictly rising and all lower than the generation, no path twice, no object twice, no path that is also a folder of another path (`a` together with `a/b`), no folder twice, no folder that is a file or below one. A path that is not a safe relative path gives `UnsafePathError`, with the same rules as in stage 1.
- `write_index(index: Index, target: Path, master_key: bytes, work: Path) -> str`: writes the readable bytes to a temporary file (mode 0600) in the folder `work`, encrypts it to `target`, always removes the readable file, returns the file id of `target` as hex.
- `read_index(source: Path, master_key: bytes, work: Path) -> tuple[Index, str]`: decrypts into a new private temporary folder in `work` (made with `tempfile.mkdtemp`), always removes it, returns the index and the file id of `source`. An index with more than 1 GiB of content is a `FormatError`, checked with `read_metadata` before decrypting.
- `file_id(path: Path) -> str`: bytes 5 to 20 of an encrypted file as hex; `FormatError` if the file is shorter than 21 bytes, does not start with the magic and version, or is not a regular file.

### Vault (`noxkeep/vault.py`)

- `create_vault(folder: Path, remote: str, passphrase: str, *, params: KdfParams = KdfParams(), control: Control | None = None) -> str`: returns the recovery code. The folder must not exist or be empty (`VaultStateError`); the cloud target must be empty (`VaultStateError`). Sends an index with generation 1 and no files.
- `recover_vault(folder: Path, remote: str, recovery_code: str, passphrase: str, *, params: KdfParams = KdfParams(), control: Control | None = None) -> list[str]`: for a new computer; returns warnings. Reads the newest index with the key from the recovery code first (so a code that does not belong to this cloud target gives an error and changes nothing), then writes the vault folder. For this the readable index is for a moment in a private folder (mode 0700) in the system's temporary folder.
- For every folder given by the user (vault, destination, source), the path to it is resolved with `os.path.realpath`, so links and `..` in it mean the same as in a shell; only the last part is kept as given. A new vault folder must not itself be a link; opening an existing vault through a link works.
- Both: the vault folder and a local cloud target must not be equal or inside each other (`ValueError`), because the key file would then be in the cloud. The folder is checked again right before the first file is written. If anything fails, exactly the files and folders they made on this computer are removed again. If `create_vault` had begun to send its index, it is deleted in the cloud too; if that fails, the error names the file to delete.
- `open_vault(folder: Path, passphrase: str) -> Vault`: reads the key file and `config.json`. The `vault_id` in the config must match the master key, else `VaultStateError`. Missing or damaged files give `VaultStateError`, a wrong passphrase stays `KeyFileError`.
- `Vault.list_all() -> Listing`: `Listing(files: list[IndexEntry], folders: list[str])`, both sorted by path; `empty_folders()` gives the folders without a file at any depth. `Vault.list_files() -> list[IndexEntry]` gives only the files.
- `Vault.create_folder(path: str) -> Listing`: puts the folder, and missing ones above it, into a new index, sent as in step 5 of an upload with the same checks and the same point of no return; then the older indexes are deleted. Returns what the vault holds now. A folder that is there already, made or not, and a path that is a file or below one, is a `ValueError`; so is a name that looks like a temporary file, or one with more than 255 bytes, because Linux could not restore anything in it.
- `Vault.upload(source: Path | Iterable[Path], *, stored_as: str | None = None, into: str | None = None, again: bool = False) -> Report`; `into` is a folder of the vault that is put before the stored names, and it does not have to exist; `again` sends unchanged files too. Several sources become one new index, so they succeed or are cancelled together. No source, or two with the same stored name, is a `ValueError`, and one wrong source stops the whole upload before anything is sent.
- `Vault.restore(destination: Path, *, path: str | Iterable[str] | None = None, overwrite: bool = False) -> Report`; the chosen folders of `Listing.folders` are made too, before the files.
- `Report(done: list[str], skipped: list[tuple[str, str]], failed: list[tuple[str, str]], unchanged: list[str], folders: list[str])`: dataclass; stored paths in `done` and `unchanged`, in `folders` the made folders that were restored or deleted, (path, reason) in the others.
- `Vault.warnings: list[str]`: filled by the operations.
- `Vault.delete(entries: Iterable[IndexEntry], folders: Iterable[str] = ()) -> Report`: deletes exactly these files and made folders, as `list_all` gave them; `done` has their paths.
- `choose(listing, paths) -> Listing`: what is in `paths`, files or folders; `select(entries, paths) -> list[IndexEntry]` is the same for files only; `None` is all of them. No path, or one that matches nothing, is a `ValueError`.
- `list_all`, `list_files`, `create_folder`, `upload`, `restore` and `delete`, like `create_vault` and `recover_vault`, also take `control: Control | None = None`, see "Progress and Cancel".

Reading the newest index:
1. Take the names in `index/` that match 12 digits + `.cvlt`. None: `VaultStateError` (never an empty vault).
2. From the highest number down, download and read. A `FormatError`, `TamperedError` or `UnsafePathError`, or a number that differs from the generation inside, means that this index is unreadable (for example an upload that was cut off): add a warning and try the next lower one. A `RemoteError` stops everything. If none is readable, raise the error of the highest one.
3. The `vault_id` must match, else `TamperedError`.
4. If the generation is lower than in `state.json`, or equal with another index id: `TamperedError` ("the cloud holds an older or different version of the vault").
5. If the generation is higher than in `state.json`, the pair of generation and index id from `state.json` must be in `history`, else `TamperedError`: the new version does not build on the one this computer knows, so uploads of this computer may be missing from it. This notices two computers that uploaded at the same moment, and a provider that hid an upload from another computer. The way out is `init --recover` into a new vault folder, and then uploading the missing files again.
6. Otherwise write the generation and index id to `state.json` (atomically, synced); numbers in `unfinished` that are not higher than this generation are dropped.

Missing and damaged objects: `list_files` and `upload` compare the index with one listing of `objects/` with sizes, and add a warning for every stored file whose object is not there or does not have exactly the size it must have (`encrypted_size` in `container.py`). Paths that the upload sends again get no warning. Damage that keeps the size is only noticed when restoring.

Upload:
1. `stored_as`, or the last part of the absolute source path, is the stored name. A folder is walked without following links; its files get `<name>/<path inside>`. The source itself being a link, missing, or neither a file nor a folder, is a `ValueError`; a source inside the vault folder or inside a local cloud target too, and a stored name with a part that looks like a temporary file (see 2). If the cloud holds an unreadable index with a higher number than the one that was read, and it is not one of this computer's own cut-off uploads (its number together with the file id in its first 21 bytes is in `unfinished`), the upload stops with a `VaultStateError` that names the file: another computer may have made it, and going on would lose its changes. The user can delete the file if it is not needed.
2. Skipped, each with a reason: symbolic links; everything that is neither a regular file nor a folder; names that match `.cloudvault-tmp-` + exactly 8 characters of `a-z0-9_`; the vault folder itself; the folder of a local cloud target. The last two are recognised by device and inode. Folders that cannot be read are reported as failed. Empty folders are not stored.
3. A new path that would be a folder of a path already in the vault, or the other way round (a file became a folder since the last upload), is reported as failed with the other path in the reason, and is not sent. The others go on.
4. An unchanged file is left out, see below. Each other file: encrypt into `work/`, take its file id, remember it for step 7, send it as `objects/<file id>.cvlt`, remove it from `work/`. `SourceChangedError`, `UnsafePathError`, `ValueError` and `OSError` of one file are reported as failed and the others go on. A `RemoteError` stops the upload.
5. If at least one file was sent: list `index/` again. If the highest number is not the same as at the start: `VaultStateError` (another computer uploaded, or the listing is wrong). The `history` of the new index is that of the old one plus the old one itself. Note the new number and index id in `unfinished`, then send the new index under the highest number + 1 (a number is never used twice, so a cut-off upload never damages the old index), download it again and compare every byte, else `RemoteError`; then write `state.json`.
6. Only then delete the objects that were replaced, and the indexes with a lower number than the new one, except the one that was read at the start. An index with a higher number is never deleted. Errors here are warnings; after three failures in a row the rest is left.
7. If the upload stops before the new index is being sent (also after Ctrl-C), the objects already sent are deleted again, as far as possible (it gives up after three failures in a row, and a warning says how many may be left; they are encrypted and no index names them). Once sending the index has begun, nothing is deleted, because it may have arrived.
8. Files that no longer exist on this computer stay in the vault.
9. If no file was sent, nothing is written: no new index, and the record stays as it is.

Deleting:
1. The newest index is read, and an unknown unreadable one stops it, as in step 1 of the upload.
2. Every entry must be in the index exactly as given, with the same object, and every folder too. Else it is a `VaultStateError` and nothing is deleted: the user agreed to delete what was on the screen, not a newer version from another computer. Files that came into a chosen folder since then stay.
3. A new index without the files is sent as in step 5 of the upload, with the same checks and the same point of no return, and `state.json` and `uploaded.json` are written. So at every moment the newest index only names objects that are there.
4. Only then the objects are deleted that the old index names and the new one does not, all in one call, and then the older indexes as in step 6 of the upload. Errors are warnings.
5. If it stops after sending the index has begun, a note on the exception says that the files may already be gone. The next look at the vault shows which list counts.

The index from before stays in the cloud until the next change, as after an upload. It is encrypted, but names the deleted files.

Leaving out unchanged files (when unsure, the file is sent):
- `uploaded.json` is `{"format":"cloudvault-uploaded","version":1,"files":[[<object id>, inode, size, mtime_ns, ctime_ns], ...]}`, sorted by object id. It holds no names. It is written after `state.json` in step 5, before the clean-up of step 6, with the old rows whose object is still in the index and the rows of the files just sent. A failure to write it is a warning. If it is missing, everything is sent; if it is damaged or unreadable too, with a warning.
- A file is unchanged only if all of this holds: the vault has an entry for its stored path; the object of this entry is in the cloud with the right size; the record has a row for exactly this object; `lstat`, when its turn comes, shows a regular file with the same inode, size, mtime and ctime as the row; size and mtime are also those of the entry. The device number is not compared, because btrfs can change it at every start.
- The change time (ctime) is what makes this safe: programs can set the modification time back, but not the change time. The values of a row come from the open file that was encrypted (`encrypt_file_observed`), not from its path.
- No row is made, so the file is sent again next time, if the change time cannot be trusted: it is less than 60 seconds old when encrypting begins, or in the future; it is a multiple of 10 ms (coarse times); the file is not on btrfs, ext4, xfs or f2fs (found with `mnt_id` in `/proc/self/fdinfo` and `/proc/self/mountinfo`); or `fsync` of the open source fails.
- The `fsync` comes before the first `fstat`. Linux changes the times of a file at the first write to a page mapped into memory, and not again until that page was written to disk. After the `fsync` the next such write is visible. Only the upload of files does this, never `encrypt_file`, because the readable index is encrypted with it and should not be forced onto the disk.

Restore:
1. `path` is one or several files or folders in the vault; `None` means everything. If one of them has no match: `ValueError`, and nothing is restored.
2. Each file goes to `destination/<whole stored path>`. The destination and missing folders are made with mode 0700. A folder on the way below the destination that is a symbolic link or not a folder makes that file fail, and so does the vault folder or the folder of a local cloud target. A destination inside one of these two is a `ValueError`.
3. Without `overwrite` an existing target makes the file fail before anything is downloaded.
4. Download into `work/`; the file id must equal the object name, else `TamperedError` (a swapped or older version); then `decrypt_file` with `expected_path`; remove the download.
5. Every `VaultError` and `OSError` of one file is reported as failed and the others go on. After three files in a row with a `RemoteError` other than `RemoteNotFoundError` the rest is not tried and reported as failed; the report is always returned.
6. In every folder it writes to, leftover temporary files (name as above) are removed when they are regular files and their change time (`st_ctime`) is more than a day old: a file still being written has a recent one.

### Automatic uploads (`noxkeep/automatic.py`)

`Round` goes over the chosen folders once, each with `Vault.upload_part` until its report has no `more`. `Vault.another()` gives the round an object of its own for the second thread; it has the same key.

`upload_part` is an upload with these differences:
- A part ends after 5 minutes, once at least one file was sent, and then has its own new index. So an interruption loses only the part that was running. Files tried in earlier parts of the same round are given in `leave` and are not tried again.
- If the cloud refuses a file but still answers, the file counts as failed and the others go on. After 10 refused files in a row, what was sent is saved, and the round goes on with the next folder. The next round tries the files that failed after all others, so that they block nothing. If the cloud does not answer, the part fails.
- What a failed or cancelled part has sent is deleted with one call of rclone, so that nobody waits long for it.
- Files on a file system where changes cannot be recognised (see "Leaving out unchanged files") are skipped with a reason, because they would be sent in every round.
- Before anything is sent, and again right before the new index is sent, it counts the files of this folder that are in the vault and have changed. From 20 on, if they are a quarter of the known ones or more, or 500, it raises `ManyChangesError`. `many=True` allows it. The files are compared with `uploaded.json`; a file without a row there counts as changed only if its size or time differs from the index. New and missing files do not count. This is made for a virus that encrypts everything or a program that goes wrong. If the second look finds it, what was sent is deleted again and the vault stays as it was. It does not notice a few files, or many files changed slowly over several parts or rounds. What the user allows with "Upload anyway" counts for the next round only; after an error Noxkeep asks again.

Some file systems store the time of a change only in whole seconds, for example ext4 with very small inodes. Then no file gets a row in `uploaded.json`, and every round sends all files again. Noxkeep does not notice this.

A folder that is missing, a link or not usable is a problem of this folder only. An error of the cloud or of the vault ends the round.

In the window, `background.py` starts a round after the vault was opened, then after the chosen time; the clock also runs while the computer sleeps. If reading failed, for example without a network, the round starts all the same and fails in the same way. After an error of the cloud it tries again in 15 minutes, while another program uses the vault every minute, and after any other error at the next normal time. Any task of the user on the vault cancels a running round, waits for its end in the thread of the task, and the round starts again a minute later. If the interrupted round had saved something, the next one reads the list of files again for the window. The window sends a message to the desktop only while it is not in use or locked, once for each problem, and never with a file or folder name, because other programs can read these messages. A problem that was only shown in the window is sent when the window locks. That nothing works, or that the cloud refuses files, is said after a day with at least three such rounds.

### Progress and Cancel (`noxkeep/control.py`)

For a program that runs an operation in a second thread, such as a window. The commands do not use it.

- `Control(progress: Callable[[Progress], None] | None = None)`: for exactly one operation; using it again is a `ValueError`.
- `Progress`: frozen dataclass with `step`, `path`, `file_done`, `file_total`, `files_done`, `files_total`, `bytes_done`, `bytes_total`. The steps are `reading`, then for each file `encrypting` and `sending`, or `downloading` and `decrypting`, then for an upload `finishing`; deleting has only `reading` and `finishing`; `cleaning up` after an upload that failed or was cancelled, with the numbers of deleted files in the cloud in `file_done` and `file_total` (at the end of `finishing` too). `bytes_done` counts the sizes of the original files, grows only while sending or downloading, and never goes back.
- The callback runs in the thread of the operation, at most ten times a second within a step. While it blocks, neither the operation nor a cancel goes on. If it raises an `Exception`, it is not called again and the operation goes on. Any other `BaseException` ends the operation as Ctrl-C does.
- `cancel() -> bool` can be called from any thread and only sets a flag. `True`: the operation will raise `CancelledError`, and the vault is as before. `False`: too late, the operation has passed the point of no return or has ended.
- The point of no return of an upload, and of deleting, is right after the new index was written to `work/`, before its number is noted in `unfinished`. The check for a cancel and the passing of this point are one step under a lock, so the answer of `cancel` is always right. A restore can be cancelled up to its end: finished files stay, the current one leaves nothing behind. `create_vault` can be cancelled until its first index was sent and compared, `recover_vault` until it begins to make the vault folder; then nothing they made stays, here or in the cloud. If the index cannot be deleted again, a note on the exception says which file to delete.
- If another `Exception` comes up after `cancel` said `True`, `CancelledError` is raised with it as `__cause__`. A window should show a `TamperedError` found there, so that a warning about changed data is not lost.
- Deleting files in the cloud that nobody needs, after a cancel or at the end of `finishing`, cannot be cancelled, and the vault stays locked meanwhile. But each rclone call then stops after 20 seconds and counts as a failure (when deleting many files in one call: 60 seconds without a deleted file), and `skip_clean_up()`, from any thread, ends the deleting at once. What may be left is a warning.
- A second operation on the same vault gets the usual `VaultStateError` and does not disturb the first.
- While rclone runs, the flag is looked at every 0.1 seconds. rclone gets SIGTERM, so that it can remove its own unfinished file, and SIGKILL if it still runs after 5 seconds. Only rclone itself is stopped, not a program it started or one behind a wrapper script. Its error output is read while it runs, and at most 64 KiB are kept in memory. The exceptions do not hold the rclone command, because the target can contain a password.
- With a `Control`, `copyto` also gets `--use-json-log --stats 200ms --stats-log-level NOTICE`. The numbers are only for display: success is decided by the exit code, the size check and, for the index, the comparison of every byte. If the user has set `RCLONE_LOG_FILE`, that log then receives these lines with the target and the path of `work/`, but no names of stored files.

Rules for the program that uses it:
- Until the operation has raised or returned, rclone may run and temporary files may exist, during a restore with readable content. So the thread must not be a daemon thread, and before the program ends, also on SIGTERM, SIGHUP and SIGINT, it must call `cancel()` and wait for the thread. `hold_interrupts` protects only the thread it runs in.
- `Progress.path`, reports, warnings and error messages contain real file names, and must not be written to a log. They are raw: they can contain control characters, characters that change the reading direction, HTML and undecodable bytes. A window must escape them and show them as plain text.

### Commands (`noxkeep/cli.py`, `noxkeep/__main__.py`)

`python -m noxkeep [--vault FOLDER] COMMAND`

- `init --remote TARGET [--recover]`: asks for the passphrase twice; with `--recover` first for the recovery code (if a line has fewer than 25 words, it asks for more, until an empty line; a mistake in the words is told before the passphrases are asked). The input is hidden from the first to the last question, not only during each, because pasted lines can arrive in between, and again when the program goes on after Ctrl+Z; lines left over after the code are thrown away and do not become a passphrase. Without it, prints the recovery code once, in five lines with numbers, with the advice to write it on paper and keep it secret.
- `upload SOURCE [--as NAME] [--again]`: the last line is `N uploaded, M unchanged, S skipped, F failed`; unchanged files are not listed one by one.
- `list`: size, local time and path per line, then `empty` and the path with `/` for each folder without files, then the number of files.
- `restore (PATH | --all) --to FOLDER [--overwrite]`
- `create-folder PATH`
- `delete PATH...`: reads the list, asks on the error output with the number and size of the files and the number of empty folders, and reads the answer from the standard input. What was typed in the terminal before the question is thrown away. Only `y` and `yes` go on; everything else, also no answer, deletes nothing and gives exit code 1. The last line is `N files deleted`, or for example `N files and M empty folders deleted`.
- Passphrases and recovery codes are only read with `getpass`, never from the command line or the environment.
- `main(argv: list[str] | None = None) -> int`: 0 all good; 1 an error (`VaultError`, `OSError`, `ValueError` or `MemoryError`), or at least one file failed; 2 wrong usage; 130 Ctrl-C. SIGTERM and SIGHUP are turned into the same orderly stop as Ctrl-C while a command runs, so temporary files are removed; the exit code is 128 + signal number. Errors are one line on stderr that starts with `error: `, without a traceback. Skipped and failed files and warnings go to stderr; warnings are printed before an error too (notes on an exception, `add_note`, are printed as warnings). A signal that was ignored before (`nohup`) stays ignored. If the recovery code cannot be shown after the vault was made, the error says so, and that the vault must be made again.
- Paths are printed with control characters and undecodable bytes escaped, so a file name cannot send commands to the terminal.

### The window (`noxkeep/gui/`)

Made with PySide6; the rest of Noxkeep does not need it. `text.py` has the texts, `widgets.py` small widgets, `start.py`, `files.py` and `transfer.py` the screens, `task.py` the second thread, `app.py` the main window, `theme.py` and `neon.py` the look, `tray.py` the icon next to the clock, `single.py` one window for each vault. The screens only show things and send signals. Only `app.py` opens the vault, and it does one task at a time.

The unlock screen tells where the files are, for example "Google Drive", so that several vaults can be told apart. The target comes from `config.json`, which nobody has checked before the unlock, and the kind of account from `rclone config dump` in a second thread; only the kind and the name of the account are kept. Options in a target are never shown, because they can hold a password. The path of the vault folder is in the tooltip. The screens for a new vault show it only if it is not the usual one.

Secrets:
- The passphrase is never saved. The field is emptied when it is sent, except in the form for a new vault, which keeps its fields until the vault is made, so that a mistake can be corrected.
- Locking drops the `Vault` with the key, the list of files and all screens. A finished task forgets its result at once, because Python can keep the task itself for a long time. The window locks with the menu, when it closes, and after 10 minutes without a key press or mouse movement in it or its dialogs. The clock also runs while the computer sleeps, and it is checked before the first key press or movement after waking, or a click on the icon next to the clock, counts as use. The window never locks during a task; the 10 minutes begin again when the task ends.
- With folders for automatic uploads, locking keeps the key in memory, because the uploads go on; the list of files and all screens are still dropped, only the chosen folders and warnings and the names of files that were left out or could not be uploaded stay, and the passphrase is needed to see them again. The unlock screen says so. Without such folders the key is dropped as before. Closing the window only hides and locks it then. "Quit Noxkeep" in the menu of the icon ends the uploads and drops the key, and so does closing if there is no icon; if an upload is running, the hidden program first deletes the files of the unfinished part in the cloud, for about 10 seconds. What is left stays in the cloud, takes space and does no harm.
- Python cannot wipe memory: after locking, copies of the key, the passphrase and names can stay in freed memory, in swap or in a hibernation image until they are overwritten. While the vault is unlocked, every program of the same user can read the key.
- If the lock takes the result of an upload or restore off the screen, the unlock screen shows its title and numbers, without names, until the next unlock. It also tells if the last upload or restore did not start.
- After a vault is made, the window shows its recovery code and then asks for two of the words. The text cannot be selected. Until both are right, the empty file `recovery-code-not-confirmed` is in the vault folder; if the program ends before, the next unlock shows the code again. This gives nothing away: whoever has the vault folder and the passphrase has the key anyway. Whoever can write to the folder can make the next correct unlock show the code. While the file cannot be written, the window does not lock itself on the screen with the code, and closing it says where to see the code later, or that it will not be shown again if the key file is gone.
- An open vault shows its recovery code again after the passphrase is typed. The passphrase must open the key file, and the key in it must be the one of the open vault. This stops somebody who finds the window open; it adds nothing against a program that can read the memory.
- "Copy" puts the words on the clipboard with the type `x-kde-passwordManagerHint` = `secret`, which the clipboard history of KDE respects. The window clears the clipboard after 60 seconds (time asleep counts), when it locks and when it closes, but not if something else was copied since. If another program has put the same words back, for example a phone, it tries to clear them too. The desktop may refuse that, and on Wayland the window sees what others copied only while it is in use. So it goes on looking until it locks, and says that another program may still have the words. On Wayland this also works while another window has the focus, and the copy ends with the program. Until then every program that may read the clipboard can read it. KDE Connect sends it to a paired phone unless sharing passwords is turned off there; what a phone or another history has kept cannot be cleared.
- To open a vault with the recovery code, the field is hidden unless the user ticks "Show what I type"; then the text can also be copied. Next to it, the window counts the words and names the place of one that is not on the list. When the window clears the field, Ctrl+Z does not bring the text back.
- Exceptions of a task lose their tracebacks, because these keep passphrases and keys alive. Mistakes in the program are written to the error output only with their type and place, never with their message, because this output can go to the system log. The size limit for core dumps is 0, in the window and in the commands. `systemd-coredump` respects this; another crash handler may not.

Folders: "New folder…" uses the only selected folder, or the one that the selected file is in, else the top. The menu of a right click uses the clicked row, and selects it if it was not selected; an empty place means the top. The window shows the new list that `create_folder` returned without reading it again, so warnings from the last reading stay. If it fails after sending has begun, the list is not shown any more until it is read again.

Dropping files on a folder uploads into it, anywhere else to the top; while dragging, the row of the folder has a frame and the line below the list names it (not while a task runs, because nothing dropped is used then), and the next screen names it before anything is sent.

Deleting: the button is never the default one. The question has the number and size of all files, also in folders, and the number of folders without files, says how many a search hides, and has "Back" as the default for Enter and Escape. What is deleted are the entries counted in the question, not the names again. Locking closes the question without deleting.

Texts: file names, targets and messages go through `escape_text` and are shown as plain text, never as HTML. The real path is kept beside the item and never read back from the screen. A source with `..` is resolved first, so that the shown name is the one that is replaced. Addresses of files on another computer are ignored. The file dialog of Qt puts U+FFFD in the place of bytes it cannot decode, so names with this character are refused there, for files and for folders. Dragging a file or folder into the window to upload it works.

Threads: the thread of a task is not a daemon. Closing during a task asks first, cancels, and closes when the thread has ended; SIGTERM, SIGHUP and SIGINT do the same without asking. Making a vault that can no longer be cancelled ends with the recovery code on the screen and not with a closed window, and an upload that was too late to cancel shows its result if something failed. When only files that nobody needs are still being deleted in the cloud, a signal stops that at once, except while a vault is being made, and the button "Stop cleaning up" does it by hand; those files then stay in the cloud, take space and do no harm.

Accounts are suggested with `rclone listremotes`, which only gives their names. A place without a colon must be a full path, because rclone would silently use a folder below the current one.

Connecting an account (`noxkeep/accounts.py`, OneDrive and Google Drive): rclone does the sign-in, and the password is only typed in the browser.
- `rclone rcd` takes the orders through a socket in a new folder with mode 0700, in `XDG_RUNTIME_DIR` (memory) or else the usual temporary folder. No token or code is in a command line, a message or a log; the output of rclone is thrown away. Variables such as `RCLONE_RC_ADDR` or `RCLONE_LOG_FILE` are not passed on, because they could let others give orders or write the token to a log.
- This rclone has a settings file of its own in that folder. After the sign-in a second rclone adds the finished account to the real settings in one step. So a cancel, an error or a crash before that leaves the real settings as they were. The name is looked up right before, and a name that exists in any spelling is never used, because rclone would replace that account.
- Each question of rclone is answered by its name. An unknown question ends the attempt.
- rclone waits for the answer of the browser on `127.0.0.1:53682` and checks a random value in it. The window opens only an address that begins like this one. Microsoft sends the browser to `localhost`, which can also mean `::1`. rclone does not listen there, so Noxkeep holds this address until the sign-in is over; otherwise another user of the computer could catch the code. The sign-in may take 15 minutes.
- Any web page can send an answer to rclone, which ends the sign-in. So neither the page at the end nor the window repeats the text of such an answer.
- Microsoft is asked for the files of the user, but not for files that others share with them or for SharePoint sites. rclone knows no way to ask only for its own files, as with `drive.file` at Google.

- For Google Drive the user makes a client ID of their own. The terms of Google forbid IDs in open source programs, and with `drive.file` every vault would be lost to rclone if a shared ID were blocked. The window only opens the two pages of Google; their addresses are fixed in the program.
- The client ID and secret may only have letters, digits and `._-`, so that they cannot add lines to the settings of rclone. The secret is hidden on the screen and reaches rclone through the socket.
- At Google a sign-in also works while the Drive API is switched off for the ID. So the new account is listed once before it is saved; otherwise the error would only come when the vault is made.
- While no vault is open, the window does not lock during the guide or the sign-in, because the steps at Google can take longer than that. It clears the passphrase and the recovery code in the form instead.
- An access that has ended: rclone then always advises `rclone config reconnect <account>:`, which `remote.py` turns into an `AccessEndedError` with that name. The message can also have text of the server, so only a possible name of an account counts, and it is quoted for the shell in the advice. An outage or a missing connection has no such advice. If the cloud refuses an access that did not run out yet, rclone gives no advice either; then the codes `authError` (Google) and `InvalidAuthenticationToken` (Microsoft) count, without a name. If the vault is directly in this account, and `can_renew` finds that it is one of OneDrive or Google Drive, the window offers to sign in again. A restore reports files one by one, so its `Report` has the error in `access_ended`. The sign-in uses temporary settings with a copy of the account but without its token. An account without a client ID of its own keeps the shared one of rclone. The new token is only taken over if one of the three newest files in the folder `index` can be downloaded with it and its beginning can be decrypted with the key of the open vault. So another account does not break this one, not even if it has a vault with the same name. After that only the token is replaced, and read back with `rclone config dump`, because rclone does not tell if it could not write its settings.
- With an open vault, the page to sign in again locks like every other. Other tasks count as use, but a sign-in only waits for the user: if nobody used the window for 10 minutes, also while the computer slept, the sign-in is cancelled and the window locks. If the new token is just being saved, it locks right after that.

Icon next to the clock: it is there while folders are uploaded automatically. Its text never has a name of a file or folder, because everybody who looks at the screen can read it. Qt asks only once whether the desktop has a place for icons, which can be too early after a login, so `tray.py` asks the desktop itself (`org.kde.StatusNotifierWatcher`) and makes the icon when the place is there. The window only hides if the icon can be seen at that moment. If the place disappears later, starting Noxkeep again shows the window.

One window for each vault: the first program holds a lock (`flock`) and listens on a socket, both in the folder `noxkeep` with mode 0700 in `XDG_RUNTIME_DIR`. A second one asks it to show its window and ends. A window that is told to use another vault folder first gets the lock for it, and stays with its own if another window has it. Only the holder of the lock replaces the socket, so one that a crash left does no harm. The question has only the activation token of the desktop, which lets the window come to the front; showing the window does not unlock the vault. Without a private folder there can be two windows; the lock of the vault still protects the data.

Start at login: the same kind of file as for the start menu, at `autostart/noxkeep.desktop` in the settings folder of the user, with the same rules. The box in the window is only ticked if the file starts exactly this copy with this vault. There is one file for all vaults, so the window asks before it replaces one with other settings. Nothing secret is stored: after the login, Noxkeep waits for the passphrase. The file shows where the project is, and the vault folder if it is not the usual one.

The look: all shapes are drawn by the program. Titles and buttons are shown in capitals, but never with the name of a file, because "a" and "A" are different names.

Start menu: `--add-to-menu` writes one file, `applications/noxkeep.desktop` in the data folder of the user. The icon stays in the project folder. `python -m` searches the current folder first, so the entry starts in the project folder, and with `-s`, which leaves out packages in `~/.local`. Paths with characters that have a meaning in such a file are refused, not escaped, because desktops read them differently. The line `X-Noxkeep-Entry=true` marks the file; a file without it is neither replaced nor removed. Adding or removing an entry also removes the one with the old name, `cloudvault.desktop`, if it has the old mark `X-CloudVault-Entry=true`. The entry has no secrets, but it does show where the project is, and the vault folder if `--vault` was given. If a package is missing or broken, the start fails with a message on the desktop too (`notify-send`, else `kdialog` or `zenity`), because nobody sees the error output after a click.

### Limits

- If the program is killed during the sign-in to a cloud account, its rclone keeps running and the temporary folder stays until the user logs out or restarts. The folder can hold the access and refresh token and, for Google, the client secret. Only this user can read it.
- The address for the sign-in is given to the browser on its command line, as programs usually do. Another user of the computer who reads it there in time can finish the sign-in with an account of their own. The vault would then go to that account: encrypted, but others could delete it. When signing in again this does not work, because the vault must already be in the account.
- If the program is killed or the desktop session crashes during a restore from the window, a readable temporary file can stay in the destination, as with the commands. A later restore into the same folder removes it once it is more than a day old.

- One computer at a time may upload or delete. If two do it at the same moment, one change can be missing from the vault, and the list can name files whose objects the other computer has deleted; they are then reported as missing. The computer that lost it refuses its next command (see `history`). A provider can cause the same on purpose; it is noticed on the computer whose upload is missing, as soon as that computer is shown the other version, but not on the other one.
- A computer that was not used while others made more than 1000 uploads is refused too, because its version is no longer in `history`. `init --recover` into a new vault folder helps.
- That a cloud folder and the vault folder overlap is only noticed for a plain local path, not for an rclone remote that points to a local folder (type `local` or `alias`). A vault folder inside a folder that another program synchronises sends the locked key file to that provider.
- A new computer has no `state.json` yet, so it cannot notice that the whole vault was put back to an older state.
- rclone sends to a name that ends with `.partial` and renames it at the end, where the cloud allows this. If rclone is killed (Ctrl-C in the commands does this), such a file can stay in `objects/`. The same can happen after a cancel if rclone runs behind a wrapper script. It is encrypted and harmless, but takes space and is never removed.
- A target written as a connection string (`:s3,...:`) can contain a password. It is stored in `config.json` and visible in the process list. A named remote in the rclone configuration is better.
- An upload that breaks off sends nothing: there is no partial progress. A large first upload over a bad line is better done folder by folder.
- "Unchanged" means that the file looks the same on this computer and that the cloud lists its object with the right size. The content of the object in the cloud was not checked. `upload --again` sends everything again.
- On other file systems than btrfs, ext4, xfs and f2fs (USB sticks with exFAT, network folders, memory) every upload sends all files again. So does the first upload of a computer without a record.
- A single write that takes longer than 60 seconds, and during which the upload reads the file, can leave a half-written copy that counts as unchanged until the file changes again.
- After a power failure, some setups (such as the mount option `lazytime`) could keep new content with an old change time. `--again` is the remedy.
- There is no version history and no trash. What was deleted or replaced can only come from the trash of the cloud service, by hand.
- If deleting is cut off after the new index was sent, the objects of the deleted files stay in the cloud, and no later run finds them.
- If the newest index in the cloud is damaged after this computer has seen it, every command refuses to work, because this looks the same as an old state put back. `init --recover` into a new vault folder then opens the previous index, with a warning; uploads are refused until the damaged index file is deleted in the cloud by hand (the error names it). Files that the last upload replaced, or that were deleted last, are then missing, because their older objects were deleted; all others can be restored.
- An encrypted file needs free disk space in the vault folder while it is sent or restored.
- After a crash or a failed clean-up, objects that no index mentions can stay in the cloud. They take space but do no harm.
