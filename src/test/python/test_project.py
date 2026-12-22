"""Tests for the Java project: fake java for the command line, a real JDK for the end-to-end runs."""

import hashlib
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from emupy.errors import JavaNotFound, JavaVersionError, LocalArtifactMissing, LockError, LockStale
from emupy.java import JavaInstall, find_java
from emupy.lock import Declaration, Lock
from emupy.project import JavaProject, argfile_text, write_argfile
from emupy.settings import Settings

WINDOWS = sys.platform == 'win32'

LIB_SOURCE = 'package demo; public class Lib { public static String greet(String name) { return "hello " + name; } }'
MAIN_SOURCE = """
package demo;
public class Main {
    public static void main(String[] args) {
        System.out.println(args[0].equals("classpath-length")
            ? String.valueOf(System.getProperty("java.class.path").length())
            : Lib.greet(args[0]));
    }
}
"""


def fake_jdk(root: Path, *, release: str = '27.0.1', exit_code: int = 0) -> Path:
    """Make a fake JDK whose ``java`` prints its arguments on one line and exits with a code.

    Returns:
        The JDK folder.

    """
    (root / 'bin').mkdir(parents=True)
    (root / 'release').write_text(f'JAVA_VERSION="{release}"\n', encoding='utf-8')
    if WINDOWS:
        (root / 'bin' / 'java.cmd').write_text(f'@echo off\r\necho %*\r\nexit /b {exit_code}\r\n', encoding='utf-8')

    else:
        script = root / 'bin' / 'java'
        script.write_text(f'#!/bin/sh\necho "$@"\nexit {exit_code}\n', encoding='utf-8')
        script.chmod(0o755)

    return root


def write_project(
    directory: Path,
    jars: Sequence[tuple[str, bytes]],
    *,
    java_version: str = '>=27',
    declaration_suffix: str = '',
    local: Sequence[str] = (),
) -> None:
    """Write ``jgo.toml``, ``java.lock.toml`` and a directory repository that holds the jars.

    Args:
        directory: The folder to write to.
        jars: Maven-layout path and content of each locked jar.
        java_version: The declaration's Java range.
        declaration_suffix: Appended to the declaration after the lock was written for it.
        local: The declaration's ``[local]`` paths.

    """
    repository = directory / 'repo'
    artifacts = []
    for path, content in jars:
        (repository / path).parent.mkdir(parents=True, exist_ok=True)
        (repository / path).write_bytes(content)
        artifacts.append(
            f'[[artifact]]\ncoordinate = "g:a:1"\nrepository = "r"\npath = "{path}"\n'
            f'sha256 = "{hashlib.sha256(content).hexdigest()}"\nsize = {len(content)}\n'
        )

    declaration = (
        f'[java]\nversion = "{java_version}"\n\n[repositories]\nr = "{repository.as_posix()}"\n\n'
        '[entrypoints]\nmain = "demo.Main"\n'
    )
    if local:
        declaration += '\n[local]\npaths = [' + ', '.join(f'"{path}"' for path in local) + ']\n'

    (directory / 'jgo.toml').write_bytes((declaration + declaration_suffix).encode())
    spec = hashlib.sha256(declaration.encode()).hexdigest()
    (directory / 'java.lock.toml').write_text(
        f'lock-version = 1\nspec-sha256 = "{spec}"\n[java]\nrequires = "{java_version}"\n' + ''.join(artifacts), encoding='utf-8'
    )


def settings_for(directory: Path, java_home: Path | None = None, *, cache: str = 'cache') -> Settings:
    """Make settings with a cache below the folder.

    Returns:
        The settings.

    """
    return Settings.model_validate({'cache': directory / cache, 'java_home': java_home, 'http_retries': 0})


def test_package_exports() -> None:
    """The names of the contract are importable from the package."""
    import emupy

    assert emupy.JavaProject is JavaProject
    assert emupy.find_java is find_java
    assert emupy.JavaInstall is JavaInstall
    assert emupy.Settings is Settings


def test_classpath_fetches_in_lock_order(tmp_path: Path) -> None:
    """The classpath lists the locked jars in lock order, after fetching them into the cache."""
    write_project(tmp_path, [('x/b/1/b-1.jar', b'second'), ('x/a/1/a-1.jar', b'first')])
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    classpath = project.classpath()

    assert [path.read_bytes() for path in classpath] == [b'second', b'first']
    assert all(project.settings.cache in path.parents for path in classpath)


def test_local_paths_come_first_relative_to_the_declaration(tmp_path: Path) -> None:
    """``[local]`` paths are resolved in the declaration's folder, in declaration order, before the locked jars."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'locked')], local=['build/classes', 'build/extra/*.jar'])
    (tmp_path / 'build' / 'classes').mkdir(parents=True)
    (tmp_path / 'build' / 'extra').mkdir()
    (tmp_path / 'build' / 'extra' / 'b.jar').write_bytes(b'b')
    (tmp_path / 'build' / 'extra' / 'a.jar').write_bytes(b'a')
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    classpath = project.classpath()

    build = tmp_path / 'build'
    assert classpath[:3] == (build / 'classes', build / 'extra' / 'a.jar', build / 'extra' / 'b.jar')
    assert classpath[3].read_bytes() == b'locked'
    assert project.local_classpath() == classpath[:3]


def test_local_path_that_matches_nothing(tmp_path: Path) -> None:
    """A pattern without a match is an error that says to build first, and nothing is fetched."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'locked')], local=['build/classes'])
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    with pytest.raises(LocalArtifactMissing, match='build it first'):
        project.classpath()

    assert not project.settings.cache.exists()


