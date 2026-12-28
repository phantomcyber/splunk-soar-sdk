__lazy_modules__ = {
    "collections.abc",
    "dataclasses",
    "json",
    "pathlib",
    "pydantic",
    "rich",
    "rich.markup",
    "soar_sdk.action_results",
    "soar_sdk.asset",
    "soar_sdk.cli.utils",
    "soar_sdk.compat",
    "soar_sdk.meta.actions",
    "soar_sdk.meta.app",
    "soar_sdk.meta.datatypes",
    "soar_sdk.params",
    "typing",
}

import dataclasses
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

import pydantic
from rich import print as rprint
from rich.markup import escape as rescape

from soar_sdk.action_results import ActionOutput, OutputField, OutputFieldSpecification
from soar_sdk.asset import FieldCategory
from soar_sdk.cli.utils import NormalizationResult, normalize_field_name
from soar_sdk.compat import PythonVersion, remove_when_soar_newer_than
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.meta.app import AppMeta
from soar_sdk.meta.datatypes import PASSWORD_DATATYPES, to_python_type
from soar_sdk.params import Param, Params


class DeserializedAppMeta(NamedTuple):
    """Named tuple containing a deserialized app metadata and related info.

    Used to return multiple values from AppMetaDeserializer.from_app_json.
    """

    app_meta: AppMeta
    actions_with_custom_views: list[str]
    has_rest_handlers: bool
    has_webhooks: bool


class AppMetaDeserializer:
    """Namespace class responsible for deserializing an AppMeta from a JSON manifest file."""

    @staticmethod
    def from_app_json(json_path: Path) -> DeserializedAppMeta:
        """Deserialize an AppMeta from a JSON manifest file.

        Args:
            json_path: The path to the JSON manifest file.

        Returns:
            A DeserializedAppMeta named tuple containing the AppMeta and info
            about actions with custom views, REST handlers, and webhooks.
        """
        manifest: dict[str, Any] = json.loads(json_path.read_text())
        AppMetaDeserializer._normalize_legacy_manifest(manifest)

        deserialized_actions = [
            ActionDeserializer.from_action_json(action)
            for action in manifest.get("actions", [])
            if isinstance(action, dict)
        ]

        manifest["actions"] = [action.action_meta for action in deserialized_actions]
        actions_with_custom_views = [
            action.action_meta.identifier
            for action in deserialized_actions
            if action.has_custom_view
        ]
        app_meta = AppMeta(project_name=json_path.parent.name, **manifest)

        remove_when_soar_newer_than(
            "7.1.0",
            "Revisit this after upgrading to Pydantic 2.x. If the issue is still present, we might need to consider making `AssetFieldSpecification` a Pydantic model instead of a TypedDict, but that's a pretty big change.",
        )
        # Pydantic converts the default value into a string for some reason, even for non-string types.
        # We will go through and convert it back.
        # This has the side effect of implicitly validating that the default value matches the type.
        for _, spec in app_meta.configuration.items():
            if "default" not in spec:
                continue
            if spec["data_type"] == "numeric":
                spec["default"] = pydantic.TypeAdapter(int | float).validate_python(
                    spec["default"]
                )
            if spec["data_type"] == "boolean":
                spec["default"] = bool(spec["default"])

        has_rest_handlers = isinstance(manifest.get("rest_handler"), str)
        has_webhooks = isinstance(manifest.get("webhooks"), dict)

        return DeserializedAppMeta(
            app_meta=app_meta,
            actions_with_custom_views=actions_with_custom_views,
            has_rest_handlers=has_rest_handlers,
            has_webhooks=has_webhooks,
        )

    @staticmethod
    def _normalize_legacy_manifest(manifest: dict[str, Any]) -> None:
        """Adapt older connector metadata before validating it as SDK metadata."""
        versions = manifest.get("python_version")
        if isinstance(versions, str):
            versions = versions.split(",")
        if isinstance(versions, list):
            supported = []
            unsupported = []
            for value in versions:
                version = str(value).strip()
                if not version:
                    continue
                try:
                    supported.append(PythonVersion.from_str(version))
                except ValueError:
                    unsupported.append(version)
            if unsupported:
                rprint(
                    f"[yellow]Ignoring unsupported Python versions: {rescape(', '.join(unsupported))}.[/]"
                )
                manifest["python_version"] = supported or PythonVersion.all()

        configuration = manifest.get("configuration", {})
        if isinstance(configuration, dict):
            for name, field in configuration.items():
                if isinstance(field, dict) and "category" not in field:
                    field["category"] = FieldCategory.CONNECTIVITY
                    rprint(
                        f"[yellow]Configuration field {rescape(repr(name))} has no category. Using 'connectivity'.[/]"
                    )


