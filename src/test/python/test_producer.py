"""Tests for the lock producer: the generated Gradle build's spec and result, the lock that is written, and real Gradle runs."""

import hashlib
import json
import shutil
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from emupy import producer
from emupy.env import ENV_PREFIX
from emupy.errors import ChecksumError, FetchError, LockStale, ResolveError
from emupy.gradle import Resolved, build_spec, repository_url, resolve
from emupy.lock import CENTRAL_REPOSITORY, CENTRAL_URL, Declaration, Lock
from emupy.producer import build_lock, check_lock, produce_lock, verify_lock
from emupy.settings import Settings

TIMESTAMP = '20261221.110059-2'

POM = (
    '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
    '<groupId>{group}</groupId><artifactId>{name}</artifactId><version>{version}</version>'
    '<dependencies>{dependencies}</dependencies></project>'
)

DEPENDENCY = '<dependency><groupId>{}</groupId><artifactId>{}</artifactId><version>{}</version></dependency>'

SNAPSHOT_METADATA = (
    '<metadata><groupId>{group}</groupId><artifactId>{name}</artifactId><version>{version}</version><versioning>'
    '<snapshot><timestamp>{date}</timestamp><buildNumber>{build}</buildNumber></snapshot>'
    '<lastUpdated>{updated}</lastUpdated><snapshotVersions>'
    '<snapshotVersion><extension>jar</extension><value>{value}</value><updated>{updated}</updated></snapshotVersion>'
    '<snapshotVersion><extension>pom</extension><value>{value}</value><updated>{updated}</updated></snapshotVersion>'
    '</snapshotVersions></versioning></metadata>'
)


def publish(
    repository: Path,
    coordinate: str,
    content: bytes,
    *,
    timestamp: str | None = None,
    dependencies: Sequence[str] = (),
) -> Resolved:
    """Write a jar and its POM into a Maven repository folder, as a release or as a unique SNAPSHOT.

    Args:
        repository: The repository folder.
        coordinate: ``group:name:version``.
        content: The content of the jar.
        timestamp: ``yyyyMMdd.HHmmss-build`` to publish a unique SNAPSHOT.
        dependencies: Coordinates of the POM's dependencies.

    Returns:
        What Gradle would report for the jar, with the file in the repository folder.

    """
    group, name, version = coordinate.split(':')
    folder = repository / group.replace('.', '/') / name / version
    folder.mkdir(parents=True, exist_ok=True)
    value = f'{version.removesuffix("SNAPSHOT")}{timestamp}' if timestamp else version
    pom = POM.format(
        group=group, name=name, version=version, dependencies=''.join(DEPENDENCY.format(*d.split(':')) for d in dependencies)
    )
    (folder / f'{name}-{value}.pom').write_text(pom, encoding='utf-8')
    jar = folder / f'{name}-{value}.jar'
    jar.write_bytes(content)
    if timestamp:
        date, build = timestamp.split('-')
        metadata = SNAPSHOT_METADATA.format(
            group=group, name=name, version=version, date=date, build=build, updated=date.replace('.', ''), value=value
        )
        (folder / 'maven-metadata.xml').write_text(metadata, encoding='utf-8')

    return Resolved(group=group, name=name, version=version, timestamp=timestamp, extension='jar', repository='r', file=jar)


def publish_environment_variants(repository: Path, coordinate: str, *, jvm: bytes, android: bytes) -> None:
    """Write a library whose Gradle module metadata has a standard-JVM and an Android runtime variant, like Guava.

    Both jars are named ``<name>-<version>.jar``; the standard-JVM one is at the Maven path, which is where a lock
    fetches it, and the Android one is in the subfolder ``android``.
    """
    group, name, version = coordinate.split(':')
    folder = repository / group.replace('.', '/') / name / version
    (folder / 'android').mkdir(parents=True)
    jar = f'{name}-{version}.jar'
    (folder / jar).write_bytes(jvm)
    (folder / 'android' / jar).write_bytes(android)

    def variant(variant_name: str, environment: str, url: str, content: bytes) -> dict[str, object]:
        return {
            'name': variant_name,
            'attributes': {
                'org.gradle.category': 'library',
                'org.gradle.dependency.bundling': 'external',
                'org.gradle.jvm.version': 8,
                'org.gradle.libraryelements': 'jar',
                'org.gradle.usage': 'java-runtime',
                'org.gradle.jvm.environment': environment,
            },
            'capabilities': [
                {'group': group, 'name': name, 'version': version},
                {'group': 'g.collections', 'name': name, 'version': version},
            ],
            'files': [
                {
                    'name': jar,
                    'url': url,
                    'size': len(content),
                    'sha1': hashlib.sha1(content, usedforsecurity=False).hexdigest(),
                    'md5': hashlib.md5(content, usedforsecurity=False).hexdigest(),
                }
            ],
        }

    module = {
        'formatVersion': '1.1',
        'component': {'group': group, 'module': name, 'version': version},
        'variants': [
            variant('jreRuntimeElements', 'standard-jvm', jar, jvm),
            variant('androidRuntimeElements', 'android', f'android/{jar}', android),
        ],
    }
    (folder / f'{name}-{version}.module').write_text(json.dumps(module), encoding='utf-8')
    pom = POM.format(group=group, name=name, version=version, dependencies='')
    pom = pom.replace('<modelVersion>', '<!-- do_not_remove: published-with-gradle-metadata -->\n<modelVersion>')
    (folder / f'{name}-{version}.pom').write_text(pom, encoding='utf-8')


