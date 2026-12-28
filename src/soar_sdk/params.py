__lazy_modules__ = {
    "pydantic",
    "pydantic.fields",
    "pydantic.main",
    "pydantic_core",
    "soar_sdk.compat",
    "soar_sdk.field_utils",
    "soar_sdk.meta.datatypes",
    "types",
    "typing",
    "typing_extensions",
}

from types import UnionType
from typing import Any, ClassVar, NotRequired, Union, get_args, get_origin

from pydantic import Field, PrivateAttr, SecretStr, model_validator
from pydantic.fields import FieldInfo
from pydantic.main import BaseModel
from pydantic_core import PydanticUndefined
from typing_extensions import TypedDict

from soar_sdk.compat import remove_when_soar_newer_than
from soar_sdk.field_utils import (
    parse_json_schema_extra,
    resolve_required,
)
from soar_sdk.meta.datatypes import as_datatype

remove_when_soar_newer_than(
    "7.0.0", "NotRequired from typing_extensions is in typing in Python 3.11+"
)

MAX_COUNT_VALUE = 4294967295
_REDACTED_ACTION_PARAMETER = "********"


def Param(
    description: str | None = None,
    required: bool | None = None,
    primary: bool = False,
    default: Any | None = None,  # noqa: ANN401
    value_list: list | None = None,
    cef_types: list | None = None,
    allow_list: bool = False,
    sensitive: bool = False,
    alias: str | None = None,
    column_name: str | None = None,
) -> Any:  # noqa: ANN401
    """Representation of a single complex action parameter.

    Use this function to define the default value for an action parameter that requires
    extra metadata for the manifest. This function is a thin wrapper around pydantic.Field.

    :param description: A short description of this parameter.
      The description is shown in the user interface when running an action manually.
    :param default: To set the default value of a variable in the UI, use this key.
      The user will be able to modify this value, so the app will need to validate it.
      This key also works in conjunction with value_list.
    :param required: Whether or not this parameter is mandatory for this action
      to function. If this parameter is not provided, the action fails.
      Deprecated: this will be removed in the next major version. Prefer
      using Optional type hints (``str | None``) to indicate optional fields.
    :param primary: Specifies if the action acts primarily on this parameter or not.
      It is used in conjunction with the contains field to display a list of contextual
      actions where the user clicks on a piece of data in the UI.
    :param value_list: To allow the user to choose from a pre-defined list of values
      displayed in a drop-down for this parameter, specify them as a list for example,
      ["one", "two", "three"]. An action can be run from the playbook, in which case
      the user can pass an arbitrary value for the parameter, so the app needs
      to validate this parameter on its own.
    :param contains: Specifies what kind of content this field contains.
    :param data_type: 	The type of variable. Supported types are string, password,
      numeric, and boolean.
    :param allow_list: Use this key to specify if the parameter supports specifying
      multiple values as a comma separated string.
    :param kwargs: additional kwargs accepted by pydantic.Field
    :param column_name: Optional name for the parameter when displayed in an output table.
    :return: returns the FieldInfo object as pydantic.Field
    """
    json_schema_extra: dict[str, Any] = {}
    if required is not None:
        json_schema_extra["required"] = required
    if primary is not None:
        json_schema_extra["primary"] = primary
    if value_list:
        json_schema_extra["value_list"] = value_list
    if cef_types is not None:
        json_schema_extra["cef_types"] = cef_types
    if allow_list is not None:
        json_schema_extra["allow_list"] = allow_list
    if sensitive is not None:
        json_schema_extra["sensitive"] = sensitive
    if column_name is not None:
        json_schema_extra["column_name"] = column_name

    # Use ... for required fields
    field_default: Any = (
        ... if default is None and (required is True or required is None) else default
    )

    validate_default = None
    if required is False and default is None:
        # Preserve legacy optional behavior for non-optional type hints
        validate_default = False

    return Field(
        default=field_default,
        description=description,
        alias=alias,
        json_schema_extra=json_schema_extra if json_schema_extra else None,
        validate_default=validate_default,
    )


class InputFieldSpecification(TypedDict):
    """Canonical data format for the JSON dictionary given to action runs by the SOAR platform."""

    order: int
    name: NotRequired[str]
    description: str
    data_type: str
    contains: NotRequired[list[str]]
    required: bool
    primary: bool
    value_list: NotRequired[list[str]]
    allow_list: NotRequired[bool]
    display_name: NotRequired[str]
    parameters: NotRequired[dict[str, "InputFieldSpecification"]]
    items: NotRequired[list["InputFieldSpecification"]]
    default: NotRequired[str | int | float | bool | list | dict]
    column_name: NotRequired[str]
    column_order: NotRequired[int]


