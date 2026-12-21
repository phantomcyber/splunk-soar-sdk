"""Validation for additional files included in an SDK package."""

__lazy_modules__ = {"pathlib", "typer"}

from pathlib import Path

import typer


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
