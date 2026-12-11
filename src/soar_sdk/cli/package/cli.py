__lazy_modules__ = {
    "asyncio",
    "contextlib",
    "datetime",
    "httpx2",
    "humanize",
    "io",
    "itertools",
    "json",
    "os",
    "pathlib",
    "rich.console",
    "rich.panel",
    "soar_sdk.cli.manifests.processors",
    "soar_sdk.cli.package.generated",
    "soar_sdk.cli.package.utils",
    "soar_sdk.cli.path_utils",
    "soar_sdk.meta.dependencies",
    "soar_sdk.meta.dependencies.index_auth",
    "soar_sdk.paths",
    "tarfile",
    "time",
    "tqdm",
    "typer",
    "typing",
}

import asyncio
import contextlib
import json
import os
import tarfile
import time
from datetime import timedelta
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import Annotated

import httpx2
import humanize
import typer
from rich.console import Console
from rich.panel import Panel
from tqdm import tqdm

from soar_sdk.cli.manifests.processors import ManifestProcessor
from soar_sdk.cli.package.generated import (
    package_manifest,
    read_generated_manifest,
    validate_static_resources,
)
from soar_sdk.cli.package.utils import (
    phantom_get_login_session,
    phantom_get_token_session,
    phantom_install_app,
)
from soar_sdk.cli.path_utils import context_directory
from soar_sdk.meta.dependencies import DependencyWheel
from soar_sdk.meta.dependencies.index_auth import (
    MissingIndexCredentialsError,
    RegistryAuth,
    UvIndexAuth,
)
from soar_sdk.paths import (
    APP_LICENSE,
    APP_NOTICE,
    APP_README,
    APP_RELEASE_NOTES,
    APP_TEMPLATES,
    SDK_TEMPLATES,
)

package = typer.Typer()
console = Console()  # For printing lots of pretty colors and stuff


async def collect_all_wheels(
    wheels: list[DependencyWheel], index_auth: UvIndexAuth
) -> list[tuple[str, bytes]]:
    """Asynchronously collect all wheels from the given list of DependencyWheel objects.

    Downloads/builds each unique wheel once while updating every DependencyWheel instance
    so the manifest records the final wheel filenames.
    """
    dedupe_map: dict[int, list[DependencyWheel]] = {}
    for wheel in wheels:
        key = hash(wheel)
        dedupe_map.setdefault(key, []).append(wheel)

    auth_by_registry = {
        registry: index_auth.for_registry(registry)
        for registry in dict.fromkeys(wheel.registry for wheel in wheels)
    }
    progress = tqdm(
        total=len(dedupe_map),
        desc="Downloading wheels",
        unit="wheel",
        colour="green",
        ncols=80,
    )

    async def collect_from_wheel(
        cache_key: int, wheel: DependencyWheel, auth: RegistryAuth | None
    ) -> tuple[int, list[tuple[str, bytes]]]:
        result: list[tuple[str, bytes]] = []
        async for path, data in wheel.collect_wheels(auth=auth):  # pragma: no cover
            result.append((path, data))
        progress.update(1)
        return cache_key, result

    with contextlib.closing(progress):
        gathered_results = await asyncio.gather(
            *(
                collect_from_wheel(
                    key, wheel_group[0], auth_by_registry[wheel_group[0].registry]
                )
                for key, wheel_group in dedupe_map.items()
            )
        )

    cache = dict(gathered_results)

    for key, wheel_group in dedupe_map.items():
        representative = wheel_group[0]
        if representative.sdist is not None or representative.source_dir is not None:
            for path, _ in cache[key]:
                wheel_name = Path(path).name
                for wheel in wheel_group:
                    wheel._record_built_wheel(wheel_name)

    return list(chain.from_iterable(cache.values()))


