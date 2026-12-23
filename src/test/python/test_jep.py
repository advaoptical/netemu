"""Tests of the JEP launcher: package lookup, environment, bootstrap script, command line and a real JVM run."""

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace

import pytest

from emupy import jep, project
from emupy.errors import JavaNotFound, JavaVersionError, JepNotFound
from emupy.java import JavaInstall, find_java
from emupy.jep import BOOT_SCRIPT, WINDOWS_FOLDERS, JepInfo, jep_environment, jep_info
from emupy.project import JavaProject, argfile_text
from emupy.settings import Settings

WINDOWS = sys.platform == 'win32'

SCRIPT = """
import json
import sys

print(json.dumps({'name': __name__, 'file': __file__, 'argv': sys.argv}))
sys.exit(3)
"""

JEP_SCRIPT = """
import sys

from java.lang import System

print('name', __name__)
print('file', __file__)
print('argv', sys.argv[1:])
print('java', System.getProperty('java.version'))
sys.exit(4)
"""


def fake_jdk(root: Path) -> Path:
    """Make a fake JDK whose ``java`` prints its arguments on one line.

    Returns:
        The JDK folder.

    """
    (root / 'bin').mkdir(parents=True)
    (root / 'release').write_text('JAVA_VERSION="27.0.1"\n', encoding='utf-8')
    if WINDOWS:
        (root / 'bin' / 'java.cmd').write_text('@echo off\r\necho %*\r\nexit /b 0\r\n', encoding='utf-8')

    else:
        script = root / 'bin' / 'java'
        script.write_text('#!/bin/sh\necho "$@"\n', encoding='utf-8')
        script.chmod(0o755)

    return root


def write_project(directory: Path, jar: bytes, *, java_version: str = '>=27') -> None:
    """Write ``jgo.toml``, ``java.lock.toml`` and a directory repository that holds one locked jar."""
    path = 'x/a/1/a-1.jar'
    repository = directory / 'repo'
    (repository / path).parent.mkdir(parents=True)
    (repository / path).write_bytes(jar)
    declaration = f'[java]\nversion = "{java_version}"\n\n[repositories]\nr = "{repository.as_posix()}"\n'
    (directory / 'jgo.toml').write_bytes(declaration.encode())
    (directory / 'java.lock.toml').write_text(
        f'lock-version = 1\nspec-sha256 = "{hashlib.sha256(declaration.encode()).hexdigest()}"\n'
        f'[java]\nrequires = "{java_version}"\n'
        f'[[artifact]]\ncoordinate = "g:a:1"\nrepository = "r"\npath = "{path}"\n'
        f'sha256 = "{hashlib.sha256(jar).hexdigest()}"\nsize = {len(jar)}\n',
        encoding='utf-8',
    )


def settings_for(directory: Path, java_home: Path | None = None) -> Settings:
    """Make settings with a cache below the folder.

    Returns:
        The settings.

    """
    return Settings.model_validate({'cache': directory / 'cache', 'java_home': java_home, 'http_retries': 0})


def fake_jep(directory: Path) -> JepInfo:
    """Describe a jep package that is not there; its jar is only named.

    Returns:
        The description.

    """
    return JepInfo(version='1', jar=directory / 'jep-1.jar', directory=directory)


