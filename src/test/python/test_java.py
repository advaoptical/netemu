"""Tests for finding Java, with fake JDK folders and one real JDK if there is one."""

import subprocess
import sys
from pathlib import Path

import pytest

from emupy.errors import JavaNotFound, JavaVersionError
from emupy.java import VersionRange, feature_release, find_java
from emupy.settings import Settings

WINDOWS = sys.platform == 'win32'


def fake_jdk(root: Path, *, release: str | None = None, probe: str | None = None, executable: bool = True) -> Path:
    """Make a fake JDK folder.

    Args:
        root: The JDK folder to create.
        release: The ``JAVA_VERSION`` in the ``release`` file; no such file if omitted.
        probe: The ``java.version`` that the fake ``java`` prints on stderr; it prints no version if omitted.
        executable: Whether to create ``bin/java``.

    Returns:
        The JDK folder.

    """
    (root / 'bin').mkdir(parents=True)
    if release is not None:
        (root / 'release').write_text(f'IMPLEMENTOR="Fake"\nJAVA_VERSION="{release}"\n', encoding='utf-8')

    if not executable:
        return root

    line = f'    java.version = {probe}' if probe is not None else '    java.runtime.name = Fake'
    if WINDOWS:
        (root / 'bin' / 'java.cmd').write_text(f'@echo off\r\necho {line} 1>&2\r\n', encoding='utf-8')

    else:
        script = root / 'bin' / 'java'
        script.write_text(f"#!/bin/sh\necho '{line}' >&2\n", encoding='utf-8')
        script.chmod(0o755)

    return root


def settings_for(java_home: Path | None = None) -> Settings:
    """Make settings with a Java home, without reading the environment.

    Returns:
        The settings.

    """
    return Settings.model_validate({'java_home': java_home})


@pytest.mark.parametrize(
    ('version', 'feature'),
    [('27.0.1.1', 27), ('27', 27), ('21-ea', 21), ('1.8.0_292', 8), ('1', 1)],
)
def test_feature_release(version: str, feature: int) -> None:
    """The feature release is read from both version schemes."""
    assert feature_release(version) == feature


@pytest.mark.parametrize('version', ['', 'abc', '-1'])
def test_feature_release_unreadable(version: str) -> None:
    """A version without a leading number is rejected."""
    with pytest.raises(ValueError, match='unreadable'):
        feature_release(version)


@pytest.mark.parametrize(
    ('text', 'inside', 'outside'),
    [
        ('>=27', (27, 28, 99), (26, 8)),
        ('27', (27,), (26, 28)),
        ('25-27', (25, 26, 27), (24, 28)),
        (' >= 27 ', (27,), (26,)),
        ('21 - 21', (21,), (20, 22)),
    ],
)
def test_version_range(text: str, inside: tuple[int, ...], outside: tuple[int, ...]) -> None:
    """The three range forms of the declaration file."""
    version_range = VersionRange.parse(text)

    assert all(feature in version_range for feature in inside)
    assert not any(feature in version_range for feature in outside)
    assert str(version_range) == text.strip()


@pytest.mark.parametrize(
    ('first', 'second', 'expected'),
    [
        ('>=21', '>=27', '>=27'),
        ('>=21', '17-24', '21-24'),
        ('25-27', '26-30', '26-27'),
        ('>=21', '22', '22'),
        ('21', '>=21', '21'),
    ],
)
def test_version_range_intersection(first: str, second: str, expected: str) -> None:
    """The intersection is the range both allow, in canonical form, whichever way round."""
    assert str(VersionRange.parse(first).intersect(VersionRange.parse(second))) == expected
    assert str(VersionRange.parse(second).intersect(VersionRange.parse(first))) == expected


def test_version_range_empty_intersection() -> None:
    """Ranges that share no release raise ValueError."""
    with pytest.raises(ValueError, match='No Java release satisfies both'):
        VersionRange.parse('>=28').intersect(VersionRange.parse('21-27'))


@pytest.mark.parametrize('text', ['', '>27', '<=27', '27+', '27-25', '>=', 'latest', '25-', '>=27-28'])
def test_version_range_invalid(text: str) -> None:
    """Anything else is rejected with the accepted forms in the message."""
    with pytest.raises(ValueError, match='expected ">=27"'):
        VersionRange.parse(text)


def test_java_home_setting_comes_first(tmp_path: Path) -> None:
    """The java_home setting beats JAVA_HOME and PATH."""
    preferred = fake_jdk(tmp_path / 'a', release='27.0.1')
    other = fake_jdk(tmp_path / 'b', release='28.0.0')

    install = find_java('>=27', settings=settings_for(preferred), environ={'JAVA_HOME': str(other), 'PATH': str(other / 'bin')})

    assert install.home == preferred
    assert install.version == '27.0.1'


def test_java_home_comes_before_path(tmp_path: Path) -> None:
    """Without the setting JAVA_HOME beats PATH."""
    home = fake_jdk(tmp_path / 'a', release='27.0.1')
    on_path = fake_jdk(tmp_path / 'b', release='28.0.0')

    install = find_java(settings=settings_for(), environ={'JAVA_HOME': str(home), 'PATH': str(on_path / 'bin')})

    assert install.home == home


def test_java_on_path(tmp_path: Path) -> None:
    """A java on PATH is found, and its version asked for, because its home is unknown."""
    jdk = fake_jdk(tmp_path / 'a', probe='27.0.2')

    install = find_java('27', settings=settings_for(), environ={'PATH': str(jdk / 'bin')})

    assert install.home is None
    assert install.executable.parent == jdk / 'bin'
    assert (install.version, install.feature) == ('27.0.2', 27)


