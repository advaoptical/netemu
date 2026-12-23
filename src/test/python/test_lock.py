"""Tests for the declaration and lock file models."""

import hashlib
from pathlib import Path

import pytest

from emupy.errors import LockError, LockStale
from emupy.lock import Artifact, Declaration, Lock

DECLARATION = b"""
[java]
version = ">=27"

[repositories]
netemu-gitlab = "https://example.invalid/458/maven"
other = "https://example.invalid/other"

[dependencies]
coordinates = ["com.example:tool:1.0-SNAPSHOT"]

[entrypoints]
generate = "com.example.Cli"

[unrelated]
jgo-only = true
"""

JAR_SHA256 = hashlib.sha256(b'jar').hexdigest()


def lock_text(spec_sha256: str | None = None, **artifact: str) -> bytes:
    """Build a lock file for DECLARATION, with ``artifact`` entries overriding the default artifact's lines.

    Returns:
        The lock file's bytes.

    """
    fields = {
        'coordinate': '"com.example:tool:1.0-20261218.101500-3"',
        'repository': '"netemu-gitlab"',
        'path': '"com/example/tool/1.0-SNAPSHOT/tool-1.0-20261218.101500-3.jar"',
        'sha256': f'"{JAR_SHA256}"',
        'size': '3',
    } | artifact
    spec = spec_sha256 or hashlib.sha256(DECLARATION).hexdigest()
    lines = '\n'.join(f'{key} = {value}' for key, value in fields.items())
    return f'lock-version = 1\nspec-sha256 = "{spec}"\n[java]\nrequires = ">=27"\n[[artifact]]\n{lines}\n'.encode()


def test_declaration_fields() -> None:
    """The used keys are read, unknown tables are ignored and the digest covers the file bytes."""
    declaration = Declaration.parse(DECLARATION)

    assert declaration.java.version == '>=27'
    assert list(declaration.repositories) == ['netemu-gitlab', 'other']
    assert declaration.dependencies.coordinates == ('com.example:tool:1.0-SNAPSHOT',)
    assert declaration.entrypoints == {'generate': 'com.example.Cli'}
    assert declaration.sha256 == hashlib.sha256(DECLARATION).hexdigest()


def test_empty_declaration_has_defaults() -> None:
    """An empty declaration is valid and holds nothing."""
    declaration = Declaration.parse(b'')

    assert declaration.java.version is None
    assert not declaration.repositories
    assert declaration.dependencies.coordinates == ()
    assert declaration.local.paths == ()


def test_declaration_local_paths() -> None:
    """The ``[local]`` paths are read in order, and they change the digest."""
    data = b'[local]\npaths = ["b/classes", "a/*.jar"]\n'

    declaration = Declaration.parse(data)

    assert declaration.local.paths == ('b/classes', 'a/*.jar')
    assert declaration.sha256 != Declaration.parse(b'').sha256


def test_declaration_groups() -> None:
    """The ``[groups]`` of a declared repository and of Maven Central are read in order, and they change the digest."""
    data = b'[repositories]\nr = "https://host/r"\n[groups]\nr = ["com.example", "org.example.tools"]\ncentral = ["one.util"]\n'

    declaration = Declaration.parse(data)

    assert declaration.groups == {'r': ('com.example', 'org.example.tools'), 'central': ('one.util',)}
    assert declaration.sha256 != Declaration.parse(b'[repositories]\nr = "https://host/r"\n').sha256
    assert not Declaration.parse(b'').groups


