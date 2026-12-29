# User guide

The details of using Noxkeep. Start with [Set up Noxkeep](../README.md#set-up-noxkeep) in the README.

[Passphrase and recovery code](#passphrase-and-recovery-code) · [The window](#the-window) · [Uploads](#uploads) · [Automatic uploads](#automatic-uploads) · [Import from the cloud](#import-from-the-cloud) · [Folders](#folders) · [Delete files](#delete-files) · [Commands](#commands) · [OneDrive](#onedrive) · [Google Drive](#google-drive) · [Other clouds](#other-clouds) · [Remove an account](#remove-an-account) · [Sign in again](#sign-in-again) · [On a new computer](#on-a-new-computer) · [How it protects files](#how-it-protects-files) · [Good to know](#good-to-know)

## Passphrase and recovery code

- Losing the passphrase and the recovery code loses everything.
- The recovery code opens everything by itself. Keep it secret.
- A stolen recovery code cannot be revoked. After such a leak, make a new vault with `init` and upload all files again.
- Write down the recovery code when you make a vault: 25 English words, in their order. The window can show it again; the commands show it only once.
- Old copies of the key file keep working with the old passphrase.
- After an interrupted passphrase change, try the new passphrase first, then the old one.

## The window

How to install and open it: [Set up Noxkeep](../README.md#set-up-noxkeep). It uses the same vault as the commands, `~/.local/share/noxkeep`. `--vault FOLDER` chooses another one. Noxkeep was called CloudVault before; a vault from that time stays in `~/.local/share/cloudvault` and is found there.

- The unlock screen shows where the files of this vault are, for example Google Drive. Rest the mouse on that line to see the vault folder on this computer.
- Drag files or folders into the window, or press Upload. Several things are uploaded together, and Cancel undoes all of them.
- Upload puts things at the top of the vault. To put them into a folder, drag them onto it (it lights up), or right-click it and choose Upload here…
- A file or folder with a name that is already in that place replaces or updates that one, even if it comes from another place. The upload screen shows this before it starts.
- To bring in files that are already in your cloud, choose Import from the cloud… in the menu, see [Import from the cloud](#import-from-the-cloud).
- To restore, select files or folders. A selected folder is restored as a whole, also the files that a search hides. Existing files are only replaced if you tick the box.
- To delete, select files or folders and press Delete…, see [Delete files](#delete-files).
- The window locks after 10 minutes without use, but not while it works for you. [Automatic uploads](#automatic-uploads) go on while it is locked. Lock the screen of your computer too when you leave it.
- Stop cleaning up, near the end of an upload or of deleting, only leaves old encrypted files in the cloud. They take space but do no harm.
- After making a vault, write the 25 words of the recovery code on paper. The window asks for two of them. If you close the window before that, it shows the code again when you unlock. Make sure nobody sees your screen, also not through screen sharing.
- "Recovery code…" in the menu shows the 25 words again after you type your passphrase, also for vaults made with an older version.
- "Copy" is meant for a password manager. The window clears the clipboard after one minute, and when it locks or closes. Until then other programs can read the words. The clipboard history of KDE leaves them out; other histories may keep them. If another program copies the words too, they can stay there; then copy something else.
- A phone paired with KDE Connect can get the copied words, keep them and send them back to the clipboard and its history. To prevent that, turn off sharing passwords in the clipboard settings of KDE Connect.
- The desktop can remember which folders you opened in file dialogs, and names you copy with Ctrl+C stay on the clipboard after locking.

If Noxkeep is already open for a vault, starting it again shows that window.

The window has little movement. If you turn animations off in the settings of KDE, there is none.

The entry in the start menu comes from `--add-to-menu`, see [step 3](../README.md#step-3-open-the-window). With `--vault FOLDER` the entry opens that vault. The entry belongs to this project folder: run the command again after you move the folder. `--remove-from-menu` takes the entry out again; the vault stays as it is. Do this before you delete the project folder or PySide6.

Tested with PySide6 6.11 on Fedora with KDE.

## Uploads

- Uploading a file again replaces the old version. There is no history of old versions.
- An upload leaves out files that did not change since the last one. When Noxkeep is not sure, it sends the file. The first upload from a computer sends everything.
- A file changed less than a minute before an upload is sent again by the next one, even if it did not change after that.
- Only files on btrfs, ext4, xfs or f2fs can be left out. From other places, such as most USB sticks and network folders, every upload sends all files again.
- `unchanged` does not mean that the copy in the cloud was opened and checked. Only its presence and size are compared. Use `upload --again` when you doubt the copy in the cloud: it sends all given files again.
- The window encrypts and sends up to 8 files at the same time. Very big files go alone. The commands send one file after the other to a cloud, and up to 8 at the same time to a local folder. The encrypted copies need free disk space for a moment; if there is not enough for all, fewer files are sent at once. The window shows the name of one of them, but the numbers count all.
- An upload that breaks off changes nothing in the vault.
- Files deleted on this computer stay in the vault until you [delete](#delete-files) them there too.
- Only one computer at a time may upload, delete or make folders.
- Links and empty folders are not stored when you upload. You can [make empty folders](#folders) in the vault itself.
- Close databases and virtual machines before encrypting. Files changed through a memory mapping are not safe.

## Automatic uploads

Choose **Automatic uploads…** in the menu of the window and add the folders, for example your documents. Each folder goes to the top of the vault under its own name.

- Noxkeep uploads new and changed files after you unlock the vault, and then every hour. You can also choose every 15 minutes or once a day. If nothing changed, nothing is sent.
- **You can close the window; the uploads go on.** Noxkeep locks and stays next to the clock. Click on the icon to open the window again. **Quit Noxkeep** in the menu of the icon ends the program and the uploads. If your desktop has no place for such icons, closing the window ends Noxkeep.
- Tick **Start at login** to open Noxkeep each time you log in. It asks for your passphrase; the uploads begin after you typed it. This works for one vault folder. Untick it before you delete the project folder, and tick it again after you move the folder.
- Files that you delete on this computer stay in the vault. Delete them there too if you do not want them any more. The other way round, a file that you delete only in the vault comes back with the next upload while it is still in a chosen folder.
- **When the window locks, the uploads go on.** The window hides your files, but the key of the vault stays in the memory of the computer until you quit Noxkeep. If an upload is running then, this takes some seconds more. Without automatic uploads, locking forgets the key too.
- Your passphrase is never saved. You type it once each time you open Noxkeep.
- **There are no old versions.** If a virus or a mistake damages your files, the damaged ones would replace the good copies in the vault. So Noxkeep stops and asks you first when at least 20 files of a folder that are in the vault have changed, and these are a quarter of them or more, or at least 500. Look at your files before you press **Upload anyway**, which counts once. It cannot notice a few damaged files, so do not keep your only copies in the vault.
- A large upload is saved in the vault about every 5 minutes. If it is interrupted, only the last minutes are sent again.
- If you upload, restore or change something yourself, the automatic upload stops and goes on a minute later. Files that were being sent start again.
- If the cloud refuses a file, for example because it is full, the other files are still uploaded. **Details…** has the reason.
- Without a network, Noxkeep tries again every 15 minutes.
- A message on the desktop appears only if Noxkeep needs you: many files have changed, the sign-in has ended, nothing worked for a day, the cloud has refused files for a day, or there is a problem with the vault.
- Folders on network drives and most USB sticks cannot be chosen, because Noxkeep cannot recognise there which files have changed. The same files inside a chosen folder are left out and listed under **Details…**
- Use automatic uploads on one computer only.
- The list of folders is in the file `automatic.json` in the vault folder on this computer. It is not encrypted and never leaves the computer.

## Import from the cloud

Choose **Import from the cloud…** in the menu of the window. Noxkeep lists what is in the cloud account of your vault. Untick what you do not want and press **Import**: the files come into the vault with the same folders. After you make a new vault, the window offers this once.

- **The originals stay in your cloud.** Noxkeep only reads them. Until you delete them yourself, your provider can still read them, and both copies need space.
- The files pass through this computer, up to 8 at the same time: each one is downloaded, encrypted and sent. For a moment this needs free disk space for these files, their encrypted copies, which are a little bigger, and 100 MiB more.
- A file in the vault is never replaced. A file that is there already is left out; a different one with the same name is listed as failed. If its copy in the vault is missing or has a wrong size, the file is listed as failed too; delete it there and import again.
- You can cancel at any time. What was imported is saved about every 5 minutes and stays in the vault. Import again to go on with the rest.
- The folder of the vault itself and files that end with `.cvlt` are left out.
- OneDrive lets no other program into its Personal Vault, even while it is unlocked. The window says that it is left out. To import those files, move them to a normal folder in OneDrive first.
- There is no import for a vault in a local folder.

With **Google Drive**, some things are different:

- Noxkeep normally only sees its own files there. So each import asks you to sign in once more in the browser, with the same account. This second access can read all files in your Google Drive but change nothing. Noxkeep does not save this extra sign-in and forgets it after the import. The normal access to your vault stays unchanged.
- Google Docs, Sheets, Slides and Drawings are converted to `.docx`, `.xlsx`, `.pptx` and `.svg`. They can look a little different and have no history of earlier versions, so check important ones before you delete an original. Other Google files, such as Forms and Sites, have no such format; the window names them as left out.
- Google Drive allows several files with the same name in one folder. They all come along, and the others get a number, for example `report (2).pdf`. Folders with the same name become one folder.
- Shortcuts are left out, and so is everything that is not in "My Drive": files that others share with you, and the folders under "Computers".

## Folders

Choose New folder… in the menu of the window, or right-click a folder or an empty place in the list. The new folder is made in the folder you selected or clicked. With the command:

```sh
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault create-folder photos/2026
```

- A folder that you made stays until you delete it, also without files. A folder that came with an upload goes away with its last file.
- Restore makes your empty folders too.
- To upload into a folder with the command, give the whole name: `upload note.txt --as photos/2026/note.txt`.
- **Once a vault has a folder that you made, every computer that uses it needs this version of Noxkeep or a newer one.** An older one says that the vault is an older or different version, or that a list cannot be read. Do not follow its advice to delete the list. When all folders that you made are deleted, older versions can read the vault again.

## Delete files

Select files or folders in the window and press Delete…, or use the command:

```sh
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault delete hello.txt
```

- Deleting cannot be undone. Noxkeep has no trash and no old versions.
- Files on your computer are not touched. If you upload the same folder again, they are back in the vault.
- A folder is deleted with everything in it, also the files that a search hides. The question tells you the number.
- You can cancel until the new list of files is sent. Until then nothing is deleted.
- If a file was changed from another computer since you read the list, nothing is deleted. Read the list again first.
- If the connection breaks, the vault stays whole. Encrypted files that belong to nothing may stay in the cloud. They take space but do no harm.
- Google Drive and OneDrive put deleted files into their own trash, still encrypted. The space is only free when that trash is emptied.
- The encrypted list from before the change stays in the cloud until the next change. It still has the names of the deleted files, and older lists can be in the trash of the cloud. Only your key opens them.

## Commands

The commands need rclone, see [Set up Noxkeep](../README.md#set-up-noxkeep). Tested with rclone version 1.76.1. An account that you connected in the window works here too. Otherwise set it up with `rclone config`; see [Google Drive](#google-drive) for an example. Run the commands from the project folder.

If you only want the commands and not the window, leave out `python3-pyside6` in step 1 of the setup, skip steps 3 to 6, connect your cloud with `rclone config`, and create the vault with `init`.

First try with a local folder. No cloud account is involved:

```sh
mkdir ~/noxkeep-test
echo hello > ~/noxkeep-test/hello.txt
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault init --remote ~/noxkeep-test/cloud
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault upload ~/noxkeep-test/hello.txt
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault list
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault restore hello.txt --to ~/noxkeep-test/restored
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/vault restore --all --to ~/noxkeep-test/restored-all
```

Each example uses the same `--vault`. A real target looks like `gdrive:backup`. You type the passphrase and the recovery code when asked, and they are not shown on the screen. They are never options. `restore` does not replace existing files unless you add `--overwrite`.

`restore` needs exactly one of PATH and `--all`.

| Command | What it does | Options |
|---|---|---|
| `--vault FOLDER` | Chooses the vault folder. It goes before the command. | Default: `~/.local/share/noxkeep`. |
| `init --remote TARGET` | Creates a new vault. Asks for the new passphrase twice. | `--remote TARGET` is required. |
| `init --remote TARGET --recover` | Opens an existing vault with a recovery code. Asks for the recovery code first, then for a new passphrase twice. | `--recover` |
| `upload SOURCE` | Encrypts and uploads the new and changed files of a file or folder. | `--as NAME` stores the source under NAME. `--again` sends unchanged files too. |
| `list` | Lists the files in the vault. | None. |
| `restore PATH --to FOLDER` | Restores one file or folder from the vault. | `--to FOLDER` is required. `--overwrite` replaces files that already exist. |
| `restore --all --to FOLDER` | Restores every file in the vault. | `--all` and `--to FOLDER` are required. `--overwrite` replaces files that already exist. |
| `create-folder PATH` | Makes an empty folder in the vault, and missing folders above it. | None. |
| `delete PATH...` | Deletes files or folders from the vault. Asks first; only `y` or `yes` goes on. | None. |

## OneDrive

In the window, choose "Create a new vault" or "Open an existing vault with its recovery code", then "Connect a cloud account…" and "OneDrive". Your browser opens, you sign in to Microsoft there and agree. The window then fills in the place, for example `onedrive:noxkeep`. This needs rclone 1.75 or newer; `rclone version` shows yours.

The commands use the same accounts. Without the window, run `rclone config` in a terminal, make a new remote of the type Microsoft OneDrive, leave the client ID and secret empty, and sign in through the browser.

- rclone, the program that Noxkeep uses for the transfer, gets access to all files in your OneDrive. Noxkeep only uses the folder you choose for the vault; an [import](#import-from-the-cloud) also lists and reads your other files, but never changes them. You can take the access back in your Microsoft account. If you cancel in the window, also close the sign-in page in the browser; if you had agreed there already, take the access back too.
- rclone keeps the access in its configuration file, usually `~/.config/rclone/rclone.conf`. Never share that file.
- The sign-in ends if rclone is not used for 90 days. See [Sign in again](#sign-in-again).
- Files that an upload replaces go to the recycle bin of OneDrive. They are encrypted, but can use space until OneDrive empties it.
- Do not rename, move or delete anything inside the cloud folder.

The automatic tests use a stand-in for Microsoft. In a small trial with a real OneDrive account, the sign-in, creating a vault and an upload worked.

## Google Drive

Google wants to know which program asks for access. rclone's own shared client ID is being retired during 2026, and Google does not allow open source programs to bring one along. So you make your own ID, once.

In the window, choose "Connect a cloud account…" and "Google Drive". Two pages show the steps: make the ID, switch on the Google Drive API, and sign in. The window then fills in the place, for example `gdrive:noxkeep`. This needs rclone 1.75 or newer.

The guide uses the [Personal mode](https://support.google.com/cloud/answer/15544987) of Google, for programs that only you use. Such an ID works only with the Google account that made it. It needs no publishing, no test users and no verification, and the sign-in does not end after a week.

Without the window, make the ID in the same way, then run `rclone config` in a terminal. Make a new remote called `gdrive` of the type Google Drive, enter the client ID and secret, and choose the scope `drive.file`.
After that, create the vault:

```sh
.venv/bin/python -m noxkeep init --remote gdrive:noxkeep
```

- With the scope `drive.file`, rclone can only reach files it created itself, with this ID. **If the ID is gone, rclone cannot see the vault any more**, not even after a new sign-in with another ID. So never delete the ID or its Google Cloud project.
- On a new computer, use the same ID again. Google shows a client secret only once; if you do not have it any more, open the ID under [Clients](https://console.cloud.google.com/auth/clients) and press "Add secret". The window shows these steps when you open an existing vault.
- Google deletes an ID that was not used for 6 months. It sends an email 30 days before. An upload or a restore now and then should prevent this; a deleted ID can usually be restored for 30 days. The files stay in your Google Drive in any case: you can download the vault folder on the website of Google Drive.
- An ID from before, whose Google app is in "Testing", works too, but its sign-in ends after a week. See [Sign in again](#sign-in-again). A new ID does not see the files of the old one.
- rclone keeps the access and the client secret in its configuration file, usually `~/.config/rclone/rclone.conf`. Never share that file. `rclone config` also shows them on the screen.
- **Do not take the access back in your Google account while you need the vault.** The help of rclone says that the permission for the files made with this ID then ends too, and Google does not say if a new sign-in brings it back. Your files stay in Google Drive, and you can still download the vault folder on its website.
- For an [import](#import-from-the-cloud), you sign in once more and allow reading all your files. Noxkeep forgets this sign-in afterwards, but Google goes on listing the permission in your Google account. Do not remove it there: Google then takes back all access of your ID at once, also the one to your vault.
- Google allows 100 sign-ins for each ID and ends the oldest one when there are more. So after about 100 imports, your vault can ask you to [sign in again](#sign-in-again).
- If you cancel in the window, also close the sign-in page in the browser.
- Do not rename, move or delete anything inside the cloud folder.

The automatic tests use a stand-in for Google. In small trials with the real Google, the guide in the window, creating a vault, an upload, signing in again and an import worked.

## Other clouds

rclone knows many more clouds. Only Google Drive and OneDrive have been tried with Noxkeep.

1. Connect your cloud with `rclone config` in a terminal and give it a name, for example `mycloud`.
2. When you create the vault, type its place yourself: the name, a colon and a folder, for example `mycloud:noxkeep`.

## Remove an account

The list under "Place in the cloud" suggests a place for each account that rclone knows, also from earlier tries. It does not show folders that exist. To take an account out of the list:

1. Choose "Create a new vault". If this computer has a vault already, first press "Use another vault folder…" and choose an empty folder.
2. Choose the account in the list and press **Remove this account…**

- Only the saved sign-in on this computer goes away. The files in the cloud stay; delete a vault folder that you do not need on the website of your cloud.
- With Google Drive, the client ID and secret go away too. To connect the account again and find a vault there, you need the same [ID](#google-drive).
- Other programs that use this account through rclone cannot use it any more either.
- The permission in your Google or Microsoft account stays. At Google, do not remove it while you need another vault there: that can end the access of all your IDs.
- An account stays if the vault on this computer uses it, or if another account in rclone needs it. Noxkeep does not know of vaults in other folders on this computer.
- Accounts of other clouds are only removed in a terminal, with `rclone config delete NAME`.

## Sign in again

The access to a cloud account can end: after a long time without use, after a new password, or if you took it back. Your files in the cloud stay as they are. If you took it back at Google, signing in again may not be enough, see [Google Drive](#google-drive).

The window then shows "Sign in again" when it reads the list, uploads or restores. You sign in through the browser with the same account as before. Noxkeep first checks that your vault is in that account, and only then replaces the access in the settings of rclone. Nothing else there changes. This works for OneDrive and Google Drive.

If you do not use the window for 10 minutes during the sign-in, the sign-in is cancelled and your vault locks. Unlock it and sign in again.

If the access ended during a restore, press Restore again after the sign-in; files that are already there count as failed then, unless you let them be replaced.

The commands say what to do: `rclone config reconnect gdrive:` in a terminal. The same is needed for other clouds, and while you create a vault or open one with the recovery code.

If Google says that the client was deleted, restore it first, see [Google Drive](#google-drive).

## On a new computer

First do steps 1 to 3 of [Set up Noxkeep](../README.md#set-up-noxkeep). In the window, choose "Open an existing vault with its recovery code". Connect the same account and use the same place in the cloud as before, for example `gdrive:cloudvault` if the vault is from the time when Noxkeep was called CloudVault; for Google Drive, use the same [client ID](#google-drive). Enter the recovery code, then choose a new passphrase.

With the command, run `init --recover` from the project folder:

```sh
.venv/bin/python -m noxkeep --vault ~/noxkeep-test/new-vault init --remote ~/noxkeep-test/cloud --recover
```

It first asks for the recovery code. Then it asks for the new passphrase twice.

- Type the 25 words in their order. The commands also take them in several lines. The first four letters of a word are enough, and capitals do not matter. If a word is not on the list, the message says which one, for example "word 7".
- Vaults made with an older version have a code of 14 groups, such as `K7QM-…`. It keeps working, in the window and in the commands.
- The words are not a crypto wallet. Never type them into a wallet or on a website.

## How it protects files

One master key protects the vault. A new key is made for each file. That file key is locked with a key made from the master key. The key file itself is locked with a passphrase. The passphrase is stretched with Argon2id before it is used. Each encryption also uses fresh random values, so encrypting the same file twice gives different output. The cloud provider can still see the number of files, which stored files are replaced or deleted, and their rounded-up size. A rounded size can still hint at a known file.

The vault also keeps an encrypted index of the files stored. The index is encrypted with a separate key made from the master key. With it, Noxkeep notices missing, changed and swapped files. It also notices when the cloud holds an older or different version of the vault, or when an upload from another computer does not build on the version this computer last saw.

The full description is in the [security design](../DESIGN.md).

## Good to know

- Restored files do not keep permissions. They get mode 0600.
- Noxkeep is not protected against malware on the computer.
- Do not put the vault folder inside a folder that another program synchronises.
- If a command says the cloud holds an older or different version of the vault, do not upload again from this folder. Open the vault with `init --recover` in a new vault folder, look at the warnings, and upload missing files again.
- Noxkeep runs on Linux only for now. Windows and macOS do not work.
- The automatic tests use local folders as the target. A small trial with Google Drive also worked: create a vault, upload two small files, restore them and open the vault again with the recovery code. The window was used for small trials with OneDrive and Google Drive.
