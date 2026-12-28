__lazy_modules__ = {
    "ast",
    "click",
    "datetime",
    "importlib.metadata",
    "json",
    "os",
    "pathlib",
    "re",
    "rich",
    "rich.console",
    "rich.markup",
    "rich.panel",
    "shutil",
    "soar_sdk.asset",
    "soar_sdk.cli.init.wizard",
    "soar_sdk.cli.manifests.deserializers",
    "soar_sdk.cli.utils",
    "soar_sdk.code_renderers.action_renderer",
    "soar_sdk.code_renderers.app_renderer",
    "soar_sdk.code_renderers.asset_renderer",
    "soar_sdk.code_renderers.pre_commit_renderer",
    "soar_sdk.code_renderers.toml_renderer",
    "soar_sdk.compat",
    "soar_sdk.meta.app",
    "soar_sdk.paths",
    "subprocess",
    "sys",
    "typer",
    "typing",
    "uuid",
}

import ast
import datetime
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Annotated, cast

import click
import typer
from rich import print as rprint
from rich.console import Console
from rich.markup import escape as rescape
from rich.panel import Panel

from soar_sdk.asset import FieldCategory
from soar_sdk.cli.init.wizard import (
    DEFAULT_COPYRIGHT,
    DEFAULT_PUBLISHER,
    DEFAULT_TYPE,
    DEFAULT_UV_INDEX,
    DEFAULT_VENDOR,
    DEFAULT_VERSION,
    InitWizardConfig,
    run_init_wizard,
)
from soar_sdk.cli.manifests.deserializers import AppMetaDeserializer
from soar_sdk.cli.utils import normalize_field_name
from soar_sdk.code_renderers.action_renderer import ActionRenderer
from soar_sdk.code_renderers.app_renderer import AppContext, AppRenderer
from soar_sdk.code_renderers.asset_renderer import AssetContext, AssetRenderer
from soar_sdk.code_renderers.pre_commit_renderer import (
    PreCommitConfigContext,
    PreCommitConfigRenderer,
)
from soar_sdk.code_renderers.toml_renderer import TomlContext, TomlRenderer
from soar_sdk.compat import PythonVersion
from soar_sdk.meta.app import AppMeta
from soar_sdk.paths import APP_INIT_TEMPLATES

console = Console()  # For printing lots of pretty colors and stuff
WORK_DIR = Path.cwd()
_AUTHORS_OPTION = typer.Option(default_factory=list)
_PYTHON_VERSIONS_OPTION = typer.Option(
    ...,
    "--python-version",
    "-p",
    help="Supported Python versions for the app.",
    default_factory=PythonVersion.all,
)
_DEPENDENCIES_OPTION = typer.Option(default_factory=list)
_APPID_OPTION = typer.Option(default_factory=uuid.uuid4)
_INIT_OPTION_NAMES = (
    "name",
    "description",
    "authors",
    "python_versions",
    "dependencies",
    "appid",
    "app_dir",
    "copyright",
    "version",
    "type",
    "vendor",
    "publisher",
    "uv_index",
    "product",
    "fips_compliant",
    "encrypt_cache_state",
    "encrypt_ingest_state",
    "overwrite",
    "private",
    "lean",
)


init = typer.Typer(invoke_without_command=True)


