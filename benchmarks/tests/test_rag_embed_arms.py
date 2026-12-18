"""MODEL-EVAL-002 embedder arm clients (ADR-224 §10), with fakes: no model, no docker."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from benchmarks import rag_embed_arms as arms

FAKE_EMBED = (
    Path(__file__).resolve().parents[2] / "tests/fixtures/fake_rag_embed_worker.py"
)


def test_embed_docker_command_is_loopback_gpu_embedding_only(tmp_path):
    spec = arms.gguf_spec(tmp_path)
    command = arms.embed_docker_command(spec)
    joined = " ".join(command)
    assert command[:4] == ["docker", "run", "--rm", "-d"]
    assert "--embedding --pooling last" in joined
    assert "--host 127.0.0.1 --port 18092" in joined
    assert "--read-only" in command and "--cap-drop" in command
    assert "local-assistant/llama-cuda:5c8854fd8" in command
    assert (
        f"{tmp_path.resolve()}/candidates/rag/qwen3-embedding-4b-gguf:/models:ro"
        in joined
    )
    assert "8080" not in joined and "--mmproj" not in command


@pytest.mark.parametrize(
    "change",
    [
        dict(name="aevra-core"),
        dict(port=8080),
        dict(port=7090),
        dict(port=80),
        dict(model_file="../x.gguf"),
    ],
)
def test_embed_server_spec_refuses(tmp_path, change):
    with pytest.raises(ValueError):
        arms.EmbedServerSpec(
            **{"name": "aevra-embed-eval-x", "model_dir": tmp_path, **change}
        )


class FakeServer:
    def __init__(self, spec):
        self.spec = spec
        self.base_url = "http://127.0.0.1:1"
        self.entered = self.exited = 0

    def __enter__(self):
        self.entered += 1
        FakeServer.last = self
        return self

    def __exit__(self, *exc):
        self.exited += 1
        return False


def gguf_dir(tmp_path, sha=arms.GGUF_SHA256, payload=b"gguf"):
    import hashlib

    directory = tmp_path / "candidates/rag/qwen3-embedding-4b-gguf"
    directory.mkdir(parents=True)
    (directory / arms.GGUF_FILE).write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (directory / "MANIFEST.json").write_text(
        json.dumps(
            dict(files=[dict(file=arms.GGUF_FILE, bytes=len(payload), sha256=digest)])
        )
    )
    return digest


def transport(eos=arms.QWEN_EOS_ID, shuffle=False, count=None):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path == "/tokenize":
            return httpx.Response(200, json=dict(tokens=[87, eos]))
        rows = [
            dict(index=i, embedding=[3.0, 4.0] + [0.0] * (arms.GGUF_DIMENSIONS - 2))
            for i in range(len(body["input"]) if count is None else count)
        ]
        if shuffle:
            rows.reverse()
        return httpx.Response(200, json=dict(data=rows))

    return httpx.MockTransport(handler), requests


def gguf_arm(tmp_path, monkeypatch, **kwargs):
    digest = gguf_dir(tmp_path)
    monkeypatch.setattr(arms, "GGUF_SHA256", digest)
    mock, requests = transport(**kwargs)
    client = httpx.AsyncClient(transport=mock, base_url="http://127.0.0.1:1")
    arm = arms.LlamaEmbedArm(
        arms.gguf_spec(tmp_path), server_factory=FakeServer, client=client
    )
    return arm, requests


def test_gguf_arm_prefixes_queries_batches_and_stops_the_server(tmp_path, monkeypatch):
    arm, requests = gguf_arm(tmp_path, monkeypatch, shuffle=True)

    async def go():
        vectors, tokens = await arm.encode("query", ["q1"] * 9)
        passages, _ = await arm.encode("passage", ["p"])
        await arm.close()
        return vectors, tokens, passages

    vectors, tokens, passages = asyncio.run(go())
    assert len(vectors) == 9 and tokens == [None] * 9
    assert vectors[0][:2] == pytest.approx([0.6, 0.8])
    inputs = [body["input"] for path, body in requests if path == "/v1/embeddings"]
    assert [len(batch) for batch in inputs] == [8, 1, 1]
    assert inputs[0][0] == arms.query_prefix() + "q1" and inputs[2] == ["p"]
    assert FakeServer.last.entered == 1 and FakeServer.last.exited == 1


def test_gguf_arm_refuses_a_server_without_the_eos_token(tmp_path, monkeypatch):
    arm, _ = gguf_arm(tmp_path, monkeypatch, eos=151645)
    with pytest.raises(arms.ArmError, match="embed_eos_missing"):
        asyncio.run(arm.encode("query", ["q"]))
    assert FakeServer.last.exited == 1 and arm.server is None


def test_gguf_arm_refuses_a_short_reply_and_stops(tmp_path, monkeypatch):
    arm, _ = gguf_arm(tmp_path, monkeypatch, count=1)
    with pytest.raises(arms.ArmError, match="embed_reply_invalid"):
        asyncio.run(arm.encode("passage", ["a", "b"]))
    assert arm.server is None


def test_gguf_arm_refuses_a_changed_model_file(tmp_path):
    gguf_dir(tmp_path)
    arm = arms.LlamaEmbedArm(arms.gguf_spec(tmp_path), server_factory=FakeServer)
    with pytest.raises(arms.ArmError, match="embed_model_pin_mismatch"):
        asyncio.run(arm.start())


class QueryWorker:
    def __init__(self):
        self.texts = []
        self.closed = False

    async def prewarm(self):
        return True

    async def encode(self, text):
        self.texts.append(text)
        return 5, [0.0, 2.0]

    async def close(self):
        self.closed = True


def test_qwen_arm_prefixes_only_queries():
    worker = QueryWorker()
    arm = arms.QwenArm(worker)

    async def go():
        await arm.start()
        query = await arm.encode("query", ["q"])
        passage = await arm.encode("passage", ["p"])
        await arm.close()
        return query, passage

    query, passage = asyncio.run(go())
    assert worker.texts == [arms.query_prefix() + "q", "p"]
    assert query == ([[0.0, 1.0]], [5]) and worker.closed


def nemotron(tmp_path, mode="ok", **kwargs):
    from scripts.rag_embed_worker_nemotron import load_profile

    _, digest = load_profile()
    return arms.NemotronArm(
        argv=[sys.executable, str(FAKE_EMBED), mode, digest, str(tmp_path)], **kwargs
    )


def test_nemotron_arm_speaks_the_protocol_and_reaps_the_worker(tmp_path):
    arm = nemotron(tmp_path, dims=1024)

    async def go():
        vectors, tokens = await arm.encode("passage", ["a b"] * 17)
        pid = arm.process.pid
        await arm.close()
        return vectors, tokens, pid

    vectors, tokens, pid = asyncio.run(go())
    assert len(vectors) == 17 and len(vectors[0]) == 1024 and tokens[0] == 4
    assert sum(v * v for v in vectors[0]) == pytest.approx(1.0)
    requests = [json.loads(x) for x in (tmp_path / "requests").read_text().splitlines()]
    assert [len(r["texts"]) for r in requests] == [16, 1]
    assert {r["dimensions"] for r in requests} == {2048}
    [env] = [json.loads(p.read_text()) for p in tmp_path.glob("embed-*")]
    assert env["CUDA_VISIBLE_DEVICES"] == "" and env["RAG_EMBED_DEVICE"] is None
    assert env["RAG_EMBED_MEMORY_BYTES"] == str(6 * 1024**3)
    assert not Path(f"/proc/{pid}").exists()


@pytest.mark.parametrize(
    ("mode", "code"),
    [("start_error", "embed_arm_unavailable"), ("refuse", "embed_token_limit")],
)
def test_nemotron_arm_failures(tmp_path, mode, code):
    arm = nemotron(tmp_path, mode)
    with pytest.raises(arms.ArmError, match=code):
        asyncio.run(arm.encode("query", ["q"]))
    assert arm.process is None


def test_nemotron_arm_timeout_kills_the_worker(tmp_path):
    arm = nemotron(tmp_path, "hang", request_seconds=0.3)
    with pytest.raises(arms.ArmError, match="embed_timeout"):
        asyncio.run(arm.encode("query", ["q"]))
    assert arm.process is None


def test_nemotron_arm_device_must_name_one_gpu(tmp_path):
    with pytest.raises(arms.ArmError, match="embed_device_invalid"):
        nemotron(tmp_path, device="cuda")
    with pytest.raises(arms.ArmError, match="embed_dimensions_invalid"):
        nemotron(tmp_path, dims=512)
    env = arms.nemotron_environment(arms.NEMOTRON_PROFILE, None, "cuda", 0, 2)
    assert env["CUDA_VISIBLE_DEVICES"] == "0" and env["RAG_EMBED_DEVICE"] == "cuda"


class Run:
    """Record docker calls; ``ready`` False makes the container exit before readiness."""

    def __init__(self, existing="", code=0):
        self.calls, self.existing, self.code = [], existing, code

    def __call__(self, argv, **kwargs):
        import subprocess

        self.calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(argv, 0, self.existing, "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, self.code, "", "")
        if argv[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "false", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_embed_server_runs_the_embedding_argv_and_removes_it_on_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(arms.llama_server, "port_busy", lambda port: False)
    run = Run()
    server = arms.EmbedServer(arms.gguf_spec(tmp_path), run=run, ready_seconds=1)
    with pytest.raises(arms.llama_server.ServerError, match="container_exited"):
        server.__enter__()
    [docker_run] = [argv for argv in run.calls if argv[:2] == ["docker", "run"]]
    assert docker_run == arms.embed_docker_command(server.spec)
    assert run.calls[-1] == ["docker", "rm", "-f", "aevra-embed-eval-qwen3-4b"]


@pytest.mark.parametrize(
    ("existing", "busy", "code"),
    [("abc", False, "container_exists"), ("", True, "port_busy")],
)
def test_embed_server_refuses_before_docker_run(
    tmp_path, monkeypatch, existing, busy, code
):
    monkeypatch.setattr(arms.llama_server, "port_busy", lambda port: busy)
    run = Run(existing=existing)
    server = arms.EmbedServer(arms.gguf_spec(tmp_path), run=run)
    with pytest.raises(arms.llama_server.ServerError, match=code):
        server.__enter__()
    assert not any(argv[:2] == ["docker", "run"] for argv in run.calls)
    assert not any(argv[:2] == ["docker", "rm"] for argv in run.calls)