@package.command()
def build(
    project_context: Annotated[
        Path,
        typer.Argument(
            default_factory=Path.cwd, show_default="current working directory"
        ),
    ],
    output_file: Annotated[
        Path | None,
        typer.Option("--output-file", "-o", show_default="derived from pyproject.toml"),
    ] = None,
    with_sdk_wheel_from: Annotated[
        Path | None,
        typer.Option(
            "--with-sdk-wheel-from",
            "-w",
            help="Optional path to an SDK wheel to include",
        ),
    ] = None,
    generated_manifest: Annotated[
        Path | None,
        typer.Option(help="Preserve the contract from a generated SOAR manifest."),
    ] = None,
    static_resource: Annotated[
        list[Path] | None,
        typer.Option(
            help="Include a project-relative file at its original archive path."
        ),
    ] = None,
) -> None:
    """Build a SOAR app package in TGZ format.

    Args:
        project_context: Path to the app project directory
        output_file: Path where the app TGZ should be created
        with_sdk_wheel_from: Optional path in which to find a wheel for this SDK
        generated_manifest: Optional generated manifest defining the app contract
        static_resource: Additional project-relative paths to include in the archive
    Options:
        --output-file, -o: Path where the packaged app will be saved
    """
    # Start timing the build process
    start_time = time.time()
    project_context = project_context.resolve()
    resources = validate_static_resources(project_context, static_resource or [])
    if generated_manifest is not None:
        generated_manifest = generated_manifest.resolve()
    if with_sdk_wheel_from:
        with_sdk_wheel_from = with_sdk_wheel_from.resolve()

    console.print(Panel("[bold]Building SOAR App Package[/]", expand=False))
    console.print(f"[blue]App directory:[/] {project_context}")

    # Resolve the output path relative to the user's working directory, not the project context
    cwd = Path.cwd()
    if output_file is not None:
        output_file = output_file.resolve()
        console.print(f"[blue]Output file:[/] {output_file}")

    try:
        index_auth = UvIndexAuth(project_context)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        httpx2.InvalidURL,
    ):
        # A configuration error or its traceback may contain an index URL with credentials.
        raise typer.BadParameter("Could not read uv index configuration") from None

    with context_directory(project_context):
        app_meta = ManifestProcessor("manifest.json", ".").build(
            is_sdk_locally_built=with_sdk_wheel_from is not None
        )
        generated = (
            read_generated_manifest(generated_manifest, app_meta)
            if generated_manifest is not None
            else None
        )
        app_name = app_meta.name

        if output_file is None:
            output_file = cwd / f"{app_name}.tgz"
            console.print(f"[blue]Output file:[/] {output_file}")

        console.print(f"Generated manifest for app:[green] {app_name}[/]")

        def filter_source_files(t: tarfile.TarInfo) -> tarfile.TarInfo | None:
            if t.isdir() and "__pycache__" not in t.name:
                return t
            if t.isfile() and t.name.endswith(".py"):
                return t
            return None

        all_wheels = (
            app_meta.pip313_dependencies.wheel + app_meta.pip315_dependencies.wheel
        )
        console.print(
            f"[yellow]Collecting [bold]{len(all_wheels)}[/bold] wheel{'' if len(set(all_wheels)) == 1 else 's'} for package[/]"
        )
        try:
            wheel_data = asyncio.run(collect_all_wheels(all_wheels, index_auth))
        except MissingIndexCredentialsError as exc:
            raise typer.BadParameter(str(exc)) from None

        with tarfile.open(output_file, "w:gz") as app_tarball:
            # Add all collected wheel data to the tarball
            for path, data in tqdm(
                wheel_data,
                colour="blue",
                ncols=80,
                desc="Adding wheels to package",
                unit="file",
            ):
                info = tarfile.TarInfo(f"{app_name}/{path}")
                info.size = len(data)
                app_tarball.addfile(info, BytesIO(data))

            console.print("Adding app files to package")
            for logo in dict.fromkeys((app_meta.logo, app_meta.logo_dark)):
                app_tarball.add(logo, f"{app_name}/{logo}")
            app_tarball.add(
                "src", f"{app_name}/src", recursive=True, filter=filter_source_files
            )

            def add_templates_to_package(
                source_path: Path, message: str, target_base: str = "templates"
            ) -> None:
                console.print(message)
                app_tarball.add(
                    str(source_path),
                    f"{app_name}/{target_base}",
                    recursive=True,
                )

            # Add app templates directory if it exists
            if APP_TEMPLATES.exists():
                add_templates_to_package(
                    APP_TEMPLATES, "Adding app templates to package"
                )

            # Add SDK base template to package
            console.print("Adding SDK base template to package")
            app_tarball.add(
                str(SDK_TEMPLATES / "base" / "base_template.html"),
                f"{app_name}/templates/base/base_template.html",
            )

            # Add documentation and license files if they exist
            for doc in [APP_LICENSE, APP_NOTICE, APP_README]:
                if doc.exists():
                    console.print(f"Adding {doc.name} to package")
                    app_tarball.add(str(doc), f"{app_name}/{doc}")

            # Add release_notes directory if it exists
            if APP_RELEASE_NOTES.exists() and APP_RELEASE_NOTES.is_dir():
                console.print("Adding release notes to package")
                app_tarball.add(
                    str(APP_RELEASE_NOTES),
                    f"{app_name}/release_notes",
                    recursive=True,
                )

            if with_sdk_wheel_from:
                console.print(f"[dim]Adding SDK wheel from {with_sdk_wheel_from}[/]")
                wheel_name = with_sdk_wheel_from.name

                wheel_archive_path = f"wheels/shared/{wheel_name}"
                app_tarball.add(with_sdk_wheel_from, f"{app_name}/{wheel_archive_path}")

                wheel_entry = DependencyWheel(
                    module="soar_sdk",
                    input_file=wheel_archive_path,
                    input_file_aarch64=wheel_archive_path,
                )
                app_meta.pip313_dependencies.wheel.append(wheel_entry)
                app_meta.pip315_dependencies.wheel.append(wheel_entry)

            packaged_paths = set(app_tarball.getnames())
            for resource in resources:
                archive_path = f"{app_name}/{resource.as_posix()}"
                if archive_path in packaged_paths:
                    raise typer.BadParameter(
                        f"Static resource already packaged: {resource}"
                    )
                app_tarball.add(resource, archive_path)

            console.print("Writing manifest")
            manifest_json = json.dumps(
                package_manifest(app_meta, generated), indent=4
            ).encode()
            manifest_info = tarfile.TarInfo(f"{app_name}/manifest.json")
            manifest_info.size = len(manifest_json)
            app_tarball.addfile(manifest_info, BytesIO(manifest_json))

    # Calculate elapsed time
    elapsed = humanize.precisedelta(timedelta(seconds=time.time() - start_time))

    console.print(f"[green]✓ App name:[/] {app_name}")
    console.print(f"[green]✓ Package successfully built and saved to:[/] {output_file}")
    console.print(f"[blue]⏱ Total build time:[/] {elapsed}")


