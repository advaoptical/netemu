"""What a JVM needs to run a Python script with JEP (Java Embedded Python): the jar, the native library and the environment."""

import ctypes
import os
import sys
from collections.abc import Mapping, Sequence
from importlib import util
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from .errors import JepNotFound

__all__ = ('BOOT_SCRIPT', 'JepInfo', 'jep_environment', 'jep_info', 'python_dll_directory')

BOOT_SCRIPT = Path(__file__).with_name('jep_boot.py')
"""The script that ``jep.Run`` runs first, and that runs the user's script."""

WINDOWS_FOLDERS = ('bin', 'DLLs', 'Library/bin', 'Library/usr/bin', 'Scripts')
"""Folders of a Python prefix that hold the DLLs the native JEP library depends on, on Windows."""


class JepInfo(BaseModel):
    """The installed ``jep`` package: its version, the jar that matches its native library, and the folder of both."""

    model_config = ConfigDict(frozen=True)

    version: str
    jar: Path
    directory: Path


def jep_info() -> JepInfo:
    """Find the ``jep`` package of the running Python, without importing it.

    The jar comes from the package and never from Maven, so jar and native library always match.

    Returns:
        The version, jar and folder.

    Raises:
        JepNotFound: If the package is not installed, or its jar is missing.

    """
    try:
        installed = version('jep')

    except PackageNotFoundError as error:
        raise JepNotFound(f'The jep package is not installed in {sys.executable}') from error

    spec = util.find_spec('jep')
    if spec is None or spec.origin is None:
        raise JepNotFound(f'The jep package is installed but cannot be found in {sys.executable}')

    directory = Path(spec.origin).resolve().parent
    jar = directory / f'jep-{installed}.jar'
    if not jar.is_file():
        raise JepNotFound(f'The jar of the jep package is missing: {jar}')

    return JepInfo(version=installed, jar=jar, directory=directory)


def python_dll_directory() -> Path:
    """Find the folder that the running Python loaded its DLL from; on other systems the base prefix.

    Returns:
        The folder.

    Raises:
        OSError: If Windows cannot tell where the DLL is.

    """
    if sys.platform != 'win32':
        return Path(sys.base_prefix)

    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetModuleFileNameW(ctypes.c_void_p(sys.dllhandle), buffer, len(buffer)):
        raise OSError(f'Cannot find the Python DLL: {ctypes.FormatError()}')

    return Path(buffer.value).parent


def jep_environment(
    base: Mapping[str, str] | None = None,
    *,
    prefix: Path | None = None,
    search_path: Sequence[str] | None = None,
    windows: bool = sys.platform == 'win32',
    dll_directory: Path | None = None,
) -> dict[str, str]:
    """Build the environment in which the JVM finds the Python that JEP embeds.

    ``PYTHONHOME`` and ``PYTHONPATH`` make the embedded interpreter the running one. On Windows, ``PATH`` also gets the
    folders of the Python prefix that hold the DLLs of the native JEP library.

    Args:
        base: The environment to extend; the current one if omitted.
        prefix: The Python prefix; that of the running Python if omitted.
        search_path: The module search path; that of the running Python if omitted.
        windows: Whether to extend ``PATH``.
        dll_directory: The folder of the Python DLL; where the running Python loaded it from if omitted.

    Returns:
        A new environment.

    """
    environment = dict(os.environ if base is None else base)
    root = prefix or Path(sys.prefix)
    environment['PYTHONHOME'] = str(root)
    environment['PYTHONPATH'] = os.pathsep.join(entry for entry in (sys.path if search_path is None else search_path) if entry)
    if not windows:
        return environment

    key = next((name for name in environment if name.upper() == 'PATH'), 'PATH')
    folders = [dll_directory or python_dll_directory(), root, *(root / name for name in WINDOWS_FOLDERS)]
    environment[key] = os.pathsep.join([*(str(folder) for folder in folders), environment.get(key, '')])
    return environment
