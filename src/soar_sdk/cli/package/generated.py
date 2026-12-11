"""Inputs for SDK packages generated from an external connector specification."""

__lazy_modules__ = {"json", "pathlib", "soar_sdk.meta.app", "typer", "typing"}

import json
from pathlib import Path
from typing import Any

import typer

from soar_sdk.meta.app import AppMeta

_BUILD_FIELDS = {
    "logo",
    "logo_dark",
    "main_module",
    "min_phantom_version",
    "packaged_by",
    "pip313_dependencies",
    "pip315_dependencies",
    "python_version",
    "utctime_updated",
}


def read_generated_manifest(path: Path, app_meta: AppMeta) -> dict[str, Any]:
    """Check that the supplied contract describes the same app and action registry."""
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise typer.BadParameter("Could not read generated manifest JSON.") from error

    if not isinstance(manifest, dict) or not isinstance(
        manifest.get("configuration"), dict
    ):
        raise typer.BadParameter("Expected a generated manifest with configuration.")
    if manifest.get("appid") != app_meta.appid or manifest.get("name") != app_meta.name:
        raise typer.BadParameter("Generated manifest must identify the SDK app.")

    actions = manifest.get("actions")
    if not isinstance(actions, list) or any(
        not isinstance(action, dict)
        or not isinstance(action.get("identifier"), str)
        or not action["identifier"]
        for action in actions
    ):
        raise typer.BadParameter("Generated manifest actions must have identifiers.")

    identifiers = {action["identifier"] for action in actions}
    registered = {action.identifier for action in app_meta.actions}
    if len(identifiers) != len(actions) or identifiers != registered:
        raise typer.BadParameter(
            "Generated action IDs must match the SDK app's actions."
        )
    return manifest


def package_manifest(
    app_meta: AppMeta, generated: dict[str, Any] | None
) -> dict[str, Any]:
    """Retain the generated contract while deriving build fields with the SDK."""
    manifest = app_meta.to_json_manifest()
    if generated is None:
        return manifest

    for key, value in generated.items():
        if key not in _BUILD_FIELDS and not (
            key.startswith("pip") and key.endswith("_dependencies")
        ):
            manifest[key] = value
    return manifest


def validate_static_resources(project: Path, paths: list[Path]) -> list[Path]:
    """Allow regular project files and reserve paths owned by the packager."""
    resources: set[Path] = set()
    for path in paths:
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in str(path)
            or path.parts[0] in {"manifest.json", "wheels"}
        ):
            raise typer.BadParameter(f"Invalid static resource path: {path}")
        source = project / path
        if source.resolve() != source or not source.is_file():
            raise typer.BadParameter(
                f"Static resource must be a regular project file: {path}"
            )
        if path in resources:
            raise typer.BadParameter(f"Duplicate static resource path: {path}")
        resources.add(path)
    return sorted(resources)
