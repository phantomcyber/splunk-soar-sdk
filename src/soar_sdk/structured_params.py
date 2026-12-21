"""Action parameter models for APIs that expose nested objects and arrays."""

__lazy_modules__ = {
    "pydantic",
    "pydantic.fields",
    "pydantic_core",
    "soar_sdk.field_utils",
    "soar_sdk.meta.datatypes",
    "soar_sdk.params",
    "types",
    "typing",
}

from types import UnionType
from typing import Annotated, Any, Union, cast, get_args, get_origin

from pydantic import ConfigDict
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from soar_sdk.field_utils import parse_json_schema_extra
from soar_sdk.meta.datatypes import as_datatype
from soar_sdk.params import InputFieldSpecification, Params


class StructuredParams(Params):
    """A Params model that can declare objects and lists of typed items.

    Use another StructuredParams class for an object and a list annotation for
    an array. Annotate a list item with Field to describe the item in SOAR.
    Pydantic handles runtime validation and defaults for these models.
    """

    model_config = ConfigDict(extra="allow")

    @classmethod
    def _apply_optional_defaults(cls, values: Any) -> Any:  # noqa: ANN401
        return values

    @classmethod
    def _to_json_schema(cls) -> dict[str, InputFieldSpecification]:
        return {
            field.alias or name: _serialize_field(field, order)
            for order, (name, field) in enumerate(cls.model_fields.items())
        }


def _serialize_field(field: FieldInfo, order: int = 0) -> InputFieldSpecification:
    annotation = field.annotation
    extra = parse_json_schema_extra(field.json_schema_extra)
    required = extra.get("required", field.is_required())
    if get_origin(annotation) in (Union, UnionType):
        (annotation,) = (arg for arg in get_args(annotation) if arg is not type(None))

    schema: InputFieldSpecification = {
        "description": field.description or "",
        "order": extra.get("order", order),
        "required": required,
        "primary": extra.get("primary", False),
        "contains": extra.get("cef_types", []),
        "value_list": extra.get("value_list", []),
        "data_type": "",
    }
    if get_origin(annotation) is list:
        (item,) = get_args(annotation)
        if get_origin(item) is Annotated:
            item_type, *metadata = get_args(item)
            item_field = FieldInfo.from_annotation(Annotated[item_type, *metadata])
        else:
            item_field = FieldInfo(annotation=item)
        schema["data_type"] = "array"
        schema["items"] = [_serialize_field(item_field)]
    elif isinstance(annotation, type) and issubclass(annotation, StructuredParams):
        schema["data_type"] = "object"
        schema["parameters"] = annotation._to_json_schema()
    else:
        schema["data_type"] = as_datatype(cast(type, annotation))

    if "manifest_default" in extra:
        schema["default"] = extra["manifest_default"]
    elif field.default not in (PydanticUndefined, None):
        schema["default"] = field.default

    if "display_name" in extra:
        schema["display_name"] = extra["display_name"]
    return schema
