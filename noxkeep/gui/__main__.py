"""Start the window with ``python -m noxkeep.gui``."""

import subprocess
import sys
import traceback


def _show(text: str) -> None:
    """Show ``text`` on the desktop: after a click in the start menu
    nobody sees the error output."""
    title = "Noxkeep cannot start"
    quiet = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    try:
        done = subprocess.run(
            [
                "notify-send", "--app-name=Noxkeep",
                "--icon=dialog-error", title, text,
            ],
            timeout=5,
            check=False,
            **quiet,
        )
        if done.returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    for command in (
        ["kdialog", "--title", title, "--error", text],
        ["zenity", "--error", "--no-markup", "--title", title, "--text", text],
    ):
        try:
            # It stays open until it is read, so do not wait for it.
            subprocess.Popen(command, start_new_session=True, **quiet)
            return
        except OSError:
            pass


def _explain(exc: ImportError) -> str:
    """Say which package is missing, without paths of this computer."""
    missing = (exc.name or "").partition(".")[0]
    if missing in ("PySide6", "shiboken6"):
        return (
            "PySide6 cannot be loaded. "
            'See "Set up Noxkeep" in README.md.'
        )
    if missing in ("cryptography", "cffi", "_cffi_backend"):
        return (
            "The Python package cryptography cannot be loaded. "
            'See "Set up Noxkeep" in README.md.'
        )
    # A package that is there but broken often gives another name.
    if sys.stderr is not None:
        traceback.print_exception(exc)
    return (
        "A Python package cannot be loaded. "
        'See "Set up Noxkeep" in README.md.'
    )


if __name__ == "__main__":
    try:
        from noxkeep.gui.app import main
    except ImportError as exc:
        message = _explain(exc)
        _show(message)
        sys.exit(f"error: {message}")
    sys.exit(main())
