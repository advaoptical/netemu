"""A Java project: a declaration and its lock, from which a classpath is fetched and Java processes are run."""

import glob
import hashlib
import os
import subprocess
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Literal, Self

from .errors import FetchError, LocalArtifactMissing, LockError
from .fetch import fetch_all
from .java import JavaInstall, VersionRange, find_java
from .jep import BOOT_SCRIPT, jep_environment, jep_info
from .lock import Declaration, Lock
from .settings import Settings

__all__ = ('JavaProject', 'write_argfile')

DECLARATION_FILE = 'jgo.toml'
"""The default name of the declaration file."""

LOCK_FILE = 'java.lock.toml'
"""The default name of the lock file."""


def argfile_text(classpath: Sequence[Path]) -> str:
    """Write a classpath as the content of a JDK ``@argfile``, where paths are quoted and backslash and double quote escape.

    Returns:
        The content: one ``-cp`` option.

    """
    paths = os.pathsep.join(str(path) for path in classpath)
    return '-cp "' + paths.replace('\\', '\\\\').replace('"', '\\"') + '"\n'


def write_argfile(cache: Path, classpath: Sequence[Path]) -> Path:
    """Write a classpath into an ``@argfile`` of the cache, named after its content, unless it is there already.

    Returns:
        The path of the file, to be given to ``java`` as ``@<path>``.

    Raises:
        FetchError: If the file cannot be written.

    """
    data = argfile_text(classpath).encode('utf-8')
    path = cache / 'argfiles' / f'{hashlib.sha256(data).hexdigest()}.args'
    if path.is_file() and path.read_bytes() == data:
        return path

    part = path.with_name(f'{path.name}.{os.getpid()}.part')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data)
        os.replace(part, path)

    except OSError as error:
        raise FetchError(f'Cannot write {path}: {error}') from error

    finally:
        part.unlink(missing_ok=True)

    return path


