"""Exercise the real resident query worker's protocol code without loading a model."""

import io
import json

import numpy as np
import pytest

from scripts import qwen_query_worker as script


def request(**fields):
    return json.dumps(fields).encode() + b"\n"


class StubEncoder:
    """Answer like QueryEncoder.handle, or fail on a chosen request id."""

    def __init__(self, fail_on=None, nan=False):
        self.calls = []
        self.fail_on = fail_on
        self.nan = nan

    def handle(self, identifier, text):
        self.calls.append((identifier, text))
        if identifier == self.fail_on:
            raise RuntimeError("encoder fault")
        value = float("nan") if self.nan else 1.0
        return dict(id=identifier, model_fingerprint="a" * 64, count=3, vector=[value])


def replies(out):
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_parse_request_accepts_one_bounded_line():
    assert script.parse_request(request(id=7, text="câu hỏi")) == (7, "câu hỏi")
    # The text type is checked by handle(), which answers retrieval_input_invalid.
    assert script.parse_request(request(id=1, text=5)) == (1, 5)


@pytest.mark.parametrize(
    "line",
    [
        json.dumps(dict(id=1, text="q")).encode(),
        b"x" * script.MAX_REQUEST_BYTES + b"\n",
        request(id=1, text="q" * script.MAX_REQUEST_BYTES),
        b"not json\n",
        b"\xff\xfe\n",
        b"[1, 2]\n",
        request(id=1),
        request(id=1, text="q", extra=True),
        request(id=True, text="q"),
        request(id="1", text="q"),
        request(id=1.0, text="q"),
        request(id=0, text="q"),
        request(id=2**53, text="q"),
    ],
)
def test_parse_request_rejects_bad_framing(line):
    with pytest.raises(ValueError):
        script.parse_request(line)


def test_serve_answers_each_request_until_stdin_closes():
    encoder = StubEncoder()
    out = io.BytesIO()
    source = io.BytesIO(request(id=1, text="a") + request(id=2, text="b"))
    assert script.serve(out, source, encoder) == 0
    assert [reply["id"] for reply in replies(out)] == [1, 2]
    assert encoder.calls == [(1, "a"), (2, "b")]


def test_serve_ends_on_bad_framing_without_reading_further():
    encoder = StubEncoder()
    out = io.BytesIO()
    source = io.BytesIO(
        request(id=1, text="a") + b"garbage\n" + request(id=3, text="c")
    )
    assert script.serve(out, source, encoder) == 1
    assert replies(out)[1] == {"error": "retrieval_request_invalid"}
    assert len(replies(out)) == 2 and encoder.calls == [(1, "a")]


def test_serve_ends_on_an_oversize_line():
    out = io.BytesIO()
    source = io.BytesIO(b"{" + b" " * script.MAX_REQUEST_BYTES + b"\n")
    assert script.serve(out, source, StubEncoder()) == 1
    assert replies(out) == [{"error": "retrieval_request_invalid"}]


@pytest.mark.parametrize("encoder", [StubEncoder(fail_on=1), StubEncoder(nan=True)])
def test_serve_reports_an_encoding_fault_and_exits(encoder):
    out = io.BytesIO()
    source = io.BytesIO(request(id=1, text="a") + request(id=2, text="b"))
    assert script.serve(out, source, encoder) == 1
    # A NaN vector is refused by send() before it leaves the worker.
    assert replies(out) == [{"id": 1, "error": "retrieval_encoding_failed"}]


class StubTokenizer:
    def __init__(self, count):
        self.count = count
        self.calls = []

    def encode(self, text, **options):
        self.calls.append((text, options))
        return list(range(self.count))


class StubCpu:
    def __init__(self, count):
        self.tokenizer = StubTokenizer(count)
        self.encoded = []

    def encode(self, texts, kind):
        self.encoded.append((texts, kind))
        return [np.ones(4, dtype=np.float32) / 2]


def query_encoder(count):
    """Build a QueryEncoder around stubs; __init__ would load the pinned model."""
    encoder = object.__new__(script.QueryEncoder)
    encoder.identity = "a" * 64
    encoder.profile = {"passage_prefix": ""}
    encoder.input_text = lambda profile, text, kind: f"{kind}:{text}"
    encoder.cpu = StubCpu(count)
    return encoder


def test_handle_counts_like_the_preflight_and_encodes_one_text():
    encoder = query_encoder(9)
    reply = encoder.handle(4, "Instruct: q")
    assert reply == dict(
        id=4, model_fingerprint="a" * 64, count=9, vector=[0.5, 0.5, 0.5, 0.5]
    )
    assert encoder.cpu.tokenizer.calls == [
        ("passage:Instruct: q", dict(add_special_tokens=True, truncation=False))
    ]
    assert encoder.cpu.encoded == [(["Instruct: q"], "passage")]


@pytest.mark.parametrize(
    "text", [5, None, ["q"], "", "   \n", "é" * (script.MAX_TEXT_BYTES // 2 + 1)]
)
def test_handle_refuses_invalid_input_without_tokenizing(text):
    encoder = query_encoder(9)
    assert encoder.handle(2, text) == dict(id=2, error="retrieval_input_invalid")
    assert encoder.cpu.tokenizer.calls == [] and encoder.cpu.encoded == []


@pytest.mark.parametrize("count", [0, script.MAX_TOKENS + 1])
def test_handle_refuses_out_of_range_token_counts_without_encoding(count):
    encoder = query_encoder(count)
    assert encoder.handle(3, "q") == dict(id=3, error="ingestion_token_limit")
    assert encoder.cpu.encoded == []
