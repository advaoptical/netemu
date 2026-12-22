"""Fetching of locked artifacts into the content-addressed cache."""

import hashlib
import netrc
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import IO, TYPE_CHECKING, Self
from urllib.parse import urljoin, urlsplit

from .errors import ChecksumError, FetchError, LocalArtifactMissing, SettingsError
from .lock import CENTRAL_REPOSITORY, CENTRAL_URL, LOCAL_REPOSITORY, Artifact
from .settings import Settings

if TYPE_CHECKING:
    import httpx  # imported at first use instead: it adds about 0.8 s to the start-up

__all__ = ('Fetcher', 'cache_path', 'fetch_all', 'is_cached')

MAX_REDIRECTS = 5
"""How many redirects a download follows."""

CHUNK_SIZE = 1 << 16
"""How many bytes are read from a response at a time."""


def cache_path(settings: Settings, artifact: Artifact) -> Path:
    """Find the cache location of an artifact, which depends on its sha256 only.

    Returns:
        The path of the jar, which may not exist.

    """
    return settings.cache / 'artifacts' / artifact.sha256[:2] / f'{artifact.sha256}.jar'


def is_cached(settings: Settings, artifact: Artifact) -> bool:
    """Check whether the artifact is in the cache, with the size the lock records.

    Returns:
        ``True`` if the cached file exists and has the recorded size.

    """
    path = cache_path(settings, artifact)
    return path.is_file() and (artifact.size is None or path.stat().st_size == artifact.size)


def authority(url: str) -> tuple[str, str]:
    """Split off the part of a URL that identifies the server.

    Returns:
        The scheme and the network location.

    """
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


