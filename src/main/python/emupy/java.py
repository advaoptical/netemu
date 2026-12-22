"""Finding a Java installation of a required version."""

import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple, Self

from pydantic import BaseModel, ConfigDict

from .env import ENV_PREFIX, getenv
from .errors import JavaNotFound, JavaVersionError
from .settings import Settings

__all__ = ('JavaInstall', 'VersionRange', 'feature_release', 'find_java')

PROBE_TIMEOUT = 30.0
"""Seconds that ``java -version`` may take."""

RELEASE_VERSION = re.compile(r'^JAVA_VERSION="([^"]+)"', re.MULTILINE)
PROPERTY_VERSION = re.compile(r'^\s*java\.version = (\S+)', re.MULTILINE)
VERSION_RANGE = re.compile(r'\s*(?:(?P<minimum>>=\s*\d+)|(?P<exact>\d+)|(?P<low>\d+)\s*-\s*(?P<high>\d+))\s*')


def feature_release(version: str) -> int:
    """Get the feature release of a ``java.version`` value, e.g. 27 for ``27.0.1.1`` and 8 for ``1.8.0_292``.

    Returns:
        The feature release.

    Raises:
        ValueError: If the version does not start with a number.

    """
    if (match := re.match(r'(\d+)(?:\.(\d+))?', version)) is None:
        raise ValueError(f'unreadable Java version {version!r}')

    first, second = match.groups()
    return int(second) if first == '1' and second is not None else int(first)


class VersionRange(BaseModel):
    """A range of feature releases, written as in the declaration file: ``>=27``, ``27`` or ``25-27`` (inclusive)."""

    model_config = ConfigDict(frozen=True)

    text: str
    minimum: int
    maximum: int | None = None
    """The highest release, or ``None`` if there is none."""

    @classmethod
    def parse(cls, text: str) -> Self:
        """Parse a range.

        Returns:
            The range.

        Raises:
            ValueError: If the text is none of ``>=N``, ``N`` and ``N-M`` with ``N`` not above ``M``.

        """
        if (match := VERSION_RANGE.fullmatch(text)) is None or (
            match['high'] is not None and int(match['low']) > int(match['high'])
        ):
            raise ValueError(f'Invalid Java version range {text!r}: expected ">=27", "27" or "25-27"')

        if match['minimum'] is not None:
            return cls(text=text.strip(), minimum=int(match['minimum'].removeprefix('>=')))

        if match['exact'] is not None:
            return cls(text=text.strip(), minimum=int(match['exact']), maximum=int(match['exact']))

        return cls(text=text.strip(), minimum=int(match['low']), maximum=int(match['high']))

    def intersect(self, other: Self, /) -> Self:
        """Narrow the range to the releases that another range also allows.

        Returns:
            The range of the releases in both, written in the canonical form (``>=N``, ``N`` or ``N-M``).

        Raises:
            ValueError: If no release is in both.

        """
        minimum = max(self.minimum, other.minimum)
        maximum = min((limit for limit in (self.maximum, other.maximum) if limit is not None), default=None)
        if maximum is not None and maximum < minimum:
            raise ValueError(f'No Java release satisfies both {self} and {other}')

        if maximum is None:
            text = f'>={minimum}'

        else:
            text = str(minimum) if minimum == maximum else f'{minimum}-{maximum}'

        return type(self)(text=text, minimum=minimum, maximum=maximum)

    def __contains__(self, feature: int) -> bool:
        """Check a feature release.

        Returns:
            ``True`` if the release is in the range.

        """
        return feature >= self.minimum and (self.maximum is None or feature <= self.maximum)

    def __str__(self) -> str:
        """Show the range as it was written.

        Returns:
            The text.

        """
        return self.text


class JavaInstall(BaseModel):
    """A Java installation that was found and whose version is known."""

    model_config = ConfigDict(frozen=True)

    home: Path | None
    """The JDK folder, or ``None`` if only the executable on ``PATH`` is known."""

    executable: Path
    version: str
    """The ``java.version`` value, e.g. ``27.0.1.1``."""

    @property
    def feature(self, /) -> int:
        """The feature release, e.g. 27."""
        return feature_release(self.version)