def test_release_file_is_preferred_to_running_java(tmp_path: Path) -> None:
    """With a release file the executable is not run: this one prints a version that cannot be parsed."""
    jdk = fake_jdk(tmp_path / 'a', release='27.0.1', probe='unreadable')

    assert find_java(settings=settings_for(jdk), environ={}).version == '27.0.1'


def test_running_java_if_release_file_lacks_the_version(tmp_path: Path) -> None:
    """A release file without JAVA_VERSION is no source: the executable is asked."""
    jdk = fake_jdk(tmp_path / 'a', probe='26.0.3')
    (jdk / 'release').write_text('IMPLEMENTOR="Fake"\n', encoding='utf-8')

    assert find_java(settings=settings_for(jdk), environ={}).version == '26.0.3'


def test_old_version_scheme(tmp_path: Path) -> None:
    """Java 8's ``1.8.0_292`` is release 8."""
    jdk = fake_jdk(tmp_path / 'a', release='1.8.0_292')

    assert find_java('8', settings=settings_for(jdk), environ={}).feature == 8


def test_later_candidate_is_used_if_the_first_is_too_old(tmp_path: Path) -> None:
    """A candidate outside the range is skipped, not an error, while another one fits."""
    old = fake_jdk(tmp_path / 'old', release='21.0.5')
    new = fake_jdk(tmp_path / 'new', release='27.0.1')

    install = find_java('>=27', settings=settings_for(old), environ={'JAVA_HOME': str(new)})

    assert install.home == new


def test_no_requirement_takes_the_first_usable(tmp_path: Path) -> None:
    """Without a range the first usable installation wins."""
    old = fake_jdk(tmp_path / 'old', release='8.0.1')

    assert find_java(settings=settings_for(old), environ={}).home == old


def test_version_error_lists_every_candidate(tmp_path: Path) -> None:
    """Found but too old: the error names the range and each candidate's version."""
    first = fake_jdk(tmp_path / 'a', release='21.0.5')
    second = fake_jdk(tmp_path / 'b', probe='17.0.9')

    with pytest.raises(JavaVersionError) as error:
        find_java('>=27', settings=settings_for(first), environ={'PATH': str(second / 'bin')})

    assert error.value.requires == '>=27'
    assert len(error.value.examined) == 2
    assert 'version 21.0.5' in error.value.examined[0]
    assert 'version 17.0.9' in error.value.examined[1]
    assert "'>=27'" in str(error.value)


def test_not_found_lists_every_place(tmp_path: Path) -> None:
    """Nothing usable: the error says what was looked at and why it failed."""
    empty = fake_jdk(tmp_path / 'empty', executable=False)

    with pytest.raises(JavaNotFound) as error:
        find_java('>=27', settings=settings_for(empty), environ={'JAVA_HOME': str(tmp_path / 'missing'), 'PATH': ''})

    assert len(error.value.examined) == 3
    assert 'java_home setting' in error.value.examined[0]
    assert 'no java executable' in error.value.examined[0]
    assert 'JAVA_HOME' in error.value.examined[1]
    assert error.value.examined[2] == 'java on PATH: no java executable'


def test_a_java_that_reports_no_version_is_unusable(tmp_path: Path) -> None:
    """A java without a java.version line is reported, not guessed."""
    jdk = fake_jdk(tmp_path / 'a')

    with pytest.raises(JavaNotFound, match=r'reports no java\.version'):
        find_java(settings=settings_for(jdk), environ={})


def test_unusable_candidate_does_not_stop_the_search(tmp_path: Path) -> None:
    """A broken JAVA_HOME is skipped when PATH has a good java."""
    broken = fake_jdk(tmp_path / 'broken', executable=False)
    good = fake_jdk(tmp_path / 'good', probe='27.0.1')

    install = find_java('>=27', settings=settings_for(), environ={'JAVA_HOME': str(broken), 'PATH': str(good / 'bin')})

    assert install.executable.parent == good / 'bin'


def test_same_installation_is_examined_once(tmp_path: Path) -> None:
    """JAVA_HOME and PATH that name the same java count as one candidate."""
    jdk = fake_jdk(tmp_path / 'a', release='21.0.1')

    with pytest.raises(JavaVersionError) as error:
        find_java('>=27', settings=settings_for(), environ={'JAVA_HOME': str(jdk), 'PATH': str(jdk / 'bin')})

    assert len(error.value.examined) == 1


def test_empty_java_home_is_unset() -> None:
    """An empty JAVA_HOME is ignored, so it is not listed as a candidate."""
    with pytest.raises(JavaNotFound) as error:
        find_java(settings=settings_for(), environ={'JAVA_HOME': '', 'PATH': ''})

    assert error.value.examined == ('java on PATH: no java executable',)


def test_invalid_range_is_rejected_before_searching() -> None:
    """A malformed range is a ValueError, not a search that finds nothing."""
    with pytest.raises(ValueError, match='Invalid Java version range'):
        find_java('newest', settings=settings_for(), environ={})


def test_real_java() -> None:
    """A Java 27 or newer, wherever the environment has one, is found and runs."""
    try:
        install = find_java('>=27', settings=settings_for())

    except (JavaNotFound, JavaVersionError) as error:
        pytest.skip(f'No Java 27 or newer on this machine: {error}')

    result = subprocess.run([str(install.executable), '-version'], capture_output=True, text=True, check=False)

    assert result.returncode == 0
    assert install.feature >= 27
    assert install.version in result.stderr
