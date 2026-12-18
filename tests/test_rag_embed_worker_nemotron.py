"""ADR-224 §10: the Nemotron-3-Embed-1B evaluation worker (E1), torch-free parts.

The torch path (bidirectional mean pooling against the card's transformers example) is
checked by tests/test_rag_rerank_parity.py in the locked worker environment.
"""

import io
import json
import math

import pytest

from scripts import rag_embed_worker_nemotron as worker

MANIFEST_REVISION = "0cdc5d16d358570653f9cbc2cff1f15cdf47cbdb"


def committed():
    return json.loads(worker.PROFILE.read_text())


def write(tmp_path, profile):
    path = tmp_path / "p.json"
    path.write_text(json.dumps(profile))
    return path


def test_committed_profile_is_the_card_formulation():
    profile, digest = worker.load_profile()
    assert len(digest) == 64
    assert profile["revision"] == MANIFEST_REVISION
    assert profile["prefixes"] == {"query": "query: ", "passage": "passage: "}
    assert profile["dimensions"] == [2048, 1024]
    assert profile["memory_bytes"] == worker.DEFAULT_MEMORY_BYTES
    assert profile["threads"] <= 4
    names = {a["local"] for a in profile["artifacts"]}
    # No remote code: the checkpoint is a stock Ministral3Model.
    assert not any(name.endswith(".py") for name in names)
    assert {"1_Pooling/config.json", "model.safetensors", "tokenizer.json"} <= names


def test_profile_pins_equal_the_manifest_when_present():
    manifest = (
        worker.ROOT.parent
        / "ai/models/candidates/rag/nemotron-3-embed-1b-bf16/MANIFEST.json"
    )
    if not manifest.is_file():
        pytest.skip("candidate model manifest not on this machine")
    files = {e["file"]: e for e in json.loads(manifest.read_text())["files"]}
    for artifact in committed()["artifacts"]:
        entry = files[artifact["local"]]
        assert (entry["bytes"], entry["sha256"]) == (
            artifact["bytes"],
            artifact["sha256"],
        )


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "qwen"},
        {"revision": "main"},
        {"dtype": "float16"},
        {"dimensions": [1024, 2048]},
        {"dimensions": []},
        {"dimensions": [2048, 8]},
        {"prefixes": {"query": "query: "}},
        {"prefixes": {"query": "", "passage": "passage: "}},
        {"max_tokens": 4},
        {"micro_batch": 0},
        {"threads": 32},
        {"memory_bytes": 512},
        {"memory_bytes": 17 * 1024**3},
        {"directory": "/abs/models"},
        {"directory": "models/../etc"},
        {"devices": ["cuda"]},
        {"devices": ["cpu", "rocm"]},
    ],
)
def test_profile_refuses_changed_fields(tmp_path, change):
    with pytest.raises(ValueError, match="embed_profile_invalid"):
        worker.load_profile(write(tmp_path, {**committed(), **change}))


@pytest.mark.parametrize(
    "artifact",
    [
        {"local": "pytorch_model.bin", "bytes": 1, "sha256": "0" * 64},
        {"local": "x.json", "bytes": 0, "sha256": "0" * 64},
        {"local": "x.json", "bytes": 1, "sha256": "0" * 63},
        {"local": "model.safetensors", "bytes": 1, "sha256": "0" * 64},
    ],
)
def test_profile_refuses_bad_artifacts(tmp_path, artifact):
    profile = committed()
    profile["artifacts"].append(artifact)
    with pytest.raises(ValueError, match="embed_profile_invalid"):
        worker.load_profile(write(tmp_path, profile))


@pytest.mark.parametrize(
    "line",
    [
        b'{"id": 1, "role": "query", "texts": ["a"], "dimensions": 2048}',
        b'{"id": 0, "role": "query", "texts": ["a"], "dimensions": 2048}\n',
        b'{"id": true, "role": "query", "texts": ["a"], "dimensions": 2048}\n',
        b'{"id": 1, "role": "query", "texts": ["a"]}\n',
        b'{"id": 1, "role": "query", "texts": ["a"], "dimensions": 2048, "x": 1}\n',
        b"[1]\n",
    ],
)
def test_parse_request_refuses_bad_framing(line):
    with pytest.raises(ValueError):
        worker.parse_request(line)


