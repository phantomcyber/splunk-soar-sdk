"""Validation for additional files included in an SDK package."""

__lazy_modules__ = {"pathlib", "tarfile", "typer"}

from pathlib import Path, PurePosixPath
from tarfile import TarFile

import typer


def validate_archive_root(name: str) -> str:
    """Return a single directory name valid on both POSIX and Windows."""
    if not name or name in {".", ".."} or any(char in name for char in "/\\:\0"):
        raise typer.BadParameter(
            "The SOAR app name must be a single archive directory."
        )
    return name


def validate_static_resources(project: Path, paths: list[Path]) -> list[Path]:
    """Allow regular project files and reserve paths owned by the packager."""
    resources: set[Path] = set()
    for path in paths:
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or any(char in str(path) for char in "\\:\0")
            or path.parts[0] in {"manifest.json", "wheels"}
        ):
            raise typer.BadParameter(f"Invalid static resource path: {path}")
        _regular_project_file(project, path)
        if path in resources:
            raise typer.BadParameter(f"Duplicate static resource path: {path}")
        resources.add(path)
    return sorted(resources)


def _regular_project_file(project: Path, resource: Path) -> Path:
    source = project / resource
    if source.resolve() != source or not source.is_file():
        raise typer.BadParameter(
            f"Static resource must be a regular project file: {resource}"
        )
    return source


def add_static_resources(
    archive: TarFile, project: Path, root: str, resources: list[Path]
) -> None:
    """Archive checked files without following links or shadowing package members."""
    members = {PurePosixPath(member.name): member for member in archive.getmembers()}
    for resource in resources:
        path = PurePosixPath(root, resource.as_posix())
        if path in members or any(
            parent in members and not members[parent].isdir() for parent in path.parents
        ):
            raise typer.BadParameter(f"Static resource already packaged: {resource}")

        source = _regular_project_file(project, resource)
        member = archive.gettarinfo(str(source), path.as_posix())
        if member is None or not member.isreg():
            raise typer.BadParameter(
                f"Static resource must be a regular project file: {resource}"
            )

        with source.open("rb") as stream:
            archive.addfile(member, stream)
        members[path] = member
