"""Validate the structural allocation of the frozen HAR-006 v4 specification."""
import json
from pathlib import Path


def check(path=Path(__file__).with_name("spec.json")):
    spec = json.loads(path.read_text())
    assert spec["schema"] == "har006-v4-spec/1"
    assert len(spec["literals"]) == 33
    assert len(spec["allocation"]["F"]) == 192
    assert len(spec["allocation"]["U"]) == 192
    assert len(spec["allocation"]["L"]) == 264
    assert len(spec["smoke"]) == 33
    assert spec["counts"]["generation_cells"] == 1545
    assert len(set(x["literal_id"] for x in spec["allocation"]["L"])) == 33
    assert {x["kind"] for x in spec["literals"]} == {"control", "user_defined"}
    return spec


if __name__ == "__main__":
    check()
    print("spec_ok")