@init.callback()
def init_callback(
    ctx: typer.Context,
    name: Annotated[
        str | None,
        typer.Option(help="Name of the app to initialize."),
    ] = None,
    description: Annotated[
        str | None,
        typer.Option(help="Description of the app to initialize."),
    ] = None,
    authors: list[str] = _AUTHORS_OPTION,
    python_versions: list[PythonVersion] = _PYTHON_VERSIONS_OPTION,
    dependencies: list[str] = _DEPENDENCIES_OPTION,
    appid: uuid.UUID = _APPID_OPTION,
    app_dir: Annotated[
        Path,
        typer.Option(
            file_okay=False,
            dir_okay=True,
            writable=True,
            readable=True,
            resolve_path=True,
            help="Directory in which to initialize the SDK app.",
            show_default="current directory/<app name>",
        ),
    ] = WORK_DIR,
    copyright: str = DEFAULT_COPYRIGHT,  # noqa: A002
    version: str = DEFAULT_VERSION,
    # TODO: Enum for app types
    type: str = DEFAULT_TYPE,  # noqa: A002
    vendor: str = DEFAULT_VENDOR,
    publisher: str = DEFAULT_PUBLISHER,
    uv_index: Annotated[
        str,
        typer.Option(
            help=(
                "URL of a custom Python Package Index your app should use when downloading dependencies. Apps distributed on Splunkbase should not change this setting."
            ),
        ),
    ] = DEFAULT_UV_INDEX,
    product: str | None = None,
    fips_compliant: bool = False,
    encrypt_cache_state: Annotated[
        bool,
        typer.Option(
            "--encrypt-cache-state/--no-encrypt-cache-state",
            help="Encrypt asset.cache_state at rest.",
        ),
    ] = True,
    encrypt_ingest_state: Annotated[
        bool,
        typer.Option(
            "--encrypt-ingest-state/--no-encrypt-ingest-state",
            help="Encrypt asset.ingest_state at rest.",
        ),
    ] = True,
    overwrite: bool = False,
    private: Annotated[
        bool,
        typer.Option(
            "--private/--public",
            help=(
                "Generate pre-commit config for a private app by omitting Splunkbase-only static tests."
            ),
        ),
    ] = False,
    non_interactive: Annotated[
        bool,
        typer.Option(
            "--non-interactive",
            help=(
                "Disable the guided wizard and require all needed options to be provided."
            ),
        ),
    ] = False,
    sdk_source: Annotated[
        Path | None,
        typer.Option(exists=True, resolve_path=True, help="Use a local SDK project."),
    ] = None,
    lean: Annotated[
        bool,
        typer.Option(
            "--lean/--full",
            help=(
                "Skip git/pre-commit/ruff setup and defer installing dependencies into "
                "a local .venv. Intended for programmatic callers that never run code "
                "from the scaffolded project in place (e.g. agent-driven scaffolding); "
                "pyproject.toml and uv.lock are still fully written and resolved."
            ),
        ),
    ] = False,
) -> None:
    """Initialize a new SOAR app."""
    if _should_run_init_wizard(ctx):
        if non_interactive or not _is_tty():
            _print_non_interactive_init_help(ctx)
            raise typer.Exit(code=1)

        wizard_config = run_init_wizard(console=console, default_app_dir=app_dir)
        if wizard_config is None:
            raise typer.Exit()
        _init_sdk_app_from_wizard_config(wizard_config)
        return

    name = _require_init_option(name, "--name")
    description = _require_init_option(description, "--description")
    if ctx.get_parameter_source("app_dir") is click.core.ParameterSource.DEFAULT:
        app_dir = app_dir / name

    init_sdk_app(
        name,
        description,
        authors,
        python_versions,
        dependencies,
        appid,
        app_dir,
        copyright,
        version,
        type,
        vendor,
        publisher,
        APP_INIT_TEMPLATES / "basic_app/logo.svg",
        APP_INIT_TEMPLATES / "basic_app/logo_dark.svg",
        uv_index,
        product,
        fips_compliant,
        encrypt_cache_state,
        encrypt_ingest_state,
        overwrite,
        private,
        lean=lean,
        sdk_source=sdk_source,
    )


def _should_run_init_wizard(ctx: typer.Context) -> bool:
    return all(
        ctx.get_parameter_source(option_name) is click.core.ParameterSource.DEFAULT
        for option_name in _INIT_OPTION_NAMES
    )


def _is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _print_non_interactive_init_help(ctx: typer.Context) -> None:
    console.print(
        "[red]Interactive app initialization is unavailable.[/]\n"
        "Run non-interactively with the required options:\n\n"
        "  soarapps init --name <app_name> --description <description>\n"
    )
    console.print(ctx.get_help())


def _require_init_option(value: str | None, option_name: str) -> str:
    if value:
        return value
    raise typer.BadParameter(
        f"{option_name} is required unless running the guided wizard with no options.",
        param_hint=option_name,
    )