def install_fake_package(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``jep_info`` find a package ``jep`` of version 9.9 in the folder, without a jar."""
    spec = SimpleNamespace(origin=str(directory / '__init__.py'))
    monkeypatch.setattr(jep, 'version', lambda name: '9.9')
    monkeypatch.setattr(jep, 'util', SimpleNamespace(find_spec=lambda name: spec))


def test_jep_info_of_an_installed_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The jar is the one of the package's version in the package's folder."""
    (tmp_path / 'jep-9.9.jar').write_bytes(b'jar')
    install_fake_package(tmp_path, monkeypatch)

    info = jep_info()

    assert info.version == '9.9'
    assert info.jar == (tmp_path / 'jep-9.9.jar').resolve()
    assert info.directory == tmp_path.resolve()


def test_jep_info_without_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing package is a JepNotFound that names the Python."""

    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(jep, 'version', missing)

    with pytest.raises(JepNotFound, match='not installed'):
        jep_info()


def test_jep_info_without_the_jar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A package without the jar of its version is a JepNotFound."""
    install_fake_package(tmp_path, monkeypatch)

    with pytest.raises(JepNotFound, match='jar'):
        jep_info()


def test_environment_on_other_systems_than_windows(tmp_path: Path) -> None:
    """The embedded Python is the given one; ``PATH`` and the given environment stay as they are."""
    base = {'PATH': 'x'}

    environment = jep_environment(base, prefix=tmp_path / 'py', search_path=['a', '', 'b'], windows=False)

    assert environment == {'PATH': 'x', 'PYTHONHOME': str(tmp_path / 'py'), 'PYTHONPATH': os.pathsep.join(['a', 'b'])}
    assert base == {'PATH': 'x'}


def test_environment_on_windows_extends_the_path(tmp_path: Path) -> None:
    """On Windows ``PATH`` gets the DLL folder, the prefix and its DLL folders first, under the key that exists."""
    prefix = tmp_path / 'py'

    environment = jep_environment({'Path': 'rest'}, prefix=prefix, search_path=[], windows=True, dll_directory=tmp_path / 'dll')

    assert list(environment) == ['Path', 'PYTHONHOME', 'PYTHONPATH']
    assert environment['Path'].split(os.pathsep) == [
        str(tmp_path / 'dll'),
        str(prefix),
        *(str(prefix / name) for name in WINDOWS_FOLDERS),
        'rest',
    ]


def test_environment_defaults_to_the_running_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without arguments the environment is the current one, extended with the running Python's prefix and path."""
    monkeypatch.setenv('EMUPY_PROBE', 'yes')

    environment = jep_environment(windows=False)

    assert environment['EMUPY_PROBE'] == 'yes'
    assert environment['PYTHONHOME'] == sys.prefix
    assert environment['PYTHONPATH'] == os.pathsep.join(entry for entry in sys.path if entry)


@pytest.mark.skipif(not WINDOWS, reason='Only Windows loads Python from a DLL that is found with GetModuleFileNameW')
def test_dll_directory_holds_the_python_dll() -> None:
    """The folder of the Python DLL has a DLL of this Python's version."""
    assert list(jep.python_dll_directory().glob(f'python{sys.version_info.major}{sys.version_info.minor}*.dll'))


def test_boot_script_runs_the_script_as_main(tmp_path: Path) -> None:
    """Escaped colons are restored, ``__file__`` and ``__name__`` are those of a script, and the exit code is the script's."""
    script = tmp_path / 'script.py'
    script.write_text(SCRIPT, encoding='utf-8')

    result = subprocess.run(
        [sys.executable, str(BOOT_SCRIPT), 'script', str(script).replace(':', '\\:'), 'a\\:b', 'plain'],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 3
    assert json.loads(result.stdout) == {'name': '__main__', 'file': str(script), 'argv': [str(script), 'a:b', 'plain']}


def test_boot_script_runs_a_module_as_main(tmp_path: Path) -> None:
    """A module runs as ``__main__`` with the given arguments, like ``python -m``."""
    (tmp_path / 'probe_module.py').write_text(SCRIPT, encoding='utf-8')

    result = subprocess.run(
        [sys.executable, str(BOOT_SCRIPT), 'module', 'probe_module', 'a\\:b'],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env=os.environ | {'PYTHONPATH': str(tmp_path)},
    )

    assert result.returncode == 3
    report = json.loads(result.stdout)
    assert report['name'] == '__main__'
    assert Path(report['file']) == tmp_path / 'probe_module.py'
    assert report['argv'] == [str(tmp_path / 'probe_module.py'), 'a:b']


def test_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command is: java, JEP's options, JVM options, ``@argfile`` with the jep jar first, boot script, script, arguments."""
    write_project(tmp_path, b'jar')
    monkeypatch.setattr(project, 'jep_info', lambda: fake_jep(tmp_path / 'jepdir'))
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk')))

    result = java_project.run_jep('script.py', 'one', 'two', jvm_args=['-Xmx1g'], capture_output=True)

    tokens = result.stdout.split()
    assert tokens[:3] == ['--enable-native-access=ALL-UNNAMED', f'-Djava.library.path={tmp_path / "jepdir"}', '-Xmx1g']
    classpath = (tmp_path / 'jepdir' / 'jep-1.jar', *java_project.classpath())
    assert Path(tokens[3][1:]).read_text(encoding='utf-8') == argfile_text(classpath)
    assert tokens[4:] == ['jep.Run', BOOT_SCRIPT.as_posix(), 'script', 'script.py', 'one', 'two']


def test_module_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A module is run by name, with its arguments after it."""
    write_project(tmp_path, b'jar')
    monkeypatch.setattr(project, 'jep_info', lambda: fake_jep(tmp_path / 'jepdir'))
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk')))

    result = java_project.run_jep_module('code', '-q', capture_output=True)

    assert result.stdout.split()[3:] == ['jep.Run', BOOT_SCRIPT.as_posix(), 'module', 'code', '-q']


def test_environment_is_extended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The given environment is the base of the one the JVM gets."""
    write_project(tmp_path, b'jar')
    monkeypatch.setattr(project, 'jep_info', lambda: fake_jep(tmp_path / 'jepdir'))
    seen: dict[str, str] = {}

    def run(command: list[str], *, env: dict[str, str], **options: object) -> subprocess.CompletedProcess[str]:
        seen.update(env)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, 'run', run)
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk')))

    java_project.run_jep('script.py', env={'EMUPY_PROBE': 'yes'})

    assert seen['EMUPY_PROBE'] == 'yes'
    assert seen['PYTHONHOME'] == sys.prefix


def test_missing_jep_is_reported_before_anything_is_fetched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the jep package nothing is fetched and no process is started."""
    write_project(tmp_path, b'jar')

    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(jep, 'version', missing)
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk')))

    with pytest.raises(JepNotFound):
        java_project.run_jep('script.py')

    assert not (tmp_path / 'cache').exists()


def small_jar(directory: Path) -> bytes:
    """Make a valid jar with one entry, which a real JVM accepts on its classpath.

    Returns:
        The jar's bytes.

    """
    path = directory / 'small.jar'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('x.txt', 'x')

    return path.read_bytes()


def real_java_with_jep() -> JavaInstall:
    """Find a Java for the real test, or skip it if there is none or if jep is not installed in this Python.

    Returns:
        The installation.

    """
    try:
        jep_info()
        return find_java()

    except JepNotFound as error:
        pytest.skip(f'Run in the jep environment (pixi run --environment jep test) to test with a real JVM: {error}')

    except (JavaNotFound, JavaVersionError) as error:
        pytest.skip(f'No JDK to run the real-JVM test: {error}')


def test_real_jvm_runs_the_script_with_jep(tmp_path: Path) -> None:
    """A script runs inside a real JVM as ``__main__``, sees its arguments, its output arrives and its exit code is passed on."""
    install = real_java_with_jep()
    write_project(tmp_path, small_jar(tmp_path), java_version='>=8')
    script = tmp_path / 'script.py'
    script.write_text(JEP_SCRIPT, encoding='utf-8')
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    result = java_project.run_jep(script, 'one', f'two:{tmp_path}', java=install, capture_output=True)

    assert result.returncode == 4, result.stderr
    assert result.stdout.splitlines() == [
        'name __main__',
        f'file {script}',
        f"argv ['one', {f'two:{tmp_path}'!r}]",
        f'java {install.version}',
    ]


def test_real_jvm_runs_a_module_with_jep(tmp_path: Path) -> None:
    """A standard library module runs inside a real JVM like ``python -m``: its arguments arrive and its output is complete."""
    install = real_java_with_jep()
    write_project(tmp_path, small_jar(tmp_path), java_version='>=8')
    java_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    result = java_project.run_jep_module('calendar', '2026', '12', java=install, capture_output=True)

    assert result.returncode == 0, result.stderr
    assert 'December 2026' in result.stdout
