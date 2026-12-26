"""Exception types for CloudVault.

Messages never contain keys, passphrases or recovery codes.
"""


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
