"""Tests for the settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from emupy.errors import SettingsError
from emupy.settings import Settings, default_cache_dir, default_config_file, normalize_id


def write(path: Path, text: str) -> Path:
    """Write a UTF-8 file, creating its folder.

    Returns:
        The path.

    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def test_defaults() -> None:
    """Without any source the defaults apply."""
    result = Settings()

    assert result.cache == default_cache_dir()
    assert result.java_home is None
    assert result.config is None
    assert result.http_timeout == 30.0
    assert result.http_retries == 2
    assert not result.repo
    assert not result.auth


def test_platform_folders() -> None:
    """The platform folders are named after the package."""
    assert 'emupy' in default_cache_dir().parts
    assert default_config_file().name == 'config.toml'
    assert 'emupy' in default_config_file().parts


@pytest.mark.parametrize('flag', [False, True], ids=['no-flag', 'flag'])
@pytest.mark.parametrize('env', [False, True], ids=['no-env', 'env'])
@pytest.mark.parametrize('file', [False, True], ids=['no-file', 'file'])
def test_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: bool, env: bool, file: bool) -> None:
    """Arguments beat environment variables, which beat the config file, which beats the default."""
    config = write(tmp_path / 'config.toml', "cache = 'FILE'\n") if file else None
    if env:
        monkeypatch.setenv('EMUPY_CACHE', 'ENV')

    result = Settings(config=config, cache=Path('FLAG')) if flag else Settings(config=config)

    assert result.cache == Path('FLAG' if flag else 'ENV' if env else 'FILE' if file else default_cache_dir())


def test_config_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """EMUPY_CONFIG names the config file."""
    monkeypatch.setenv('EMUPY_CONFIG', str(write(tmp_path / 'other.toml', "java_home = '/jdk'\n")))

    assert Settings().java_home == Path('/jdk')


def test_default_config_file_is_used_if_present(isolated: Path) -> None:
    """The default config file is read when it exists."""
    write(isolated, 'http_retries = 5\n')

    assert Settings().http_retries == 5


def test_explicit_config_replaces_default(tmp_path: Path, isolated: Path) -> None:
    """A given config file is used instead of the default one, not in addition to it."""
    write(isolated, 'http_retries = 5\nhttp_timeout = 7\n')

    result = Settings(config=write(tmp_path / 'config.toml', 'http_retries = 1\n'))

    assert (result.http_retries, result.http_timeout) == (1, 30.0)


def test_empty_environment_value_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty environment variable does not override anything."""
    monkeypatch.setenv('EMUPY_HTTP_RETRIES', '')

    assert Settings().http_retries == 2


def test_environment_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every setting has an EMUPY_ variable."""
    monkeypatch.setenv('EMUPY_JAVA_HOME', '/jdk')
    monkeypatch.setenv('EMUPY_HTTP_TIMEOUT', '1.5')
    monkeypatch.setenv('EMUPY_HTTP_RETRIES', '0')
    monkeypatch.setenv('EMUPY_GRADLE', 'gradlew')

    result = Settings()

    assert result.gradle == 'gradlew'

    assert (result.java_home, result.http_timeout, result.http_retries) == (Path('/jdk'), 1.5, 0)


def test_repositories_merge_across_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Repository overrides from the environment and the file are merged, per id, with the environment first."""
    monkeypatch.setenv('EMUPY_REPO__A', 'env-a')
    config = write(tmp_path / 'config.toml', "[repo]\na = 'file-a'\nb = 'file-b'\n")

    assert Settings(config=config).repo == {'a': 'env-a', 'b': 'file-b'}


def test_repository_ids_are_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    """A declared id with ``-`` and mixed case finds the override that an environment variable name spells with ``_``."""
    monkeypatch.setenv('EMUPY_REPO__NETEMU_GITLAB', 'https://mirror.invalid/maven')
    monkeypatch.setenv('EMUPY_AUTH__NETEMU_GITLAB', 'PRIVATE-TOKEN: secret')

    result = Settings()

    assert result.repo_override('netemu-gitlab') == 'https://mirror.invalid/maven'
    assert result.repo_override('Netemu-GitLab') == 'https://mirror.invalid/maven'
    assert result.repo_override('other') is None
    header = result.auth_header('netemu-gitlab')
    assert header is not None
    assert header.get_secret_value() == 'PRIVATE-TOKEN: secret'
    assert result.auth_header('other') is None


def test_colliding_repository_ids_are_rejected() -> None:
    """Two ids that normalize to the same id are an error, not a silent choice."""
    with pytest.raises(ValidationError, match='must differ'):
        Settings(repo={'a-b': 'x', 'A_B': 'y'})


def test_secrets_are_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The credentials do not appear in the representation of the settings."""
    monkeypatch.setenv('EMUPY_AUTH__X', 'Authorization: Bearer topsecret')

    assert 'topsecret' not in repr(Settings())


@pytest.mark.parametrize('text', ["auth = {x = 'Authorization: y'}\n", "config = 'other.toml'\n"], ids=['auth', 'config'])
def test_config_file_must_not_set_credentials_or_itself(tmp_path: Path, text: str) -> None:
    """The config file cannot carry credentials or name another config file."""
    with pytest.raises(SettingsError, match='must not set'):
        Settings(config=write(tmp_path / 'config.toml', text))


@pytest.mark.parametrize(
    'text',
    ['unknown = 1\n', "java-home = '/jdk'\n", "http_retries = 'many'\n", 'http_timeout = 0\n', 'http_retries = -1\n'],
    ids=['unknown-key', 'kebab-key', 'wrong-type', 'zero-timeout', 'negative-retries'],
)
def test_invalid_config_values(tmp_path: Path, text: str) -> None:
    """Unknown keys and invalid values are rejected."""
    with pytest.raises(ValidationError):
        Settings(config=write(tmp_path / 'config.toml', text))


def test_malformed_config_file(tmp_path: Path) -> None:
    """A config file that is not TOML names itself in the error."""
    path = write(tmp_path / 'config.toml', 'not = [valid')

    with pytest.raises(SettingsError, match=r'config\.toml'):
        Settings(config=path)


def test_missing_explicit_config_file(tmp_path: Path) -> None:
    """A config file that was asked for must exist."""
    with pytest.raises(SettingsError, match='does not exist'):
        Settings(config=tmp_path / 'missing.toml')


def test_settings_are_frozen() -> None:
    """Settings cannot be changed after creation."""
    result = Settings()
    name = 'http_retries'

    with pytest.raises(ValidationError, match='frozen'):
        setattr(result, name, 3)


def test_normalize_id() -> None:
    """Ids are lower-cased and ``-`` becomes ``_``."""
    assert normalize_id('Netemu-GitLab') == 'netemu_gitlab'
