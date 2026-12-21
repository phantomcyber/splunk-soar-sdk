from typing import Annotated

from pydantic import Field

from soar_sdk.action_results import ActionOutput, OutputField
from soar_sdk.app import App
from soar_sdk.asset import AssetField, BaseAsset
from soar_sdk.cli.manifests.serializers import OutputsSerializer
from soar_sdk.structured_params import StructuredParams


class Filter(StructuredParams):
    name: str = Field(alias="field", json_schema_extra={"cef_types": ["file name"]})
    limit: int | None = 10


class Query(StructuredParams):
    filters: list[Annotated[Filter, Field(description="An individual filter")]]
    ids: list[str] | None = Field(
        default=None, json_schema_extra={"order": 0, "display_name": "Record IDs"}
    )
    include_archived: bool | None = Field(
        default=None, json_schema_extra={"manifest_default": ""}
    )


def test_typed_nested_parameters_serialize():
    params = Query(filters=[{"field": "source"}])
    assert params.filters[0].name == "source"
    assert params.filters[0].limit == 10
    assert params.ids is None

    schema = Query._to_json_schema()
    filter_item = schema["filters"]["items"][0]
    assert filter_item["description"] == "An individual filter"
    assert filter_item["data_type"] == "object"
    assert filter_item["parameters"]["field"]["contains"] == ["file name"]
    assert filter_item["parameters"]["limit"]["default"] == 10
    assert schema["ids"]["data_type"] == "array"
    assert schema["ids"]["items"][0]["data_type"] == "string"
    assert schema["ids"]["order"] == 0
    assert schema["ids"]["display_name"] == "Record IDs"
    assert schema["include_archived"]["default"] == ""

    datapaths = list(OutputsSerializer.serialize_parameter_datapaths(Filter))
    assert datapaths[0]["contains"] == ["file name"]
    assert datapaths[1]["data_type"] == "numeric"


def test_only_declared_output_datapaths_are_serialized():
    class Results(ActionOutput):
        include_result_metadata = False

        config: dict | None = OutputField(
            datapath="action_result.data.*.result.config",
            example_values=[],
            value_list=[],
        )
        online: bool | None = OutputField(
            datapath="action_result.data.*.online",
            example_values=[True],
        )

    assert OutputsSerializer.serialize_datapaths(Query, Results) == [
        {
            "data_path": "action_result.data.*.result.config",
            "data_type": "object",
            "example_values": [],
            "value_list": [],
        },
        {
            "data_path": "action_result.data.*.online",
            "data_type": "boolean",
            "example_values": [True],
        },
    ]


def test_app_and_action_metadata():
    app = App(
        name="Example",
        app_type="endpoint",
        logo="logo.svg",
        logo_dark="logo.svg",
        product_vendor="Splunk",
        product_name="Example",
        publisher="Splunk",
        appid="1e1618e7-2f70-4fc0-916a-f96facc2d2e4",
        app_version="1.2.3-45",
        name_camelcase="example",
        product_version_regex=".*",
        custom_metadata={"release": "1.2.3"},
    )

    assert app.app_meta_info["app_version"] == "1.2.3-45"
    assert app.app_meta_info["custom_metadata"] == {"release": "1.2.3"}

    def handler(params: Query): ...

    action = app.register_action(handler, params_class=Query, output_class=ActionOutput)
    action.meta.display_name = "Query records"
    action.meta.requires_es_saa_integration = True
    action.meta.proxy = {"proxy_path": "/proxy"}
    meta = action.meta.model_dump()
    assert meta["display_name"] == "Query records"
    assert meta["requires_es_saa_integration"]
    assert meta["proxy"] == {"proxy_path": "/proxy"}


def test_ungrouped_asset_fields_with_explicit_order_and_examples():
    class Asset(BaseAsset):
        url: str = AssetField(category=None, order=0)
        verify_ssl: bool = AssetField(
            default=True,
            required=False,
            category=None,
            order=3,
            example_values=[True, False],
        )
        internal: int = Field(default=5, exclude=True)

    assert Asset(url="https://example.test").verify_ssl
    fields = Asset.to_json_schema()
    assert fields["url"]["required"]
    assert fields["verify_ssl"] == {
        "data_type": "boolean",
        "description": "Verify Ssl",
        "order": 3,
        "example_values": [True, False],
        "default": True,
    }
    assert "internal" not in fields