async def upload_app(
    soar_instance: str,
    app_tarball: Path,
    force: bool = False,
    username: str = "",
    password: str = "",
    token: str = "",
    verify: bool = True,
) -> httpx2.Response:
    """Asynchronously upload an app tgz to a Splunk SOAR system, via REST API."""
    base_url = (
        soar_instance
        if soar_instance.startswith("https://")
        else f"https://{soar_instance}"
    )

    payload = {"app": app_tarball.read_bytes()}
    if token:
        session_ctx = phantom_get_token_session(base_url, token, verify=verify)
    else:
        session_ctx = phantom_get_login_session(
            base_url, username, password, verify=verify
        )
    async with session_ctx as client:
        response = await phantom_install_app(client, "app_install", payload, force)
    return response


@package.command()
def install(
    app_tarball: Path,
    soar_instance: Annotated[
        str,
        typer.Argument(envvar="SOAR_INSTANCE"),
    ],
    username: Annotated[
        str,
        typer.Option(envvar="PHANTOM_USERNAME"),
    ] = "",
    force: bool = False,
    insecure: Annotated[
        bool,
        typer.Option("--insecure", help="Disable TLS certificate verification."),
    ] = False,
) -> None:
    """Install the app tgz to the specified Splunk SOAR system.

    ..note:
        Authentication can be provided in several ways:

        - Set the PH_AUTH_TOKEN environment variable to use token-based auth
          (recommended for CI/CD and SAML-only instances).
        - Set the PHANTOM_USERNAME and PHANTOM_PASSWORD environment variables for
          password-based auth.
        - Otherwise, you will be prompted for username and password interactively.

        The SOAR instance can also be set via the SOAR_INSTANCE environment variable.
    """
    app_tarball = app_tarball.resolve()
    if not app_tarball.exists():
        raise typer.BadParameter(f"App tarball {app_tarball} does not exist")

    if not app_tarball.is_file():
        raise typer.BadParameter(f"{app_tarball} is not a file")

    token = os.getenv("PH_AUTH_TOKEN", "")

    if token:
        app_install_request = asyncio.run(
            upload_app(
                soar_instance,
                app_tarball,
                force,
                token=token,
                verify=not insecure,
            )
        )
    else:
        if not username:
            username = typer.prompt("Please enter your SOAR username")

        if not (password := os.getenv("PHANTOM_PASSWORD", "")):
            password = typer.prompt("Please enter your SOAR password", hide_input=True)

        app_install_request = asyncio.run(
            upload_app(
                soar_instance,
                app_tarball,
                force,
                username=username,
                password=password,
                verify=not insecure,
            )
        )

    try:
        app_install_request.raise_for_status()
    except Exception as exception:
        console.print(f"[bold red]Error:[/] {exception}", style="red")
        raise typer.Exit(1) from exception

    console.print(f"App installed successfully on {soar_instance}")
