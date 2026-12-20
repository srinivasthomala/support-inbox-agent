"""Offline checks on the shape of every tool schema sent to Claude.

The fake Claude client in the other tests never looks at the schemas, so a schema
the API would reject (for example a list "type" with an "enum", which returns a
400) could pass every test. These checks catch that without calling the API.
"""
import pytest

from app.agent.tools import TOOL_DEFINITIONS as SUPPORT_TOOLS
from app.leads.tools import MODE_TOOLS, TOOL_DEFINITIONS as LEAD_TOOLS, tools_for

PY_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None),
            "object": dict, "array": list}
ALL_TOOLS = [("support", t) for t in SUPPORT_TOOLS] + [("leads", t) for t in LEAD_TOOLS.values()]


def walk(schema, path):
    yield path, schema
    for key in ("anyOf", "oneOf", "allOf"):
        for i, branch in enumerate(schema.get(key, [])):
            yield from walk(branch, f"{path}.{key}[{i}]")
    for name, sub in schema.get("properties", {}).items():
        yield from walk(sub, f"{path}.{name}")
    if isinstance(schema.get("items"), dict):
        yield from walk(schema["items"], f"{path}[]")


def problems(tool) -> list[str]:
    found = []
    for path, node in walk(tool["input_schema"], tool["name"]):
        declared = node.get("type")
        for t in declared if isinstance(declared, list) else [declared] if declared else []:
            if t not in PY_TYPES:
                found.append(f"{path}: unknown type {t!r}")
        if "enum" in node:
            if not isinstance(declared, str):
                found.append(f"{path}: an enum needs one string type, not {declared!r} (use anyOf for null)")
            else:
                for value in node["enum"]:
                    ok = isinstance(value, PY_TYPES[declared]) and not (declared != "boolean" and isinstance(value, bool))
                    if not ok:
                        found.append(f"{path}: enum value {value!r} does not match type {declared!r}")
            if len(set(map(repr, node["enum"]))) != len(node["enum"]):
                found.append(f"{path}: duplicate enum values")
        if "anyOf" in node and "type" in node:
            found.append(f"{path}: has both anyOf and type")
        if declared == "object" or "properties" in node:
            props = set(node.get("properties", {}))
            if node.get("additionalProperties") is not False:
                found.append(f"{path}: strict tools need additionalProperties: false")
            missing = props - set(node.get("required", []))
            if missing:
                found.append(f"{path}: strict tools need every property required, missing {sorted(missing)}")
            unknown = set(node.get("required", [])) - props
            if unknown:
                found.append(f"{path}: required names unknown properties {sorted(unknown)}")
        if declared == "array" and "items" not in node:
            found.append(f"{path}: array without items")
    return found


@pytest.mark.parametrize("agent,tool", ALL_TOOLS, ids=[f"{a}:{t['name']}" for a, t in ALL_TOOLS])
def test_tool_schema_shape(agent, tool):
    assert set(tool) >= {"name", "description", "input_schema"}
    assert tool["input_schema"].get("type") == "object"
    assert problems(tool) == []


def test_tool_names_unique_and_every_mode_resolves():
    for tools in (SUPPORT_TOOLS, list(LEAD_TOOLS.values())):
        names = [t["name"] for t in tools]
        assert len(names) == len(set(names))
    for mode in MODE_TOOLS:
        assert tools_for(mode)


def test_the_checker_catches_the_400_we_hit():
    bad = {"name": "x", "input_schema": {"type": "object", "additionalProperties": False, "required": ["kind"],
                                         "properties": {"kind": {"type": ["string", "null"], "enum": ["cafe", None]}}}}
    assert any("anyOf" in p for p in problems(bad))
