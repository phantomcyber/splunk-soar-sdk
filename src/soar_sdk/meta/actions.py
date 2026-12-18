__lazy_modules__ = {
    "pydantic",
    "soar_sdk.action_results",
    "soar_sdk.cli.manifests.serializers",
    "soar_sdk.params",
    "soar_sdk.types",
    "typing",
    "warnings",
}

import warnings
from typing import Any, Type  # noqa: UP035

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from soar_sdk.action_results import ActionOutput
from soar_sdk.cli.manifests.serializers import OutputsSerializer, ParamsSerializer
from soar_sdk.params import Params
from soar_sdk.types import NamedCallable


class ActionLock(BaseModel):
    """Synchronization metadata for an action."""

    model_config = ConfigDict(extra="forbid")

    data_path: str | None = Field(default=None, min_length=1)
    timeout: int | None = Field(default=None, ge=0)


class ActionMap(BaseModel):
    """Configure SOAR's native map for an action.

    Args:
        datapaths: Map labels paired with published manifest datapaths.
            The lowercase labels "latitude" and "longitude" are required.
            Use "name" for the pin title and other labels for pin details.
        title: Optional title for the map widget.
        width: Optional widget width in dashboard grid units.
        height: Optional widget height in dashboard grid units.
    """

    model_config = ConfigDict(extra="forbid")

    datapaths: dict[str, str]
    title: str | None = None
    width: int | None = None
    height: int | None = None

    @field_validator("datapaths")
    @classmethod
    def validate_datapaths(cls, datapaths: dict[str, str]) -> dict[str, str]:
        """Validate the labels and their assignment to individual output entries."""
        missing = {"latitude", "longitude"} - datapaths.keys()
        if missing:
            raise ValueError(f"Map requires datapaths for {', '.join(sorted(missing))}")

        labels_by_path: dict[str, str] = {}
        for label, path in datapaths.items():
            if not label.strip():
                raise ValueError(f"Blank map label for datapath {path!r}")
            if not path.strip():
                raise ValueError(f"Blank map datapath for label {label!r}")
            if path in labels_by_path:
                raise ValueError(
                    f"Map datapath {path!r} is assigned to both "
                    f"{labels_by_path[path]!r} and {label!r}"
                )
            labels_by_path[path] = label
        return datapaths


def _validate_map_options(
    render_as: str | None, map_config: ActionMap | None, *, has_view_handler: bool
) -> None:
    if render_as == "map":
        if has_view_handler:
            raise ValueError("render_as='map' cannot be combined with view_handler")
        if map_config is None:
            raise ValueError("render_as='map' requires map_config")
    elif map_config is not None:
        raise ValueError("map_config requires render_as='map'")


class ActionMeta(BaseModel):
    """Metadata for an action, to be serialized in the manifest."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    action: str
    identifier: str
    description: str
    type: str  # contain, correct, generic, investigate or test
    read_only: bool
    versions: str = "EQ(*)"
    verbose: str = ""
    parameters: Type[Params] = Field(default=Params)  # noqa: UP006
    output: Type[ActionOutput] = Field(default=ActionOutput)  # noqa: UP006
    render_as: str | None = None
    view_handler: NamedCallable | None = None
    map_config: ActionMap | None = Field(default=None, exclude=True)
    summary_type: Type[ActionOutput] | None = Field(default=None, exclude=True)  # noqa: UP006
    lock: ActionLock | None = None
    enable_concurrency_lock: bool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def normalize_legacy_concurrency_lock(self) -> "ActionMeta":
        """Warn for the legacy lock flag while rejecting ambiguous configuration."""
        if getattr(self, "enable_concurrency_lock", False):
            if getattr(self, "lock", None) is not None:
                raise ValueError(
                    "lock and enable_concurrency_lock cannot both be configured"
                )
            warnings.warn(
                "enable_concurrency_lock is deprecated and will be removed in a "
                "future major release. Remove this argument to retain the platform's "
                "default concurrency behavior. Use lock=ActionLock(...) only when "
                "exclusive action locking is required.",
                DeprecationWarning,
                stacklevel=2,
            )
        return self

    @model_validator(mode="after")
    def validate_map_options(self) -> "ActionMeta":
        """Validate the native map options against the action's rendering mode."""
        _validate_map_options(
            getattr(self, "render_as", None),
            getattr(self, "map_config", None),
            has_view_handler=getattr(self, "view_handler", None) is not None,
        )
        return self

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        """Serializes the action metadata to a dictionary."""
        data = super().model_dump(*args, **kwargs)
        data.pop("lock", None)
        data["parameters"] = ParamsSerializer.serialize_fields_info(self.parameters)
        data["output"] = OutputsSerializer.serialize_datapaths(
            self.parameters, self.output, summary_class=self.summary_type
        )
        if self.view_handler:
            self.render_as = "custom"

        if self.render_as:
            data["render"] = {
                "type": self.render_as,
            }

        if self.view_handler:
            module = self.view_handler.__module__
            module_parts = module.split(".")
            if len(module_parts) > 1:
                relative_module = ".".join(module_parts[1:])
            else:
                relative_module = module
            data["render"]["view"] = f"{relative_module}.{self.view_handler.__name__}"

        if self.map_config is not None:
            labels_by_path = {
                path: label for label, path in self.map_config.datapaths.items()
            }
            published_paths = {entry["data_path"] for entry in data["output"]}
            unknown_paths = labels_by_path.keys() - published_paths
            if unknown_paths:
                path = min(unknown_paths)
                raise ValueError(
                    f"Unknown map datapath {path!r} for label {labels_by_path[path]!r}"
                )
            data["output"] = [
                {**entry, "map_info": labels_by_path[path]}
                if (path := entry["data_path"]) in labels_by_path
                else entry
                for entry in data["output"]
            ]
            data["render"].update(
                self.map_config.model_dump(exclude={"datapaths"}, exclude_none=True)
            )

        # Remove view_handler from the output since in render
        data.pop("view_handler", None)
        data.pop("render_as", None)

        if self.lock is not None:
            data["lock"] = {
                "enabled": True,
                "concurrency": False,
                **self.lock.model_dump(exclude_none=True),
            }
        elif self.enable_concurrency_lock:
            data["lock"] = {"enabled": True}

        return data
