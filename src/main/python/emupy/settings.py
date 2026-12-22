"""Settings: arguments, environment variables, config file and defaults, in this order of precedence."""

import tomllib
from pathlib import Path
from typing import Any

from platformdirs import user_cache_dir, user_config_dir
from pydantic import Field, SecretStr, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from .env import ENV_PREFIX
from .errors import SettingsError
from .lock import CENTRAL_REPOSITORY
from .maven_settings import central_mirror, default_maven_settings

__all__ = ('ConfigFileSource', 'Settings', 'default_cache_dir', 'default_config_file', 'normalize_id')

CONFIG_FILE_FORBIDDEN = frozenset({'config', 'auth'})
"""Settings that the config file must not set: its own location and the credentials."""


def default_cache_dir() -> Path:
    """Find the per-user cache folder of the current platform.

    Returns:
        The folder, which may not exist yet.

    """
    return Path(user_cache_dir(__package__, appauthor=False))


def default_config_file() -> Path:
    """Find the per-user config file of the current platform.

    Returns:
        The path of the file, which may not exist.

    """
    return Path(user_config_dir(__package__, appauthor=False, roaming=True)) / 'config.toml'


def normalize_id(repository_id: str) -> str:
    """Normalize a repository id as environment variable names do: lower case, ``-`` equal to ``_``.

    Returns:
        The normalized id.

    """
    return repository_id.lower().replace('-', '_')


def normalize_keys[Value](mapping: dict[str, Value]) -> dict[str, Value]:
    """Normalize the repository ids that are the keys of a mapping.

    Returns:
        The mapping with normalized keys.

    Raises:
        ValueError: If two keys normalize to the same id.

    """
    normalized = {normalize_id(key): value for key, value in mapping.items()}
    if len(normalized) != len(mapping):
        raise ValueError(f'repository ids must differ after normalization: {sorted(mapping)}')

    return normalized


class ConfigFileSource(PydanticBaseSettingsSource):
    """Settings from the TOML config file: the one named by ``config``, else the default one if it exists."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        """Not used: the whole file is read at once.

        Returns:
            No value.

        """
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        """Read the config file.

        Returns:
            The file's settings, or none if there is no file.

        Raises:
            SettingsError: If the file named by ``config`` does not exist, or a file is not valid TOML
                or sets a setting that must not come from a file.

        """
        explicit = self.current_state.get('config')
        path = default_config_file() if explicit is None else Path(explicit)
        if not path.is_file():
            if explicit is not None:
                raise SettingsError(f'Config file {path} does not exist')

            return {}

        try:
            data = tomllib.loads(path.read_text(encoding='utf-8'))

        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise SettingsError(f'Cannot read config file {path}: {error}') from error

        if forbidden := CONFIG_FILE_FORBIDDEN & data.keys():
            raise SettingsError(f'Config file {path} must not set {sorted(forbidden)}')

        return data


class Settings(BaseSettings):
    """The settings of the package.

    Precedence: arguments, environment variables (``EMUPY_<NAME>``), config file, defaults.
    """

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, env_nested_delimiter='__', env_ignore_empty=True, frozen=True, extra='forbid'
    )

    config: Path | None = None
    """The config file, in place of the default one. Not read from the config file itself."""

    cache: Path = Field(default_factory=default_cache_dir)
    """The folder of the artifact cache."""

    java_home: Path | None = None
    """The Java installation to use before ``JAVA_HOME`` and ``PATH``."""

    gradle: str = 'gradle'
    """The Gradle command that resolves a declaration into a lock: a name on ``PATH`` or a path, e.g. a ``gradlew`` wrapper."""

    http_timeout: float = Field(default=30.0, gt=0)
    """The timeout of each HTTP operation in seconds."""

    http_retries: int = Field(default=2, ge=0)
    """How often to retry a failed HTTP connection."""

    repo: dict[str, str] = {}
    """Repository id to base URL or directory (Maven layout), replacing the declaration's URL. Environment: ``EMUPY_REPO__ID``."""

    maven_settings: Path = Field(default_factory=default_maven_settings)
    """The Maven settings file whose mirror of Maven Central is used, unless ``repo`` has ``central``.

    Environment: ``EMUPY_MAVEN_SETTINGS``.
    """

    auth: dict[str, SecretStr] = {}
    """Repository id to an HTTP header line ``Name: value``. Environment only: ``EMUPY_AUTH__<ID>``."""

    @field_validator('repo', 'auth')
    @classmethod
    def normalize_repository_ids(cls, mapping: dict[str, Any]) -> dict[str, Any]:
        """Normalize the repository ids, because environment variable names cannot keep their case or ``-``.

        Returns:
            The mapping with normalized keys.

        """
        return normalize_keys(mapping)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Use arguments, environment variables and the config file, in this order.

        Returns:
            The sources, highest precedence first.

        """
        return init_settings, env_settings, ConfigFileSource(settings_cls)

    def repo_override(self, repository_id: str, /) -> str | None:
        """Look up the override of a repository's base: ``repo``, and for Maven Central also the Maven settings mirror.

        An invalid Maven settings file is a ``SettingsError``, but only when the lookup is for Maven Central.

        Returns:
            The base URL or directory, or ``None`` if the repository is not overridden.

        """
        normalized = normalize_id(repository_id)
        if (override := self.repo.get(normalized)) is not None:
            return override

        if normalized == CENTRAL_REPOSITORY:
            return central_mirror(self.maven_settings)

        return None

    def auth_header(self, repository_id: str, /) -> SecretStr | None:
        """Look up the credentials of a repository.

        Returns:
            The header line ``Name: value``, or ``None`` if there are none.

        """
        return self.auth.get(normalize_id(repository_id))
