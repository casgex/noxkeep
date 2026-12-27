# CloudVault

## What it is for

CloudVault encrypts files on this computer before they go to a cloud provider. The provider cannot read the contents, names or folders of encrypted files. Only one master key opens a file, and that key stays on this computer, locked by a passphrase.

## Status

Encryption, the encrypted index, upload with rclone, the commands and a window exist. The automatic tests use local folders as the target. A small trial with Google Drive also worked: create a vault, upload two small files, restore them and open the vault again with the recovery code. The window was used for small trials with [OneDrive](#onedrive) and [Google Drive](#google-drive). Large files, many files and interrupted uploads have not been tried with a real cloud account.

CloudVault runs on Linux only for now. Windows and macOS do not work.

CloudVault has had no independent security review. Do not use it as the only copy of real files.

## Set up CloudVault

From nothing to a working vault. You do these steps once.

### What you need

| What | Why | Where it comes from |
|---|---|---|
| Linux | Windows and macOS do not work yet. | Tested on Fedora 44 with KDE. |
| Python 3 | CloudVault is written in it. | Part of Fedora. Tested with 3.14. |
| git | Downloads CloudVault. | Step 1 |
| rclone 1.75 or newer | Sends the encrypted files to your cloud. | Step 1 |
| PySide6 | Draws the window. | Step 1 |
| cryptography | Does the encryption. | Step 2 |
| A Google Drive or OneDrive account | Keeps the encrypted files. | You need to have one already. |
| Free disk space | CloudVault makes an encrypted copy of each file before it sends it, one at a time. | At least the size of your largest file. |
| Paper and a pen | For your recovery code. | |

### Who does what

| CloudVault does | You do |
|---|---|
| Makes the key and encrypts your files, with their names and folders. | Install the programs, steps 1 and 2. |
| Sets up rclone for Google Drive and OneDrive. | Sign in to your cloud in the browser, and agree there. |
| Shows you each step of making a Google ID. | Make that ID at Google. Only for Google Drive, and only once. |
| Makes the recovery code. | Choose a passphrase, write the recovery code on paper, and keep both safe. **Nobody can reset them.** |
| Finds out which files are new or changed when you upload. | Start each upload yourself. There are no automatic uploads yet. |
| Checks every file when it restores it. | Keep your own files too. The vault must not be the only copy. |

CloudVault never sees the password of your cloud account.

### Step 1: Install the programs

On Fedora, in a terminal:

```sh
sudo dnf install git rclone python3-pyside6
```

On another Linux, install the same programs with its own package manager. This has not been tested. `rclone version` shows if yours is new enough.

### Step 2: Get CloudVault

Go to the folder where CloudVault should stay, for example your home folder. Then run these one after the other:

```sh
git clone https://github.com/casgex/cloudvault.git
cd cloudvault
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
```

The last two lines make a folder `.venv` inside `cloudvault` and put cryptography into it. The rest of your system does not change.

### Step 3: Open the window

Put CloudVault into the start menu, from the same folder:

```sh
.venv/bin/python -s -m cloudvault.gui --add-to-menu
```

Now open CloudVault from the start menu, in KDE under Utilities. Without the start menu, this opens it too:

```sh
.venv/bin/python -s -m cloudvault.gui
```

### Step 4: Connect your cloud

1. Press **Create a new vault**, then **Connect a cloud account…**
2. Choose your cloud:
   - **OneDrive:** your browser opens. Sign in to Microsoft and agree.
   - **Google Drive:** first make your own ID at Google. The window shows how, on two pages. Then press **Sign in**, sign in to Google in the browser and agree. [Why Google needs this](#google-drive)
3. Go back to the window. "Place in the cloud" is now filled in, for example `gdrive:cloudvault`. You can leave it like that.

### Step 5: Create the vault

1. Type a new passphrase twice. It needs at least 12 characters; five random words are a good choice.
2. Press **Create vault**.
3. The window shows 25 words. This is your recovery code. Write the words on paper, in this order.
4. Press **I have saved them** and type the two words that the window asks for.

You need the passphrase each time you open the vault. The recovery code opens it if you forget the passphrase or lose this computer. **If you lose both, your files are lost.**

### Step 6: Check that it works

1. Drag a small file into the window and press **Upload**, then **Done**. The file is now in the list.
2. Select it, press **Restore selected…**, choose an empty folder and press **Restore**.
3. Open the restored file. If it looks right, your vault works.

On the website of your cloud, you see a folder `cloudvault` with two folders in it, `index` and `objects`. Their files have names like `5997bace….cvlt`. That is right: nobody can read them there. Do not rename, move or delete anything in that folder.

### Other ways

- **You have a vault already:** do steps 1 to 3, then see [On a new computer](#on-a-new-computer).
- **Another cloud that rclone knows:** connect it with `rclone config` in a terminal first. Then type its place yourself in step 5, for example `mycloud:cloudvault`. Only Google Drive and OneDrive have been tried.
- **Only the terminal, without the window:** leave out `python3-pyside6` in step 1 and skip steps 3 to 6. Connect your cloud with `rclone config`, then see [Commands](#commands).

## How it protects files

One master key protects the vault. A new key is made for each file. That file key is locked with a key made from the master key. The key file itself is locked with a passphrase. The passphrase is stretched with Argon2id before it is used. Each encryption also uses fresh random values, so encrypting the same file twice gives different output. The cloud provider can still see the number of files, which stored files are replaced or deleted, and their rounded-up size. A rounded size can still hint at a known file.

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
- Write down the recovery code when you make a vault: 25 English words, in their order. The window can show it again; the commands show it only once.
- Uploading a file again replaces the old version. There is no history of old versions.
- An upload leaves out files that did not change since the last one. When CloudVault is not sure, it sends the file. The first upload from a computer sends everything.
- A file changed less than a minute before an upload is sent again by the next one, even if it did not change after that.
- Only files on btrfs, ext4, xfs or f2fs can be left out. From other places, such as most USB sticks and network folders, every upload sends all files again.
- `unchanged` does not mean that the copy in the cloud was opened and checked. Only its presence and size are compared. Use `upload --again` when you doubt the copy in the cloud: it sends all given files again.
- An upload that breaks off changes nothing in the vault.
- Files deleted on this computer stay in the vault until you [delete](#delete-files) them there too.
- Only one computer at a time may upload or delete.
- Links and empty folders are not stored when you upload. You can [make empty folders](#folders) in the vault itself.
- Do not put the vault folder inside a folder that another program synchronises.
- If a command says the cloud holds an older or different version of the vault, do not upload again from this folder. Open the vault with `init --recover` in a new vault folder, look at the warnings, and upload missing files again.

## The window

How to install and open it: [Set up CloudVault](#set-up-cloudvault). It uses the same vault as the commands, `~/.local/share/cloudvault`. `--vault FOLDER` chooses another one.

- Drag files or folders into the window, or press Upload. Several things are uploaded together, and Cancel undoes all of them.
- Upload puts things at the top of the vault. To put them into a folder, drag them onto it (it lights up), or right-click it and choose Upload here…
- A file or folder with a name that is already in that place replaces or updates that one, even if it comes from another place. The upload screen shows this before it starts.
- To restore, select files or folders. A selected folder is restored as a whole, also the files that a search hides. Existing files are only replaced if you tick the box.
- To delete, select files or folders and press Delete…, see [Delete files](#delete-files).
- The window locks after 10 minutes without use, but not while it works for you. Lock the screen of your computer too when you leave it.
- Stop cleaning up, near the end of an upload or of deleting, only leaves old encrypted files in the cloud. They take space but do no harm.
- After making a vault, write the 25 words of the recovery code on paper. The window asks for two of them. If you close the window before that, it shows the code again when you unlock. Make sure nobody sees your screen, also not through screen sharing.
- "Recovery code…" shows the 25 words again after you type your passphrase, also for vaults made with an older version.
- "Copy" is meant for a password manager. The window clears the clipboard after one minute, and when it locks or closes. Until then other programs can read the words. The clipboard history of KDE leaves them out; other histories may keep them. If another program copies the words too, they can stay there; then copy something else.
- A phone paired with KDE Connect can get the copied words, keep them and send them back to the clipboard and its history. To prevent that, turn off sharing passwords in the clipboard settings of KDE Connect.
- The desktop can remember which folders you opened in file dialogs, and names you copy with Ctrl+C stay on the clipboard after locking.

The entry in the start menu comes from `--add-to-menu`, see [step 3](#step-3-open-the-window). With `--vault FOLDER` the entry opens that vault. The entry belongs to this project folder: run the command again after you move the folder. `--remove-from-menu` takes the entry out again; the vault stays as it is. Do this before you delete the project folder or PySide6.

Tested with PySide6 6.11 on Fedora with KDE.

## Commands

The commands need rclone, see [Set up CloudVault](#set-up-cloudvault). Tested with rclone version 1.76.1. An account that you connected in the window works here too. Otherwise set it up with `rclone config`; see [Google Drive](#google-drive) for an example. Run the commands from the project folder.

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
| `create-folder PATH` | Makes an empty folder in the vault, and missing folders above it. | None. |
| `delete PATH...` | Deletes files or folders from the vault. Asks first; only `y` or `yes` goes on. | None. |

## Folders

Press New folder… in the window, or right-click a folder or an empty place in the list. The new folder is made in the folder you selected or clicked. With the command:

```sh
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault create-folder photos/2026
```

- A folder that you made stays until you delete it, also without files. A folder that came with an upload goes away with its last file.
- Restore makes your empty folders too.
- To upload into a folder with the command, give the whole name: `upload note.txt --as photos/2026/note.txt`.
- **Once a vault has a folder that you made, every computer that uses it needs this version of CloudVault or a newer one.** An older one says that the vault is an older or different version, or that a list cannot be read. Do not follow its advice to delete the list. When all folders that you made are deleted, older versions can read the vault again.

## Delete files

Select files or folders in the window and press Delete…, or use the command:

```sh
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/vault delete hello.txt
```

- Deleting cannot be undone. CloudVault has no trash and no old versions.
- Files on your computer are not touched. If you upload the same folder again, they are back in the vault.
- A folder is deleted with everything in it, also the files that a search hides. The question tells you the number.
- You can cancel until the new list of files is sent. Until then nothing is deleted.
- If a file was changed from another computer since you read the list, nothing is deleted. Read the list again first.
- If the connection breaks, the vault stays whole. Encrypted files that belong to nothing may stay in the cloud. They take space but do no harm.
- Google Drive and OneDrive put deleted files into their own trash, still encrypted. The space is only free when that trash is emptied.
- The encrypted list from before the change stays in the cloud until the next change. It still has the names of the deleted files, and older lists can be in the trash of the cloud. Only your key opens them.

## OneDrive

In the window, choose "Create a new vault" or "Open an existing vault with its recovery code", then "Connect a cloud account…" and "OneDrive". Your browser opens, you sign in to Microsoft there and agree. The window then fills in the place, for example `onedrive:cloudvault`. This needs rclone 1.75 or newer; `rclone version` shows yours.

The commands use the same accounts. Without the window, run `rclone config` in a terminal, make a new remote of the type Microsoft OneDrive, leave the client ID and secret empty, and sign in through the browser.

- rclone gets access to all files in your OneDrive, not only to those of CloudVault. You can take the access back in your Microsoft account. If you cancel in the window, also close the sign-in page in the browser; if you had agreed there already, take the access back too.
- rclone keeps the access in its configuration file, usually `~/.config/rclone/rclone.conf`. Never share that file.
- The sign-in ends if rclone is not used for 90 days. See [Sign in again](#sign-in-again).
- Files that an upload replaces go to the recycle bin of OneDrive. They are encrypted, but can use space until OneDrive empties it.
- Do not rename, move or delete anything inside the cloud folder.

The automatic tests use a stand-in for Microsoft. In a small trial with a real OneDrive account, the sign-in, creating a vault and an upload worked.

## Google Drive

Google wants to know which program asks for access. rclone's own shared client ID is being retired during 2026, and Google does not allow open source programs to bring one along. So you make your own ID, once.

In the window, choose "Connect a cloud account…" and "Google Drive". Two pages show the steps: make the ID, switch on the Google Drive API, and sign in. The window then fills in the place, for example `gdrive:cloudvault`. This needs rclone 1.75 or newer.

The guide uses the [Personal mode](https://support.google.com/cloud/answer/15544987) of Google, for programs that only you use. Such an ID works only with the Google account that made it. It needs no publishing, no test users and no verification, and the sign-in does not end after a week.

Without the window, make the ID in the same way, then run `rclone config` in a terminal. Make a new remote called `gdrive` of the type Google Drive, enter the client ID and secret, and choose the scope `drive.file`.
After that, create the vault:

```sh
.venv/bin/python -m cloudvault init --remote gdrive:cloudvault
```

- With the scope `drive.file`, rclone can only reach files it created itself, with this ID. **If the ID is gone, rclone cannot see the vault any more**, not even after a new sign-in with another ID. So never delete the ID or its Google Cloud project.
- On a new computer, use the same ID again. Google shows a client secret only once; if you do not have it any more, open the ID under [Clients](https://console.cloud.google.com/auth/clients) and press "Add secret". The window shows these steps when you open an existing vault.
- Google deletes an ID that was not used for 6 months. It sends an email 30 days before. An upload or a restore now and then should prevent this; a deleted ID can usually be restored for 30 days. The files stay in your Google Drive in any case: you can download the vault folder on the website of Google Drive.
- An ID from before, whose Google app is in "Testing", works too, but its sign-in ends after a week. See [Sign in again](#sign-in-again). A new ID does not see the files of the old one.
- rclone keeps the access and the client secret in its configuration file, usually `~/.config/rclone/rclone.conf`. Never share that file. `rclone config` also shows them on the screen.
- **Do not take the access back in your Google account while you need the vault.** The help of rclone says that the permission for the files made with this ID then ends too, and Google does not say if a new sign-in brings it back. Your files stay in Google Drive, and you can still download the vault folder on its website.
- If you cancel in the window, also close the sign-in page in the browser.
- Do not rename, move or delete anything inside the cloud folder.

The automatic tests use a stand-in for Google. In small trials with the real Google, the guide in the window, creating a vault, an upload and signing in again worked.

## Sign in again

The access to a cloud account can end: after a long time without use, after a new password, or if you took it back. Your files in the cloud stay as they are. If you took it back at Google, signing in again may not be enough, see [Google Drive](#google-drive).

The window then shows "Sign in again" when it reads the list, uploads or restores. You sign in through the browser with the same account as before. CloudVault first checks that your vault is in that account, and only then replaces the access in the settings of rclone. Nothing else there changes. This works for OneDrive and Google Drive.

If you do not use the window for 10 minutes during the sign-in, the sign-in is cancelled and your vault locks. Unlock it and sign in again.

If the access ended during a restore, press Restore again after the sign-in; files that are already there count as failed then, unless you let them be replaced.

The commands say what to do: `rclone config reconnect gdrive:` in a terminal. The same is needed for other clouds, and while you create a vault or open one with the recovery code.

If Google says that the client was deleted, restore it first, see [Google Drive](#google-drive).

## On a new computer

First do steps 1 to 3 of [Set up CloudVault](#set-up-cloudvault). In the window, choose "Open an existing vault with its recovery code". Connect the same account and use the same place in the cloud as before; for Google Drive, use the same [client ID](#google-drive). Enter the recovery code, then choose a new passphrase.

With the command, run `init --recover` from the project folder:

```sh
.venv/bin/python -m cloudvault --vault ~/cloudvault-test/new-vault init --remote ~/cloudvault-test/cloud --recover
```

It first asks for the recovery code. Then it asks for the new passphrase twice.

- Type the 25 words in their order. The commands also take them in several lines. The first four letters of a word are enough, and capitals do not matter. If a word is not on the list, the message says which one, for example "word 7".
- Vaults made with an older version have a code of 14 groups, such as `K7QM-…`. It keeps working, in the window and in the commands.
- The words are not a crypto wallet. Never type them into a wallet or on a website.

## Tests

```sh
.venv/bin/python -m unittest
```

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
| `cloudvault/gui/` | The window: `app.py` is the main window, the others are its screens and helpers. |
| `cloudvault/accounts.py` | Connects a cloud account with rclone, or signs in to it again; used by the window. |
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

## License

Copyright (C) 2026 Casi

CloudVault is free software under the GNU General Public License, version 3. See [LICENSE](LICENSE) for the full text. It comes without any warranty. The word list in `cloudvault/_words.py` comes from [BIP39](https://github.com/bitcoin/bips/blob/master/bip-0039.mediawiki) and is under the MIT License, which is in that file.
