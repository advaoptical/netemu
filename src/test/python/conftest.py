"""Fixtures shared by all tests."""

import os
from pathlib import Path

import pytest

from emupy import settings


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate the test from the developer's environment.

    Removes EMUPY_* variables, points the default config file and the home folder (netrc) into a temp folder
    and keeps proxies out of the way of the local test servers.

    Returns:
        The path of the default config file, which does not exist.

    """
    for name in [name for name in os.environ if name.startswith('EMUPY_')]:
        monkeypatch.delenv(name)

    default = tmp_path / 'default' / 'config.toml'
    monkeypatch.setattr(settings, 'default_config_file', lambda: default)

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    return default