def declaration_for(repository: Path, coordinates: Sequence[str], *, extra: str = '') -> bytes:
    """Make a declaration that lists the coordinates and one repository ``r``.

    Returns:
        The content of the declaration file.

    """
    listed = ', '.join(f'"{coordinate}"' for coordinate in coordinates)
    text = (
        f'[java]\nversion = ">=27"\n\n[repositories]\nr = "{repository.as_posix()}"\n\n[dependencies]\ncoordinates = [{listed}]\n'
    )
    return (text + extra).encode()


def settings_for(tmp_path: Path, **values: object) -> Settings:
    """Make settings with a cache below the folder and no HTTP retries.

    Returns:
        The settings.

    """
    return Settings.model_validate({'cache': tmp_path / 'cache', 'http_retries': 0, **values})


def test_repository_url_of_a_directory_is_a_file_url(tmp_path: Path) -> None:
    """Gradle takes URLs: a directory becomes a ``file`` URL, an HTTP URL stays as it is."""
    assert repository_url('https://host/maven') == 'https://host/maven'
    assert repository_url(str(tmp_path)) == tmp_path.resolve().as_uri()


def test_spec_puts_central_after_the_declared_repositories(tmp_path: Path) -> None:
    """Repositories keep the declared order; Maven Central follows unless the declaration lists it."""
    declaration = Declaration.parse(declaration_for(tmp_path, ['g:a:1']))

    spec, environment = build_spec(declaration, settings_for(tmp_path), tmp_path / 'result.json')

    assert [repository.id for repository in spec.repositories] == ['r', CENTRAL_REPOSITORY]
    assert spec.repositories[-1].url == CENTRAL_URL
    assert spec.dependencies == ('g:a:1',)
    assert spec.output == tmp_path / 'result.json'
    assert environment == {}


def test_spec_keeps_a_declared_central_where_it_is(tmp_path: Path) -> None:
    """A repository ``central`` of the declaration is not added a second time."""
    declaration = Declaration.parse(
        b'[repositories]\ncentral = "https://mirror/maven"\nr = "https://host/r"\n[dependencies]\ncoordinates = ["g:a:1"]\n'
    )

    spec, _ = build_spec(declaration, settings_for(tmp_path), tmp_path / 'result.json')

    assert [(repository.id, repository.url) for repository in spec.repositories] == [
        ('central', 'https://mirror/maven'),
        ('r', 'https://host/r'),
    ]


def test_spec_applies_overrides_and_credentials(tmp_path: Path) -> None:
    """A repository override replaces the declared base; credentials reach the build through an environment variable."""
    declaration = Declaration.parse(declaration_for(tmp_path, ['g:a:1']))
    settings = settings_for(tmp_path, repo={'r': 'https://mirror/r'}, auth={'r': SecretStr('X-Token: abc')})

    spec, environment = build_spec(declaration, settings, tmp_path / 'result.json')

    assert spec.repositories[0].url == 'https://mirror/r'
    assert spec.repositories[0].auth_env == f'{ENV_PREFIX}AUTH__R'
    assert spec.repositories[1].auth_env is None
    assert environment == {f'{ENV_PREFIX}AUTH__R': 'X-Token: abc'}
    assert 'abc' not in spec.model_dump_json()


