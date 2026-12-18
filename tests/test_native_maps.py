from pathlib import Path

import pytest
from pydantic import ValidationError

from soar_sdk.action_results import ActionOutput, OutputField
from soar_sdk.cli.manifests.processors import ManifestProcessor
from soar_sdk.meta.actions import ActionMap
from soar_sdk.params import Params

COORDINATES = {
    "latitude": "action_result.data.*.latitude",
    "longitude": "action_result.data.*.longitude",
}


def example_action(params: Params) -> ActionOutput:
    return ActionOutput()


def example_view() -> dict:
    return {}


def test_example_map_manifests_and_results(mocker):
    example_path = Path(__file__).parent / "example_app"
    processor = ManifestProcessor(str(example_path / "app.json"), str(example_path))
    meta = processor.build()
    actions = {
        action["identifier"]: action for action in meta.to_json_manifest()["actions"]
    }

    flat = actions["geolocate_ip"]
    assert flat["render"] == {
        "type": "map",
        "title": "IP Geolocation",
        "width": 10,
        "height": 5,
    }
    assert "map_config" not in flat
    flat_map_entries = {
        entry["map_info"]: entry for entry in flat["output"] if "map_info" in entry
    }
    assert {label: entry["data_path"] for label, entry in flat_map_entries.items()} == {
        **COORDINATES,
        "name": "action_result.parameter.ip",
        "Country": "action_result.data.*.country_name",
        "City": "action_result.data.*.city_name",
        "Postal Code": "action_result.data.*.postal_code",
        "Organization": "action_result.data.*.as_org",
        "State/Province": "action_result.data.*.state_name",
    }
    assert flat_map_entries["latitude"] == {
        "data_path": COORDINATES["latitude"],
        "data_type": "numeric",
        "example_values": [23.0333],
        "map_info": "latitude",
    }
    assert flat_map_entries["name"] == {
        "data_path": "action_result.parameter.ip",
        "data_type": "string",
        "contains": ["ip", "ipv6"],
        "map_info": "name",
    }

    nested = actions["geolocate_nested"]
    assert nested["render"] == {"type": "map"}
    nested_map_entries = {
        entry["map_info"]: entry for entry in nested["output"] if "map_info" in entry
    }
    assert nested_map_entries == {
        "latitude": {
            "data_path": "action_result.data.*.loc.latitude",
            "data_type": "string",
            "example_values": ["23.0333"],
            "map_info": "latitude",
        },
        "longitude": {
            "data_path": "action_result.data.*.loc.longitude",
            "data_type": "string",
            "example_values": ["72.6167"],
            "map_info": "longitude",
        },
        "name": flat_map_entries["name"],
    }

    app = processor.import_app_instance(meta)
    add_result = mocker.patch.object(app.actions_manager, "add_result")
    for identifier, coords in [
        ("geolocate_ip", {"latitude": 23.0333, "longitude": 72.6167}),
        ("geolocate_nested", {"loc": {"latitude": "23.0333", "longitude": "72.6167"}}),
    ]:
        action = app.actions_manager.get_actions()[identifier]
        assert action(action.params_class(ip="203.0.113.10"))
        result = add_result.call_args.args[0]
        assert result.get_param() == {"ip": "203.0.113.10"}
        assert len(result.get_data()) == 1
        assert result.get_data()[0].items() >= coords.items()


@pytest.mark.parametrize(
    ("datapaths", "error"),
    [
        ({"latitude": COORDINATES["latitude"]}, "requires datapaths for longitude"),
        ({"longitude": COORDINATES["longitude"]}, "requires datapaths for latitude"),
        ({**COORDINATES, " ": "action_result.parameter.ip"}, "Blank map label"),
        ({**COORDINATES, "name": " "}, "Blank map datapath for label 'name'"),
        ({**COORDINATES, "name": COORDINATES["latitude"]}, "assigned to both"),
    ],
)
def test_invalid_map_datapaths(datapaths, error):
    with pytest.raises(ValidationError, match=error):
        ActionMap(datapaths=datapaths)


@pytest.mark.parametrize("via_register", [False, True])
@pytest.mark.parametrize(
    ("render_as", "map_config", "view_handler", "error"),
    [
        ("map", None, None, "render_as='map' requires map_config"),
        (
            "map",
            ActionMap(datapaths=COORDINATES),
            example_view,
            "render_as='map' cannot be combined with view_handler",
        ),
        (None, ActionMap(datapaths=COORDINATES), None, "map_config requires render_as"),
        (
            "table",
            ActionMap(datapaths=COORDINATES),
            None,
            "map_config requires render_as",
        ),
        (
            "json",
            ActionMap(datapaths=COORDINATES),
            None,
            "map_config requires render_as",
        ),
        (
            "custom",
            ActionMap(datapaths=COORDINATES),
            example_view,
            "map_config requires render_as",
        ),
    ],
)
def test_invalid_map_registration(
    simple_app, via_register, render_as, map_config, view_handler, error
):
    if via_register:
        with pytest.raises(ValueError, match=error):
            simple_app.register_action(
                example_action,
                render_as=render_as,
                map_config=map_config,
                view_handler=view_handler,
            )
    else:
        with pytest.raises(ValueError, match=error):
            simple_app.action(
                render_as=render_as, map_config=map_config, view_handler=view_handler
            )(example_action)
    assert simple_app.actions_manager.get_actions() == {}


def test_map_datapath_must_match_published_path(simple_app):
    class MapOutput(ActionOutput):
        lat: float = OutputField(alias="latitude")
        longitude: float

    def aliased_action(params: Params) -> MapOutput:
        return MapOutput(lat=23.0333, longitude=72.6167)

    config = ActionMap(
        datapaths={**COORDINATES, "latitude": "action_result.data.*.lat"}
    )
    action = simple_app.register_action(
        aliased_action, render_as="map", map_config=config
    )

    with pytest.raises(
        ValueError, match=r"Unknown map datapath 'action_result\.data\.\*\.lat'"
    ):
        action.meta.model_dump()
