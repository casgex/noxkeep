# CloudVault

## What it is for

CloudVault encrypts files on this computer before they go to a cloud provider. The provider cannot read the contents, names or folders of encrypted files. Only one master key opens a file, and that key stays on this computer, locked by a passphrase.

## Status

Stages 1 and 2 exist. Stage 1 is encryption. Stage 2 is the encrypted index, upload with rclone, and the commands. There is no window yet. The automatic tests use local folders as the target. A small trial with Google Drive also worked: create a vault, upload two small files, restore them and open the vault again with the recovery code. Large files, many files and interrupted uploads have not been tried with a real cloud account.

CloudVault has had no independent security review. Do not use it as the only copy of real files.

## How it protects files

One master key protects the vault. A new key is made for each file. That file key is locked with a key made from the master key. The key file itself is locked with a passphrase. The passphrase is stretched with Argon2id before it is used. Each encryption also uses fresh random values, so encrypting the same file twice gives different output. The cloud provider can still see the number of files, which stored files are replaced at each upload, and their rounded-up size. A rounded size can still hint at a known file.

The vault also keeps an encrypted index of the files stored. The index is encrypted with a separate key made from the master key. With it, CloudVault notices missing, changed and swapped files. It also notices when the cloud holds an older or different version of the vault, or when an upload from another computer does not build on the version this computer last saw.

## Things to know

- Losing the passphrase and the recovery code loses everything.
- The recovery code opens everything by itself. Keep it secret.
- A stolen recovery code cannot be revoked. After such a leak, make a new vault with `init` and upload all files again.
- Old copies of the key file keep working with the old passphrase.
- After an interrupted passphrase change, try the new passphrase first, then the old one.
- Close databases and virtual machines before encrypting. Files changed through a memory mapping are not safe.
- Restored files do not keep permissions. They get mode 0600.
- CloudVault is not protected against malware on the computer.
- Write down the recovery code when you run `init`. It is shown only once.
- Uploading a file again replaces the old version. There is no history of old versions.
- An upload leaves out files that did not change since the last one. When CloudVault is not sure, it sends the file. The first upload from a computer sends everything.
- A file changed less than a minute before an upload is sent again by the next one, even if it did not change after that.
- Only files on btrfs, ext4, xfs or f2fs can be left out. From other places, such as most USB sticks and network folders, every upload sends all files again.
- `unchanged` does not mean that the copy in the cloud was opened and checked. Only its presence and size are compared. Use `upload --again` when you doubt the copy in the cloud: it sends all given files again.
- An upload that breaks off changes nothing in the vault.
- Files deleted on this computer stay in the vault. There is no command to remove a file from the vault.
- Only one computer at a time may upload.
- Links and empty folders are not stored.
- Do not put the vault folder inside a folder that another program synchronises.
- If a command says the cloud holds an older or different version of the vault, do not upload again from this folder. Open the vault with `init --recover` in a new vault folder, look at the warnings, and upload missing files again.

## Setup and tests

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest
```

Tested with Python 3.14.

## Commands

The commands need rclone. Tested with rclone version 1.76.1. For a real cloud account, set up the target first with `rclone config`; see [Google Drive](#google-drive) for an example. Run the commands from the project folder.

First try with a local folder. No cloud account is involved:

```sh
mkdir ~/cloudvault-test
echo hello > ~/cloudvault-test/hello.txt
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault init --remote ~/cloudvault-test/cloud
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault upload ~/cloudvault-test/hello.txt
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault list
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault restore hello.txt --to ~/cloudvault-test/restored
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault restore --all --to ~/cloudvault-test/restored-all
```

Each example uses the same `--vault`. A real target looks like `gdrive:backup`. You type the passphrase and the recovery code when asked, and they are not shown on the screen. They are never options. `restore` does not replace existing files unless you add `--overwrite`.

`restore` needs exactly one of PATH and `--all`.

| Command | What it does | Options |
|---|---|---|
| `--vault FOLDER` | Chooses the vault folder. It goes before the command. | Default: `~/.local/share/cloudvault`. |
| `init --remote TARGET` | Creates a new vault. Asks for the new passphrase twice. | `--remote TARGET` is required. |
| `init --remote TARGET --recover` | Opens an existing vault with a recovery code. Asks for the recovery code first, then for a new passphrase twice. | `--recover` |
| `upload SOURCE` | Encrypts and uploads the new and changed files of a file or folder. | `--as NAME` stores the source under NAME. `--again` sends unchanged files too. |
| `list` | Lists the files in the vault. | None. |
| `restore PATH --to FOLDER` | Restores one file or folder from the vault. | `--to FOLDER` is required. `--overwrite` replaces files that already exist. |
| `restore --all --to FOLDER` | Restores every file in the vault. | `--all` and `--to FOLDER` are required. `--overwrite` replaces files that already exist. |

## Google Drive

rclone's own shared client ID for Google Drive is being retired during 2026, so make your own first. The full steps are in the [rclone guide](https://rclone.org/drive/#making-your-own-client-id). In short, in the [Google Cloud Console](https://console.cloud.google.com/):

1. Create a project and enable the Google Drive API.
2. Set up the consent screen with the audience "External".
3. Under "Data Access", add the scope `https://www.googleapis.com/auth/drive.file`. With it, rclone can only reach files it created itself.
4. Under "Audience", add your own Google account as a test user, or publish the app.
5. Create an OAuth client of the type "Desktop app" and note the client ID and client secret.

Then run `rclone config`, make a new remote called `gdrive` of the type Google Drive, enter the client ID and secret, and choose the scope `drive.file`. After that, create the vault:

```sh
.venv/bin/python -m cloudvault init --remote gdrive:cloudvault
```

- While the Google app is in "Testing", the sign-in expires after a week. Renew it with `rclone config reconnect gdrive:`.
- rclone keeps the access to your account in its configuration file, usually `~/.config/rclone/rclone.conf`. Never share that file. `rclone config` also shows the client secret and the access token on the screen.
- Do not delete the Google Cloud project, and keep using the same client ID. With the scope `drive.file`, rclone cannot see files made with another client ID.
- Do not rename, move or delete anything inside the cloud folder.

## On a new computer

Use `init --recover` to open the same vault on a new computer. Use the same target as the original vault. Enter the recovery code, then choose a new passphrase. Run it from the project folder:

```sh
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/new-vault init --remote ~/cloudvault-test/cloud --recover
```

It first asks for the recovery code. Then it asks for the new passphrase twice.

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

## Files

| File | What it does |
|---|---|
| `cloudvault/__init__.py` | Package marker with a short description. |
| `cloudvault/_files.py` | Low-level helpers for safe file replacement. |
| `cloudvault/container.py` | Encrypts and decrypts files, and reads metadata. |
| `cloudvault/errors.py` | Error types used by the other modules. |
| `cloudvault/keys.py` | Master keys, key files, passphrases and recovery codes. |
| `cloudvault/__main__.py` | Entry point that runs the command line. |
| `cloudvault/cli.py` | The commands: init, upload, list and restore. |
| `cloudvault/index.py` | The encrypted index of the files in a vault. |
| `cloudvault/remote.py` | Transfer of encrypted files with rclone. |
| `cloudvault/vault.py` | Vault operations: create, recover, open, upload and restore. |

See [DESIGN.md](DESIGN.md) for the full security design.

## License

Copyright (C) 2026 Casi

CloudVault is free software under the GNU General Public License, version 3. See [LICENSE](LICENSE) for the full text. It comes without any warranty.