def test_spec_carries_the_groups_of_each_repository(tmp_path: Path) -> None:
    """A repository gets the groups the declaration lists for it; the others, Maven Central included, get none."""
    declaration = Declaration.parse(declaration_for(tmp_path, ['g:a:1'], extra='\n[groups]\nr = ["g", "h.sub"]\n'))

    spec, _ = build_spec(declaration, settings_for(tmp_path), tmp_path / 'result.json')

    assert [(repository.id, repository.groups) for repository in spec.repositories] == [
        ('r', ('g', 'h.sub')),
        (CENTRAL_REPOSITORY, ()),
    ]


def test_resolved_snapshot_has_a_timestamped_path(tmp_path: Path) -> None:
    """A unique SNAPSHOT is locked under its timestamped name, with the declared coordinate kept for information."""
    resolved = Resolved(
        group='com.adtran.at',
        name='sdn4j-yang',
        version='0.4.1-SNAPSHOT',
        timestamp=TIMESTAMP,
        extension='jar',
        repository='netemu-gitlab',
        file=tmp_path / 'x.jar',
    )

    assert resolved.coordinate == 'com.adtran.at:sdn4j-yang:0.4.1-20261221.110059-2'
    assert resolved.path == 'com/adtran/at/sdn4j-yang/0.4.1-SNAPSHOT/sdn4j-yang-0.4.1-20261221.110059-2.jar'
    assert resolved.declared == 'com.adtran.at:sdn4j-yang:0.4.1-SNAPSHOT'


def test_resolved_release_path(tmp_path: Path) -> None:
    """A release keeps its version in the path and has nothing declared separately."""
    resolved = Resolved(
        group='one.util', name='streamex', version='0.9.0', extension='jar', repository='central', file=tmp_path / 'x.jar'
    )

    assert resolved.coordinate == 'one.util:streamex:0.9.0'
    assert resolved.path == 'one/util/streamex/0.9.0/streamex-0.9.0.jar'
    assert resolved.declared is None


@pytest.mark.parametrize(
    'values',
    [{'classifier': 'sources'}, {'extension': 'pom'}, {'timestamp': 'yesterday'}],
    ids=['classifier', 'packaging', 'timestamp'],
)
def test_resolved_rejects_what_the_lock_cannot_express(values: dict[str, str], tmp_path: Path) -> None:
    """Classifier artifacts, other packagings and malformed timestamps are errors, not silent gaps."""
    fields = {
        'group': 'g',
        'name': 'a',
        'version': '1',
        'extension': 'jar',
        'repository': 'r',
        'file': tmp_path / 'x.jar',
        **values,
    }

    with pytest.raises(ValidationError):
        Resolved.model_validate(fields)


def test_lock_is_written_deterministically(tmp_path: Path) -> None:
    """The written lock parses back to the same lock, passes the stale check, and the same input gives the same bytes."""
    repository = tmp_path / 'repo'
    declaration = Declaration.parse(declaration_for(repository, ['g:a:1', 'g:s:1-SNAPSHOT']))
    resolved = [publish(repository, 'g:a:1', b'release'), publish(repository, 'g:s:1-SNAPSHOT', b'snapshot', timestamp=TIMESTAMP)]

    lock = build_lock(declaration, resolved)
    data = lock.to_toml()

    assert Lock.parse(data) == lock
    assert build_lock(declaration, resolved).to_toml() == data
    assert b'\r' not in data
    lock.check(declaration)
    assert [artifact.coordinate for artifact in lock.artifacts] == ['g:a:1', 'g:s:1-20261221.110059-2']
    assert lock.artifacts[0].sha256 == hashlib.sha256(b'release').hexdigest()
    assert lock.artifacts[0].size == len(b'release')
    assert lock.artifacts[0].declared is None
    assert lock.artifacts[1].declared == 'g:s:1-SNAPSHOT'
    assert lock.java.requires == '>=27'


def prepared(monkeypatch: pytest.MonkeyPatch, resolved: Sequence[Resolved]) -> None:
    """Make the producer use the given jars instead of running Gradle."""
    monkeypatch.setattr(producer, 'resolve', lambda *_args, **_kwargs: tuple(resolved))


