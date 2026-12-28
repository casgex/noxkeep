"""Short messages on the desktop, for when nobody looks at the window."""

import subprocess


def notify(text: str, icon: str = "dialog-warning") -> None:
    """Show ``text``, which must not have names of files.

    Other programs can read it, and the desktop keeps a history.
    """
    try:
        subprocess.Popen(
            [
                "notify-send", "--app-name=CloudVault",
                f"--icon={icon}", "CloudVault", text,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        # Then only the window shows it.
        pass