def _init_sdk_app_from_wizard_config(config: InitWizardConfig) -> None:
    init_sdk_app(
        config.name,
        config.description,
        config.authors,
        config.python_versions,
        config.dependencies,
        config.appid,
        config.app_dir,
        config.copyright,
        config.version,
        config.type,
        config.vendor,
        config.publisher,
        APP_INIT_TEMPLATES / "basic_app/logo.svg",
        APP_INIT_TEMPLATES / "basic_app/logo_dark.svg",
        config.uv_index,
        config.product,
        config.fips_compliant,
        config.encrypt_cache_state,
        config.encrypt_ingest_state,
        config.overwrite,
        config.private,
    )


def init_sdk_app(
    name: str,
    description: str,
    authors: list[str],
    python_versions: list[PythonVersion],
    dependencies: list[str],
    appid: uuid.UUID,
    app_dir: Path,
    copyright: str,  # noqa: A002
    version: str,
    # TODO: Enum for app types
    type: str,  # noqa: A002
    vendor: str,
    publisher: str,
    logo: Path,
    logo_dark: Path,
    uv_index: str,
    product: str | None = None,
    fips_compliant: bool = False,
    encrypt_cache_state: bool = True,
    encrypt_ingest_state: bool = True,
    overwrite: bool = False,
    private: bool = False,
    lean: bool = False,
    app_content: list[ast.stmt] | None = None,
    asset_class: ast.ClassDef | None = None,
    display_name: str | None = None,
    sdk_source: Path | None = None,
) -> None:
    """Initialize a new SOAR app in the specified directory."""
    app_dir.mkdir(exist_ok=True)

    if next(app_dir.iterdir(), None) is not None:
        if overwrite:
            shutil.rmtree(app_dir)
            app_dir.mkdir()
        else:
            rprint(
                f"[red]Output directory {app_dir} is not empty. Use --overwrite to force conversion."
            )
            raise typer.Exit(code=1)

    console.print(Panel(f"Creating new app at {app_dir}", expand=False))
    console.rule()

    rprint("[blue]Creating app directory structure")
    src_dir = app_dir / "src"
    src_dir.mkdir()
    (src_dir / "__init__.py").write_text('from . import app\n\n__all__ = ["app"]\n')

    pre_commit_config = PreCommitConfigRenderer(
        PreCommitConfigContext(private=private)
    ).render()
    (app_dir / ".pre-commit-config.yaml").write_text(pre_commit_config)
    shutil.copy(
        APP_INIT_TEMPLATES / "basic_app/.gitignore",
        app_dir / ".gitignore",
    )

    # Use Jinja2 to render the pyproject.toml file
    rprint("[blue]Creating pyproject.toml")
    toml_context = TomlContext(
        name=name,
        version=version,
        description=description,
        copyright=copyright.format(year=datetime.datetime.now(datetime.UTC).year),
        uv_index=uv_index,
        python_versions=python_versions,
        authors=authors,
        dependencies=dependencies,
    )
    toml_text = TomlRenderer(toml_context).render()
    (app_dir / "pyproject.toml").write_text(toml_text)

    # Copy app logos
    rprint("[blue]Copying app logos")
    shutil.copy(logo, app_dir / logo.name)
    shutil.copy(logo_dark, app_dir / logo_dark.name)

    rprint("[blue]Creating app code")
    app_context = AppContext(
        name=display_name or name,
        app_type=type,
        logo=logo.name,
        logo_dark=logo_dark.name,
        product_vendor=vendor,
        product_name=product or name,
        publisher=publisher,
        appid=str(appid),
        fips_compliant=fips_compliant,
        encrypt_cache_state=encrypt_cache_state,
        encrypt_ingest_state=encrypt_ingest_state,
    )

    if app_content is None:
        app_context.app_content = [ActionRenderer.AST_STUBS["test connectivity"]]
    else:
        app_context.app_content = app_content

    if asset_class is not None:
        app_context.asset_cls = asset_class

    app_module = AppRenderer(app_context).render()
    app_module = ast.fix_missing_locations(app_module)
    app_text = ast.unparse(app_module)
    (app_dir / "src/app.py").write_text(app_text)

    release_notes_dir = app_dir / "release_notes"
    release_notes_dir.mkdir(exist_ok=True)
    (release_notes_dir / "unreleased.md").write_text("**Unreleased**\n")

    uv_path = shutil.which("uv")
    if not uv_path:
        rprint("[red]uv command not found. Please install uv to continue.[/]")
        # This should never happen, since this command will be running from within uv, but we have to null check anyways
        raise typer.Exit(code=1)

    if not lean:
        git_path = shutil.which("git")
        if not git_path:
            rprint("[red]git command not found. Please install git to continue.[/]")
            raise typer.Exit(code=1)

        rprint("[blue]Initializing git repository")
        subprocess.run([git_path, "init"], check=True, cwd=app_dir)  # noqa: S603

    uv_add = [uv_path, "add"]
    if lean:
        uv_add += ["--no-sync", "--no-workspace"]

    rprint("[blue]Installing SOAR SDK")
    sdk_requirement = (
        str(sdk_source)
        if sdk_source is not None
        else f"splunk-soar-sdk=={importlib.metadata.version('splunk-soar-sdk')}"
    )
    subprocess.run(  # noqa: S603
        [*uv_add, sdk_requirement], check=True, cwd=app_dir
    )

    rprint("[blue]Adding pre-commit and ruff")
    subprocess.run(  # noqa: S603
        [*uv_add, "--dev", "pre-commit", "ruff"], check=True, cwd=app_dir
    )

    if not lean:
        rprint("[blue]Installing pre-commit hooks")
        subprocess.run(  # noqa: S603
            [uv_path, "run", "pre-commit", "install"], check=True, cwd=app_dir
        )

        rprint("[blue]Running ruff format on the app code")
        subprocess.run([uv_path, "run", "ruff", "format"], check=True, cwd=app_dir)  # noqa: S603

    rprint(f"[green]Successfully created app at[/] {app_dir}")


