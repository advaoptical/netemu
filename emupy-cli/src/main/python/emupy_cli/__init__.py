"""Command line for emupy: fetch the locked dependencies of a Java project and run Java with them."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

import rich_click as click

from emupy import JavaProject, Settings, find_java
from emupy.env import ENV_PREFIX
from emupy.errors import EmuError
from emupy.producer import check_lock, produce_lock
from emupy.project import LOCK_FILE

__all__ = ('main',)


class Overrides(TypedDict, total=False):
    """The settings that were given as options; a setting that is left out keeps its place in the order of sources."""

    config: Path
    cache: Path
    java_home: Path
    gradle: str
    repo: dict[str, str]


@contextmanager
def reported() -> Generator[None]:
    """Turn an error of emupy into the message and exit code 1 of the command.

    A ``ValueError`` is invalid settings (pydantic's ``ValidationError``) or an invalid or empty Java version range.

    Yields:
        Nothing; the body of the ``with`` block runs here.

    Raises:
        ClickException: With the message of the error.

    """
    try:
        yield

    except (EmuError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def repositories(_context: click.Context, _parameter: click.Parameter, values: tuple[str, ...]) -> dict[str, str]:
    """Split the ``ID=URL`` values of ``--repo``.

    Returns:
        The base URL by repository id; a later value of the same id wins.

    Raises:
        BadParameter: If a value is not of the form ``ID=URL``.

    """
    result: dict[str, str] = {}
    for value in values:
        repository_id, separator, url = value.partition('=')
        if not (separator and repository_id and url):
            raise click.BadParameter(f'{value!r} is not of the form ID=URL')

        result[repository_id] = url

    return result


def project_options[Function: Callable[..., object]](function: Function) -> Function:
    """Add the options that select the Java project of a command.

    Returns:
        The decorated command function.

    """
    function = click.option('--package', help='Installed Python package that ships the declaration and the lock.')(function)
    return click.option(
        '--project',
        type=click.Path(path_type=Path, exists=True, file_okay=False),
        help='Folder with the declaration and the lock. [default: .]',
    )(function)


def load_project(settings: Settings, project: Path | None, package: str | None) -> JavaProject:
    """Read the project that a command works on.

    Returns:
        The project of the package, or of the folder (the current one by default).

    Raises:
        UsageError: If both a folder and a package are given.

    """
    if project is not None and package is not None:
        raise click.UsageError('Give either --project or --package, not both.')

    if package is not None:
        return JavaProject.from_package(package, settings=settings)

    return JavaProject.from_directory(project or Path(), settings=settings)


@click.group()
@click.version_option(package_name=__package__)
@click.option('--config', type=click.Path(path_type=Path, dir_okay=False), help=f'Settings file (env: {ENV_PREFIX}CONFIG).')
@click.option('--cache', type=click.Path(path_type=Path, file_okay=False), help=f'Cache folder (env: {ENV_PREFIX}CACHE).')
@click.option('--java-home', type=click.Path(path_type=Path, file_okay=False), help=f'JDK folder (env: {ENV_PREFIX}JAVA_HOME).')
@click.option('--gradle', help=f'Gradle command for `lock`, on PATH or a path (env: {ENV_PREFIX}GRADLE). [default: gradle]')
@click.option(
    '--repo',
    callback=repositories,
    multiple=True,
    metavar='ID=URL',
    help=f'Base URL of a repository, replacing the declared one; repeatable (env: {ENV_PREFIX}REPO__<ID>).',
)
@click.pass_context
def main(
    ctx: click.Context, config: Path | None, cache: Path | None, java_home: Path | None, gradle: str | None, repo: dict[str, str]
) -> None:
    """Lock, fetch and run the Java dependencies of a project.

    Settings come from these options, then from environment variables, then from the settings file.
    """
    overrides: Overrides = {}
    if config is not None:
        overrides['config'] = config

    if cache is not None:
        overrides['cache'] = cache

    if java_home is not None:
        overrides['java_home'] = java_home

    if gradle is not None:
        overrides['gradle'] = gradle

    if repo:
        overrides['repo'] = repo

    with reported():
        ctx.obj = Settings(**overrides)


@main.command()
@click.option(
    '--project',
    type=click.Path(path_type=Path, exists=True, file_okay=False),
    help='Folder with the declaration and the lock. [default: .]',
)
@click.option('--no-verify', is_flag=True, help='Do not fetch the locked jars into an empty cache to prove that the lock works.')
@click.option('--check', is_flag=True, help='Write nothing: check that the lock fits and its jars can be fetched.')
@click.pass_obj
def lock(settings: Settings, project: Path | None, no_verify: bool, check: bool) -> None:
    """Resolve the declaration with Gradle and write the lock file next to it.

    Raises:
        UsageError: If --check and --no-verify are both given.

    """
    directory = project or Path()
    with reported():
        if check:
            if no_verify:
                raise click.UsageError('--check proves the lock by fetching, so it cannot be combined with --no-verify.')

            result = check_lock(directory, settings=settings)
            click.echo(f'{directory / LOCK_FILE} fits its declaration; {len(result.artifacts)} jar(s) can be fetched.')

        else:
            result = produce_lock(directory, settings=settings, verify=not no_verify)
            click.echo(f'Locked {len(result.artifacts)} jar(s) in {directory / LOCK_FILE}')


@main.command()
@project_options
@click.pass_obj
def classpath(settings: Settings, project: Path | None, package: str | None) -> None:
    """Fetch what is missing and print the locked jars, one path per line."""
    with reported():
        paths = load_project(settings, project, package).classpath()

    for path in paths:
        click.echo(path)


@main.command()
@project_options
@click.pass_obj
def fetch(settings: Settings, project: Path | None, package: str | None) -> None:
    """Fetch the locked jars into the cache."""
    with reported():
        paths = load_project(settings, project, package).classpath()

    click.echo(f'{len(paths)} jar(s) in {settings.cache}')


@main.command(context_settings={'allow_interspersed_args': False})
@project_options
@click.option('--java-version', 'requires', metavar='RANGE', help='Java releases to accept, narrowing the declared ones.')
@click.option('--jvm-arg', 'jvm_args', multiple=True, metavar='OPTION', help='Option for the JVM; repeatable.')
@click.argument('main_class', metavar='MAIN')
@click.argument('args', nargs=-1)
@click.pass_context
def run(
    ctx: click.Context,
    project: Path | None,
    package: str | None,
    requires: str | None,
    jvm_args: tuple[str, ...],
    main_class: str,
    args: tuple[str, ...],
) -> None:
    """Run MAIN, a main class or the name of an entry point of the declaration, with the locked jars as classpath.

    Everything after MAIN goes to the program. The exit code is the one of the program.
    """
    settings = ctx.ensure_object(Settings)
    with reported():
        java_project = load_project(settings, project, package)
        result = java_project.run_java(main_class, *args, jvm_args=jvm_args, java=java_project.java(requires))

    ctx.exit(result.returncode)


@main.command(context_settings={'allow_interspersed_args': False, 'ignore_unknown_options': True})
@project_options
@click.option('--java-version', 'requires', metavar='RANGE', help='Java releases to accept, narrowing the declared ones.')
@click.option('--jvm-arg', 'jvm_args', multiple=True, metavar='OPTION', help='Option for the JVM; repeatable.')
@click.option('-m', '--module', metavar='MODULE', help='Run a module as __main__ instead of a script, like python -m.')
@click.argument('args', nargs=-1, metavar='[SCRIPT] [ARGS]...')
@click.pass_context
def run_jep(
    ctx: click.Context,
    project: Path | None,
    package: str | None,
    requires: str | None,
    jvm_args: tuple[str, ...],
    module: str | None,
    args: tuple[str, ...],
) -> None:
    """Run SCRIPT, a Python script, or with -m a module, inside a JVM with JEP and the locked jars as classpath.

    The jep package of the Python that runs emupy is used, and that Python is the one the JVM embeds. Everything after
    SCRIPT, or after the options if -m is given, goes to the script or module. The exit code is the one of the
    script or module.
    """
    settings = ctx.ensure_object(Settings)
    with reported():
        java_project = load_project(settings, project, package)
        install = java_project.java(requires)
        if module is not None:
            result = java_project.run_jep_module(module, *args, jvm_args=jvm_args, java=install)

        else:
            if not args:
                ctx.fail('Missing SCRIPT, or give -m MODULE.')

            script, *script_args = args
            if not Path(script).is_file():
                ctx.fail(f'SCRIPT {script!r} is not a file.')

            result = java_project.run_jep(script, *script_args, jvm_args=jvm_args, java=install)

    ctx.exit(result.returncode)


@main.command()
@click.option('--requires', metavar='RANGE', help='Java releases to accept, e.g. 25-27.')
@click.pass_obj
def java(settings: Settings, requires: str | None) -> None:
    """Print the version and the location of the Java that would be used."""
    with reported():
        install = find_java(requires, settings=settings)

    click.echo(f'{install.version} {install.home or install.executable}')
