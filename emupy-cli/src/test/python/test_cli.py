"""Tests for the command line: throwaway projects with a directory repository, a fake java and, if there is one, a real JDK."""

import hashlib
import os
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from emupy import jep, project, settings
from emupy.env import ENV_PREFIX
from emupy.errors import JavaNotFound, JavaVersionError
from emupy.java import find_java
from emupy.jep import BOOT_SCRIPT, JepInfo
from emupy_cli import main

WINDOWS = sys.platform == 'win32'

JAR = b'jar'
JAR_PATH = 'x/a/1/a-1.jar'


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate the test from the developer's environment and give the help output room."""
    for name in [name for name in os.environ if name.startswith(ENV_PREFIX)]:
        monkeypatch.delenv(name)

    default = tmp_path / 'default' / 'config.toml'
    monkeypatch.setattr(settings, 'default_config_file', lambda: default)

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('COLUMNS', '200')


def fake_jdk(root: Path, *, exit_code: int = 0) -> Path:
    """Make a fake JDK whose ``java`` prints its arguments on one line and exits with a code.

    Returns:
        The JDK folder.

    """
    (root / 'bin').mkdir(parents=True)
    (root / 'release').write_text('JAVA_VERSION="27.0.1"\n', encoding='utf-8')
    if WINDOWS:
        (root / 'bin' / 'java.cmd').write_text(f'@echo off\r\necho %*\r\nexit /b {exit_code}\r\n', encoding='utf-8')

    else:
        script = root / 'bin' / 'java'
        script.write_text(f'#!/bin/sh\necho "$@"\nexit {exit_code}\n', encoding='utf-8')
        script.chmod(0o755)

    return root


def write_project(directory: Path, *, java_version: str = '>=27', declaration_suffix: str = '') -> Path:
    """Write ``jgo.toml``, ``java.lock.toml`` and a directory repository that holds one jar.

    Args:
        directory: The folder to write to.
        java_version: The declaration's Java range.
        declaration_suffix: Appended to the declaration after the lock was written for it.

    Returns:
        The repository folder.

    """
    repository = directory / 'repo'
    (repository / JAR_PATH).parent.mkdir(parents=True)
    (repository / JAR_PATH).write_bytes(JAR)

    declaration = (
        f'[java]\nversion = "{java_version}"\n\n[repositories]\nr = "{repository.as_posix()}"\n\n'
        '[dependencies]\ncoordinates = ["g:a:1"]\n\n[entrypoints]\nmain = "demo.Main"\n'
    )
    (directory / 'jgo.toml').write_bytes((declaration + declaration_suffix).encode())
    spec = hashlib.sha256(declaration.encode()).hexdigest()
    (directory / 'java.lock.toml').write_bytes(
        (
            f'lock-version = 1\nspec-sha256 = "{spec}"\n[java]\nrequires = "{java_version}"\n'
            f'[[artifact]]\ncoordinate = "g:a:1"\nrepository = "r"\npath = "{JAR_PATH}"\n'
            f'sha256 = "{hashlib.sha256(JAR).hexdigest()}"\nsize = {len(JAR)}\n'
        ).encode()
    )
    return repository


def emupy(*args: str | Path) -> Result:
    """Run the command line in process.

    Returns:
        The result, with standard output and error in ``output``.

    """
    return CliRunner().invoke(main, [str(arg) for arg in args], prog_name='emupy')


def cached_jars(cache: Path) -> list[Path]:
    """List the jars in a cache folder.

    Returns:
        The jar files.

    """
    return sorted(cache.rglob('*.jar'))


def test_help_lists_the_commands() -> None:
    """The group's help names every command."""
    result = emupy('--help')

    assert result.exit_code == 0
    for command in ('classpath', 'fetch', 'run', 'java'):
        assert command in result.output


def test_version() -> None:
    """The version is the one of the installed distribution."""
    result = emupy('--version')

    assert result.exit_code == 0
    assert result.output.startswith('emupy, version ')


def test_module_runs_the_command_line() -> None:
    """``python -m emupy_cli`` is the same command line."""
    result = subprocess.run([sys.executable, '-m', 'emupy_cli', '--help'], capture_output=True, text=True, check=False)

    assert result.returncode == 0
    assert 'classpath' in result.stdout


def test_classpath_fetches_and_prints_the_jars(tmp_path: Path) -> None:
    """The classpath command prints one path per locked jar, after fetching it into the cache."""
    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'classpath', '--project', tmp_path)

    assert result.exit_code == 0
    assert [Path(line) for line in result.output.splitlines()] == cached_jars(tmp_path / 'cache')
    assert cached_jars(tmp_path / 'cache')[0].read_bytes() == JAR


