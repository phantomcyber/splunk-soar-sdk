from soar_sdk.action_results import ActionOutput, OutputField
from soar_sdk.params import Param, Params


class NestedGeolocateParams(Params):
    ip: str = Param(description="IP address to display", cef_types=["ip", "ipv6"])


class Coordinates(ActionOutput):
    lat: str = OutputField(alias="latitude", example_values=["23.0333"])
    lon: str = OutputField(alias="longitude", example_values=["72.6167"])


class NestedGeolocateOutput(ActionOutput):
    loc: Coordinates


def geolocate_nested(params: NestedGeolocateParams) -> NestedGeolocateOutput:
    """Return a fixed location using nested coordinates."""
    return NestedGeolocateOutput(loc=Coordinates(lat="23.0333", lon="72.6167"))
