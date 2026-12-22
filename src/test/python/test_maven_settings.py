"""Tests of reading the Maven Central mirror from a Maven settings file."""

from pathlib import Path

import pytest

from emupy.errors import SettingsError
from emupy.gradle import build_spec
from emupy.lock import CENTRAL_REPOSITORY, Declaration
from emupy.maven_settings import central_mirror, default_maven_settings
from emupy.settings import Settings

URL = 'https://mirror.example.com/maven2/'

MIRROR = '<mirror><id>m</id><mirrorOf>{of}</mirrorOf><url>{url}</url></mirror>'
"""One ``<mirror>`` element."""

SETTINGS = '<?xml version="1.0" encoding="UTF-8"?>\n<settings{attributes}><mirrors>{mirrors}</mirrors></settings>\n'
"""A settings file around ``<mirrors>``."""

NAMESPACE = ' xmlns="http://maven.apache.org/SETTINGS/1.2.0"'


def write_settings(directory: Path, mirrors: str = '', attributes: str = '', name: str = 'settings.xml') -> Path:
    """Write a Maven settings file.

    Returns:
        The path of the file.

    """
    path = directory / name
    path.write_text(SETTINGS.format(attributes=attributes, mirrors=mirrors), encoding='utf-8')
    return path


def mirror(of: str, url: str = URL) -> str:
    """Make a ``<mirror>`` element.

    Returns:
        The XML text.

    """
    return MIRROR.format(of=of, url=url)


@pytest.mark.parametrize(
    'of', ['central', '*', 'external:*', 'other,central', 'central, other', 'external:*,!other', ' central ']
)
def test_mirror_of_central(tmp_path: Path, of: str) -> None:
    """A mirror whose ``mirrorOf`` includes Maven Central is found."""
    path = write_settings(tmp_path, mirror(of))

    assert central_mirror(path) == URL


@pytest.mark.parametrize('of', ['other', 'external:http:*', '*,!central', 'external:*,!central', 'central-extra', ''])
def test_mirror_of_something_else(tmp_path: Path, of: str) -> None:
    """A mirror of other repositories, or one that excludes Maven Central, is not a mirror of Maven Central."""
    path = write_settings(tmp_path, mirror(of))

    assert central_mirror(path) is None