def test_parse_request_refuses_an_oversized_line():
    with pytest.raises(ValueError):
        worker.parse_request(b"x" * (worker.MAX_REQUEST_BYTES + 1) + b"\n")


@pytest.mark.parametrize(
    ("role", "texts", "dims"),
    [
        ("doc", ["a"], 2048),
        ("query", ["a"], 512),
        ("query", ["a"], True),
        ("query", [], 2048),
        ("query", ["a"] * 17, 2048),
        ("query", [" "], 2048),
        ("query", [1], 2048),
        ("query", "abc", 2048),
        ("query", ["x" * 8193], 2048),
    ],
)
def test_validate_refuses_bad_input(role, texts, dims):
    with pytest.raises(ValueError, match="embed_input_invalid"):
        worker.validate(role, texts, dims, (2048, 1024))


def test_boundary_inputs_are_accepted():
    worker.validate("passage", ["x" * 8192] * 16, 1024, (2048, 1024))


def test_mrl_slice_then_normalize():
    row = [3.0, 4.0, 12.0]
    assert worker.normalized(row, 3) == pytest.approx([3 / 13, 4 / 13, 12 / 13])
    assert worker.normalized(row, 2) == pytest.approx([0.6, 0.8])
    # Slicing a unit vector and normalizing again equals slicing the raw pooled vector.
    full = worker.normalized(row, 3)
    assert worker.normalized(full, 2) == pytest.approx(worker.normalized(row, 2))


@pytest.mark.parametrize("row", [[0.0, 0.0], [math.nan, 1.0], [math.inf, 1.0], [1.0]])
def test_normalized_refuses_bad_vectors(row):
    with pytest.raises(ValueError, match="embed_output_invalid"):
        worker.normalized(row, 2)


class Tokenizer:
    pad_token_id = 11

    def encode(self, text, add_special_tokens, truncation, split_special_tokens):
        assert split_special_tokens is True and truncation is False
        return [20 + (len(word) % 50) for word in text.split()] or []


class Fake(worker.NemotronEmbedder):
    """The embedder without torch: pooled rows are the mean of token ids on 4 axes."""

    def __init__(self, max_tokens=64, micro_batch=2):
        self.tokenizer = Tokenizer()
        self.special_ids = frozenset({1, 2})
        self.prefixes = {"query": "query: ", "passage": "passage: "}
        self.max_tokens = max_tokens
        self.dimensions = (4, 2)
        self.profile = {"micro_batch": micro_batch}
        self.batches = []

    def pooled(self, ids, mask):
        self.batches.append((ids, mask))
        rows = []
        for row, flags in zip(ids, mask):
            kept = [t for t, f in zip(row, flags) if f]
            m = sum(kept) / len(kept)
            rows.append([m, m + 1.0, len(kept), 1.0])
        return rows


def test_encode_prefixes_and_keeps_input_order():
    model = Fake()
    vectors, tokens = model.encode("query", ["a bb ccc", "d"], 4)
    assert tokens == [
        len(model.text_ids("query", "a bb ccc")),
        len(model.text_ids("query", "d")),
    ]
    assert tokens == [4, 2]  # "query:" adds one word
    for vector in vectors:
        assert sum(v * v for v in vector) == pytest.approx(1.0)
    # Right padding: real tokens first.
    for ids, mask in model.batches:
        for row_mask in mask:
            assert row_mask == sorted(row_mask, reverse=True)
    mrl, _ = model.encode("query", ["a bb ccc", "d"], 2)
    assert mrl[0] == pytest.approx(worker.normalized(vectors[0], 2))


def test_roles_get_different_prefixes():
    model = Fake()
    assert model.text_ids("query", "x") == [26, 21]
    assert model.text_ids("passage", "x") == [28, 21]


def test_token_limit_refuses_without_truncation():
    model = Fake(max_tokens=3)
    reply = worker.handle(model, 7, "passage", ["a", "a b c d"], 2)
    assert reply == {"id": 7, "error": "embed_token_limit"}
    assert model.batches == []


def test_a_special_token_in_the_text_is_refused():
    model = Fake()
    model.tokenizer.encode = lambda text, **kwargs: [1, 30]
    with pytest.raises(ValueError, match="embed_tokenizer_invalid"):
        model.encode("query", ["x"], 4)


