"""Resolving a declaration into jars with Gradle: a generated build is run once and its JSON result lists what was resolved."""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .env import ENV_PREFIX
from .errors import ResolveError
from .lock import CENTRAL_REPOSITORY, CENTRAL_URL, Declaration
from .settings import Settings, normalize_id

__all__ = ('Resolved', 'Spec', 'SpecRepository', 'build_spec', 'repository_url', 'resolve')

BUILD_FILES = ('settings.gradle', 'build.gradle')
"""The files of the generated build, which are package data in the folder ``gradle_build``."""

TASK = 'emupyLock'
"""The task of the generated build that writes the result."""


class SpecRepository(BaseModel):
    """A repository of the generated build."""

    id: str
    url: str
    auth_env: str | None = None
    """The name of the environment variable that holds the header line ``Name: value``, if the repository needs one."""

    groups: tuple[str, ...] = ()
    """The Maven groups, with their subgroups, that only this repository serves."""


class Spec(BaseModel):
    """The input of the generated build."""

    repositories: tuple[SpecRepository, ...]
    dependencies: tuple[str, ...]
    output: Path
    """Where the build writes its result."""


class Resolved(BaseModel):
    """A jar that Gradle resolved, with the repository it came from."""

    model_config = ConfigDict(frozen=True, extra='forbid')

    group: str
    name: str
    version: str
    """The version as declared, e.g. ``0.4.1-SNAPSHOT``."""

    timestamp: Annotated[str, Field(pattern=r'^\d{8}\.\d{6}-\d+$')] | None = None
    """The ``yyyyMMdd.HHmmss-build`` of a unique SNAPSHOT, the part of its file name that replaces ``SNAPSHOT``."""

    classifier: str | None = None
    extension: str
    repository: str
    """The id of the repository, which is the name of the repository in the generated build."""

    file: Path
    """The file in Gradle's cache."""

    @model_validator(mode='after')
    def only_plain_jars(self) -> Self:
        """Reject what the lock cannot express: classifiers and packagings other than ``jar``.

        Returns:
            The artifact.

        Raises:
            ValueError: If the artifact is not a plain jar.

        """
        if self.classifier is not None or self.extension != 'jar':
            raise ValueError(
                f'{self.group}:{self.name}:{self.version} resolved to a {self.classifier or "plain"} .{self.extension} file; '
                'only plain jars can be locked'
            )

        return self

    @property
    def file_version(self) -> str:
        """The version as it appears in the file name: a unique SNAPSHOT's timestamp replaces ``SNAPSHOT``."""
        if self.timestamp is None:
            return self.version

        return f'{self.version.removesuffix("SNAPSHOT")}{self.timestamp}'

    @property
    def coordinate(self) -> str:
        """The fully resolved coordinate."""
        return f'{self.group}:{self.name}:{self.file_version}'

    @property
    def declared(self) -> str | None:
        """The coordinate as declared, if it differs from the resolved one."""
        return f'{self.group}:{self.name}:{self.version}' if self.timestamp is not None else None

    @property
    def path(self) -> str:
        """The jar's path below the repository base, in Maven layout."""
        return f'{self.group.replace(".", "/")}/{self.name}/{self.version}/{self.name}-{self.file_version}.jar'


class Resolution(BaseModel):
    """The result of the generated build."""

    artifacts: tuple[Resolved, ...]


def repository_url(base: str) -> str:
    """Turn the base of a repository into the URL that Gradle takes.

    Returns:
        The base itself for ``http`` and ``https``, else the ``file`` URL of the directory.

    """
    if urlsplit(base).scheme in {'http', 'https'}:
        return base

    return Path(base).resolve().as_uri()


def build_spec(declaration: Declaration, settings: Settings, output: Path) -> tuple[Spec, dict[str, str]]:
    """Describe what the generated build resolves, with repository overrides and credentials from the settings applied.

    Maven Central comes after the declared repositories unless the declaration lists a repository ``central``.

    Args:
        declaration: The declaration to resolve.
        settings: Where the repository overrides and the credentials come from.
        output: The file the build writes its result to.

    Returns:
        The spec, and the environment variables that hold the credentials the spec refers to.

    """
    bases = dict(declaration.repositories)
    bases.setdefault(CENTRAL_REPOSITORY, CENTRAL_URL)

    environment: dict[str, str] = {}
    repositories: list[SpecRepository] = []
    for repository_id, declared in bases.items():
        auth_env = None
        if (header := settings.auth_header(repository_id)) is not None:
            auth_env = f'{ENV_PREFIX}AUTH__{normalize_id(repository_id).upper()}'
            environment[auth_env] = header.get_secret_value()

        base = settings.repo_override(repository_id) or declared
        groups = declaration.groups.get(repository_id, ())
        repositories.append(SpecRepository(id=repository_id, url=repository_url(base), auth_env=auth_env, groups=groups))

    return Spec(repositories=tuple(repositories), dependencies=declaration.dependencies.coordinates, output=output), environment


def resolve(declaration: Declaration, settings: Settings, *, environ: Mapping[str, str] = os.environ) -> tuple[Resolved, ...]:
    """Resolve the declared dependencies, and all they need, with Gradle.

    Args:
        declaration: The declaration to resolve.
        settings: The Gradle command, the Java home that runs it, repository overrides and credentials.
        environ: The environment Gradle runs in.

    Returns:
        The jars in the order of Gradle's resolution, which is the order of the classpath.

    Raises:
        ResolveError: If Gradle is not found or fails, or its result is unusable.

    """
    gradle = shutil.which(settings.gradle)
    if gradle is None:
        raise ResolveError(f'Gradle command {settings.gradle!r} not found: set {ENV_PREFIX}GRADLE to Gradle or a gradlew wrapper')

    with tempfile.TemporaryDirectory(prefix='emupy-lock-') as folder:
        directory = Path(folder)
        source = resources.files() / 'gradle_build'
        for name in BUILD_FILES:
            (directory / name).write_bytes((source / name).read_bytes())

        output = directory / 'result.json'
        spec, credentials = build_spec(declaration, settings, output)
        (directory / 'spec.json').write_text(spec.model_dump_json(indent=2), encoding='utf-8')

        env = {**environ, **credentials}
        if settings.java_home is not None:
            env['JAVA_HOME'] = str(settings.java_home)

        command = [
            gradle,
            '-p',
            str(directory),
            TASK,
            f'-PemupySpec={directory / "spec.json"}',
            '--no-daemon',
            '--no-configuration-cache',
            '--console=plain',
            '--quiet',
        ]
        try:
            completed = subprocess.run(command, env=env, capture_output=True, text=True, check=False)

        except OSError as error:
            raise ResolveError(f'Cannot run {gradle}: {error}') from error

        if completed.returncode != 0:
            message = completed.stderr.strip() or completed.stdout.strip()
            raise ResolveError(f'Gradle exited with {completed.returncode}:\n{message}')

        try:
            return Resolution.model_validate_json(output.read_bytes()).artifacts

        except (OSError, ValidationError) as error:
            raise ResolveError(f'Unusable result of Gradle: {error}') from error
