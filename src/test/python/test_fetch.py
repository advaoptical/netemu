"""Tests for fetching artifacts, with local HTTP servers and directory repositories."""

import hashlib
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from emupy.errors import ChecksumError, FetchError, LocalArtifactMissing, SettingsError
from emupy.fetch import Fetcher, cache_path, fetch_all, is_cached
from emupy.lock import CENTRAL_REPOSITORY, CENTRAL_URL, LOCAL_REPOSITORY, Artifact
from emupy.settings import Settings

JAR = b'jar bytes'
PATH = 'com/example/tool/1.0/tool-1.0.jar'
URL_PATH = f'/{PATH}'


@dataclass
class Recorder:
    """What a test server was asked."""

    url: str
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)


class QuietServer(ThreadingHTTPServer):
    """A test server that does not report the connections that clients abandoned."""

    def handle_error(self, request: object, client_address: object) -> None:
        """Ignore the error."""


@contextmanager
def serve(
    routes: Mapping[str, bytes],
    *,
    redirects: Mapping[str, str] | None = None,
    fail_first: int = 0,
    delay: float = 0,
) -> Generator[Recorder]:
    """Serve GET requests on a free local port.

    Args:
        routes: Request path to response body; other paths answer 404.
        redirects: Request path to the ``Location`` of a 302 response.
        fail_first: Close the connection of this many first requests without answering.
        delay: Seconds to wait before answering.

    Yields:
        The recorder of the requests, with the URL of the server.

    """
    locations: Mapping[str, str] = redirects or {}
    recorder = Recorder('')

    class Handler(BaseHTTPRequestHandler):
        """The test server's request handler."""

        def do_GET(self) -> None:
            """Answer a GET request."""
            recorder.requests.append((self.path, {name.lower(): value for name, value in self.headers.items()}))
            if len(recorder.requests) <= fail_first:
                self.close_connection = True
                return

            time.sleep(delay)
            if (location := locations.get(self.path)) is not None:
                self.send_response(302)
                self.send_header('Location', location)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return

            if (body := routes.get(self.path)) is None:
                self.send_error(404)
                return

            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Do not log."""

    server = QuietServer(('127.0.0.1', 0), Handler)
    recorder.url = f'http://127.0.0.1:{server.server_port}'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield recorder

    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def artifact(content: bytes = JAR, *, repository: str = 'r', size: int | None = None, sha256: str | None = None) -> Artifact:
    """Make a locked artifact for the given bytes.

    Returns:
        The artifact, with the sha256 of the bytes unless one is given.

    """
    return Artifact(
        coordinate='com.example:tool:1.0',
        repository=repository,
        path=PATH,
        sha256=sha256 or hashlib.sha256(content).hexdigest(),
        size=len(content) if size is None else size,
    )


def settings_for(tmp_path: Path, **values: object) -> Settings:
    """Make settings with a cache in the temp folder.

    Returns:
        The settings.

    """
    return Settings.model_validate({'cache': tmp_path / 'cache', 'http_timeout': 5.0, 'http_retries': 0} | values)


def leftovers(settings: Settings) -> list[Path]:
    """List the partial downloads left in the cache.

    Returns:
        The paths of the ``.part`` files.

    """
    return list(settings.cache.rglob('*.part'))


def test_download_verifies_and_caches(tmp_path: Path) -> None:
    """A download lands in the cache, under its sha256."""
    settings = settings_for(tmp_path)
    locked = artifact()

    with serve({URL_PATH: JAR}) as server, Fetcher({'r': server.url}, settings) as fetcher:
        path = fetcher.fetch(locked)

    assert path == cache_path(settings, locked)
    assert path.read_bytes() == JAR
    assert path.name == f'{locked.sha256}.jar'
    assert [request for request, _ in server.requests] == [URL_PATH]
    assert not leftovers(settings)


def test_cached_artifact_is_not_fetched_again(tmp_path: Path) -> None:
    """A second fetch asks nobody."""
    settings = settings_for(tmp_path)

    with serve({URL_PATH: JAR}) as server, Fetcher({'r': server.url}, settings) as fetcher:
        fetcher.fetch(artifact())
        fetcher.fetch(artifact())

    assert len(server.requests) == 1


def test_cached_artifact_needs_no_repository(tmp_path: Path) -> None:
    """With a warm cache the repository need not be reachable, or declared."""
    settings = settings_for(tmp_path)
    locked = artifact()
    with serve({URL_PATH: JAR}) as server:
        fetch_all([locked], {'r': server.url}, settings)

    assert fetch_all([locked], {}, settings) == (cache_path(settings, locked),)


def test_cached_file_of_wrong_size_is_replaced(tmp_path: Path) -> None:
    """A truncated cache file is downloaded again."""
    settings = settings_for(tmp_path)
    locked = artifact()
    target = cache_path(settings, locked)
    target.parent.mkdir(parents=True)
    target.write_bytes(JAR[:3])
    assert not is_cached(settings, locked)

    with serve({URL_PATH: JAR}) as server:
        fetch_all([locked], {'r': server.url}, settings)

    assert target.read_bytes() == JAR


def test_fetch_all_keeps_the_order(tmp_path: Path) -> None:
    """The paths come back in the order of the artifacts."""
    settings = settings_for(tmp_path)
    other = b'other'
    first = artifact()
    second = Artifact(coordinate='x:y:1', repository='r', path='x/y/1/y-1.jar', sha256=hashlib.sha256(other).hexdigest())

    with serve({URL_PATH: JAR, '/x/y/1/y-1.jar': other}) as server:
        paths = fetch_all([second, first], {'r': server.url}, settings)

    assert paths == (cache_path(settings, second), cache_path(settings, first))


def test_wrong_sha256_is_rejected(tmp_path: Path) -> None:
    """Content that does not match the lock never reaches the cache."""
    settings = settings_for(tmp_path)
    locked = artifact(sha256=hashlib.sha256(b'something else').hexdigest())

    with serve({URL_PATH: JAR}) as server, pytest.raises(ChecksumError, match='sha256'):
        fetch_all([locked], {'r': server.url}, settings)

    assert not cache_path(settings, locked).exists()
    assert not leftovers(settings)


def test_wrong_size_is_rejected(tmp_path: Path) -> None:
    """A size that differs from the lock is an error."""
    settings = settings_for(tmp_path)

    with serve({URL_PATH: JAR}) as server, pytest.raises(ChecksumError, match='bytes'):
        fetch_all([artifact(size=1)], {'r': server.url}, settings)

    assert not leftovers(settings)


def test_http_error_status(tmp_path: Path) -> None:
    """A non-200 answer names the URL and the status."""
    with serve({}) as server, pytest.raises(FetchError, match='HTTP 404'):
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path))


def test_unreachable_server(tmp_path: Path) -> None:
    """A refused connection is a FetchError, not an httpx exception."""
    with serve({}) as server:
        url = server.url

    with pytest.raises(FetchError, match=r'127\.0\.0\.1'):
        fetch_all([artifact()], {'r': url}, settings_for(tmp_path))


def test_undeclared_repository(tmp_path: Path) -> None:
    """A repository that is neither declared nor overridden is an error."""
    with pytest.raises(FetchError, match='not declared'):
        fetch_all([artifact()], {}, settings_for(tmp_path))


def test_central_needs_no_declaration(tmp_path: Path) -> None:
    """Maven Central is known without a declaration, a declared ``central`` replaces it, and an override replaces both."""
    central = artifact(repository=CENTRAL_REPOSITORY)
    with Fetcher({}, settings_for(tmp_path)) as fetcher:
        assert fetcher.base(central) == CENTRAL_URL

    with Fetcher({'central': 'https://mirror/maven'}, settings_for(tmp_path)) as fetcher:
        assert fetcher.base(central) == 'https://mirror/maven'

    with serve({URL_PATH: JAR}) as server:
        paths = fetch_all([central], {}, settings_for(tmp_path, repo={'central': server.url}))

    assert paths[0].read_bytes() == JAR


def test_override_replaces_declared_url(tmp_path: Path) -> None:
    """The settings' repository override wins over the declared URL, and matches ids by normalized name."""
    with serve({URL_PATH: JAR}) as server:
        settings = settings_for(tmp_path, repo={'Netemu_GitLab': server.url})
        paths = fetch_all([artifact(repository='netemu-gitlab')], {'netemu-gitlab': 'http://127.0.0.1:9'}, settings)

    assert paths[0].read_bytes() == JAR