convert = typer.Typer(invoke_without_command=True)


@convert.callback()
def convert_connector_to_sdk(
    app_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            dir_okay=True,
            writable=True,
            readable=True,
            resolve_path=True,
        ),
    ],
    output_dir: Annotated[
        Path | None,
        typer.Argument(
            file_okay=False,
            dir_okay=True,
            writable=True,
            readable=True,
            resolve_path=True,
            help="Directory to output the converted SDK app.",
        ),
    ] = None,
    overwrite: bool = False,
    uv_index: str = "https://pypi.python.org/simple",
) -> None:
    """Convert a SOAR connector to a SOAR SDK app.

    This command will convert a SOAR connector directory into a SOAR SDK app directory.
    The connector directory should contain the necessary files and structure for conversion.
    """
    if output_dir is None:
        output_dir = app_dir / "sdk_app"

    console.line()
    console.print(Panel(f"Converting connector at {app_dir}", expand=False))

    json_path = get_app_json(app_dir)

    deserialized_app_meta = AppMetaDeserializer.from_app_json(json_path)
    app_meta = deserialized_app_meta.app_meta

    # Convert the main module path to the SDK format, but save a reference to the original
    app_meta.main_module = "src.app:app"

    app_python_versions = PythonVersion.from_csv(app_meta.python_version)
    enforced_python_versions = PythonVersion.all()
    if set(app_python_versions) != set(enforced_python_versions):
        rprint(
            f"[yellow]The provided app declares support for Python versions '{app_meta.python_version}'.[/]"
        )
        rprint(
            f"[yellow]The converted app will support the default versions {[str(v) for v in enforced_python_versions]}.[/]"
        )

    init_sdk_app(
        name=app_meta.project_name,
        display_name=app_meta.name,
        description=app_meta.description,
        authors=[author.name for author in app_meta.contributors],
        python_versions=enforced_python_versions,
        dependencies=[],
        app_dir=output_dir,
        copyright=app_meta.license,
        version=app_meta.app_version,
        appid=uuid.UUID(app_meta.appid),
        type=app_meta.type,
        vendor=app_meta.product_vendor,
        uv_index=uv_index,
        product=app_meta.product_name,
        publisher=app_meta.publisher,
        logo=app_dir / app_meta.logo,
        logo_dark=app_dir / (app_meta.logo_dark or app_meta.logo),
        fips_compliant=app_meta.fips_compliant,
        overwrite=overwrite,
        asset_class=generate_asset_definition_ast(app_meta),
        app_content=generate_action_definitions_ast(app_meta),
    )

    with console.status("[green]Adding dependencies to app."):
        resolve_dependencies(app_dir, output_dir)

    actions_with_custom_views = deserialized_app_meta.actions_with_custom_views
    if actions_with_custom_views:
        rprint(
            f"[yellow]The following actions have custom views: {', '.join(actions_with_custom_views)}[/]"
        )
        rprint("[yellow]You will need to manually implement these in the new app.[/]")

    if deserialized_app_meta.has_rest_handlers:
        rprint(
            "[yellow]The app has REST handlers defined. You will need to manually re-implement these as Webhooks in the new app.[/]"
        )

    if deserialized_app_meta.has_webhooks:
        rprint(
            "[yellow]The app has Webhooks defined. You will need to manually re-implement these in the new app.[/]"
        )

    console.print(
        Panel(
            f"[green]Successfully converted app [/]{app_dir}[green] -> [/]{output_dir}",
            expand=False,
        )
    )