@pytest.mark.parametrize(
    'data',
    [
        b'not = [valid',
        b'\xff\xfe',
        b'[repositories]\nid = 5\n',
        b'[dependencies]\ncoordinates = "x"\n',
        b'[local]\npaths = "x"\n',
        b'[groups]\nr = "com.example"\n',
        b'[repositories]\nr = "u"\n[groups]\nr = ["com..example"]\n',
        b'[repositories]\nr = "u"\n[groups]\nr = ["com/example"]\n',
        b'[repositories]\nr = "u"\n[groups]\nundeclared = ["com.example"]\n',
        b'[repositories]\nr = "u"\ns = "v"\n[groups]\nr = ["com.example"]\ns = ["com.example"]\n',
    ],
    ids=[
        'syntax',
        'encoding',
        'repository-type',
        'coordinates-type',
        'local-type',
        'groups-type',
        'group-empty-part',
        'group-character',
        'group-repository-undeclared',
        'group-claimed-twice',
    ],
)
def test_declaration_errors(data: bytes) -> None:
    """Malformed declarations raise LockError naming the source."""
    with pytest.raises(LockError, match='demo'):
        Declaration.parse(data, 'demo')


def test_lock_fields() -> None:
    """The kebab-case keys and the artifact table are read."""
    lock = Lock.parse(lock_text())

    assert lock.lock_version == 1
    assert lock.spec_sha256 == hashlib.sha256(DECLARATION).hexdigest()
    assert lock.java.requires == '>=27'
    assert lock.artifacts == (
        Artifact(
            coordinate='com.example:tool:1.0-20261218.101500-3',
            repository='netemu-gitlab',
            path='com/example/tool/1.0-SNAPSHOT/tool-1.0-20261218.101500-3.jar',
            sha256=JAR_SHA256,
            size=3,
        ),
    )


def test_lock_check_accepts_matching_declaration() -> None:
    """A lock written for the declaration passes the stale check."""
    Lock.parse(lock_text()).check(Declaration.parse(DECLARATION))


def test_lock_check_rejects_changed_declaration() -> None:
    """Any change of the declaration's content makes the lock stale."""
    with pytest.raises(LockStale):
        Lock.parse(lock_text()).check(Declaration.parse(DECLARATION + b'# changed\n'))


def test_declaration_sha256_ignores_crlf() -> None:
    """A declaration checked out with CRLF line endings hashes like the LF original."""
    crlf = DECLARATION.replace(b'\n', b'\r\n')
    assert crlf != DECLARATION
    declaration = Declaration.parse(crlf)
    assert declaration.sha256 == Declaration.parse(DECLARATION).sha256
    Lock.parse(lock_text()).check(declaration)


@pytest.mark.parametrize(
    'artifact',
    [
        {'sha256': '"ABC"'},
        {'sha256': f'"{JAR_SHA256.upper()}"'},
        {'path': '"/absolute/tool.jar"'},
        {'path': '"com/../tool.jar"'},
        {'path': '"com\\\\example\\\\tool.jar"'},
        {'path': '""'},
        {'size': '-1'},
        {'size': 'true'},
        {'unknown': '1'},
    ],
    ids=['short-sha', 'upper-sha', 'absolute', 'parent', 'backslash', 'empty-path', 'negative-size', 'bool-size', 'unknown-key'],
)
def test_lock_artifact_errors(artifact: dict[str, str]) -> None:
    """Invalid artifact entries are rejected."""
    with pytest.raises(LockError):
        Lock.parse(lock_text(**artifact))


def test_lock_version_must_be_one() -> None:
    """Other lock versions are rejected."""
    with pytest.raises(LockError, match='lock-version'):
        Lock.parse(lock_text().replace(b'lock-version = 1', b'lock-version = 2'))


def test_load_reads_files(tmp_path: Path) -> None:
    """``load`` reads declaration and lock files from disk."""
    (tmp_path / 'jgo.toml').write_bytes(DECLARATION)
    (tmp_path / 'java.lock.toml').write_bytes(lock_text())

    Lock.load(tmp_path / 'java.lock.toml').check(Declaration.load(tmp_path / 'jgo.toml'))


def test_load_missing_file(tmp_path: Path) -> None:
    """A missing file raises LockError, not OSError."""
    with pytest.raises(LockError, match='Cannot read lock'):
        Lock.load(tmp_path / 'missing.toml')