def test_directory_repository(tmp_path: Path) -> None:
    """A repository base that is a directory is read in Maven layout."""
    repository = tmp_path / 'repo'
    (repository / PATH).parent.mkdir(parents=True)
    (repository / PATH).write_bytes(JAR)
    settings = settings_for(tmp_path)

    paths = fetch_all([artifact()], {'r': str(repository)}, settings)

    assert paths[0].read_bytes() == JAR
    assert not leftovers(settings)


def test_directory_repository_missing_file(tmp_path: Path) -> None:
    """A file missing from a directory repository is a FetchError."""
    with pytest.raises(FetchError, match='does not exist'):
        fetch_all([artifact()], {'r': str(tmp_path / 'empty')}, settings_for(tmp_path))


def test_local_artifact_without_override(tmp_path: Path) -> None:
    """A local-only artifact says how to supply it."""
    with pytest.raises(LocalArtifactMissing, match='EMUPY_REPO__LOCAL'):
        fetch_all([artifact(repository=LOCAL_REPOSITORY)], {}, settings_for(tmp_path))


def test_local_artifact_with_directory_override(tmp_path: Path) -> None:
    """A local-only artifact is found in the directory that the override names."""
    repository = tmp_path / 'm2'
    (repository / PATH).parent.mkdir(parents=True)
    (repository / PATH).write_bytes(JAR)
    settings = settings_for(tmp_path, repo={LOCAL_REPOSITORY: str(repository)})

    assert fetch_all([artifact(repository=LOCAL_REPOSITORY)], {}, settings)[0].read_bytes() == JAR


