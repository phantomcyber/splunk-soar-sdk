import pytest
from pydantic import Field, ValidationError

from soar_sdk.asset import AssetField, AssetFieldSpecification, BaseAsset, FieldCategory
from soar_sdk.exceptions import AppContextRequired


def test_asset_with_aliased_field():
    """Ensure that asset field serialization uses the field alias if available, not the name."""

    class AliasedAsset(BaseAsset):
        aliased_field: str = AssetField(alias="_aliased_field")

    result = AliasedAsset.to_json_schema()
    assert result["_aliased_field"] == AssetFieldSpecification(
        data_type="string",
        required=True,
        description="Aliased Field",
        order=0,
        category=FieldCategory.CONNECTIVITY,
    )


def test_asset_reserved_field_validation():
    """Test that subclasses of BaseAsset cannot define fields starting with '_reserved_'."""

    # This should be fine
    class ValidAsset(BaseAsset):
        normal_field: str
        another_field: int

    try:
        ValidAsset(normal_field="test", another_field=42)
    except ValueError:
        pytest.fail("ValidAsset should not raise a ValueError")

    class InvalidAsset(BaseAsset):
        _reserved_field: str

    with pytest.raises(ValueError, match=r".+starts with.+not allowed"):
        InvalidAsset(_reserved_field="test")


def test_asset_implicitly_reserved_config_field_validation():
    """
    Test that subclasses of BaseAsset cannot define fields that are implicitly reserved by the platform.
    """

    class AppVersion(BaseAsset):
        app_version: str = ""

    class Directory(BaseAsset):
        directory: str = ""

    class Ingest(BaseAsset):
        ingest: dict = Field(default_factory=dict)

    class MainModule(BaseAsset):
        main_module: str = ""

    class Appname(BaseAsset):
        appname: str = ""

    for asset_class in (
        AppVersion,
        Directory,
        Ingest,
        MainModule,
        Appname,
    ):
        with pytest.raises(ValueError, match="is reserved by the platform"):
            asset_class()


def test_sensitive_field_must_be_str():
    class BrokenPassword(BaseAsset):
        secret: bool = AssetField(sensitive=True)

    with pytest.raises(TypeError, match="must be type str"):
        BrokenPassword.to_json_schema()


def test_bad_datatype():
    class BadDatatype(BaseAsset):
        bad: list

    with pytest.raises(TypeError, match="Unsupported field type: list"):
        BadDatatype.to_json_schema()


def test_fields_requiring_decryption():
    """
    Test that fields requiring decryption are correctly identified.
    """

    class AssetWithSensitiveFields(BaseAsset):
        sensitive_field: str = AssetField(sensitive=True)
        secret_alias: str = AssetField(sensitive=True, alias="bearer_token")
        normal_field: str = AssetField()
        normal_alias: str = AssetField(alias="normal_json_name")

    assert AssetWithSensitiveFields.fields_requiring_decryption() == {
        "sensitive_field",
        "bearer_token",
    }

    schema = AssetWithSensitiveFields.to_json_schema()
    assert schema["sensitive_field"]["data_type"] == "password"
    assert schema["bearer_token"]["data_type"] == "password"
    assert "secret_alias" not in schema


def test_asset_field_none_annotation():
    class TestAsset(BaseAsset):
        field_with_type: str

    TestAsset.model_fields["field_with_type"].annotation = None
    schema = TestAsset.to_json_schema()
    assert "field_with_type" not in schema


def test_asset_field_with_none_values():
    class TestAsset(BaseAsset):
        field1: str = AssetField(required=None, sensitive=None)

    # This should work without errors - None values for optional params
    schema = TestAsset.to_json_schema()
    assert "field1" in schema


def test_asset_state_unavailable_outside_action():
    with pytest.raises(AppContextRequired):
        _ = BaseAsset().auth_state
    with pytest.raises(AppContextRequired):
        _ = BaseAsset().cache_state
    with pytest.raises(AppContextRequired):
        _ = BaseAsset().ingest_state


def test_file_field():
    class FileAsset(BaseAsset):
        certificate: str = AssetField(is_file=True, description="Upload certificate")

    schema = FileAsset.to_json_schema()
    assert schema["certificate"]["data_type"] == "file"


def test_file_field_must_be_str():
    class BrokenFileAsset(BaseAsset):
        certificate: int = AssetField(is_file=True)

    with pytest.raises(TypeError, match="must be type str"):
        BrokenFileAsset.to_json_schema()


def test_python_script_field():
    class PythonScriptAsset(BaseAsset):
        parser: str = AssetField(
            is_python_script=True, description="Upload Python parser"
        )

    schema = PythonScriptAsset.to_json_schema()
    assert schema["parser"]["data_type"] == "python_script"


def test_python_script_field_must_be_str():
    class BrokenPythonScriptAsset(BaseAsset):
        parser: int = AssetField(is_python_script=True)

    with pytest.raises(TypeError, match="must be type str"):
        BrokenPythonScriptAsset.to_json_schema()


def test_python_script_field_cannot_also_be_file():
    with pytest.raises(ValueError, match="cannot be both"):
        AssetField(is_file=True, is_python_script=True)


def test_asset_field_legacy_optional_behavior():
    """Test that AssetField with required=False and default=None uses validate_default=False."""

    class LegacyOptionalAsset(BaseAsset):
        optional_field: str = AssetField(required=False, default=None)

    # Should allow instantiation without the field
    asset = LegacyOptionalAsset()
    assert not hasattr(asset, "optional_field") or asset.optional_field is None


def test_asset_with_optional_type_hint():
    """Test that optional fields via type hints get populated with None."""

    class OptionalAsset(BaseAsset):
        optional_field: str | None = AssetField()

    # Should populate with None when not provided
    asset = OptionalAsset()
    assert asset.optional_field is None

    # Should also work when provided
    asset2 = OptionalAsset(optional_field="value")
    assert asset2.optional_field == "value"


@pytest.mark.parametrize("minimum", [0, 1, 0.5])
def test_asset_field_minimum_in_manifest(minimum):
    class LimitAsset(BaseAsset):
        max_emails: float = AssetField(minimum=minimum, default=100)

    assert LimitAsset.to_json_schema()["max_emails"] == AssetFieldSpecification(
        data_type="numeric",
        required=True,
        description="Max Emails",
        order=0,
        category=FieldCategory.CONNECTIVITY,
        default=100,
        minimum=minimum,
    )


@pytest.mark.parametrize(
    ("value", "accepted"),
    [(-5, False), (0, False), (1, True), (100, True), (None, True)],
)
def test_asset_field_minimum_validates_values(value, accepted):
    class LimitAsset(BaseAsset):
        max_emails: int | None = AssetField(minimum=1)

    if accepted:
        assert LimitAsset(max_emails=value).max_emails == value
    else:
        with pytest.raises(ValidationError, match="greater than or equal to 1"):
            LimitAsset(max_emails=value)


@pytest.mark.parametrize("field_type", [str, bool])
def test_asset_field_minimum_requires_numeric_type(field_type):
    class BrokenLimitAsset(BaseAsset):
        limit: field_type = AssetField(minimum=1)

    with pytest.raises(TypeError, match="requires a numeric type"):
        BrokenLimitAsset.to_json_schema()


def test_asset_field_default_below_minimum():
    with pytest.raises(ValueError, match="below its minimum"):
        AssetField(minimum=1, default=0)
