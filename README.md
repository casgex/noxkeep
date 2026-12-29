# Noxkeep

Encrypts your files on your computer before they go to your cloud.

You keep using Google Drive or OneDrive, but the provider cannot read the contents, names or folders of the files in your vault. They open only with your passphrase or your recovery code. Files that are already in your cloud outside the vault stay as they are.

Noxkeep has a window and a few terminal commands, and runs on Linux only for now.

> [!WARNING]
> Noxkeep is at an early stage and has had no independent security review. Do not use it as the only copy of real files.

![The Noxkeep window with a list of folders and files, a menu, and buttons to upload, restore and delete.](docs/window.png)

[What it does](#what-it-does) · [What it protects](#what-it-protects-and-what-it-does-not) · [Set up](#set-up-noxkeep) · [Everyday use](#everyday-use) · [Update](#update) · [Help](#help) · [Contributing](#contributing) · [License](#license)

## What it does

- Encrypts the contents, names and folders of your files before they leave your computer.
- Leaves out files that have not changed since the last upload, when it can be sure.
- Uploads the folders you choose by itself, also after you close its window.
- Restores single files, folders or everything.
- Warns when files are missing in the cloud, and refuses changed or swapped files when you restore them.
- Connects Google Drive and OneDrive from the window. The transfer is done by [rclone](https://rclone.org/).
- Opens your vault on a new computer with a recovery code of 25 words.

## What it protects, and what it does not

Noxkeep is made to protect your files from a curious provider and from a data leak there. There are limits:

- **Losing both the passphrase and the recovery code loses everything.** Nobody can reset them.
- Whoever has your recovery code can open your vault. A stolen code cannot be revoked; you then need a new vault and must upload everything again.
- Noxkeep does not protect against malware on your computer.
- The provider still sees how many files there are, their rounded sizes, and which ones change and when. A size can hint at a known file.
- There is no history: uploading a file again replaces the old version, and deleting cannot be undone.
- Links, empty folders in an upload, and file permissions are not kept.
- Only small trials were done with real accounts. Large files, many files and interrupted uploads have not been tried with one yet.

How the encryption works is in the [security design](DESIGN.md).

## Set up Noxkeep

From nothing to a working vault. You do these steps once.

Do you have a vault already? Do steps 1 to 3, then [open it with the recovery code](docs/usage.md#on-a-new-computer). Without the window, see [Commands](docs/usage.md#commands).

### What you need

| What | Why | Where it comes from |
|---|---|---|
| Linux | Windows and macOS do not work yet. | Tested on Fedora 44 with KDE. |
| Python 3 | Noxkeep is written in it. | Part of Fedora. Tested with 3.14. |
| git | Downloads Noxkeep. | Step 1 |
| rclone 1.75 or newer | Sends the encrypted files to your cloud. | Step 1 |
| PySide6 | Draws the window. | Step 1 |
| cryptography | Does the encryption. | Step 2 |
| A Google Drive or OneDrive account | Keeps the encrypted files. | You need to have one already. [Other clouds](docs/usage.md#other-clouds) |
| Free disk space | Noxkeep makes an encrypted copy of each file before it sends it. The window handles up to 8 files at once, fewer if space is short. | At least the size of your largest file. |
| Paper and a pen | For your recovery code. | |

### Who does what

| Noxkeep does | You do |
|---|---|
| Makes the key and encrypts your files, with their names and folders. | Install the programs, steps 1 and 2. |
| Sets up rclone for Google Drive and OneDrive. | Sign in to your cloud in the browser, and agree there. |
| Shows you each step of making a Google ID. | Make that ID at Google. Only for Google Drive, and only once. |
| Makes the recovery code. | Choose a passphrase, write the recovery code on paper, and keep both safe. **Nobody can reset them.** |
| Finds out which files are new or changed, and can upload chosen folders by itself. | Choose these folders, and type your passphrase after each start. |
| Checks every file when it restores it. | Keep your own files too. The vault must not be the only copy. |

Noxkeep never sees the password of your cloud account.

### Step 1: Install the programs

On Fedora, in a terminal:

```sh
sudo dnf install git rclone python3-pyside6
```

On another Linux, install the same programs with its own package manager. This has not been tested. To see if your rclone is new enough, run `rclone version`.

### Step 2: Get Noxkeep

1. In the terminal, go to the folder where Noxkeep should stay, for example your home folder.
2. Download it and go into its folder:

   ```sh
   git clone https://github.com/casgex/noxkeep.git
   cd noxkeep
   ```

3. Install cryptography into a folder called `.venv`. The rest of your system does not change.

   ```sh
   python3 -m venv --system-site-packages .venv
   .venv/bin/pip install -r requirements.txt
   ```

### Step 3: Open the window

1. In the same terminal, put Noxkeep into the start menu. In a new terminal, go into the `noxkeep` folder first.

   ```sh
   .venv/bin/python -s -m noxkeep.gui --add-to-menu
   ```

2. Open Noxkeep from the start menu. In KDE it is under Utilities.

Without the start menu, this command opens the window:

```sh
.venv/bin/python -s -m noxkeep.gui
```

### Step 4: Connect your cloud

1. In the window, press **Create a new vault**, then **Connect a cloud account…**
2. Choose your cloud:
   - **OneDrive:** your browser opens. Sign in to Microsoft and agree.
   - **Google Drive:** first make your own ID at Google; the window shows how, on two pages. Then press **Sign in**, sign in to Google in the browser and agree. Never delete this ID, and do not take its access back in your Google account: Noxkeep may then not find your vault any more. [Why Google needs an ID](docs/usage.md#google-drive)
3. Go back to the window. "Place in the cloud" is now filled in, for example `gdrive:noxkeep`. You can leave it like that.

### Step 5: Create the vault

1. Type a new passphrase twice. It needs at least 12 characters; five random words are a good choice.
2. Press **Create vault**. The window shows 25 words, your recovery code.
3. Write the words on paper, in this order.
4. Press **I have saved them** and type the two words that the window asks for.

> [!IMPORTANT]
> You need the passphrase each time you open the vault. The recovery code opens it if you forget the passphrase or lose this computer. If you lose both, your files are lost.

### Step 6: Check that it works

1. Drag a small file into the window and press **Upload**, then **Done**. The file is now in the list.
2. Select it, press **Restore…**, choose an empty folder and press **Restore**.
3. Open the restored file. If it looks right, your vault works.

On the website of your cloud, you see a folder `noxkeep` with two folders in it, `index` and `objects`. Their files have names like `5997bace….cvlt`, so nobody can read them there. Do not rename, move or delete anything in that folder.

### If something goes wrong

| Message | What to do |
|---|---|
| PySide6 cannot be loaded | Do step 1, then the last part of step 2 again. |
| The Python package cryptography cannot be loaded | Do the last part of step 2 again. |
| Rclone is not installed | Do step 1. |
| Connecting an account needs rclone 1.75 or newer | Your system has an older one. Install a newer one from [rclone.org](https://rclone.org/install/). |
| The cloud target is not empty | There is something in this place already. If it is your vault, go back and choose **Open an existing vault with its recovery code**. If not, write another folder name after the colon. |
| Another sign-in of rclone is open on this computer | Close the other sign-in and try again. |

## Everyday use

- **Upload:** drag files or folders into the window. To put them into a folder of the vault, drop them on it. Close databases and virtual machines first.
- **Automatic uploads:** choose **Automatic uploads…** in the menu and add folders. New and changed files are uploaded after you unlock the vault and then every hour. Closing the window does not stop this: Noxkeep stays next to the clock until you choose **Quit Noxkeep** there. [Details](docs/usage.md#automatic-uploads)
- **Import from the cloud:** choose **Import from the cloud…** in the menu to bring in files that are already in your cloud. The originals stay there. With Google Drive you sign in once more for each import. [Details](docs/usage.md#import-from-the-cloud)
- **Restore:** select files or folders and press **Restore…**, or choose **Restore all…** in the menu.
- **New folder:** right-click in the list, or choose **New folder…** in the menu.
- **Delete:** select files or folders and press **Delete…** The files on your computer stay.
- **Google Drive:** upload or restore something every few months. Google deletes an ID that was not used for 6 months, and Noxkeep then cannot find your vault. [Details](docs/usage.md#google-drive)
- **Sign in again:** if the access to your cloud has ended, the window offers it.
- **Remove an account:** choose it in the list when you create a vault and press **Remove this account…** [Details](docs/usage.md#remove-an-account)
- **New computer:** do steps 1 to 3 there, then [open your vault with the recovery code](docs/usage.md#on-a-new-computer).

Upload, delete or make folders from only one computer at a time.

The same works in a terminal, from the `noxkeep` folder that you downloaded:

```sh
.venv/bin/python -m noxkeep upload ~/Documents
.venv/bin/python -m noxkeep list
.venv/bin/python -m noxkeep restore --all --to ~/restored
```

The [user guide](docs/usage.md) has all commands and the details.

## Update

1. Close the window. If Noxkeep is next to the clock, choose **Quit Noxkeep** there.
2. In the `noxkeep` folder, run:

   ```sh
   git pull
   .venv/bin/pip install -r requirements.txt
   ```

**From CloudVault to Noxkeep:** the program had another name before. Your project folder is then still called `cloudvault`, and that is fine. Also run this in it, with `--vault FOLDER` at the end if you used that before:

```sh
.venv/bin/python -s -m noxkeep.gui --add-to-menu
```

Tick **Start at login** again if you use it. Your vault, its place in the cloud and your recovery code stay the same.

If you use the vault on several computers, update all of them. If Noxkeep does not start after an upgrade of your system, do the last part of step 2 again.

## Help

- **Questions and mistakes:** open an [issue](https://github.com/casgex/noxkeep/issues). Leave out file names, passphrases, recovery codes and the settings of rclone.
- **Security problems:** report them privately, see [SECURITY.md](SECURITY.md).

## Contributing

Noxkeep is made by [casgex](https://github.com/casgex). How to run the tests and where things are in the code is in [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Copyright (C) 2026 Casi

Noxkeep is free software under the GNU General Public License, version 3. See [LICENSE](LICENSE) for the full text. It comes without any warranty. The word list in `noxkeep/_words.py` comes from [BIP39](https://github.com/bitcoin/bips/blob/master/bip-0039.mediawiki) and is under the MIT License, which is in that file.
