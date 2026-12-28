# Working on CloudVault

Found a mistake or have an idea? Open an [issue](https://github.com/casgex/cloudvault/issues). Report security problems privately, see [SECURITY.md](SECURITY.md).

## Setup and tests

Install CloudVault as in steps 1 and 2 of the [README](README.md#set-up-cloudvault). Then run the tests from the project folder:

```sh
.venv/bin/python -m unittest
```

Tested with Python 3.14. The tests use local folders and stand-ins for Microsoft and Google, so they need no cloud account.

## Where things are

| File | What it does |
|---|---|
| `cloudvault/__init__.py` | Package marker with a short description. |
| `cloudvault/gui/` | The window: `app.py` is the main window, `theme.py` and `neon.py` are the look, `tray.py` is the icon next to the clock, the others are screens and helpers. |
| `cloudvault/accounts.py` | Connects a cloud account with rclone, or signs in to it again; used by the window. |
| `cloudvault/automatic.py` | The folders for automatic uploads, and one round over them. |
| `cloudvault/control.py` | Progress and Cancel, used by the window. |
| `cloudvault/_text.py` | Makes names safe to show. |
| `cloudvault/_files.py` | Low-level helpers for safe file replacement. |
| `cloudvault/_words.py` | The list of words for the recovery code. |
| `cloudvault/container.py` | Encrypts and decrypts files, and reads metadata. |
| `cloudvault/errors.py` | Error types used by the other modules. |
| `cloudvault/keys.py` | Master keys, key files, passphrases and recovery codes. |
| `cloudvault/__main__.py` | Entry point that runs the command line. |
| `cloudvault/cli.py` | The commands: init, upload, list, restore, create-folder and delete. |
| `cloudvault/index.py` | The encrypted index of the files in a vault. |
| `cloudvault/remote.py` | Transfer of encrypted files with rclone. |
| `cloudvault/vault.py` | Vault operations: create, recover, open, upload, restore, make folders and delete. |

See [DESIGN.md](DESIGN.md) for the full security design.

## Use from Python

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