@pytest.mark.parametrize(
    'attributes',
    [NAMESPACE, '', ' xmlns="http://maven.apache.org/POM/4.0.0"', ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'],
    ids=['settings-namespace', 'no-namespace', 'pom-namespace', 'prefix-only'],
)
def test_namespace_is_not_checked(tmp_path: Path, attributes: str) -> None:
    """Maven does not check the namespace of the settings, so neither does the lookup."""
    path = write_settings(tmp_path, mirror('central'), attributes)

    assert central_mirror(path) == URL


def test_first_matching_mirror_wins(tmp_path: Path) -> None:
    """Mirrors that do not cover Maven Central or have no URL are skipped, the first usable one is taken."""
    mirrors = (
        mirror('other', 'https://other')
        + mirror('central', '')
        + mirror('*', 'https://first')
        + mirror('central', 'https://second')
    )

    assert central_mirror(write_settings(tmp_path, mirrors)) == 'https://first'


def test_mirror_outside_mirrors_is_ignored(tmp_path: Path) -> None:
    """Only ``settings/mirrors/mirror`` counts."""
    path = tmp_path / 'settings.xml'
    path.write_text(
        f'<settings><profiles><profile>{mirror("central")}</profile></profiles>{mirror("central")}</settings>', encoding='utf-8'
    )

    assert central_mirror(path) is None


def test_missing_file_has_no_mirror(tmp_path: Path) -> None:
    """Without a settings file there is no mirror."""
    assert central_mirror(tmp_path / 'absent.xml') is None


def test_malformed_file(tmp_path: Path) -> None:
    """A file that is not XML is an error that names it."""
    path = tmp_path / 'broken.xml'
    path.write_text('<settings><mirrors>', encoding='utf-8')

    with pytest.raises(SettingsError, match=r'broken\.xml'):
        central_mirror(path)


def test_wrong_root_element(tmp_path: Path) -> None:
    """A file that is not a settings file is an error and not silently no mirror."""
    path = tmp_path / 'pom.xml'
    path.write_text(f'<project><mirrors>{mirror("central")}</mirrors></project>', encoding='utf-8')

    with pytest.raises(SettingsError, match=r'<settings> root'):
        central_mirror(path)


def test_environment_placeholder_is_resolved_on_every_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``${env.NAME}`` is read from the environment each time, not frozen with the parsed file."""
    path = write_settings(tmp_path, mirror('central', 'https://${env.MIRROR_HOST}/maven'))

    monkeypatch.setenv('MIRROR_HOST', 'one.example.com')
    assert central_mirror(path) == 'https://one.example.com/maven'

    monkeypatch.setenv('MIRROR_HOST', 'two.example.com')
    assert central_mirror(path) == 'https://two.example.com/maven'


def test_unset_environment_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A placeholder for an unset environment variable is an error, not a literal URL."""
    monkeypatch.delenv('MIRROR_HOST', raising=False)
    path = write_settings(tmp_path, mirror('central', 'https://${env.MIRROR_HOST}/maven'))

    with pytest.raises(SettingsError, match=r'\$\{env\.MIRROR_HOST\}.*not set'):
        central_mirror(path)


def test_other_placeholders_are_rejected(tmp_path: Path) -> None:
    """Only ``${env.NAME}`` is supported; any other placeholder is an error that names it."""
    path = write_settings(tmp_path, mirror('central', 'file://${user.home}/mirror'))

    with pytest.raises(SettingsError, match=r'\$\{user\.home\}'):
        central_mirror(path)


def test_default_file_is_in_the_home_folder() -> None:
    """The default is the per-user Maven settings, found through the home folder."""
    assert default_maven_settings() == Path.home() / '.m2' / 'settings.xml'
    assert Settings().maven_settings == default_maven_settings()
    assert Settings().repo_override('central') is None


def test_settings_use_the_mirror_for_central_only(tmp_path: Path) -> None:
    """The mirror replaces Maven Central, and no other repository, even for ``mirrorOf *``."""
    settings = Settings(maven_settings=write_settings(tmp_path, mirror('*')))

    assert settings.repo_override(CENTRAL_REPOSITORY) == URL
    assert settings.repo_override('Central') == URL
    assert settings.repo_override('netemu-gitlab') is None


def test_explicit_central_override_beats_the_mirror(tmp_path: Path) -> None:
    """``repo`` (``EMUPY_REPO__CENTRAL``, config file) has precedence over the Maven settings."""
    settings = Settings(maven_settings=write_settings(tmp_path, mirror('central')), repo={'central': 'https://explicit'})

    assert settings.repo_override(CENTRAL_REPOSITORY) == 'https://explicit'


def test_maven_settings_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``EMUPY_MAVEN_SETTINGS`` names another settings file."""
    monkeypatch.setenv('EMUPY_MAVEN_SETTINGS', str(write_settings(tmp_path, mirror('central'), name='other.xml')))

    assert Settings().repo_override(CENTRAL_REPOSITORY) == URL


def test_gradle_build_resolves_through_the_mirror(tmp_path: Path) -> None:
    """The lock's Gradle build and the runtime fetch use the same mirror, because both ask the settings."""
    settings = Settings(maven_settings=write_settings(tmp_path, mirror('central')), cache=tmp_path / 'cache')
    declaration = Declaration.parse(b'[dependencies]\ncoordinates = ["g:a:1"]\n')

    spec, _ = build_spec(declaration, settings, tmp_path / 'result.json')

    assert [(repository.id, repository.url) for repository in spec.repositories] == [(CENTRAL_REPOSITORY, URL)]