def test_fetch_fills_the_cache(tmp_path: Path) -> None:
    """The fetch command reports how many jars are in the cache folder."""
    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'fetch', '--project', tmp_path)

    assert result.exit_code == 0
    assert result.output.startswith('1 jar(s) in ')
    assert len(cached_jars(tmp_path / 'cache')) == 1


def test_project_defaults_to_the_current_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``--project`` the declaration and lock are read from the current folder."""
    write_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'fetch')

    assert result.exit_code == 0


def test_package_ships_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--package`` reads the declaration and lock from an importable package."""
    package = tmp_path / 'site' / 'emupy_cli_demo_package'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('', encoding='utf-8')
    write_project(package)
    monkeypatch.syspath_prepend(tmp_path / 'site')

    result = emupy('--cache', tmp_path / 'cache', 'fetch', '--package', 'emupy_cli_demo_package')

    assert result.exit_code == 0
    assert len(cached_jars(tmp_path / 'cache')) == 1


def test_project_and_package_exclude_each_other(tmp_path: Path) -> None:
    """Giving both selectors is a usage error."""
    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'fetch', '--project', tmp_path, '--package', 'emupy_cli')

    assert result.exit_code == 2
    assert 'either --project or --package' in result.output


def test_missing_lock_is_reported(tmp_path: Path) -> None:
    """A folder without declaration and lock gives a message and exit code 1, not a traceback."""
    result = emupy('--cache', tmp_path / 'cache', 'fetch', '--project', tmp_path)

    assert result.exit_code == 1
    assert 'Traceback' not in result.output
    assert 'jgo.toml' in result.output


def test_stale_lock_is_reported_before_fetching(tmp_path: Path) -> None:
    """A declaration that changed after the lock was written stops the command before anything is fetched."""
    write_project(tmp_path, declaration_suffix='\n# edited\n')

    result = emupy('--cache', tmp_path / 'cache', 'fetch', '--project', tmp_path)

    assert result.exit_code == 1
    assert 'Lock was written for declaration' in result.output
    assert not (tmp_path / 'cache').exists()


def test_cache_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment sets the cache folder when no option does."""
    write_project(tmp_path)
    monkeypatch.setenv(f'{ENV_PREFIX}CACHE', str(tmp_path / 'env-cache'))

    result = emupy('fetch', '--project', tmp_path)

    assert result.exit_code == 0
    assert len(cached_jars(tmp_path / 'env-cache')) == 1


def test_option_beats_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An option overrides the same setting from the environment."""
    write_project(tmp_path)
    monkeypatch.setenv(f'{ENV_PREFIX}CACHE', str(tmp_path / 'env-cache'))

    result = emupy('--cache', tmp_path / 'flag-cache', 'fetch', '--project', tmp_path)

    assert result.exit_code == 0
    assert len(cached_jars(tmp_path / 'flag-cache')) == 1
    assert not (tmp_path / 'env-cache').exists()


def test_cache_from_config_file(tmp_path: Path) -> None:
    """``--config`` names a settings file that is read below options and environment."""
    write_project(tmp_path)
    config = tmp_path / 'settings.toml'
    config.write_text(f'cache = "{(tmp_path / "file-cache").as_posix()}"\n', encoding='utf-8')

    result = emupy('--config', config, 'fetch', '--project', tmp_path)

    assert result.exit_code == 0
    assert len(cached_jars(tmp_path / 'file-cache')) == 1


def test_invalid_setting_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An invalid value in the environment gives a message naming the setting and exit code 1."""
    write_project(tmp_path)
    monkeypatch.setenv(f'{ENV_PREFIX}HTTP_TIMEOUT', '0')

    result = emupy('fetch', '--project', tmp_path)

    assert result.exit_code == 1
    assert 'http_timeout' in result.output


def test_repo_option_replaces_the_declared_repository(tmp_path: Path) -> None:
    """``--repo ID=URL`` points a declared repository somewhere else, e.g. to a mirror."""
    repository = write_project(tmp_path)
    moved = repository.rename(tmp_path / 'moved')

    broken = emupy('--cache', tmp_path / 'cache', 'fetch', '--project', tmp_path)
    fixed = emupy('--cache', tmp_path / 'cache', '--repo', f'r={moved}', 'fetch', '--project', tmp_path)

    assert broken.exit_code == 1
    assert fixed.exit_code == 0
    assert len(cached_jars(tmp_path / 'cache')) == 1


def test_repo_option_beats_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An option overrides the environment's override of the same repository id, whatever its case."""
    repository = write_project(tmp_path)
    moved = repository.rename(tmp_path / 'moved')
    monkeypatch.setenv(f'{ENV_PREFIX}REPO__R', str(tmp_path / 'nowhere'))

    result = emupy('--cache', tmp_path / 'cache', '--repo', f'r={moved}', 'fetch', '--project', tmp_path)

    assert result.exit_code == 0