def test_produce_writes_a_lock_that_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``produce_lock`` writes ``java.lock.toml`` next to the declaration, and ``check_lock`` accepts it."""
    repository = tmp_path / 'repo'
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1']))
    prepared(monkeypatch, [publish(repository, 'g:a:1', b'jar')])
    settings = settings_for(tmp_path)

    lock = produce_lock(tmp_path, settings=settings)

    assert (tmp_path / 'java.lock.toml').read_bytes() == lock.to_toml()
    assert check_lock(tmp_path, settings=settings) == lock
    assert not (tmp_path / 'cache').exists()


def test_produce_does_not_write_when_verifying_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path that a consumer cannot fetch stops the command before the existing lock is replaced."""
    repository = tmp_path / 'repo'
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1']))
    (tmp_path / 'java.lock.toml').write_bytes(b'old')
    resolved = publish(repository, 'g:a:1', b'jar')
    resolved.file.rename(resolved.file.with_name('elsewhere.jar'))
    prepared(monkeypatch, [resolved.model_copy(update={'file': resolved.file.with_name('elsewhere.jar')})])

    with pytest.raises(FetchError):
        produce_lock(tmp_path, settings=settings_for(tmp_path))

    assert (tmp_path / 'java.lock.toml').read_bytes() == b'old'


def test_produce_without_verifying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``verify=False`` writes the lock without fetching anything."""
    repository = tmp_path / 'repo'
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1']))
    resolved = publish(repository, 'g:a:1', b'jar')
    resolved.file.unlink()
    elsewhere = tmp_path / 'elsewhere.jar'
    elsewhere.write_bytes(b'jar')
    prepared(monkeypatch, [resolved.model_copy(update={'file': elsewhere})])

    produce_lock(tmp_path, settings=settings_for(tmp_path), verify=False)

    assert (tmp_path / 'java.lock.toml').is_file()


def test_produce_needs_dependencies(tmp_path: Path) -> None:
    """A declaration without dependencies is reported before Gradle is started."""
    (tmp_path / 'jgo.toml').write_bytes(b'[java]\nversion = ">=27"\n')

    with pytest.raises(ResolveError, match=r'lists no dependencies'):
        produce_lock(tmp_path, settings=settings_for(tmp_path, gradle='no-such-gradle-command'))


def test_check_rejects_a_stale_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``check_lock`` fails on a declaration that changed after the lock was written."""
    repository = tmp_path / 'repo'
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1']))
    prepared(monkeypatch, [publish(repository, 'g:a:1', b'jar')])
    produce_lock(tmp_path, settings=settings_for(tmp_path))
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1'], extra='# edited\n'))

    with pytest.raises(LockStale):
        check_lock(tmp_path, settings=settings_for(tmp_path))


def test_check_finds_a_changed_jar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repository that serves other content than the lock recorded fails the check with a checksum error."""
    repository = tmp_path / 'repo'
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:a:1']))
    resolved = publish(repository, 'g:a:1', b'jar')
    prepared(monkeypatch, [resolved])
    produce_lock(tmp_path, settings=settings_for(tmp_path))
    resolved.file.write_bytes(b'JAR')

    with pytest.raises(ChecksumError):
        check_lock(tmp_path, settings=settings_for(tmp_path))


def test_verify_uses_an_empty_cache(tmp_path: Path) -> None:
    """Verifying fetches into a temporary cache, never into the configured one."""
    repository = tmp_path / 'repo'
    declaration = Declaration.parse(declaration_for(repository, ['g:a:1']))
    lock = build_lock(declaration, [publish(repository, 'g:a:1', b'jar')])

    verify_lock(declaration, lock, settings_for(tmp_path))

    assert not (tmp_path / 'cache').exists()


def test_missing_gradle_is_reported(tmp_path: Path) -> None:
    """An unknown Gradle command is an error that names the setting."""
    declaration = Declaration.parse(declaration_for(tmp_path / 'repo', ['g:a:1']))

    with pytest.raises(ResolveError, match=f'{ENV_PREFIX}GRADLE'):
        resolve(declaration, settings_for(tmp_path, gradle='no-such-gradle-command'))


def require_gradle() -> None:
    """Skip the test with a visible reason if there is no Gradle to run."""
    if shutil.which('gradle') is None:
        pytest.skip('No `gradle` on PATH to run the real Gradle tests')


def test_real_gradle_locks_transitive_dependencies_and_a_snapshot(tmp_path: Path) -> None:
    """Gradle resolves a release with a transitive dependency and a unique SNAPSHOT from a folder repository."""
    require_gradle()
    repository = tmp_path / 'repo'
    publish(repository, 'g:dep:2.0', b'dependency')
    publish(repository, 'g:lib:1.0', b'library', dependencies=['g:dep:2.0'])
    publish(repository, 'g:snap:1.0-SNAPSHOT', b'snapshot', timestamp=TIMESTAMP)
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:lib:1.0', 'g:snap:1.0-SNAPSHOT']))
    settings = settings_for(tmp_path)

    lock = produce_lock(tmp_path, settings=settings)

    by_coordinate = {artifact.coordinate: artifact for artifact in lock.artifacts}
    assert sorted(by_coordinate) == ['g:dep:2.0', 'g:lib:1.0', 'g:snap:1.0-20261221.110059-2']
    assert {artifact.repository for artifact in lock.artifacts} == {'r'}
    assert by_coordinate['g:snap:1.0-20261221.110059-2'].path == 'g/snap/1.0-SNAPSHOT/snap-1.0-20261221.110059-2.jar'
    assert by_coordinate['g:snap:1.0-20261221.110059-2'].declared == 'g:snap:1.0-SNAPSHOT'
    assert by_coordinate['g:dep:2.0'].sha256 == hashlib.sha256(b'dependency').hexdigest()
    assert Lock.load(tmp_path / 'java.lock.toml') == lock
    check_lock(tmp_path, settings=settings)


def test_real_gradle_picks_the_standard_jvm_variant(tmp_path: Path) -> None:
    """A library with standard-JVM and Android runtime variants, like Guava, locks the standard-JVM jar."""
    require_gradle()
    repository = tmp_path / 'repo'
    publish_environment_variants(repository, 'g:multi:1.0', jvm=b'jvm jar', android=b'android jar')
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:multi:1.0']))

    lock = produce_lock(tmp_path, settings=settings_for(tmp_path))

    assert [(artifact.coordinate, artifact.sha256) for artifact in lock.artifacts] == [
        ('g:multi:1.0', hashlib.sha256(b'jvm jar').hexdigest())
    ]


def test_real_gradle_reports_an_unresolvable_dependency(tmp_path: Path) -> None:
    """A dependency that no repository has makes the command fail with Gradle's message and writes no lock."""
    require_gradle()
    repository = tmp_path / 'repo'
    repository.mkdir()
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(repository, ['g:missing:1.0']))

    with pytest.raises(ResolveError, match=r'g:missing:1\.0'):
        produce_lock(tmp_path, settings=settings_for(tmp_path))

    assert not (tmp_path / 'java.lock.toml').exists()