class JavaProject:
    """A declaration and its lock, with the settings that say where to fetch from and which Java to use."""

    def __init__(self, declaration: Declaration, lock: Lock, settings: Settings | None = None, base: Path | None = None) -> None:
        """Remember the files' content; the settings default to ``Settings()``.

        ``base`` is the folder of the declaration file, which the declaration's ``[local]`` paths are relative to.
        """
        self.declaration = declaration
        self.lock = lock
        self.settings = settings or Settings()
        self.base = base

    @classmethod
    def from_package(
        cls,
        package: str,
        declaration: str = DECLARATION_FILE,
        lock: str = LOCK_FILE,
        *,
        settings: Settings | None = None,
    ) -> Self:
        """Read the declaration and the lock that an installed package ships.

        Returns:
            The project.

        Raises:
            LockError: If the package or one of the files is missing, or a file is invalid.

        """
        try:
            root = resources.files(package)
            declaration_data = (root / declaration).read_bytes()
            lock_data = (root / lock).read_bytes()

        except (ModuleNotFoundError, OSError) as error:
            raise LockError(f'Cannot read {declaration} and {lock} of package {package!r}: {error}') from error

        return cls(
            Declaration.parse(declaration_data, f'{package}/{declaration}'), Lock.parse(lock_data, f'{package}/{lock}'), settings
        )

    @classmethod
    def from_directory(
        cls,
        directory: Path,
        declaration: str = DECLARATION_FILE,
        lock: str = LOCK_FILE,
        *,
        settings: Settings | None = None,
    ) -> Self:
        """Read the declaration and the lock from a folder, e.g. a development checkout.

        A missing or invalid file raises :class:`~emupy.errors.LockError`.

        Returns:
            The project.

        """
        return cls(Declaration.load(directory / declaration), Lock.load(directory / lock), settings, directory)

    def java_requirement(self, requires: str | None = None, /) -> str | None:
        """Combine the Java range of the declaration with a narrower one of the caller.

        An invalid range, or ranges that share no release, raise :class:`ValueError`.

        Returns:
            The range both allow, or ``None`` if neither gives one.

        """
        declared = self.declaration.java.version
        if requires is None:
            return declared

        if declared is None:
            return str(VersionRange.parse(requires))

        return str(VersionRange.parse(declared).intersect(VersionRange.parse(requires)))

    def java(self, requires: str | None = None) -> JavaInstall:
        """Find a Java installation for the project.

        Args:
            requires: A range that narrows the declaration's, e.g. ``'25-27'``.

        Returns:
            The installation.

        """
        return find_java(self.java_requirement(requires), settings=self.settings)

    def local_classpath(self) -> tuple[Path, ...]:
        """Find the files and folders that the declaration's ``[local]`` paths match.

        A pattern matches in the order of its sorted matches. Each pattern must match something, since a local build
        that is not there yet would otherwise be missing from the classpath without a trace.

        Returns:
            The paths, in the order of the declaration; none if it has no ``[local]`` paths.

        Raises:
            LockError: If the declaration has ``[local]`` paths and the project has no folder to resolve them in.
            LocalArtifactMissing: If a pattern matches nothing.

        """
        patterns = self.declaration.local.paths
        if not patterns:
            return ()

        if self.base is None:
            raise LockError('The declaration has [local] paths, so the project must be read from a folder')

        found: list[Path] = []
        for pattern in patterns:
            matches = sorted(glob.glob(pattern, root_dir=self.base, recursive=True))
            if not matches:
                raise LocalArtifactMissing(f'No local path matches {pattern!r} in {self.base}: build it first')

            found.extend(self.base / match for match in matches)

        return tuple(found)

    def classpath(self) -> tuple[Path, ...]:
        """Fetch the locked jars that are not in the cache yet, after checking that the lock fits the declaration.

        Returns:
            The local paths of the declaration, then the paths of all locked jars in the order of the lock.

        """
        self.lock.check(self.declaration)
        local = self.local_classpath()
        return (*local, *fetch_all(self.lock.artifacts, self.declaration.repositories, self.settings))

    def run_java(
        self,
        main: str,
        *args: str,
        jvm_args: Sequence[str] = (),
        java: JavaInstall | None = None,
        check: bool = False,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture_output: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a main class with the locked jars as its classpath.

        The classpath goes through an ``@argfile`` in the cache, because a command line of many jars can exceed what the
        operating system allows.

        Args:
            main: A main class, or the name of an entry point of the declaration.
            args: The program arguments, passed on unchanged.
            jvm_args: Options for the JVM, put before the classpath.
            java: The installation to run; found with :meth:`java` if omitted.
            check: Raise :class:`subprocess.CalledProcessError` if the process fails.
            cwd: The working directory of the process.
            env: The environment of the process; the current one if omitted.
            capture_output: Capture standard output and error as text.
            timeout: Seconds after which the process is killed.

        Returns:
            The finished process.

        """
        install = java or self.java()
        argfile = write_argfile(self.settings.cache, self.classpath())
        command = [
            str(install.executable),
            *jvm_args,
            f'@{argfile}',
            self.declaration.entrypoints.get(main, main),
            *args,
        ]
        return subprocess.run(command, cwd=cwd, env=env, capture_output=capture_output, text=True, timeout=timeout, check=check)

    def run_jep(
        self,
        script: Path | str,
        *args: str,
        jvm_args: Sequence[str] = (),
        java: JavaInstall | None = None,
        check: bool = False,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture_output: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a Python script inside a JVM with JEP, the locked jars and the jar of the ``jep`` package as its classpath.

        The ``jep`` package must be installed in the running Python, which is also the Python that the JVM embeds. Its
        jar and native library are used, so they always match. The script runs as ``__main__``, with ``sys.argv`` as
        given, and its output is flushed when it ends.

        Args:
            script: The path of the script, relative to ``cwd`` if that is given.
            args: The arguments of the script, passed on unchanged.
            jvm_args: Options for the JVM, put after the ones that JEP needs.
            java: The installation to run; found with :meth:`java` if omitted.
            check: Raise :class:`subprocess.CalledProcessError` if the process fails.
            cwd: The working directory of the process.
            env: The environment to extend with what the embedded Python needs; the current one if omitted.
            capture_output: Capture standard output and error as text.
            timeout: Seconds after which the process is killed.

        Returns:
            The finished process.

        """
        command = self.jep_command('script', str(script), args, jvm_args, java)
        return subprocess.run(
            command, cwd=cwd, env=jep_environment(env), capture_output=capture_output, text=True, timeout=timeout, check=check
        )

    def run_jep_module(
        self,
        module: str,
        *args: str,
        jvm_args: Sequence[str] = (),
        java: JavaInstall | None = None,
        check: bool = False,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture_output: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a Python module as ``__main__`` inside a JVM with JEP, like ``python -m``, e.g. ``code`` or ``IPython``.

        Everything else is as in :meth:`run_jep`; the module must be importable by the running Python.

        Args:
            module: The module name.
            args: The arguments of the module, passed on unchanged.
            jvm_args: Options for the JVM, put after the ones that JEP needs.
            java: The installation to run; found with :meth:`java` if omitted.
            check: Raise :class:`subprocess.CalledProcessError` if the process fails.
            cwd: The working directory of the process.
            env: The environment to extend with what the embedded Python needs; the current one if omitted.
            capture_output: Capture standard output and error as text.
            timeout: Seconds after which the process is killed.

        Returns:
            The finished process.

        """
        command = self.jep_command('module', module, args, jvm_args, java)
        return subprocess.run(
            command, cwd=cwd, env=jep_environment(env), capture_output=capture_output, text=True, timeout=timeout, check=check
        )

    def jep_command(
        self,
        mode: Literal['script', 'module'],
        target: str,
        args: Sequence[str] = (),
        jvm_args: Sequence[str] = (),
        java: JavaInstall | None = None,
    ) -> list[str]:
        """Build the command that runs a script or module inside a JVM with JEP; fetches what the classpath needs.

        Args:
            mode: Whether ``target`` is the path of a script or the name of a module.
            target: The script or module.
            args: The arguments of the script or module.
            jvm_args: Options for the JVM, put after the ones that JEP needs.
            java: The installation to run; found with :meth:`java` if omitted.

        Returns:
            The command.

        """
        info = jep_info()
        install = java or self.java()
        argfile = write_argfile(self.settings.cache, (info.jar, *self.classpath()))
        return [
            str(install.executable),
            '--enable-native-access=ALL-UNNAMED',
            f'-Djava.library.path={info.directory}',
            *jvm_args,
            f'@{argfile}',
            'jep.Run',
            BOOT_SCRIPT.as_posix(),
            mode,
            target,
            *args,
        ]
