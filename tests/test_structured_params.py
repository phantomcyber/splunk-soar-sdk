from types import GenericAlias
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from soar_sdk.action_results import ActionOutput, OutputField
from soar_sdk.app import App
from soar_sdk.asset import AssetField, BaseAsset, FieldCategory
from soar_sdk.cli.manifests.serializers import OutputsSerializer
from soar_sdk.params import Param, Params


class Filter(BaseModel):
    name: str = Field(alias="field", json_schema_extra={"cef_types": ["file name"]})
    limit: int | None = 10


class Query(Params):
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

    datapaths = list(OutputsSerializer.serialize_parameter_datapaths(Query))
    assert datapaths[0]["data_type"] == "array"
    assert datapaths[1]["data_type"] == "array"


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
        custom_metadata={"release": "1.2.3"},
    )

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


def test_asset_fields_follow_declaration_order_and_keep_examples():
    class Asset(BaseAsset):
        url: str = AssetField()
        verify_ssl: bool = AssetField(
            default=True,
            required=False,
            example_values=[True, False],
        )
        internal: int = Field(default=5, exclude=True)

    assert Asset(url="https://example.test").verify_ssl
    fields = Asset.to_json_schema()
    assert fields["url"]["required"]
    assert fields["verify_ssl"] == {
        "data_type": "boolean",
        "description": "Verify Ssl",
        "order": 1,
        "category": FieldCategory.CONNECTIVITY,
        "required": False,
        "example_values": [True, False],
        "default": True,
    }
    assert "internal" not in fields


def test_structured_inputs_use_pydantic_defaults():
    class Options(Params):
        labels: list[str] | None = Field(default_factory=list)
        filters: list[Filter] | None = Field(default_factory=list)
        label: str | None = Param()
        query_name: str | None = Field(default=None, description="")

    values = Options()
    assert values.labels == []
    assert values.filters == []
    assert values.label is None
    schema = Options._to_json_schema()
    assert schema["labels"]["required"] is False
    assert schema["labels"]["items"][0]["data_type"] == "string"
    assert schema["query_name"]["description"] == "Query Name"


def test_params_reject_heterogeneous_union():
    class Ambiguous(Params):
        choice: int | str

    with pytest.raises(TypeError, match="only Optional"):
        Ambiguous._to_json_schema()


def test_params_reject_list_with_multiple_item_types():
    item_types = GenericAlias(list, (int, str))

    class Ambiguous(Params):
        items: item_types

    with pytest.raises(TypeError, match="must declare one item type"):
        Ambiguous._to_json_schema()
