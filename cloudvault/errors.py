"""Exception types for CloudVault.

Messages never contain keys, passphrases or recovery codes.
"""


class CancelledError(Exception):
    """The operation was cancelled.

    Deliberately not a ``VaultError`` or ``OSError``, so it is never
    mistaken for a single failed file. ``report`` is set by restore
    when a cancelled restore leaves behind a partial result.
    """

    report = None


class VaultError(Exception):
    """Base class for all CloudVault errors."""


class KeyFileError(VaultError):
    """Wrong passphrase, or a damaged or unreadable key file."""


class RecoveryCodeError(VaultError):
    """A recovery code is malformed or has a wrong checksum."""


class FormatError(VaultError):
    """Not a CloudVault file, unknown version, or broken structure."""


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


class VaultStateError(VaultError):
    """The vault folder is missing, incomplete, damaged, already exists
    or is in use, or the vault was changed by another computer."""
