"""ADR-211 §8: the CPU e5 encoder adapter (artifact check, CPU only, L2, prefixes)."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from src.application.services.decision_layer import truncate_ids
from src.infrastructure import e5_decision_encoder as enc
from src.infrastructure.e5_decision_encoder import (
    DecisionEncoderError,
    E5DecisionEncoder,
    mean_normalize,
    verify_artifacts,
)

ROOT = Path(__file__).resolve().parents[1]
PROFILES = json.loads((ROOT / "configs/embedding-candidates.json").read_text())


def profile(model_id="e5-small-int8"):
    return next(item for item in PROFILES["candidates"] if item["id"] == model_id)


def model_present(model_id="e5-small-int8"):
    try:
        verify_artifacts(profile(model_id), ROOT / "models/embedding")
    except DecisionEncoderError:
        return False
    return True


def fake_profile(tmp_path, content=b"abc"):
    folder = tmp_path / "m"
    folder.mkdir()
    artifacts = []
    for name in ("model.onnx", "tokenizer.json"):
        (folder / name).write_bytes(content)
        artifacts.append(
            {
                "local": name,
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    return {"id": "m", "artifacts": artifacts, "dimension": 4}


def test_verify_artifacts_accepts_exact_bytes(tmp_path):
    found = verify_artifacts(fake_profile(tmp_path), tmp_path)
    assert set(found) == {"model.onnx", "tokenizer.json"}


def test_verify_artifacts_refuses_a_changed_size(tmp_path):
    item = fake_profile(tmp_path)
    item["artifacts"][0]["bytes"] = 4
    with pytest.raises(DecisionEncoderError) as error:
        verify_artifacts(item, tmp_path)
    assert error.value.code == "artifact_mismatch"


def test_verify_artifacts_refuses_a_changed_sha(tmp_path):
    item = fake_profile(tmp_path)
    (tmp_path / "m" / "model.onnx").write_bytes(b"abd")
    with pytest.raises(DecisionEncoderError) as error:
        verify_artifacts(item, tmp_path)
    assert error.value.code == "artifact_mismatch"


def test_verify_artifacts_refuses_a_missing_file(tmp_path):
    item = fake_profile(tmp_path)
    (tmp_path / "m" / "tokenizer.json").unlink()
    with pytest.raises(DecisionEncoderError):
        verify_artifacts(item, tmp_path)


def test_mean_normalize_pools_attended_tokens_only():
    hidden = np.array([[[1.0, 0.0], [0.0, 1.0], [5.0, 5.0]]], dtype=np.float32)
    mask = np.array([[1, 1, 0]])
    vector = mean_normalize(hidden, mask, 2)
    assert np.allclose(vector, [[2**-0.5, 2**-0.5]])
    with pytest.raises(DecisionEncoderError):
        mean_normalize(hidden, np.zeros((1, 3), dtype=np.int64), 2)
    with pytest.raises(DecisionEncoderError):
        mean_normalize(hidden * np.nan, mask, 2)


def test_import_failure_is_finite(monkeypatch, tmp_path):
    import builtins

    real = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name == "onnxruntime":
            raise ImportError("no")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse)
    with pytest.raises(DecisionEncoderError) as error:
        E5DecisionEncoder(fake_profile(tmp_path), model_root=tmp_path)
    assert error.value.code == "import_failed"


def test_unknown_profile_is_artifact_mismatch(tmp_path):
    with pytest.raises(DecisionEncoderError) as error:
        E5DecisionEncoder.from_candidates("nope")
    assert error.value.code == "artifact_mismatch"


def test_error_codes_are_finite():
    assert DecisionEncoderError("weird").code == "load_failed"
    assert str(DecisionEncoderError("input_invalid")) == "input_invalid"


def test_bounded_parts_cut_head_and_tail_bytes():
    assert enc.bounded_parts("short") == ("short", None)
    text = "Đầu " + "x" * 40000 + " ghi đè file gốc."
    head, tail = enc.bounded_parts(text)
    assert head.startswith("Đầu ") and tail.endswith("ghi đè file gốc.")
    half = enc.MAX_TEXT_BYTES // 2
    assert len(head.encode()) <= half and len(tail.encode()) <= half
    # A multi-byte character cut at an edge is dropped, never decoded as garbage.
    head, tail = enc.bounded_parts("ệ" * 20000)
    assert set(head) == {"ệ"} and set(tail) == {"ệ"}


real_model = pytest.mark.skipif(
    not model_present(), reason="pinned e5-small-int8 artifacts not present"
)


@pytest.fixture(scope="module")
def encoder():
    if not model_present():
        pytest.skip("pinned e5-small-int8 artifacts not present")
    return E5DecisionEncoder.from_candidates("e5-small-int8", threads=1)


@real_model
def test_real_model_runs_on_cpu_only(encoder):
    assert encoder.session.get_providers() == ["CPUExecutionProvider"]
    assert len(encoder.fingerprint) == 64 and encoder.dimension == 384


@real_model
def test_real_vectors_are_unit_and_prefix_dependent(encoder):
    texts = ["Vẽ một con mèo", "Draw a cat"]
    queries = encoder.encode_queries(texts)
    passages = encoder.encode_passages(texts)
    assert queries.shape == (2, 384) and queries.dtype == np.float32
    assert np.allclose(np.linalg.norm(queries, axis=1), 1.0, atol=1e-5)
    assert not np.allclose(queries, passages)
    again = encoder.encode_queries(texts[:1])
    assert np.allclose(again[0], queries[0], atol=1e-5)


@real_model
def test_real_token_ids_carry_prefix_and_truncate(encoder):
    ids = encoder.token_ids("x " * 500, enc.QUERY_PREFIX)
    prefix = encoder.prefix_ids[enc.QUERY_PREFIX]
    assert ids[0] == encoder.bos and ids[-1] == encoder.eos
    assert ids[1 : 1 + len(prefix)] == prefix
    assert len(ids) == 2 + len(prefix) + 128


@real_model
def test_real_input_validation(encoder):
    with pytest.raises(DecisionEncoderError) as error:
        encoder.encode_queries([" "])
    assert error.value.code == "input_invalid"
    with pytest.raises(DecisionEncoderError):
        encoder.encode_queries("not a list")


@real_model
def test_real_long_text_keeps_head_and_tail_instead_of_failing(encoder):
    # ADR-211 §8.3: a text over MAX_TEXT_BYTES is cut to head and tail tokens, not refused
    # (a refusal turned the whole decision layer off for long pastes).
    filler = "Đây là nội dung dài. " * 2000
    text = "Mở đầu tài liệu. " + filler + "Ghi đè thẳng vào file gốc giúp mình."
    assert len(text.encode("utf-8")) > enc.MAX_TEXT_BYTES
    ids = encoder.token_ids(text, enc.QUERY_PREFIX)
    prefix = encoder.prefix_ids[enc.QUERY_PREFIX]
    content = ids[1 + len(prefix) : -1]
    assert len(content) == 128
    assert content[:4] == encoder._content_ids("Mở đầu tài liệu.")[:4]
    end = encoder._content_ids("Ghi đè thẳng vào file gốc giúp mình.")
    assert content[-len(end) :] == end
    vector = encoder.encode_queries([text])
    assert vector.shape == (1, 384)
    assert np.allclose(np.linalg.norm(vector, axis=1), 1.0, atol=1e-5)


@real_model
def test_real_short_text_ids_are_unchanged_by_the_byte_bound(encoder):
    text = "x " * 500
    prefix = encoder.prefix_ids[enc.QUERY_PREFIX]
    ids = encoder.token_ids(text, enc.QUERY_PREFIX)
    assert ids[1 + len(prefix) : -1] == truncate_ids(encoder._content_ids(text))
