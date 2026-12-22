"""Reading of the package's environment variables."""

from collections.abc import Mapping

__all__ = ('ENV_PREFIX', 'getenv')

ENV_PREFIX = f'{__package__.upper()}_'
"""Prefix of all environment variables read by the package."""


def getenv(environ: Mapping[str, str], name: str) -> str | None:
    """Return the value of an environment variable, treating an empty value as unset.

    Returns:
        The value, or ``None`` if the variable is unset or empty.

    """
    return environ.get(name) or None
