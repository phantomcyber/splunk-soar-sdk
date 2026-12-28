__lazy_modules__ = {
    "zoneinfo",
}

from zoneinfo import ZoneInfo

PASSWORD_DATATYPES = frozenset({"password", "encrypted"})


def as_datatype(t: type) -> str:
    """Convert a Python type to a SOAR data type string."""
    if t is str:
        return "string"
    elif t in (int, float):
        return "numeric"
    elif t is bool:
        return "boolean"
    elif t is dict:
        return "object"
    elif t is ZoneInfo:
        return "timezone"
    raise TypeError(f"Unsupported field type: {t.__name__}")


def to_python_type(datatype: str) -> type:
    """Convert a SOAR data type string to a Python type."""
    datatype = datatype.lower()
    if (
        datatype in ("string", "file", "python_script")
        or datatype in PASSWORD_DATATYPES
    ):
        return str
    if datatype == "numeric":
        return int
    if datatype == "boolean":
        return bool
    if datatype == "object":
        return dict
    if datatype == "timezone":
        return ZoneInfo
    raise TypeError(f"Unsupported datatype: {datatype}")