def test_handle_maps_input_refusals_and_raises_faults():
    model = Fake()
    assert worker.handle(model, 3, "doc", ["a"], 4) == {
        "id": 3,
        "error": "embed_input_invalid",
    }
    model.pooled = lambda ids, mask: []
    with pytest.raises(ValueError, match="embed_output_invalid"):
        worker.handle(model, 4, "query", ["a"], 4)


def serve(lines, model):
    out = io.BytesIO()
    code = worker.serve(out, io.BytesIO(b"".join(lines)), model)
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def test_serve_answers_until_stdin_closes():
    line = json.dumps(dict(id=1, role="query", texts=["a"], dimensions=4)).encode()
    code, replies = serve(
        [line + b"\n", line.replace(b'"id": 1', b'"id": 2') + b"\n"], Fake()
    )
    assert code == 0 and [r["id"] for r in replies] == [1, 2]


def test_serve_ends_on_bad_framing_and_on_a_fault():
    code, replies = serve([b"{not json}\n"], Fake())
    assert code == 1 and replies == [{"error": "embed_request_invalid"}]
    model = Fake()
    model.pooled = lambda ids, mask: (_ for _ in ()).throw(RuntimeError("oom"))
    line = json.dumps(dict(id=5, role="query", texts=["a"], dimensions=4)).encode()
    code, replies = serve([line + b"\n", line + b"\n"], model)
    assert code == 1 and replies == [{"id": 5, "error": "embed_failed"}]


class _Out(io.BytesIO):
    def close(self):
        pass


def _main(monkeypatch, environ):
    limits, out = [], _Out()
    monkeypatch.setattr(
        worker.resource, "setrlimit", lambda kind, value: limits.append((kind, value))
    )
    from scripts import qwen_ingestion_encoder, rag_reranker_worker

    monkeypatch.setattr(rag_reranker_worker, "private_stdout", lambda: out)
    monkeypatch.setattr(qwen_ingestion_encoder, "supervise_parent", lambda: None)
    for name in (
        "CUDA_VISIBLE_DEVICES",
        worker.DEVICE_ENV,
        worker.MEMORY_ENV,
        worker.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    created = []
    monkeypatch.setattr(
        worker,
        "NemotronEmbedder",
        lambda *args: created.append(args) or (_ for _ in ()).throw(ValueError("x")),
    )
    code = worker.main()
    return code, limits, json.loads(out.getvalue()), created


def test_main_caps_memory_and_refuses_when_the_model_cannot_load(monkeypatch):
    code, limits, reply, created = _main(monkeypatch, {"CUDA_VISIBLE_DEVICES": ""})
    assert code == 1 and reply == {"error": "embed_unavailable"}
    assert limits[0] == (
        worker.resource.RLIMIT_AS,
        (worker.DEFAULT_MEMORY_BYTES, worker.DEFAULT_MEMORY_BYTES),
    )
    assert created and created[0][3] == "cpu"


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"CUDA_VISIBLE_DEVICES": "0"},
        {"CUDA_VISIBLE_DEVICES": "", worker.DEVICE_ENV: "gpu"},
        {"CUDA_VISIBLE_DEVICES": "", worker.DEVICE_ENV: "cuda"},
        {"CUDA_VISIBLE_DEVICES": "", worker.MEMORY_ENV: str(5 * 1024**3)},
        {"CUDA_VISIBLE_DEVICES": "", worker.MEMORY_ENV: "6G"},
    ],
)
def test_main_refuses_a_bad_runtime_before_loading(monkeypatch, environ):
    code, _, reply, created = _main(monkeypatch, environ)
    assert code == 1 and reply == {"error": "embed_unavailable"} and created == []


def test_cuda_worker_has_no_address_space_cap(monkeypatch):
    code, limits, _, created = _main(
        monkeypatch, {"CUDA_VISIBLE_DEVICES": "0", worker.DEVICE_ENV: "cuda"}
    )
    assert code == 1
    assert [kind for kind, _ in limits] == [worker.resource.RLIMIT_CPU]
    assert created and created[0][3] == "cuda"


def test_worker_script_is_locked_to_transformers_5_20():
    text = worker.ROOT.joinpath("scripts/rag_embed_worker_nemotron.py").read_text()
    assert '"transformers==5.20.0"' in text and '"torch==2.10.0+cpu"' in text
    lock = worker.ROOT.joinpath("scripts/rag_embed_worker_nemotron.py.lock").read_text()
    assert 'name = "transformers"\nversion = "5.20.0"' in lock
