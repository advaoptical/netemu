"""Producing the lock of a declaration: resolve with Gradle, hash the files, prove the result by fetching, write the lock file."""

import hashlib
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .errors import LockError, ResolveError
from .fetch import fetch_all
from .gradle import Resolved, resolve
from .lock import Artifact, Declaration, Lock, LockJavaSection
from .project import DECLARATION_FILE, LOCK_FILE
from .settings import Settings

__all__ = ('build_lock', 'check_lock', 'produce_lock', 'verify_lock')


def hash_file(path: Path) -> tuple[str, int]:
    """Hash a file.

    Returns:
        The sha256 and the size in bytes.

    Raises:
        ResolveError: If the file cannot be read.

    """
    try:
        with path.open('rb') as file:
            return hashlib.file_digest(file, 'sha256').hexdigest(), path.stat().st_size

    except OSError as error:
        raise ResolveError(f'Cannot read the resolved file {path}: {error}') from error


def build_lock(declaration: Declaration, resolved: Sequence[Resolved]) -> Lock:
    """Make the lock of a declaration from the jars that were resolved for it.

    Returns:
        The lock, with the artifacts in the order given.

    """
    artifacts = []
    for item in resolved:
        sha256, size = hash_file(item.file)
        artifacts.append(
            Artifact(
                coordinate=item.coordinate,
                repository=item.repository,
                path=item.path,
                sha256=sha256,
                size=size,
                declared=item.declared,
            )
        )

    return Lock(
        lock_version=1,
        spec_sha256=declaration.sha256,
        java=LockJavaSection(requires=declaration.java.version),
        artifacts=tuple(artifacts),
    )


def verify_lock(declaration: Declaration, lock: Lock, settings: Settings) -> None:
    """Prove that a lock can be used, by fetching all its artifacts into an empty cache with the same code a consumer uses.

    A lock that was written for another declaration raises :class:`~emupy.errors.LockStale`.
    """
    lock.check(declaration)
    with tempfile.TemporaryDirectory(prefix='emupy-verify-') as cache:
        fetch_all(lock.artifacts, declaration.repositories, settings.model_copy(update={'cache': Path(cache)}))


def write_file(path: Path, data: bytes) -> None:
    """Write a file so that it is either the old or the new content.

    Raises:
        LockError: If the file cannot be written.

    """
    part = path.with_name(f'{path.name}.{os.getpid()}.part')
    try:
        part.write_bytes(data)
        os.replace(part, path)

    except OSError as error:
        raise LockError(f'Cannot write {path}: {error}') from error

    finally:
        part.unlink(missing_ok=True)


def produce_lock(
    directory: Path,
    declaration: str = DECLARATION_FILE,
    lock: str = LOCK_FILE,
    *,
    settings: Settings | None = None,
    verify: bool = True,
) -> Lock:
    """Resolve the declaration in a folder and write the lock file next to it.

    Nothing is written if resolving or, unless switched off, verifying fails.

    Args:
        directory: The folder of the declaration and the lock.
        declaration: The name of the declaration file.
        lock: The name of the lock file.
        settings: The settings; ``Settings()`` if omitted.
        verify: Fetch every locked artifact into an empty cache before writing, to prove that the lock works for a consumer.

    Returns:
        The lock that was written.

    Raises:
        ResolveError: If the declaration lists no dependencies.

    """
    settings = settings or Settings()
    parsed = Declaration.load(directory / declaration)
    if not parsed.dependencies.coordinates:
        raise ResolveError(f'{directory / declaration} lists no dependencies')

    result = build_lock(parsed, resolve(parsed, settings))
    if verify:
        verify_lock(parsed, result, settings)

    write_file(directory / lock, result.to_toml())
    return result


def check_lock(
    directory: Path, declaration: str = DECLARATION_FILE, lock: str = LOCK_FILE, *, settings: Settings | None = None
) -> Lock:
    """Check that the lock in a folder fits its declaration and can be fetched into an empty cache.

    Returns:
        The lock.

    """
    settings = settings or Settings()
    parsed = Declaration.load(directory / declaration)
    result = Lock.load(directory / lock)
    verify_lock(parsed, result, settings)
    return result
