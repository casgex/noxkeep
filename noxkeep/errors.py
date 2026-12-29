"""Exception types for Noxkeep.

Messages never contain keys, passphrases or recovery codes.
"""

import shlex


class CancelledError(Exception):
    """The operation was cancelled.

    Deliberately not a ``VaultError`` or ``OSError``, so it is never
    mistaken for a single failed file. ``report`` is set by restore
    when a cancelled restore leaves behind a partial result.
    """

    report = None


class VaultError(Exception):
    """Base class for all Noxkeep errors."""


class KeyFileError(VaultError):
    """Wrong passphrase, or a damaged or unreadable key file."""


class RecoveryCodeError(VaultError):
    """A recovery code is malformed or has a wrong checksum."""


class FormatError(VaultError):
    """Not a Noxkeep file, unknown version, or broken structure."""


class TamperedError(VaultError):
    """Authentication failed: wrong key or changed data."""


class SourceChangedError(VaultError):
    """The file changed while it was being encrypted."""


class UnsafePathError(VaultError):
    """A stored path is not a safe relative path."""


class RemoteError(VaultError):
    """rclone is missing, failed, or did not do what it reported."""


class RemoteNotFoundError(RemoteError):
    """The requested file does not exist in the cloud."""


def renewal_command(account: str) -> str:
    """Return the command that renews the access to ``account``."""
    return f"rclone config reconnect {shlex.quote(account + ':')}"


class AccessEndedError(RemoteError):
    """The access to a cloud account has ended.

    ``account`` is its name, or ``None`` if rclone did not tell. The
    window sets ``renewable`` if it can renew the access itself.
    """

    renewable = False

    def __init__(self, account: str | None) -> None:
        """Create the error for the account that rclone names."""
        if account is None:
            text = (
                "the sign-in to the cloud account has ended; renew it with "
                '"rclone config reconnect", the name of the account and ":"'
            )
        else:
            text = (
                f"the sign-in to the cloud account {account} has ended; "
                f'renew it with "{renewal_command(account)}"'
            )
        super().__init__(text)
        self.account = account


class SignInNeededError(RemoteError):
    """The import needs an access of its own to the cloud account."""


class ReadingEndedError(AccessEndedError):
    """The access for an import has ended; not the one of the vault."""

    def __init__(self) -> None:
        """Create the error; there is no account to renew."""
        RemoteError.__init__(
            self,
            "the sign-in for this import has ended; choose the import again",
        )
        self.account = None


class VaultStateError(VaultError):
    """The vault folder is missing, incomplete, damaged, already exists
    or is in use, or the vault was changed by another computer."""


class VaultBusyError(VaultStateError):
    """Another command is using the vault right now."""


class ManyChangesError(VaultError):
    """So many files changed that they may have been damaged.

    ``changed`` of the ``known`` files that are in the vault already look
    different on this computer. The vault was not changed.
    """

    def __init__(self, changed: int, known: int) -> None:
        """Create the error for ``changed`` of ``known`` files."""
        super().__init__(f"{changed:,} of {known:,} files have changed")
        self.changed = changed
        self.known = known