def resolve_dependencies(app_dir: Path, output_dir: Path) -> None:
    """Write the app metadata to a pyproject.toml file in the output directory."""
    validated_deps = {"splunk-soar-sdk"}

    if (req_txt := app_dir / "requirements.txt").exists():
        deps = req_txt.read_text().splitlines()

        # Be extra careful to avoid untrusted inputs
        for _dep in deps:
            dep = _dep.strip()
            if not dep or dep.startswith("#"):
                continue
            if not re.match(r"^[a-zA-Z0-9_.=<>~\-\[\]]+$", dep):
                rprint(f"[yellow]Skipping invalid dependency: {rescape(dep)}[/]")
                continue
            validated_deps.add(dep)

    subprocess.run(  # noqa: S603 [inputs validated above]
        ["uv", "add", *validated_deps],  # noqa: S607
        env={"PATH": os.environ["PATH"]},
        cwd=output_dir,
        check=True,
        capture_output=True,
    )


def get_app_json(app_dir: Path) -> Path:
    """Find the app's JSON metadata file in the given directory.

    Args:
        app_dir (Path): The directory to search for app.json.

    Returns:
        app_json (Path): The path to the app's JSON metadata file.
    """
    for path in app_dir.glob("*.json"):
        # Some connectors have postman JSONs. Skip those quickly
        if ".postman_collection." in path.name:
            continue

        # Only way to find an app's JSON is to crack it open and check the contents
        try:
            manifest = json.loads(path.read_text())
            if not (isinstance(manifest, dict) and "main_module" in manifest):
                raise ValueError()

            return path
        except Exception as e:
            console.print(e)
            print(f"[dim]Skipping {path} as it is not a valid app manifest.[/]")

    raise FileNotFoundError(
        f"No valid app manifest found in {app_dir}. Please ensure the directory contains a valid app JSON file."
    )


def generate_asset_definition_ast(app_meta: AppMeta) -> ast.ClassDef:
    """Generate the asset definition AST from the app metadata.

    Args:
        app_meta (AppMeta): The app metadata containing configuration specifications.

    Returns:
        ast.stmt: The AST node representing the Asset class with its fields.
    """
    asset_context: list[AssetContext] = []
    for name, config_spec in app_meta.configuration.items():
        normalized = normalize_field_name(name)
        if config_spec["data_type"].startswith("ph"):
            # Skip the cosmetic placeholder fields
            continue

        asset_context.append(
            AssetContext(
                name=normalized.normalized,
                description=config_spec.get("description"),
                required=config_spec.get("required", False),
                default=config_spec.get("default"),
                data_type=config_spec["data_type"],
                value_list=config_spec.get("value_list"),
                alias=normalized.original if normalized.modified else None,
                category=config_spec.get("category", FieldCategory.CONNECTIVITY),
            )
        )

    renderer = AssetRenderer(asset_context)
    asset_def = next(renderer.render_ast())
    return cast(ast.ClassDef, asset_def)


def generate_action_definitions_ast(app_meta: AppMeta) -> list[ast.stmt]:
    """Generate action definitions from the app metadata and return them as a list of AST statements."""
    action_defs: list[ast.stmt] = []

    for action_meta in app_meta.actions:
        renderer = ActionRenderer(action_meta)

        # Render the action's AST
        action_asts = list(renderer.render_ast())

        # Push reserved actions to the front of the list
        if action_meta.action in ActionRenderer.AST_STUBS:
            action_defs[:0] = action_asts
        else:
            action_defs.extend(action_asts)

    return action_defs
