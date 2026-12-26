# CloudVault

## What it is for

CloudVault encrypts files on this computer before they go to a cloud provider. The provider cannot read the contents, names or folders of encrypted files. Only one master key opens a file, and that key stays on this computer, locked by a passphrase.

## Status

Only stage 1 exists. Stage 1 is the encryption core. There are no commands to type. There is no window. There is no upload yet. Those come next. Do not use CloudVault as the only copy of real files yet.

## How it protects files

One master key protects the vault. A new key is made for each file. That file key is locked with a key made from the master key. The key file itself is locked with a passphrase. The passphrase is stretched with Argon2id before it is used. Each encryption also uses fresh random values, so encrypting the same file twice gives different output. The cloud provider can still see the number of files, when files change and their rounded-up size. A rounded size can still hint at a known file.

## Things to know

- Losing the passphrase and the recovery code loses everything.
- The recovery code opens everything by itself. Keep it secret.
- A stolen recovery code cannot be revoked. After such a leak, make a new master key and encrypt all files again.
- Old copies of the key file keep working with the old passphrase.
- After an interrupted passphrase change, try the new passphrase first, then the old one.
- Close databases and virtual machines before encrypting. Files changed through a memory mapping are not safe.
- Restored files do not keep permissions. They get mode 0600.
- CloudVault is not protected against malware on the computer.

## Setup and tests

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest
```

Tested with Python 3.14.

## Example

Run this from the project folder. It works only inside a temporary folder. It never prints the key or the recovery code.

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from cloudvault.container import decrypt_file, encrypt_file, read_metadata
from cloudvault.keys import (
    create_key_file,
    from_recovery_code,
    load_key_file,
    to_recovery_code,
)

PASSPHRASE = "correct horse battery staple"
TEXT = "Hello from CloudVault.\n"

with TemporaryDirectory() as tmp:
    base = Path(tmp)
    source = base / "hello.txt"
    source.write_text(TEXT, encoding="utf-8")

    master_key = create_key_file(base / "vault.key", PASSPHRASE)
    print("Key file created: PASS")
    code = to_recovery_code(master_key)
    print("Recovery code created: PASS")

    encrypted = base / "hello.encrypted"
    meta = encrypt_file(source, encrypted, master_key, "notes/hello.txt")
    print("Encrypted, stored path:", meta.path)
    print("Encrypted, size:", meta.size)

    read_meta = read_metadata(encrypted, master_key)
    print("Metadata matches:", read_meta == meta)

    restored = base / "restored.txt"
    decrypt_file(
        encrypted, restored, master_key, expected_path="notes/hello.txt"
    )
    print("Decrypted content matches:", restored.read_text(encoding="utf-8") == TEXT)

    restored_key = from_recovery_code(code)
    print("Key restored from recovery code:", restored_key == master_key)
    create_key_file(base / "restored.key", PASSPHRASE, master_key=restored_key)
    print(
        "Restored key file loads:",
        load_key_file(base / "restored.key", PASSPHRASE) == master_key,
    )
```

## Files

| File | What it does |
|---|---|
| `cloudvault/__init__.py` | Package marker with a short description. |
| `cloudvault/_files.py` | Low-level helpers for safe file replacement. |
| `cloudvault/container.py` | Encrypts and decrypts files, and reads metadata. |
| `cloudvault/errors.py` | Error types used by the other modules. |
| `cloudvault/keys.py` | Master keys, key files, passphrases and recovery codes. |

See [DESIGN.md](DESIGN.md) for the full security design.