class Fetcher:
    """Fetches artifacts into the cache from the repositories of a declaration, or from their overrides.

    A repository base that is not an ``http`` or ``https`` URL is a directory in Maven layout.
    Use it as a context manager to close the HTTP client.
    """

    def __init__(self, repositories: Mapping[str, str], settings: Settings) -> None:
        """Remember the declared repositories (id to base) and the settings."""
        self.repositories = repositories
        self.settings = settings
        self.client: httpx.Client | None = None

    def __enter__(self) -> Self:
        """Enter the context.

        Returns:
            The fetcher.

        """
        return self

    def __exit__(self, *exception: object) -> None:
        """Close the HTTP client, if one was used."""
        if self.client is not None:
            self.client.close()
            self.client = None

    def fetch(self, artifact: Artifact) -> Path:
        """Make an artifact available in the cache, downloading and verifying it unless it is cached.

        Returns:
            The path of the cached jar.

        Raises:
            FetchError: If the artifact cannot be fetched, or (as its subclass ChecksumError) does not have the recorded
                sha256 or size.

        """
        target = cache_path(self.settings, artifact)
        if is_cached(self.settings, artifact):
            return target

        base = self.base(artifact)
        target.parent.mkdir(parents=True, exist_ok=True)
        part_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.part', delete=False) as part:
                part_path = Path(part.name)
                if urlsplit(base).scheme in {'http', 'https'}:
                    self.download(f'{base.rstrip("/")}/{artifact.path}', artifact.repository, part)

                else:
                    self.copy(Path(base) / artifact.path, artifact.repository, part)

            self.verify(part_path, artifact)
            try:
                os.replace(part_path, target)

            except OSError as error:
                if not is_cached(self.settings, artifact):
                    raise FetchError(f'Cannot move {artifact.coordinate} into the cache at {target}: {error}') from error

        finally:
            if part_path is not None:
                part_path.unlink(missing_ok=True)

        return target

    def fetch_all(self, artifacts: Iterable[Artifact]) -> tuple[Path, ...]:
        """Make all artifacts available in the cache.

        Returns:
            The paths of the cached jars, in the order of the artifacts.

        """
        return tuple(self.fetch(artifact) for artifact in artifacts)

    def base(self, artifact: Artifact) -> str:
        """Find the base URL or directory of an artifact's repository.

        Returns:
            The override from the settings, else the declared base, else the one of Maven Central for ``central``.

        Raises:
            FetchError: If the repository is neither overridden, declared nor Maven Central.
            LocalArtifactMissing: If the artifact is local only and nothing overrides its repository.

        """
        if (override := self.settings.repo_override(artifact.repository)) is not None:
            return override

        if artifact.repository == LOCAL_REPOSITORY:
            raise LocalArtifactMissing(
                f'{artifact.coordinate} exists only in a local Maven repository: '
                f'set EMUPY_REPO__{LOCAL_REPOSITORY.upper()} to a directory that holds it'
            )

        if (declared := self.repositories.get(artifact.repository)) is not None:
            return declared

        if artifact.repository == CENTRAL_REPOSITORY:
            return CENTRAL_URL

        raise FetchError(f'Repository {artifact.repository!r} of {artifact.coordinate} is not declared')

    def copy(self, source: Path, repository: str, sink: IO[bytes]) -> None:
        """Copy an artifact from a directory repository.

        Raises:
            FetchError: If the file cannot be read.
            LocalArtifactMissing: If the file does not exist in the local repository.

        """
        try:
            with source.open('rb') as file:
                shutil.copyfileobj(file, sink, CHUNK_SIZE)

        except FileNotFoundError as error:
            if repository == LOCAL_REPOSITORY:
                raise LocalArtifactMissing(f'{source} does not exist') from error

            raise FetchError(f'{source} does not exist') from error

        except OSError as error:
            raise FetchError(f'Cannot read {source}: {error}') from error

    def download(self, url: str, repository: str, sink: IO[bytes]) -> None:
        """Download an artifact, restarting after failed connections as often as the settings allow.

        Raises:
            FetchError: If the download fails.

        """
        import httpx

        attempts = self.settings.http_retries + 1
        for attempt in range(1, attempts + 1):
            sink.seek(0)
            sink.truncate()
            try:
                self.attempt(url, repository, sink)

            except httpx.TransportError as error:
                if attempt == attempts:
                    raise FetchError(f'{url}: {error}') from error

            except (httpx.HTTPError, httpx.InvalidURL) as error:
                raise FetchError(f'{url}: {error}') from error

            else:
                return

    def attempt(self, url: str, repository: str, sink: IO[bytes]) -> None:
        """Download once, following redirects by hand so that the credentials stay with the repository's server.

        Raises:
            FetchError: If the response is not a successful one.

        """
        import httpx

        if self.client is None:
            self.client = httpx.Client(timeout=self.settings.http_timeout)

        headers = self.auth_headers(repository)
        auth = None if headers else self.netrc_auth()
        origin = authority(url)
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            with self.client.stream(
                'GET', current, headers=headers if authority(current) == origin else None, auth=auth
            ) as response:
                if response.is_redirect:
                    if (location := response.headers.get('location')) is None:
                        raise FetchError(f'{current}: redirect without a location')

                    current = urljoin(str(response.url), location)
                    continue

                if response.status_code != 200:
                    raise FetchError(f'{current}: HTTP {response.status_code}')

                for chunk in response.iter_bytes(CHUNK_SIZE):
                    sink.write(chunk)

                return

        raise FetchError(f'{url}: more than {MAX_REDIRECTS} redirects')

    def auth_headers(self, repository: str) -> dict[str, str]:
        """Parse the credentials of a repository, which are one HTTP header line.

        Returns:
            The header, or nothing if the repository has no credentials.

        Raises:
            SettingsError: If the credentials are not of the form ``Header-Name: value``.

        """
        if (secret := self.settings.auth_header(repository)) is None:
            return {}

        name, separator, value = secret.get_secret_value().partition(':')
        if not separator or not name.strip():
            raise SettingsError(f'The credentials of repository {repository!r} must look like "Header-Name: value"')

        return {name.strip(): value.strip()}

    def netrc_auth(self) -> 'httpx.NetRCAuth | None':
        """Load the user's netrc file.

        Returns:
            The authentication from ``~/.netrc``, or nothing if there is no such file.

        Raises:
            FetchError: If the file cannot be parsed.

        """
        import httpx

        path = Path.home() / '.netrc'
        if not path.is_file():
            return None

        try:
            return httpx.NetRCAuth(str(path))

        except (OSError, netrc.NetrcParseError) as error:
            raise FetchError(f'Cannot read {path}: {error}') from error

    def verify(self, path: Path, artifact: Artifact) -> None:
        """Check a downloaded file against the size and sha256 of the lock.

        Raises:
            ChecksumError: If either differs.

        """
        if artifact.size is not None and (size := path.stat().st_size) != artifact.size:
            raise ChecksumError(f'{artifact.coordinate} has {size} bytes, but the lock records {artifact.size}')

        with path.open('rb') as file:
            digest = hashlib.file_digest(file, 'sha256').hexdigest()

        if digest != artifact.sha256:
            raise ChecksumError(f'{artifact.coordinate} has sha256 {digest}, but the lock records {artifact.sha256}')


def fetch_all(artifacts: Iterable[Artifact], repositories: Mapping[str, str], settings: Settings) -> tuple[Path, ...]:
    """Make all artifacts available in the cache.

    Returns:
        The paths of the cached jars, in the order of the artifacts.

    """
    with Fetcher(repositories, settings) as fetcher:
        return fetcher.fetch_all(artifacts)