class Candidate(NamedTuple):
    """A place to look for Java."""

    label: str
    home: Path | None
    executable: Path | None


def candidates(settings: Settings, environ: Mapping[str, str]) -> Iterator[Candidate]:
    """List the places to look for Java, most preferred first.

    Yields:
        The ``java_home`` setting, ``JAVA_HOME``, and ``java`` on ``PATH``, as far as they are set.

    """
    homes = (
        (f'{ENV_PREFIX}JAVA_HOME or java_home setting', settings.java_home),
        ('JAVA_HOME', Path(java_home) if (java_home := getenv(environ, 'JAVA_HOME')) else None),
    )
    for label, home in homes:
        if home is not None:
            executable = shutil.which('java', path=str(home / 'bin'))
            yield Candidate(f'{label}={home}', home, Path(executable) if executable else None)

    if executable := shutil.which('java', path=environ.get('PATH', '')):
        yield Candidate(f'java on PATH ({executable})', None, Path(executable))

    else:
        yield Candidate('java on PATH', None, None)


def release_version(home: Path) -> str | None:
    """Read the version from the ``release`` file of a JDK.

    Returns:
        The ``JAVA_VERSION`` value, or ``None`` if the file is missing or has none.

    """
    try:
        text = (home / 'release').read_text(encoding='utf-8')

    except OSError:
        return None

    return match[1] if (match := RELEASE_VERSION.search(text)) else None


def probe_version(executable: Path) -> str:
    """Ask a ``java`` executable for its version.

    Returns:
        The ``java.version`` property.

    Raises:
        ValueError: If the executable cannot be run or does not report a version.

    """
    try:
        result = subprocess.run(
            [str(executable), '-XshowSettings:properties', '-version'],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            check=False,
        )

    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f'cannot run {executable}: {error}') from error

    if (match := PROPERTY_VERSION.search(result.stderr + result.stdout)) is None:
        raise ValueError(f'{executable} reports no java.version')

    return match[1]


def examine(candidate: Candidate) -> JavaInstall:
    """Find out which version a candidate is.

    Returns:
        The installation.

    Raises:
        ValueError: With the reason why the candidate is unusable.

    """
    if candidate.executable is None:
        raise ValueError('no java executable')

    version = release_version(candidate.home) if candidate.home is not None else None
    version = version or probe_version(candidate.executable)
    feature_release(version)
    return JavaInstall(home=candidate.home, executable=candidate.executable, version=version)


def find_java(
    requires: str | None = None, *, settings: Settings | None = None, environ: Mapping[str, str] = os.environ
) -> JavaInstall:
    """Find the first Java installation that satisfies a version range.

    Looks at the ``java_home`` setting (``EMUPY_JAVA_HOME``), then ``JAVA_HOME``, then ``java`` on ``PATH``. Downloads nothing.

    Args:
        requires: The range of feature releases, e.g. ``'>=27'``; any version if omitted.
        settings: The settings, which default to ``Settings()``.
        environ: Where ``JAVA_HOME`` and ``PATH`` are read from.

    Returns:
        The installation.

    Raises:
        JavaNotFound: If no candidate is a usable Java installation; the error lists each candidate and why it is unusable.
        JavaVersionError: If installations were found, but none is in the range; the error lists each one's version.

    """
    wanted = None if requires is None else VersionRange.parse(requires)
    settings = settings or Settings()
    examined: list[str] = []
    seen: set[Path] = set()
    usable = False
    for candidate in candidates(settings, environ):
        if candidate.executable is not None:
            if (resolved := candidate.executable.resolve()) in seen:
                continue

            seen.add(resolved)

        try:
            install = examine(candidate)

        except ValueError as error:
            examined.append(f'{candidate.label}: {error}')
            continue

        usable = True
        if wanted is None or install.feature in wanted:
            return install

        examined.append(f'{candidate.label}: version {install.version}')

    if usable and wanted is not None:
        raise JavaVersionError(str(wanted), examined)

    raise JavaNotFound(examined)