def test_local_paths_need_a_folder(tmp_path: Path) -> None:
    """A project that was not read from a folder cannot resolve ``[local]`` paths."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'locked')], local=['build/classes'])
    folder_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))
    project = JavaProject(folder_project.declaration, folder_project.lock, folder_project.settings)

    with pytest.raises(LockError, match='folder'):
        project.classpath()


def test_without_local_paths_the_classpath_is_the_lock_only(tmp_path: Path) -> None:
    """A declaration without ``[local]`` has no local classpath, even for a project without a folder."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'locked')])
    folder_project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))
    project = JavaProject(folder_project.declaration, folder_project.lock, folder_project.settings)

    assert project.local_classpath() == ()
    assert len(project.classpath()) == 1


def test_stale_lock(tmp_path: Path) -> None:
    """A declaration that changed after the lock was written is rejected before anything is fetched."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'jar')], declaration_suffix='\n# edited\n')
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    with pytest.raises(LockStale):
        project.classpath()

    assert not project.settings.cache.exists()


def test_from_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The declaration and lock of an installed package are found by package name."""
    package = tmp_path / 'site' / 'emupy_demo_package'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('', encoding='utf-8')
    write_project(package, [('x/a/1/a-1.jar', b'jar')])
    monkeypatch.syspath_prepend(tmp_path / 'site')

    project = JavaProject.from_package('emupy_demo_package', settings=settings_for(tmp_path))

    assert project.declaration.entrypoints == {'main': 'demo.Main'}
    assert [path.read_bytes() for path in project.classpath()] == [b'jar']


def test_from_package_missing(tmp_path: Path) -> None:
    """A package that does not exist, or lacks the files, raises LockError."""
    with pytest.raises(LockError, match='no_such_emupy_package'):
        JavaProject.from_package('no_such_emupy_package', settings=settings_for(tmp_path))

    with pytest.raises(LockError, match='emupy'):
        JavaProject.from_package('emupy', settings=settings_for(tmp_path))


def test_from_directory_missing(tmp_path: Path) -> None:
    """A folder without the files raises LockError."""
    with pytest.raises(LockError, match='Cannot read'):
        JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))


def test_argfile_content_and_reuse(tmp_path: Path) -> None:
    """The argfile holds one quoted, escaped ``-cp`` option, is named by its content and is not written twice."""
    classpath = [tmp_path / 'one two' / 'a.jar', tmp_path / 'b.jar']

    path = write_argfile(tmp_path / 'cache', classpath)
    modified = path.stat().st_mtime_ns
    again = write_argfile(tmp_path / 'cache', classpath)

    assert again == path
    assert path.stat().st_mtime_ns == modified
    assert path.read_text(encoding='utf-8') == argfile_text(classpath)
    assert path.parent == tmp_path / 'cache' / 'argfiles'
    assert path.name == f'{hashlib.sha256(path.read_bytes()).hexdigest()}.args'
    assert not list(path.parent.glob('*.part'))
    expected = os.pathsep.join(str(item).replace('\\', '\\\\') for item in classpath)
    assert path.read_text(encoding='utf-8') == f'-cp "{expected}"\n'


def test_argfile_escapes_quotes() -> None:
    """A double quote in a path is escaped, so it cannot end the quoted list."""
    assert argfile_text([Path('a"b.jar')]) == '-cp "a\\"b.jar"\n'


def test_command_line(tmp_path: Path) -> None:
    """The command is: java, JVM options, ``@argfile``, main class, program arguments."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'jar')])
    jdk = fake_jdk(tmp_path / 'jdk')
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, jdk))

    result = project.run_java('demo.Other', 'one', 'two', jvm_args=['-Xmx1g'], capture_output=True)

    tokens = result.stdout.split()
    assert tokens[0] == '-Xmx1g'
    assert tokens[1].startswith('@')
    assert Path(tokens[1][1:]).read_text(encoding='utf-8') == argfile_text(project.classpath())
    assert tokens[2:] == ['demo.Other', 'one', 'two']


def test_entrypoint_name_is_resolved(tmp_path: Path) -> None:
    """A name from the declaration's entry points is replaced by its main class."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'jar')])
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk')))

    assert project.run_java('main', capture_output=True).stdout.split()[-1] == 'demo.Main'


