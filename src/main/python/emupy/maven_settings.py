"""The Maven Central mirror of a Maven ``settings.xml``."""

import functools
import os
import re
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

from .errors import SettingsError

__all__ = ('central_mirror', 'default_maven_settings')

CENTRAL_PATTERNS = frozenset({'central', '*', 'external:*'})
"""The ``mirrorOf`` entries that include Maven Central."""

PLACEHOLDER = re.compile(r'\$\{([^}]*)\}')
"""A ``${...}`` placeholder of a Maven settings value."""

ENVIRONMENT_PREFIX = 'env.'
"""The prefix of the only placeholders that are resolved: ``${env.NAME}``."""


def default_maven_settings() -> Path:
    """Find the per-user Maven settings file.

    Returns:
        The path of the file, which may not exist.

    """
    return Path.home() / '.m2' / 'settings.xml'


def covers_central(mirror_of: str) -> bool:
    """Tell whether a ``mirrorOf`` value includes Maven Central, as Maven reads it.

    Returns:
        ``True`` if an entry names ``central`` or all external repositories and none excludes ``central``.

    """
    patterns = {pattern.strip() for pattern in mirror_of.split(',')}
    return '!central' not in patterns and not CENTRAL_PATTERNS.isdisjoint(patterns)


def local_name(element: ElementTree.Element) -> str:
    """Get an element's name without its XML namespace, which Maven does not check.

    Returns:
        The tag after the namespace.

    """
    return element.tag.rpartition('}')[2]


def children(element: ElementTree.Element, name: str) -> Iterator[ElementTree.Element]:
    """Iterate the direct children with a name, whatever their namespace.

    Yields:
        The matching child elements, in document order.

    """
    for child in element:
        if local_name(child) == name:
            yield child


def child_text(element: ElementTree.Element, name: str) -> str:
    """Read the text of the first child with a name.

    Returns:
        The stripped text, empty if there is no such child.

    """
    return next(((child.text or '').strip() for child in children(element, name)), '')


@functools.cache
def read_central_mirror(path: Path) -> str | None:
    """Find the first mirror of Maven Central in ``settings/mirrors/mirror`` of a Maven settings file.

    Returns:
        The mirror's URL as written, or ``None`` if the file does not exist or has no such mirror.

    Raises:
        SettingsError: If the file is not valid XML or its root element is not ``settings``.

    """
    if not path.is_file():
        return None

    try:
        root = ElementTree.parse(path).getroot()

    except (OSError, ElementTree.ParseError) as error:
        raise SettingsError(f'Cannot read Maven settings {path}: {error}') from error

    if local_name(root) != 'settings':
        raise SettingsError(f'Maven settings {path} must have a <settings> root element, not <{local_name(root)}>')

    for mirrors in children(root, 'mirrors'):
        for mirror in children(mirrors, 'mirror'):
            if (url := child_text(mirror, 'url')) and covers_central(child_text(mirror, 'mirrorOf')):
                return url

    return None


def interpolate(url: str, path: Path) -> str:
    """Resolve the ``${env.NAME}`` placeholders of a mirror URL from the environment, as Maven does.

    Returns:
        The URL with the values of the environment variables.

    Raises:
        SettingsError: If a placeholder is not ``${env.NAME}`` or names an environment variable that is not set.

    """
    parts = []
    position = 0
    for placeholder in PLACEHOLDER.finditer(url):
        name = placeholder.group(1)
        if not name.startswith(ENVIRONMENT_PREFIX):
            raise SettingsError(f'Maven settings {path}: only ${{env.NAME}} is supported in the mirror URL, not ${{{name}}}')

        if (value := os.environ.get(name.removeprefix(ENVIRONMENT_PREFIX))) is None:
            raise SettingsError(f'Maven settings {path}: the environment variable of ${{{name}}} is not set')

        parts += [url[position : placeholder.start()], value]
        position = placeholder.end()

    return ''.join([*parts, url[position:]])


def central_mirror(path: Path) -> str | None:
    """Find the URL of the Maven Central mirror in a Maven settings file, with ``${env.NAME}`` resolved.

    Credentials (``<server>``) are never read. An invalid file or placeholder is a ``SettingsError``.

    Returns:
        The mirror's URL, or ``None`` if the file does not exist or has no mirror of Maven Central.

    """
    if (url := read_central_mirror(path)) is None:
        return None

    return interpolate(url, path)