def _parameter_annotation(
    field_type: type | None,
    field_name: str,
) -> tuple[type, bool]:
    if field_type is None:
        raise TypeError(f"Parameter {field_name} has no type annotation")
    if get_origin(field_type) in (Union, UnionType):
        members = [
            member for member in get_args(field_type) if member is not type(None)
        ]
        if len(members) != 1:
            raise TypeError(
                f"Action parameter field {field_name} is invalid: only Optional[T] is supported for unions."
            )
        return members[0], True
    return field_type, False


def _parameter_data_type(annotation: type, field_name: str) -> str:
    if get_origin(annotation) is list:
        return "array"
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "object"
    try:
        return as_datatype(annotation)
    except TypeError as err:
        raise TypeError(
            f"Failed to serialize action parameter {field_name}: {err}"
        ) from None


def _serialize_parameter(
    field: FieldInfo,
    field_name: str | None,
    order: int,
    *,
    use_annotation_required: bool,
) -> InputFieldSpecification:
    annotation, optional = _parameter_annotation(field.annotation, field_name or "item")
    data_type = _parameter_data_type(annotation, field_name or "item")
    extra = parse_json_schema_extra(field.json_schema_extra)
    if extra.get("sensitive", False):
        if annotation is not str:
            raise TypeError(
                f"Sensitive parameter {field_name} must be type str, not {annotation.__name__}"
            )
        data_type = "password"

    description = field.description
    if description is None or (use_annotation_required and description == ""):
        description = (
            Params._default_field_description(field_name) if field_name else ""
        )
    schema = InputFieldSpecification(
        order=extra.get("order", order),
        description=description,
        data_type=data_type,
        required=resolve_required(
            extra,
            optional
            if use_annotation_required and data_type not in {"array", "object"}
            else not field.is_required(),
        ),
        primary=bool(extra.get("primary", False)),
        allow_list=bool(extra.get("allow_list", False)),
    )
    if field_name is not None:
        schema["name"] = field_name

    if data_type == "array":
        item_types = get_args(annotation)
        if len(item_types) != 1:
            raise TypeError(
                f"Array parameter {field_name or 'item'} must declare one item type."
            )
        item = FieldInfo.from_annotation(item_types[0])
        schema["items"] = [
            _serialize_parameter(item, None, 0, use_annotation_required=False)
        ]
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        schema["parameters"] = _serialize_parameter_fields(annotation)

    if cef_types := extra.get("cef_types"):
        schema["contains"] = cef_types
    if value_list := extra.get("value_list"):
        schema["value_list"] = value_list
    if "display_name" in extra:
        schema["display_name"] = extra["display_name"]
    if "manifest_default" in extra:
        schema["default"] = extra["manifest_default"]
    elif (default := field.default) not in (PydanticUndefined, None):
        schema["default"] = (
            default.model_dump(mode="json", by_alias=True)
            if isinstance(default, BaseModel)
            else default
        )
    return schema


def _serialize_parameter_fields(
    model: type[BaseModel],
) -> dict[str, InputFieldSpecification]:
    return {
        field.alias or name: _serialize_parameter(
            field, name, order, use_annotation_required=issubclass(model, Params)
        )
        for order, (name, field) in enumerate(model.model_fields.items())
    }


class Params(BaseModel):
    """Define action inputs using scalars, typed lists, and nested Pydantic models.

    Use :func:`soar_sdk.params.Param` for SOAR field metadata. Annotate a list
    item with Pydantic `Field` to describe the item in the manifest.
    """

    def _to_action_result_params(self) -> dict[str, Any]:
        """Serialize result parameters with sensitive values masked."""
        sensitive_fields = {
            name: field
            for name, field in type(self).model_fields.items()
            if parse_json_schema_extra(field.json_schema_extra).get("sensitive")
        }
        if not sensitive_fields:
            return self.model_dump(by_alias=True)

        redacted = self.model_copy(
            update={
                name: _REDACTED_ACTION_PARAMETER
                for name in sensitive_fields
                if getattr(self, name, None) is not None
            }
        )
        # An alias and a field name can both be present when extras are allowed.
        if extra := redacted.model_extra:
            sensitive_keys = {
                key
                for name, field in sensitive_fields.items()
                for key in (name, field.alias, field.serialization_alias)
                if key is not None
            }
            for key in extra.keys() & sensitive_keys:
                extra[key] = _REDACTED_ACTION_PARAMETER
        return redacted.model_dump(by_alias=True)

    @model_validator(mode="before")
    @classmethod
    def _apply_optional_defaults(cls, values: Any) -> Any:  # noqa: ANN401
        """Populate omitted optional scalars with None for existing apps."""
        for name, field in cls.model_fields.items():
            if name in values or (field.alias and field.alias in values):
                continue

            annotation, optional = _parameter_annotation(field.annotation, name)
            if not optional:
                continue

            # Pydantic manages defaults and default factories for structured fields.
            if get_origin(annotation) is list or (
                isinstance(annotation, type)
                and issubclass(annotation, BaseModel | dict)
            ):
                continue
            values[name] = None

        return values

    @staticmethod
    def _default_field_description(field_name: str) -> str:
        words = field_name.split("_")
        return " ".join(words).title()

    @classmethod
    def _to_json_schema(cls) -> dict[str, InputFieldSpecification]:
        return _serialize_parameter_fields(cls)