def test_local_artifact_missing_from_override_directory(tmp_path: Path) -> None:
    """A local-only artifact that the override directory lacks raises LocalArtifactMissing."""
    settings = settings_for(tmp_path, repo={LOCAL_REPOSITORY: str(tmp_path / 'empty')})

    with pytest.raises(LocalArtifactMissing):
        fetch_all([artifact(repository=LOCAL_REPOSITORY)], {}, settings)


def test_redirect_is_followed(tmp_path: Path) -> None:
    """A redirect on the same server is followed."""
    with serve({'/real.jar': JAR}, redirects={URL_PATH: '/real.jar'}) as server:
        paths = fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path))

    assert paths[0].read_bytes() == JAR
    assert [request for request, _ in server.requests] == [URL_PATH, '/real.jar']


def test_redirect_loop_is_stopped(tmp_path: Path) -> None:
    """A redirect loop ends in a FetchError."""
    with serve({}, redirects={URL_PATH: URL_PATH}) as server, pytest.raises(FetchError, match='redirects'):
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path))


def test_credentials_header_is_sent(tmp_path: Path) -> None:
    """The repository's credentials are sent as the configured header."""
    settings = settings_for(tmp_path, auth={'r': 'PRIVATE-TOKEN: secret'})

    with serve({URL_PATH: JAR}) as server:
        fetch_all([artifact()], {'r': server.url}, settings)

    assert server.requests[0][1]['private-token'] == 'secret'


def test_credentials_do_not_follow_a_redirect_to_another_server(tmp_path: Path) -> None:
    """After a redirect to another origin the header is no longer sent."""
    settings = settings_for(tmp_path, auth={'r': 'PRIVATE-TOKEN: secret'})

    with serve({URL_PATH: JAR}) as storage, serve({}, redirects={URL_PATH: f'{storage.url}{URL_PATH}'}) as registry:
        fetch_all([artifact()], {'r': registry.url}, settings)

    assert registry.requests[0][1]['private-token'] == 'secret'
    assert 'private-token' not in storage.requests[0][1]


def test_malformed_credentials_are_rejected_without_the_secret(tmp_path: Path) -> None:
    """Credentials that are not a header line raise SettingsError, which does not show them."""
    settings = settings_for(tmp_path, auth={'r': 'topsecret'})

    with serve({URL_PATH: JAR}) as server, pytest.raises(SettingsError) as error:
        fetch_all([artifact()], {'r': server.url}, settings)

    assert 'topsecret' not in str(error.value)
    assert not server.requests


def test_netrc_credentials_are_used(tmp_path: Path) -> None:
    """Without a configured header, ~/.netrc supplies Basic authentication."""
    (Path.home() / '.netrc').write_text('machine 127.0.0.1 login user password pass\n', encoding='utf-8')

    with serve({URL_PATH: JAR}) as server:
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path))

    assert server.requests[0][1]['authorization'].startswith('Basic ')


def test_malformed_netrc(tmp_path: Path) -> None:
    """A netrc file that cannot be parsed is a FetchError that names it."""
    (Path.home() / '.netrc').write_text('machine\n', encoding='utf-8')

    with serve({URL_PATH: JAR}) as server, pytest.raises(FetchError, match='netrc'):
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path))


def test_retry_after_dropped_connection(tmp_path: Path) -> None:
    """A dropped connection is retried as often as the settings allow."""
    with serve({URL_PATH: JAR}, fail_first=1) as server:
        paths = fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path, http_retries=1))

    assert paths[0].read_bytes() == JAR
    assert len(server.requests) == 2


def test_no_retry_without_retries(tmp_path: Path) -> None:
    """With no retries a dropped connection is an error."""
    with serve({URL_PATH: JAR}, fail_first=1) as server, pytest.raises(FetchError):
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path, http_retries=0))

    assert len(server.requests) == 1


def test_timeout(tmp_path: Path) -> None:
    """A server slower than the timeout is a FetchError."""
    with serve({URL_PATH: JAR}, delay=1.5) as server, pytest.raises(FetchError, match='timed out'):
        fetch_all([artifact()], {'r': server.url}, settings_for(tmp_path, http_timeout=0.2))
