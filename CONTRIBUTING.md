# Working on Noxkeep

Found a mistake or have an idea? Open an [issue](https://github.com/casgex/noxkeep/issues). Report security problems privately, see [SECURITY.md](SECURITY.md).

## Setup and tests

Install Noxkeep as in steps 1 and 2 of the [README](README.md#set-up-noxkeep). Then run the tests from the project folder:

```sh
.venv/bin/python -m unittest
```

Tested with Python 3.14. The tests use local folders and stand-ins for Microsoft and Google, so they need no cloud account.

## Where things are

| File | What it does |
|---|---|
| `noxkeep/__init__.py` | Package marker with a short description. |
| `noxkeep/gui/` | The window: `app.py` is the main window, `theme.py` and `neon.py` are the look, `tray.py` is the icon next to the clock, `importing.py` has the screens of the import, the others are screens and helpers. |
| `noxkeep/accounts.py` | Connects a cloud account with rclone, or signs in to it again; used by the window. |
| `noxkeep/automatic.py` | The folders for automatic uploads, and one round over them. |
| `noxkeep/control.py` | Progress and Cancel, used by the window. |
| `noxkeep/_text.py` | Makes names safe to show. |
| `noxkeep/_files.py` | Low-level helpers for safe file replacement. |
| `noxkeep/_words.py` | The list of words for the recovery code. |
| `noxkeep/container.py` | Encrypts and decrypts files, and reads metadata. |
| `noxkeep/errors.py` | Error types used by the other modules. |
| `noxkeep/keys.py` | Master keys, key files, passphrases and recovery codes. |
| `noxkeep/__main__.py` | Entry point that runs the command line. |
| `noxkeep/cli.py` | The commands: init, upload, list, restore, create-folder and delete. |
| `noxkeep/source.py` | Lists and fetches the readable files in the cloud account, for the import. |
| `noxkeep/importing.py` | Imports these files into the vault, part by part. |
| `noxkeep/index.py` | The encrypted index of the files in a vault. |
| `noxkeep/_rclone.py` | One running rclone that does many orders. |
| `noxkeep/remote.py` | Transfer of encrypted files with rclone. |
| `noxkeep/vault.py` | Vault operations: create, recover, open, upload, restore, make folders and delete. |

See [DESIGN.md](DESIGN.md) for the full security design.

## Use from Python

Run this from the project folder. It works only inside a temporary folder. It never prints the key or the recovery code.

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from noxkeep.container import decrypt_file, encrypt_file, read_metadata
from noxkeep.keys import (
    create_key_file,
    from_recovery_code,
    load_key_file,
    to_recovery_code,
)

PASSPHRASE = "correct horse battery staple"
TEXT = "Hello from Noxkeep.\n"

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