class OnPollParams(Params):
    """Canonical parameters for the special 'on poll' action."""

    start_time: int | None = Param(
        description="Start of time range, in epoch time (milliseconds).",
        required=False,
    )

    end_time: int | None = Param(
        description="End of time range, in epoch time (milliseconds).",
        required=False,
    )

    container_count: int | None = Param(
        description="Maximum number of container records to query for.",
        required=False,
    )

    artifact_count: int | None = Param(
        description="Maximum number of artifact records to query for.",
        required=False,
    )

    container_id: str | None = Param(
        description="Comma-separated list of container IDs to limit the ingestion to.",
        required=False,
        allow_list=True,
    )

    def is_manual_poll(self) -> bool:
        """Check if this is a manual poll execution (poll now) vs scheduled polling."""
        if not self.container_count:
            return False
        return int(self.container_count) != MAX_COUNT_VALUE


class OnESPollParams(Params):
    """Canonical parameters for the special 'on es poll' action."""

    _base_url: str | None = PrivateAttr(default=None)
    _access_token: SecretStr | None = PrivateAttr(default=None)

    @property
    def base_url(self) -> str | None:
        """The execution's ES URL, absent in classic mode and excluded from dumps."""
        return self._base_url

    @property
    def access_token(self) -> SecretStr | None:
        """The execution's ES token; never an action parameter or serialized field."""
        return self._access_token

    start_time: int = Param(
        description="Start of time range, in epoch time (milliseconds).",
        required=False,
    )
    end_time: int = Param(
        description="End of time range, in epoch time (milliseconds).",
        required=False,
    )
    container_count: int = Param(
        description="Maximum number of findings to query for.",
        required=False,
    )

    def is_manual_poll(self) -> bool:
        """Check if this is a manual poll execution (poll now) vs scheduled polling."""
        if not self.container_count:
            return False
        return int(self.container_count) != MAX_COUNT_VALUE


class MakeRequestParams(Params):
    """Canonical parameters for the special make request action."""

    # Define allowed field names for subclasses
    _ALLOWED_FIELDS: ClassVar[set[str]] = {
        "http_method",
        "endpoint",
        "headers",
        "query_parameters",
        "body",
        "timeout",
        "verify_ssl",
    }

    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401
        """Validate that subclasses only define allowed fields."""
        super().__init_subclass__(**kwargs)

    def model_post_init(self, __context: Any) -> None:  # noqa: ANN401
        """Ensure model fields are validated after instance is created."""
        super().model_post_init(__context)
        # Check if any fields are not in the allowed set
        invalid_fields = (
            set(self.__class__.model_fields.keys()) - self.__class__._ALLOWED_FIELDS
        )
        if invalid_fields:
            raise TypeError(
                f"MakeRequestParams subclass '{self.__class__.__name__}' can only define these fields: "
                f"{sorted(self.__class__._ALLOWED_FIELDS)}. Invalid fields: {sorted(invalid_fields)}"
            )

    http_method: str = Param(
        description="The HTTP method to use for the request.",
        required=True,
        value_list=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    )

    endpoint: str = Param(
        description="The endpoint to send the request to.",
        required=True,
    )

    headers: str = Param(
        description="The headers to send with the request (JSON object). An example is {'Content-Type': 'application/json'}",
        required=False,
    )

    query_parameters: str = Param(
        description="Parameters to append to the URL (JSON object or query string). An example is ?key=value&key2=value2",
        required=False,
    )

    body: str = Param(
        description="The body to send with the request (JSON object). An example is {'key': 'value', 'key2': 'value2'}",
        required=False,
    )

    timeout: int = Param(
        description="The timeout for the request in seconds.",
        required=False,
    )

    verify_ssl: bool = Param(
        description="Whether to verify the SSL certificate. Default is True.",
        required=False,
        default=True,
    )
