"""Exceptions raised by the package."""

from collections.abc import Sequence

__all__ = (
    'ChecksumError',
    'EmuError',
    'FetchError',
    'JavaNotFound',
    'JavaVersionError',
    'JepNotFound',
    'LocalArtifactMissing',
    'LockError',
    'LockStale',
    'ResolveError',
    'SettingsError',
)


class EmuError(Exception):
    """Base class of all errors raised by the package."""


class LockError(EmuError):
    """The declaration or lock file is missing, malformed or unusable."""


class LockStale(LockError):
    """The lock file was written for a different declaration than the one shipped next to it."""


class SettingsError(EmuError):
    """The settings (environment variables, config file or arguments) are invalid."""


class FetchError(EmuError):
    """A locked artifact could not be fetched."""


class ChecksumError(FetchError):
    """A fetched or cached artifact does not match the sha256 recorded in the lock."""


class LocalArtifactMissing(FetchError):
    """A locked artifact exists only in a developer's local repository and no override provides it."""


class ResolveError(EmuError):
    """The dependencies of a declaration could not be resolved, so no lock was written."""


class JepNotFound(EmuError):
    """The ``jep`` package is not installed in the running Python, or its jar is missing."""


class JavaNotFound(EmuError):
    """No Java installation was found."""

    def __init__(self, examined: Sequence[str]) -> None:
        """Remember the examined candidates, one description per candidate."""
        self.examined = tuple(examined)
        super().__init__('No Java found. Examined: ' + ('; '.join(self.examined) or 'nothing'))


class JavaVersionError(EmuError):
    """Java installations were found, but none satisfies the required version."""

    def __init__(self, requires: str, examined: Sequence[str]) -> None:
        """Remember the requirement and the examined candidates, one description per candidate."""
        self.requires = requires
        self.examined = tuple(examined)
        super().__init__(f'No Java satisfying {requires!r} found. Examined: ' + '; '.join(self.examined))