def test_real_gradle_takes_a_listed_group_from_its_repository_only(tmp_path: Path) -> None:
    """Without ``[groups]`` Maven Central serves ``g:lib``; with the group listed for ``r`` it is not asked, so the lock fails."""
    require_gradle()
    publish(tmp_path / 'central', 'g:lib:1.0', b'library')
    (tmp_path / 'private').mkdir()
    settings = settings_for(tmp_path, repo={CENTRAL_REPOSITORY: str(tmp_path / 'central')})
    (tmp_path / 'jgo.toml').write_bytes(declaration_for(tmp_path / 'private', ['g:lib:1.0']))

    lock = produce_lock(tmp_path, settings=settings)

    assert [(artifact.coordinate, artifact.repository) for artifact in lock.artifacts] == [('g:lib:1.0', CENTRAL_REPOSITORY)]

    (tmp_path / 'jgo.toml').write_bytes(declaration_for(tmp_path / 'private', ['g:lib:1.0'], extra='\n[groups]\nr = ["g"]\n'))

    with pytest.raises(ResolveError, match=r'Could not find g:lib:1\.0'):
        produce_lock(tmp_path, settings=settings)


def test_real_gradle_takes_a_group_of_a_subgroup_from_its_repository(tmp_path: Path) -> None:
    """A listed group covers its subgroups, and other groups still come from Maven Central."""
    require_gradle()
    publish(tmp_path / 'central', 'com.example.tools:lib:1.0', b'subgroup')
    publish(tmp_path / 'central', 'org.other:lib:1.0', b'other')
    (tmp_path / 'private').mkdir()
    settings = settings_for(tmp_path, repo={CENTRAL_REPOSITORY: str(tmp_path / 'central')})
    extra = '\n[groups]\nr = ["com.example"]\n'

    (tmp_path / 'jgo.toml').write_bytes(declaration_for(tmp_path / 'private', ['org.other:lib:1.0'], extra=extra))
    lock = produce_lock(tmp_path, settings=settings)

    assert [artifact.coordinate for artifact in lock.artifacts] == ['org.other:lib:1.0']

    (tmp_path / 'jgo.toml').write_bytes(declaration_for(tmp_path / 'private', ['com.example.tools:lib:1.0'], extra=extra))

    with pytest.raises(ResolveError, match=r'Could not find com\.example\.tools:lib:1\.0'):
        produce_lock(tmp_path, settings=settings)
