"""Protocol and shared-helper tests for HAR-006 v4 common infrastructure."""

from pathlib import Path

import pytest

from benchmarks import context_har006_v4_common as common


def test_canonical_digest_is_sorted_and_utf8():
    assert common.canonical({"b": 1, "a": "é"}) == '{"a":"é","b":1}'.encode()
    assert common.digest({"b": 1, "a": "é"}) == common.sha256_bytes(
        '{"a":"é","b":1}'.encode()
    )


def test_private_json_is_exclusive_and_private(tmp_path):
    path = tmp_path / "x.json"
    common.write_private_json(path, {"x": 1})
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        common.write_private_json(path, {"x": 2})


def test_atomic_json_is_idempotent_and_rejects_different_output(tmp_path):
    path = tmp_path / "x.json"
    assert common.write_atomic_json(path, {"x": 1}) is True
    assert common.write_atomic_json(path, {"x": 1}) is False
    with pytest.raises(common.OutputMismatch):
        common.write_atomic_json(path, {"x": 2})
    assert path.stat().st_mode & 0o777 == 0o600


def test_root_and_url_guards(tmp_path):
    root = tmp_path / "data" / "benchmarks" / "har006_v4"
    assert common.check_root(root) == root
    with pytest.raises(common.Refusal) as error:
        common.check_root(tmp_path)
    assert error.value.code == "root_not_har006_v4"
    assert common.check_core_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    with pytest.raises(common.Refusal):
        common.check_core_url("http://0.0.0.0:8080")


def test_code_and_detail_registry():
    assert common.code("COMPLETE") == "COMPLETE"
    assert common.detail("cell_timeout") == "cell_timeout"
    with pytest.raises(common.UnregisteredCode):
        common.code("not_a_protocol_code")
    with pytest.raises(common.UnregisteredCode):
        common.detail("bad detail!")


def test_read_lines_plain_and_gzip(tmp_path):
    import gzip

    payload = '{"a": 1}\n\n{"a": 2}\n'
    plain = tmp_path / "x.jsonl"
    plain.write_text(payload)
    packed = tmp_path / "x.jsonl.gz"
    with gzip.open(packed, "wt") as handle:
        handle.write(payload)
    assert list(common.read_lines(plain)) == [{"a": 1}, {"a": 2}]
    assert list(common.read_lines(packed)) == [{"a": 1}, {"a": 2}]


def test_constants_match_protocol():
    text = Path("docs/HAR006_V4_PROTOCOL.md").read_text()
    assert "10,800 s per window" in text
    assert common.MAX_TOKENS == 512
    assert common.PRODUCT_TEMPERATURE == 0.7
    assert common.WINDOWS == ("A", "B")
