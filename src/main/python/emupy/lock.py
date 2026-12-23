"""The declaration file (jgo.toml) and the lock file (java.lock.toml)."""

import hashlib
import tomllib
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator

from .errors import LockError, LockStale

__all__ = (
    'CENTRAL_REPOSITORY',
    'CENTRAL_URL',
    'LOCAL_REPOSITORY',
    'Artifact',
    'Declaration',
    'DependenciesSection',
    'JavaSection',
    'LocalSection',
    'Lock',
    'LockJavaSection',
    'MavenGroup',
    'Sha256',
)

LOCAL_REPOSITORY = 'local'
"""Repository id of artifacts that exist only in a developer's local Maven repository."""

CENTRAL_REPOSITORY = 'central'
"""Repository id of Maven Central, which a declaration need not list: it is tried after the declared repositories."""

CENTRAL_URL = 'https://repo.maven.apache.org/maven2'
"""The base URL of Maven Central, used unless the declaration lists a repository ``central`` or a setting overrides it."""

Sha256 = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
"""A lower-case hex sha256 digest."""

MavenGroup = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$')]
"""A Maven group id such as ``com.example``."""


def parse_model[Model: BaseModel](model: type[Model], data: bytes, source: str, **computed: object) -> Model:
    """Parse TOML bytes into a model; ``computed`` values are added to (and override) the file's own keys.

    Returns:
        The validated model.

    Raises:
        LockError: If the bytes are not valid UTF-8 TOML or do not fit the model.

    """
    try:
        return model.model_validate(tomllib.loads(data.decode('utf-8')) | computed)

    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise LockError(f'{source}: {error}') from error


def read_file(path: Path, what: str) -> bytes:
    """Read a file's bytes, turning I/O errors into :class:`~emupy.errors.LockError`.

    Returns:
        The file's bytes.

    Raises:
        LockError: If the file cannot be read.

    """
    try:
        return path.read_bytes()

    except OSError as error:
        raise LockError(f'Cannot read {what} {path}: {error}') from error


class JavaSection(BaseModel):
    """The ``[java]`` table of the declaration file."""

    version: str | None = None
    """The required Java version range, e.g. ``'>=27'``."""


class DependenciesSection(BaseModel):
    """The ``[dependencies]`` table of the declaration file."""

    coordinates: tuple[str, ...] = ()
    """The declared Maven coordinates."""


class LocalSection(BaseModel):
    """The ``[local]`` table of the declaration file: files and folders that are put on the classpath without being locked."""

    paths: tuple[str, ...] = ()
    """Paths relative to the declaration file's folder, or absolute; ``*`` and ``**`` patterns are allowed."""


class Declaration(BaseModel):
    """The parsed declaration file: what to resolve, where from, and which entry points exist.

    Keys of the file that the package does not use (it is jgo's own format) are ignored.
    """

    model_config = ConfigDict(frozen=True, extra='ignore')

    sha256: Sha256
    """The sha256 of the declaration file's bytes, with CRLF line endings read as LF."""

    java: JavaSection = JavaSection()
    repositories: dict[str, str] = {}
    """Repository id to base URL, in order of preference."""

    groups: dict[str, tuple[MavenGroup, ...]] = {}
    """Repository id to the Maven groups, with their subgroups, that only this repository serves and no other is asked for."""

    dependencies: DependenciesSection = DependenciesSection()
    local: LocalSection = LocalSection()
    entrypoints: dict[str, str] = {}
    """Entry point name to main class."""

    @model_validator(mode='after')
    def check_groups(self) -> Self:
        """Reject groups of an unknown repository, and a group that two repositories claim.

        Returns:
            The declaration itself.

        Raises:
            ValueError: If a repository id is neither declared nor Maven Central, or a group is listed twice.

        """
        if unknown := self.groups.keys() - self.repositories.keys() - {CENTRAL_REPOSITORY}:
            raise ValueError(f'groups name repositories that are not declared: {sorted(unknown)}')

        claimed: dict[str, str] = {}
        for repository_id, groups in self.groups.items():
            for group in groups:
                if (other := claimed.setdefault(group, repository_id)) != repository_id:
                    raise ValueError(f'group {group!r} is claimed by the repositories {other!r} and {repository_id!r}')

        return self

    @classmethod
    def parse(cls, data: bytes, source: str = 'declaration') -> Self:
        """Parse the bytes of a declaration file.

        The sha256 ignores the difference between CRLF and LF line endings, so a checkout with converted line
        endings keeps a committed lock valid.

        Returns:
            The declaration, carrying the sha256 of ``data`` with CRLF read as LF.

        """
        return parse_model(cls, data, source, sha256=hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest())

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read and parse a declaration file.

        Returns:
            The declaration, carrying the line-ending-independent sha256 of the file.

        """
        return cls.parse(read_file(path, 'declaration'), str(path))


class Artifact(BaseModel):
    """A locked jar: fully resolved coordinate, where to find it and what it must hash to."""

    model_config = ConfigDict(frozen=True, extra='forbid')

    coordinate: str
    repository: str
    """The id of a repository from the declaration, or :data:`LOCAL_REPOSITORY`."""

    path: str
    """The jar's path below the repository base, in Maven layout, with ``/`` separators."""

    sha256: Sha256
    size: StrictInt | None = Field(default=None, ge=0)
    scope: str = 'runtime'
    declared: str | None = None
    """The coordinate as declared, e.g. with ``-SNAPSHOT``; informational."""

    @field_validator('path')
    @classmethod
    def check_relative_maven_path(cls, path: str) -> str:
        """Reject empty, absolute, backslash-separated and parent-escaping paths.

        Returns:
            The unchanged path.

        Raises:
            ValueError: If the path is not a relative path with ``/`` separators and no ``..`` part.

        """
        if not path or '\\' in path or (pure_path := PurePosixPath(path)).is_absolute() or '..' in pure_path.parts:
            raise ValueError('must be relative, with "/" separators and no ".."')

        return path


class LockJavaSection(BaseModel):
    """The ``[java]`` table of the lock file."""

    requires: str | None = None
    """The Java version range the lock was written for."""


class Lock(BaseModel):
    """The parsed lock file."""

    model_config = ConfigDict(
        frozen=True, extra='forbid', alias_generator=lambda name: name.replace('_', '-'), populate_by_name=True
    )

    lock_version: Literal[1]
    spec_sha256: Sha256
    """The sha256 of the declaration file the lock was written for."""

    java: LockJavaSection = LockJavaSection()
    artifacts: tuple[Artifact, ...] = Field(default=(), alias='artifact')

    @classmethod
    def parse(cls, data: bytes, source: str = 'lock') -> Self:
        """Parse the bytes of a lock file.

        Returns:
            The lock.

        """
        return parse_model(cls, data, source)

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read and parse a lock file.

        Returns:
            The lock.

        """
        return cls.parse(read_file(path, 'lock'), str(path))

    def to_toml(self) -> bytes:
        """Write the lock file: the same content gives the same bytes, UTF-8 with LF line endings.

        Returns:
            The content of the lock file.

        """
        return tomli_w.dumps(self.model_dump(by_alias=True, exclude_none=True)).encode()

    def check(self, declaration: Declaration, /) -> None:
        """Check that the lock was written for exactly this declaration.

        Raises:
            LockStale: If the declaration's sha256 differs from the one recorded in the lock.

        """
        if self.spec_sha256 != declaration.sha256:
            raise LockStale(f'Lock was written for declaration {self.spec_sha256}, but the declaration is {declaration.sha256}')