@pytest.mark.parametrize('value', ['r', 'r=', '=url'])
def test_repo_option_needs_id_and_url(value: str, tmp_path: Path) -> None:
    """A ``--repo`` value must have both sides of the ``=``."""
    result = emupy('--repo', value, 'fetch', '--project', tmp_path)

    assert result.exit_code == 2
    assert 'ID=URL' in result.output


def test_java_prints_version_and_home(tmp_path: Path) -> None:
    """The java command names the version and folder of the JDK that was found."""
    jdk = fake_jdk(tmp_path / 'jdk')

    result = emupy('--java-home', jdk, 'java')

    assert result.exit_code == 0
    assert result.output.strip() == f'27.0.1 {jdk}'


def test_java_range_that_nothing_satisfies(tmp_path: Path) -> None:
    """A range that excludes the found JDK is reported with exit code 1."""
    jdk = fake_jdk(tmp_path / 'jdk')

    result = emupy('--java-home', jdk, 'java', '--requires', '28')

    assert result.exit_code == 1
    assert '28' in result.output


def test_run_passes_arguments_in_order(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    """JVM options come first, then the argfile, the resolved entry point and the program's arguments unchanged."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk')

    options = ('--cache', tmp_path / 'cache', '--java-home', jdk)

    result = emupy(*options, 'run', '--project', tmp_path, '--jvm-arg=-Xmx1g', 'main', 'a', '-v', '--jvm-arg')

    tokens = capfd.readouterr().out.split()
    assert result.exit_code == 0
    assert tokens[0] == '-Xmx1g'
    assert tokens[1].startswith('@')
    assert tokens[2:] == ['demo.Main', 'a', '-v', '--jvm-arg']


def test_run_exit_code_is_the_programs(tmp_path: Path) -> None:
    """The command exits with the exit code of the Java process."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk', exit_code=3)

    result = emupy('--cache', tmp_path / 'cache', '--java-home', jdk, 'run', '--project', tmp_path, 'main')

    assert result.exit_code == 3


def test_run_java_version_narrows_the_declared_range(tmp_path: Path) -> None:
    """``--java-version`` is intersected with the declared range; no common release is an error."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk')

    options = ('--cache', tmp_path / 'cache', '--java-home', jdk)

    result = emupy(*options, 'run', '--project', tmp_path, '--java-version', '25-26', 'main')

    assert result.exit_code == 1


def test_run_jep_passes_arguments_in_order(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """JEP's options come first, then JVM options, the argfile, ``jep.Run``, the boot script, the script and its arguments."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk')
    monkeypatch.setattr(project, 'jep_info', lambda: JepInfo(version='1', jar=tmp_path / 'jep-1.jar', directory=tmp_path))
    script = tmp_path / 'script.py'
    script.write_text('', encoding='utf-8')

    options = ('--cache', tmp_path / 'cache', '--java-home', jdk)

    result = emupy(*options, 'run-jep', '--project', tmp_path, '--jvm-arg=-Xmx1g', script, 'a', '-v', '--jvm-arg')

    tokens = capfd.readouterr().out.split()
    assert result.exit_code == 0
    assert tokens[:3] == ['--enable-native-access=ALL-UNNAMED', f'-Djava.library.path={tmp_path}', '-Xmx1g']
    assert tokens[3].startswith('@')
    assert tokens[4:] == ['jep.Run', BOOT_SCRIPT.as_posix(), 'script', str(script), 'a', '-v', '--jvm-arg']