def test_given_java_is_used(tmp_path: Path) -> None:
    """A java passed in is used, and none is searched for."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'jar')])
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, None))
    install = find_java(settings=settings_for(tmp_path, fake_jdk(tmp_path / 'jdk', release='99.0.0')), environ={})

    assert project.run_java('main', java=install, capture_output=True).stdout.split()[-1] == 'demo.Main'


def test_check_raises_for_a_failing_process(tmp_path: Path) -> None:
    """A failing process is an exit code, or with ``check`` a CalledProcessError."""
    write_project(tmp_path, [('x/a/1/a-1.jar', b'jar')])
    jdk = fake_jdk(tmp_path / 'jdk', exit_code=3)
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, jdk))

    assert project.run_java('main', capture_output=True).returncode == 3
    with pytest.raises(subprocess.CalledProcessError):
        project.run_java('main', check=True, capture_output=True)


def test_java_requirement_is_narrowed(tmp_path: Path) -> None:
    """A caller's range narrows the declaration's, it does not replace it."""
    write_project(tmp_path, [], java_version='>=21')
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))

    assert project.java_requirement() == '>=21'
    assert project.java_requirement('>=25') == '>=25'
    assert project.java_requirement('17-24') == '21-24'
    assert project.java_requirement('22') == '22'
    with pytest.raises(ValueError, match='No Java release'):
        project.java_requirement('1-20')


def test_java_uses_the_declared_range(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``java()`` finds an installation in the declared range and reports one outside it, with no other Java around."""
    monkeypatch.delenv('JAVA_HOME', raising=False)
    monkeypatch.setenv('PATH', '')
    write_project(tmp_path, [], java_version='>=25')
    old = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'old', release='21.0.1')))
    new = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, fake_jdk(tmp_path / 'new', release='26.0.1')))

    assert new.java().version == '26.0.1'
    assert new.java('26').version == '26.0.1'
    with pytest.raises(JavaVersionError):
        old.java()

    with pytest.raises(JavaVersionError):
        new.java('27-28')


def test_range_without_declared_version(tmp_path: Path) -> None:
    """Without a declared range the caller's range is used as it is, and without either there is none."""
    lock = Lock.parse(f'lock-version = 1\nspec-sha256 = "{"0" * 64}"\n'.encode())
    project = JavaProject(Declaration.parse(b''), lock, settings_for(tmp_path))

    assert project.java_requirement() is None
    assert project.java_requirement('26') == '26'


def real_java_with_javac() -> tuple[JavaInstall, str]:
    """Find a Java 27 or newer that has a compiler, or skip the test with the reason.

    Returns:
        The installation and the path of its ``javac``.

    """
    try:
        install = find_java('>=27')

    except (JavaNotFound, JavaVersionError) as error:
        pytest.skip(f'No Java 27 or newer on this machine: {error}')

    if (javac := shutil.which('javac', path=str(install.executable.parent))) is None:
        pytest.skip(f'No javac next to {install.executable}')

    return install, javac


def compile_jars(directory: Path, javac: str) -> tuple[bytes, bytes]:
    """Compile the demo classes and pack each into a jar.

    Returns:
        The bytes of the jar with ``demo.Main`` and the jar with ``demo.Lib``.

    """
    sources = directory / 'src'
    sources.mkdir()
    (sources / 'Lib.java').write_text(LIB_SOURCE, encoding='utf-8')
    (sources / 'Main.java').write_text(MAIN_SOURCE, encoding='utf-8')
    subprocess.run([javac, '-d', str(directory / 'lib'), str(sources / 'Lib.java')], check=True)
    subprocess.run([javac, '-cp', str(directory / 'lib'), '-d', str(directory / 'main'), str(sources / 'Main.java')], check=True)
    jars = []
    for name, class_file in (('main', 'Main'), ('lib', 'Lib')):
        jar = directory / f'{name}.jar'
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.write(directory / name / 'demo' / f'{class_file}.class', f'demo/{class_file}.class')

        jars.append(jar.read_bytes())

    return jars[0], jars[1]


def test_real_java_runs_the_locked_classpath(tmp_path: Path) -> None:
    """Two jars are fetched from a directory repository and run by a real JVM through an argfile in a path with a space."""
    _, javac = real_java_with_javac()
    main_jar, lib_jar = compile_jars(tmp_path, javac)
    write_project(tmp_path, [('demo/main/1/main-1.jar', main_jar), ('demo/lib/1/lib-1.jar', lib_jar)])
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path, cache='a cache'))

    result = project.run_java('main', 'world', capture_output=True, check=True)

    assert result.stdout.strip() == 'hello world'
    assert ' ' in str(project.settings.cache)


def test_real_java_with_a_classpath_longer_than_a_windows_command_line(tmp_path: Path) -> None:
    """A classpath of over 32,767 characters runs, because it is in the argfile and not on the command line."""
    _, javac = real_java_with_javac()
    main_jar, lib_jar = compile_jars(tmp_path, javac)
    jars = [('demo/main/1/main-1.jar', main_jar)] + [(f'demo/lib/{number}/lib-{number}.jar', lib_jar) for number in range(600)]
    write_project(tmp_path, jars)
    project = JavaProject.from_directory(tmp_path, settings=settings_for(tmp_path))
    length = len(os.pathsep.join(str(path) for path in project.classpath()))
    assert length > 32767

    result = project.run_java('main', 'classpath-length', capture_output=True, check=True)

    assert int(result.stdout) == length
