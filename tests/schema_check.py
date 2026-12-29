"""Check a value against the JSON-schema subset the tool argument schemas use."""

import re

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
}


def conforms(schema, value):
    """True when ``value`` fits ``schema``."""
    if "anyOf" in schema:
        return sum(conforms(item, value) for item in schema["anyOf"]) >= 1
    if "const" in schema and value != schema["const"]:
        return False
    if "const" in schema and type(value) is not type(schema["const"]):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    kind = schema.get("type")
    if kind == "integer":
        if type(value) is not int:
            return False
    elif kind == "number":
        if type(value) not in (int, float):
            return False
    elif kind is not None and type(value) is not TYPES[kind]:
        return False
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            return False
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False
        if schema.get("format") == "uuid" and not UUID_RE.match(value):
            return False
    if type(value) in (int, float) and type(value) is not bool:
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False
    if isinstance(value, list) and "items" in schema:
        return all(conforms(schema["items"], item) for item in value)
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if any(key not in value for key in schema.get("required", ())):
            return False
        for key, item in value.items():
            if key in properties:
                if not conforms(properties[key], item):
                    return False
            elif schema.get("additionalProperties", True) is False:
                return False
    return True