class FieldSpec(NamedTuple):
    """Named tuple representing the metadata required to create a pydantic field specification."""

    type_: type
    default: Any


@dataclasses.dataclass
class OutputFieldModel:
    """Canonical representation of an output field specification in an app manifest."""

    data_path: str
    data_type: str
    contains: list[str] | None = None
    example_values: Sequence[str | int | float | bool] | None = None
    column_name: str | None = None
    column_order: int | None = None
    value_list: Sequence[str | int | float | bool] | None = None


# Recursive type representing nested output field structures:
# leaf nodes are OutputFieldModel, interior nodes are dicts or lists of nested fields.
type NestedField = list[NestedField] | dict[str, NestedField] | OutputFieldModel


class DeserializedActionMeta(NamedTuple):
    """Named tuple containing a deserialized action metadata and related info.

    Used to return multiple values from ActionDeserializer.from_app_json.
    """

    action_meta: ActionMeta
    has_custom_view: bool


class ActionDeserializer:
    """Namespace class responsible for deserializing an ActionMeta from a JSON action definition."""

    @classmethod
    def from_action_json(cls, action: dict[str, Any]) -> DeserializedActionMeta:
        """Deserialize an ActionMeta from a JSON action definition.

        Args:
            action: The JSON dictionary representing the action.

        Returns:
            A DeserializedActionMeta named tuple containing the ActionMeta and
            info about whether the action has a custom view.
        """
        action.pop("lock", None)

        action["parameters"] = cls.parse_parameters(
            action["action"], action.get("parameters", {})
        )
        action["output"] = cls.parse_output(action["action"], action.get("output", []))
        return DeserializedActionMeta(
            action_meta=ActionMeta.model_validate(action),
            has_custom_view=action.get("render", {}).get("type") == "custom",
        )

    @classmethod
    def parse_parameters(
        cls, action_name: str, parameters: dict[str, Any]
    ) -> type[Params]:
        """Parses the parameters from a dictionary to generate a Params model class."""
        # If no parameters, return base Params class
        if not parameters:
            return Params

        # Create field definitions for each parameter
        fields: dict[str, FieldSpec] = {}
        for param_name, param_spec in parameters.items():
            if param_spec["data_type"].startswith("ph"):
                # Skip parameters that are placeholders
                continue
            normalized = normalize_field_name(param_name)
            if normalized.modified:
                param_spec["alias"] = normalized.original
            fields[normalized.normalized] = cls._create_param_field(param_spec)

        # Dynamically create a subclass of Params
        action_name = cls._clean_action_name(action_name).normalized
        return pydantic.create_model(
            f"{action_name}Params",
            __base__=Params,
            **(
                cast(dict[str, Any], fields)
            ),  # our type hints are more precise than pydantic's
        )

    @staticmethod
    def _create_param_field(param_spec: dict[str, Any]) -> FieldSpec:
        """Create a parameter field from a parameter specification."""
        # Get the Python type from data_type
        data_type = param_spec.get("data_type", "string").lower()
        python_type = to_python_type(data_type)

        # Create Param field with all the metadata
        param_field = Param(
            description=param_spec.get("description"),
            required=param_spec.get("required", False),
            primary=param_spec.get("primary", False),
            default=param_spec.get("default"),
            value_list=param_spec.get("value_list"),
            cef_types=param_spec.get("contains"),  # 'contains' maps to 'cef_types'
            allow_list=param_spec.get("allow_list", False),
            sensitive=data_type in PASSWORD_DATATYPES,
            alias=param_spec.get("alias"),
        )

        return FieldSpec(python_type, param_field)

    @classmethod
    def parse_output(
        cls, action_name: str, output: list[OutputFieldSpecification]
    ) -> type[ActionOutput]:
        """Parses a list of OutputFieldSpecification to generate an ActionOutput model class."""
        # Filter out automatic fields and extract the action's real output fields
        output_fields = cls._filter_output_fields(output)

        # If no interesting output, return base ActionOutput class
        if not output_fields:
            return ActionOutput

        # Build a map from datapath to spec, ensuring no duplicates and preparing for nested structure
        fields_by_datapath: dict[str, OutputFieldModel] = {}
        for field_spec in output_fields:
            if field_spec["data_path"] in fields_by_datapath:
                raise ValueError(
                    f"Duplicate output field data path: action_result.data.*.{field_spec['data_path']}"
                )
            fields_by_datapath[field_spec["data_path"]] = OutputFieldModel(**field_spec)

        output_structure = cls._build_output_structure(fields_by_datapath)
        return cls._build_output_class(action_name, output_structure)

    @staticmethod
    def _build_output_structure(
        datapath_specs: dict[str, OutputFieldModel],
    ) -> dict[str, NestedField]:
        """Parse a datapath string into a dictionary.

        Args:
            datapath_specs: The set of datapaths and their types to parse.

        Returns:
            dict: A dictionary representing the blown-up data structure of the datapaths, where the leaf values are their specifications
        """

        def set_nested_value(
            field_struct: dict[str, NestedField],
            path_parts: list[str],
            field_spec: OutputFieldModel,
        ) -> NestedField:
            """Recursively set a field spec in the nested output field structure."""
            # Base case: we're at a leaf node and can return the field spec directly
            if not path_parts:
                return field_spec

            current_key = path_parts.pop(0)

            # Recursive case: this portion of the datapath is a list (indicated by '*')
            if current_key == "*":
                return [set_nested_value({}, path_parts, field_spec)]

            # Recursive case: this portion of the datapath is an object key
            next_field_struct = cast(
                dict[str, NestedField],
                field_struct.get(current_key, {}),
            )
            field_struct[current_key] = set_nested_value(
                next_field_struct, path_parts, field_spec
            )
            return field_struct

        def merge(base: NestedField, new_structure: NestedField) -> NestedField:
            """Merge two nested structures, handling arrays and objects."""
            if isinstance(new_structure, list) and isinstance(base, list):
                # Both are arrays - merge their first elements
                # These shouldn't be empty, hence the pragmas, but we handle them gracefully
                if not base:  # pragma: no cover
                    return new_structure
                if not new_structure:  # pragma: no cover
                    return base
                # isinstance(x, list) narrows to list[Unknown], so cast items
                base_item = cast(NestedField, base[0])
                new_item = cast(NestedField, new_structure[0])
                return [merge(base_item, new_item)]

            if isinstance(new_structure, dict) and isinstance(base, dict):
                # Both are dicts - merge recursively
                # isinstance(x, dict) narrows to dict[Unknown, Unknown], so cast
                base_dict = cast(dict[str, NestedField], base)
                new_dict = cast(dict[str, NestedField], new_structure)
                result = base_dict.copy()
                for key, value in new_dict.items():
                    if key in result:
                        result[key] = merge(result[key], value)
                    else:
                        result[key] = value
                return result

            # One is OutputFieldModel or they're different types - new takes precedence
            # Should never happen in reality, hence the pragma, but we handle it gracefully
            return new_structure  # pragma: no cover

        result: dict[str, NestedField] = {}

        for datapath, field_spec in datapath_specs.items():
            path_parts = datapath.split(".")
            nested_structure = cast(
                dict[str, NestedField],
                set_nested_value({}, path_parts, field_spec),
            )
            # Both inputs are dicts, so the result will always be a dict
            result = cast(dict[str, NestedField], merge(result, nested_structure))

        return result

    @classmethod
    def _build_output_class(
        cls,
        action_name: str,
        output_structure: dict[str, NestedField],
    ) -> type[ActionOutput]:
        """Build dynamic pydantic models for an action output, from the output data paths.

        This function is part of a depth-first recursive approach to build nested
        models, in tandem with _build_output_field.

        Returns:
            A dynamically created ActionOutput class with nested structure based on the output fields.
        """
        fields: dict[str, FieldSpec] = {}
        for field_name, field_struct in output_structure.items():
            normalized_name, field_spec = cls._build_output_field(
                field_name, field_struct
            )
            fields[normalized_name] = field_spec

        return pydantic.create_model(
            f"{cls._clean_action_name(action_name).normalized}Output",
            __base__=ActionOutput,
            **(cast(dict[str, Any], fields)),
        )

    @classmethod
    def _build_output_field(
        cls, field_name: str, output_structure: NestedField
    ) -> tuple[str, FieldSpec]:
        """Build dynamic specs for an action output field, from an output data path.

        This function is part of a depth-first recursive approach to build nested
        models, in tandem with _build_output_class.

        Returns:
            A tuple containing the normalized field name and its FieldSpec.
        """
        normalized_name = normalize_field_name(field_name)

        # Base case: primitive (leaf node) output field
        if isinstance(output_structure, OutputFieldModel):
            py_type = to_python_type(output_structure.data_type)
            return normalized_name.normalized, FieldSpec(
                py_type,
                OutputField(
                    cef_types=output_structure.contains,
                    example_values=output_structure.example_values,
                    value_list=output_structure.value_list,
                    alias=normalized_name.original
                    if normalized_name.modified
                    else None,
                ),
            )

        # Recursive case: list node
        if isinstance(output_structure, list):
            # By convention, a list output structure should contain exactly one item.
            if len(output_structure) != 1:  # pragma: no cover
                raise ValueError(
                    f"List output structure for field '{field_name}' must contain exactly one item, got {len(output_structure)}"
                )
            output_spec = output_structure.pop()
            field_name, field_spec = cls._build_output_field(field_name, output_spec)
            field_type = (
                field_spec.type_
            )  # this helps mypy, but it's still not quite happy
            return field_name, FieldSpec(
                type_=list[field_type],  # type: ignore[valid-type]
                default=field_spec.default,
            )

        # Recursive case: object node
        if isinstance(output_structure, dict):
            model = cls._build_output_class(field_name, output_structure)
            return normalized_name.normalized, FieldSpec(model, ...)

        raise TypeError(  # pragma: no cover
            f"Unexpected output structure type: {type(output_structure)} for field '{field_name}'"
        )

    @staticmethod
    def _filter_output_fields(
        output: list[OutputFieldSpecification],
    ) -> list[OutputFieldSpecification]:
        """Filter out automatic fields and extract the action's real output fields."""
        output_fields: list[OutputFieldSpecification] = []
        for output_spec in output:
            data_path = output_spec["data_path"].removeprefix("action_result.")

            # Only process data.* fields
            if data_path.startswith("data.*."):
                field = output_spec.copy()
                field["data_path"] = data_path.removeprefix("data.*.")
                output_fields.append(field)

            # Implicitly skips the automatic output fields;
            # like parameter, status, message, and summary

        return output_fields

    @staticmethod
    def _clean_action_name(action_name: str) -> NormalizationResult:
        """Clean action name for use in class names."""
        return normalize_field_name(
            action_name.title().replace(" ", "").replace("_", "")
        )