def test_run_jep_module(tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """``-m`` runs a module, and the arguments after the options, unknown ones included, go to it."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk')
    monkeypatch.setattr(project, 'jep_info', lambda: JepInfo(version='1', jar=tmp_path / 'jep-1.jar', directory=tmp_path))

    options = ('--cache', tmp_path / 'cache', '--java-home', jdk)

    result = emupy(*options, 'run-jep', '--project', tmp_path, '-m', 'IPython', '--simple-prompt', 'x')

    tokens = capfd.readouterr().out.split()
    assert result.exit_code == 0
    assert tokens[3:] == ['jep.Run', BOOT_SCRIPT.as_posix(), 'module', 'IPython', '--simple-prompt', 'x']


def test_run_jep_needs_a_script_or_a_module(tmp_path: Path) -> None:
    """Without a script and without ``-m`` the command is a usage error."""
    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'run-jep', '--project', tmp_path)

    assert result.exit_code == 2


def test_run_jep_exit_code_is_the_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command exits with the exit code of the JVM process."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk', exit_code=3)
    monkeypatch.setattr(project, 'jep_info', lambda: JepInfo(version='1', jar=tmp_path / 'jep-1.jar', directory=tmp_path))
    script = tmp_path / 'script.py'
    script.write_text('', encoding='utf-8')

    result = emupy('--cache', tmp_path / 'cache', '--java-home', jdk, 'run-jep', '--project', tmp_path, script)

    assert result.exit_code == 3


def test_run_jep_needs_an_existing_script(tmp_path: Path) -> None:
    """A script that does not exist is a usage error."""
    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'run-jep', '--project', tmp_path, tmp_path / 'missing.py')

    assert result.exit_code == 2


def test_run_jep_reports_a_missing_jep_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the jep package the command fails with one message and nothing is fetched."""
    write_project(tmp_path)
    jdk = fake_jdk(tmp_path / 'jdk')
    script = tmp_path / 'script.py'
    script.write_text('', encoding='utf-8')

    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(jep, 'version', missing)

    result = emupy('--cache', tmp_path / 'cache', '--java-home', jdk, 'run-jep', '--project', tmp_path, script)

    assert result.exit_code == 1
    assert 'jep package is not installed' in result.output
    assert not (tmp_path / 'cache').exists()


def test_real_java_runs_with_the_locked_classpath(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    """A real JDK is started with the argfile; ``--version`` makes it print its version and exit."""
    try:
        install = find_java('>=27')

    except (JavaNotFound, JavaVersionError) as error:
        pytest.skip(f'No JDK to run the real-JVM test: {error}')

    write_project(tmp_path)

    result = emupy('--cache', tmp_path / 'cache', 'run', '--project', tmp_path, '--jvm-arg=--version', 'main')

    assert result.exit_code == 0
    assert install.version in capfd.readouterr().out


def test_lock_check_proves_the_lock(tmp_path: Path) -> None:
    """``lock --check`` accepts a lock that fits its declaration and whose jars can be fetched, and writes nothing."""
    write_project(tmp_path)
    before = sorted(tmp_path.rglob('*'))

    result = emupy('lock', '--check', '--project', tmp_path)

    assert result.exit_code == 0
    assert 'fits its declaration' in result.output
    assert sorted(tmp_path.rglob('*')) == before


def test_lock_check_cannot_skip_the_fetch(tmp_path: Path) -> None:
    """``--check`` and ``--no-verify`` contradict each other."""
    write_project(tmp_path)

    result = emupy('lock', '--check', '--no-verify', '--project', tmp_path)

    assert result.exit_code == 2
    assert '--no-verify' in result.output


def test_lock_check_reports_a_stale_lock(tmp_path: Path) -> None:
    """A declaration that changed after the lock was written is reported."""
    write_project(tmp_path, declaration_suffix='\n# edited\n')

    result = emupy('lock', '--check', '--project', tmp_path)

    assert result.exit_code == 1
    assert 'Lock was written for declaration' in result.output


def test_lock_reports_a_missing_gradle(tmp_path: Path) -> None:
    """An unknown Gradle command gives a message that names the setting and exit code 1."""
    write_project(tmp_path)

    result = emupy('--gradle', 'no-such-gradle-command', 'lock', '--project', tmp_path)

    assert result.exit_code == 1
    assert f'{ENV_PREFIX}GRADLE' in result.output


def test_lock_needs_dependencies(tmp_path: Path) -> None:
    """A declaration without dependencies is reported before Gradle is started."""
    (tmp_path / 'jgo.toml').write_bytes(b'[java]\nversion = ">=27"\n')

    result = emupy('--gradle', 'no-such-gradle-command', 'lock', '--project', tmp_path)

    assert result.exit_code == 1
    assert 'lists no dependencies' in result.output


def test_real_gradle_writes_the_lock(tmp_path: Path) -> None:
    """``lock`` resolves a folder repository with Gradle, and the lock it writes passes ``lock --check``."""
    if shutil.which('gradle') is None:
        pytest.skip('No `gradle` on PATH to run the real Gradle test')

    repository = tmp_path / 'repo'
    folder = repository / 'g' / 'a' / '1'
    folder.mkdir(parents=True)
    (folder / 'a-1.jar').write_bytes(JAR)
    (folder / 'a-1.pom').write_text(
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        '<groupId>g</groupId><artifactId>a</artifactId><version>1</version></project>',
        encoding='utf-8',
    )
    (tmp_path / 'jgo.toml').write_bytes(
        f'[repositories]\nr = "{repository.as_posix()}"\n\n[dependencies]\ncoordinates = ["g:a:1"]\n'.encode()
    )

    locked = emupy('lock', '--project', tmp_path)
    checked = emupy('lock', '--check', '--project', tmp_path)

    assert locked.exit_code == 0
    assert 'Locked 1 jar(s)' in locked.output
    assert f'sha256 = "{hashlib.sha256(JAR).hexdigest()}"' in (tmp_path / 'java.lock.toml').read_text(encoding='utf-8')
    assert checked.exit_code == 0
