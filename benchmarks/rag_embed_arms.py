"""Embedder arm clients of MODEL-EVAL-002 (ADR-224 §10); evaluation only, no Qdrant.

- E0 ``QwenArm``: the production Qwen3-Embedding-0.6B CPU query worker (the same pinned model,
  last-token pooling and fingerprint as ingestion). Queries get the approved instruction
  prefix, passages none, exactly as production.
- E1 ``NemotronArm``: ``scripts/rag_embed_worker_nemotron.py`` (``query: `` / ``passage: ``,
  mean pooling, 2048 values); the 1024 arm is the MRL slice of the same pass, normalized
  again, which equals the worker's own ``dimensions=1024`` reply (the slice and the norm
  commute with the positive scale of the first normalization).
- E2 ``LlamaEmbedArm``: Qwen3-Embedding-4B Q8_0 GGUF on the pinned llama.cpp image
  (``--embedding --pooling last``), a second container on a loopback port other than 8080,
  removed on every exit path. Queries get the same instruction prefix as E0; before the first
  vector the arm checks that the server appends ``<|endoftext|>`` (the last-token pooling of
  the model card needs it).

Every arm returns unit vectors and per-text token counts, and times each call.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from benchmarks.ocr_eval import llama_server

ROOT = Path(__file__).resolve().parents[1]
NEMOTRON_WORKER = ROOT / "scripts/rag_embed_worker_nemotron.py"
NEMOTRON_PROFILE = ROOT / "configs/embedding-nemotron-3-embed-1b.json"
EMBED_PROTOCOL = "rag-embed-v1"
MAX_LINE_BYTES = 8 * 1024**2
NAME_PREFIX = "aevra-embed-eval-"
DEFAULT_PORT = 18092
GGUF_DIR = "models/candidates/rag/qwen3-embedding-4b-gguf"
GGUF_FILE = "Qwen3-Embedding-4B-Q8_0.gguf"
GGUF_SHA256 = "b60ae5ce2dd6a0b77f82cadf21def1f310a3e10cde380ad0081b07a9d416949d"
QWEN_EOS_ID = 151643
GGUF_DIMENSIONS = 2560


class ArmError(RuntimeError):
    """An embedder arm could not start, answer or keep its contract."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def unit(values, dims=None):
    """``values`` (first ``dims``) scaled to unit length; refuse non-finite or zero vectors."""
    head = [float(v) for v in (values if dims is None else values[:dims])]
    if (dims is not None and len(head) != dims) or not all(
        math.isfinite(v) for v in head
    ):
        raise ArmError("embed_vector_invalid")
    norm = math.sqrt(sum(v * v for v in head))
    if not norm > 0:
        raise ArmError("embed_vector_invalid")
    return [v / norm for v in head]


def query_prefix():
    from src.infrastructure.qwen_query import query_prefix as approved

    return approved()


class QwenArm:
    """E0: the production query worker for queries (prefixed) and passages (unprefixed)."""

    name = "E0"
    dimensions = 1024

    def __init__(self, worker=None):
        if worker is None:
            from src.infrastructure.qwen_query_worker import QwenQueryWorker
            from src.infrastructure.rag_deployment import approved_selection

            model = approved_selection()["collection"]["model_fingerprint"]
            worker = QwenQueryWorker(model)
        self.worker = worker
        self.prefix = query_prefix()

    async def start(self):
        if not await self.worker.prewarm():
            raise ArmError("embed_arm_unavailable")

    async def encode(self, role, texts):
        vectors, tokens = [], []
        for text in texts:
            count, vector = await self.worker.encode(
                (self.prefix if role == "query" else "") + text
            )
            vectors.append(unit(vector))
            tokens.append(count)
        return vectors, tokens

    async def close(self):
        await self.worker.close()


def nemotron_environment(profile, model_dir, device, gpu_index, threads):
    """Offline, credential-free worker environment with parent supervision."""
    env = dict(
        PATH=os.environ.get("PATH", "/usr/bin:/bin"),
        LANG="C.UTF-8",
        PYTHONPATH=str(ROOT),
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS=str(threads),
        MALLOC_ARENA_MAX="2",
        TOKENIZERS_PARALLELISM="false",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
        CUDA_VISIBLE_DEVICES="" if device == "cpu" else str(int(gpu_index)),
        UV_CACHE_DIR=str(Path.home() / ".cache/uv"),
        UV_PYTHON_DOWNLOADS="never",
        QWEN_INGESTION_PARENT_PID=str(os.getpid()),
        QWEN_INGESTION_PARENT_START=Path("/proc/self/stat")
        .read_text()
        .rsplit(")", 1)[1]
        .split()[19],
        RAG_EMBED_PROFILE=str(profile),
        RAG_EMBED_MEMORY_BYTES=str(
            json.loads(Path(profile).read_text())["memory_bytes"]
        ),
    )
    if model_dir is not None:
        env["RAG_EMBED_MODEL_DIR"] = str(model_dir)
    if device == "cuda":
        env["RAG_EMBED_DEVICE"] = "cuda"
        env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    return env


class NemotronArm:
    """E1: one resident Nemotron-3-Embed worker; ``dims`` 2048 or 1024 (MRL)."""

    def __init__(
        self,
        dims=2048,
        *,
        profile=NEMOTRON_PROFILE,
        model_dir=None,
        device="cpu",
        gpu_index=None,
        argv=None,
        start_seconds=600.0,
        request_seconds=600.0,
    ):
        from scripts.rag_embed_worker_nemotron import load_profile

        self.profile, self.profile_sha256 = load_profile(profile)
        if dims not in self.profile["dimensions"]:
            raise ArmError("embed_dimensions_invalid")
        if device not in ("cpu", "cuda") or (device == "cuda") != (
            gpu_index is not None
        ):
            raise ArmError("embed_device_invalid")
        self.dims, self.full = dims, self.profile["dimensions"][0]
        self.name = f"E1@{dims}"
        self.dimensions = dims
        self.profile_path, self.model_dir = Path(profile), model_dir
        self.device, self.gpu_index = device, gpu_index
        self.argv = argv
        self.start_seconds, self.request_seconds = start_seconds, request_seconds
        self.process = None
        self.fingerprint = None
        self.next_id = 0
        self.batch = 16

    def command(self):
        if self.argv is not None:
            return list(self.argv)
        uv = shutil.which("uv")
        if not uv:
            raise ArmError("embed_runtime_missing")
        return [uv, "run", "--offline", "--frozen", "--script", str(NEMOTRON_WORKER)]

    async def start(self):
        if self.process is not None:
            return
        env = nemotron_environment(
            self.profile_path,
            self.model_dir,
            self.device,
            self.gpu_index,
            self.profile["threads"],
        )
        self.process = await asyncio.create_subprocess_exec(
            *self.command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=ROOT,
            start_new_session=True,
            limit=MAX_LINE_BYTES,
        )
        try:
            ready = await self._read(self.start_seconds)
            if (
                not isinstance(ready, dict)
                or ready.get("ready") != EMBED_PROTOCOL
                or ready.get("profile_sha256") != self.profile_sha256
                or ready.get("device") != self.device
                or ready.get("dimensions") != self.profile["dimensions"]
                or not isinstance(ready.get("fingerprint"), str)
            ):
                raise ArmError("embed_arm_unavailable")
            self.fingerprint = ready["fingerprint"]
        except BaseException:
            await self.close()
            raise

    async def _read(self, seconds):
        try:
            line = await asyncio.wait_for(self.process.stdout.readline(), seconds)
        except asyncio.TimeoutError:
            raise ArmError("embed_timeout") from None
        except ValueError:
            raise ArmError("embed_reply_invalid") from None
        if not line:
            raise ArmError("embed_arm_unavailable")
        try:
            return json.loads(line)
        except ValueError:
            raise ArmError("embed_reply_invalid") from None

    async def encode(self, role, texts):
        """Unit vectors of ``self.dims`` values; one worker request per 16 texts."""
        await self.start()
        vectors, tokens = [], []
        try:
            for start in range(0, len(texts), self.batch):
                part = list(texts[start : start + self.batch])
                self.next_id += 1
                request = dict(
                    id=self.next_id, role=role, texts=part, dimensions=self.full
                )
                self.process.stdin.write(
                    json.dumps(request, ensure_ascii=False).encode() + b"\n"
                )
                await self.process.stdin.drain()
                reply = await self._read(self.request_seconds)
                if not isinstance(reply, dict) or reply.get("id") != self.next_id:
                    raise ArmError("embed_reply_invalid")
                if "error" in reply:
                    raise ArmError(str(reply["error"])[:48])
                rows, counts = reply.get("vectors"), reply.get("tokens")
                if (
                    not isinstance(rows, list)
                    or not isinstance(counts, list)
                    or len(rows) != len(part)
                    or len(counts) != len(part)
                ):
                    raise ArmError("embed_reply_invalid")
                vectors.extend(unit(row, self.dims) for row in rows)
                tokens.extend(counts)
        except BaseException:
            # A timeout, a fault or a cancelled caller leaves no half-answered worker.
            await self.close()
            raise
        return vectors, tokens

    async def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()


@dataclass(frozen=True)
class EmbedServerSpec:
    """Registered launch parameters of the Qwen3-Embedding-4B GGUF arm."""

    name: str
    model_dir: Path
    model_file: str = GGUF_FILE
    alias: str = "qwen3-embedding-4b-q8"
    port: int = DEFAULT_PORT
    ctx_size: int = 8192
    ubatch: int = 8192
    threads: int = 4
    uid: str = "1000:1000"

    def __post_init__(self):
        if not self.name.startswith(NAME_PREFIX):
            raise ValueError("container name must use the evaluation prefix")
        if not 1024 < self.port < 65536 or self.port in (8080, 7090):
            raise ValueError("port must be a free loopback port other than 8080/7090")
        if "/" in self.model_file or self.model_file.startswith("."):
            raise ValueError("model file is a plain name inside model_dir")


def embed_docker_command(spec, image=llama_server.IMAGE):
    """docker run argv: GPU, loopback only, read-only rootfs and model mount, embeddings."""
    return [
        "docker",
        "run",
        "--rm",
        "-d",
        "--name",
        spec.name,
        "--gpus",
        "all",
        "--network",
        "host",
        "--read-only",
        "--tmpfs",
        "/tmp:size=64m,mode=1777",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--user",
        spec.uid,
        "--pids-limit",
        "256",
        "-v",
        f"{Path(spec.model_dir).resolve()}:{llama_server.MOUNT}:ro",
        "--entrypoint",
        llama_server.SERVER_BIN,
        image,
        "--model",
        f"{llama_server.MOUNT}/{spec.model_file}",
        "--alias",
        spec.alias,
        "--host",
        "127.0.0.1",
        "--port",
        str(spec.port),
        "--embedding",
        "--pooling",
        "last",
        "--n-gpu-layers",
        "99",
        "--ctx-size",
        str(spec.ctx_size),
        "--batch-size",
        str(spec.ubatch),
        "--ubatch-size",
        str(spec.ubatch),
        "--parallel",
        "1",
        "--threads",
        str(spec.threads),
        "--threads-batch",
        str(spec.threads),
        "--threads-http",
        "2",
        "--offline",
        "--no-webui",
    ]


class EmbedServer(llama_server.OcrServer):
    """The OCR server lifecycle (readiness, alias check, removal) with the embedding argv.

    ``__enter__`` mirrors ``OcrServer.__enter__`` (whose file is pinned by MODEL-EVAL-006)
    with ``embed_docker_command``: refuse an existing name or a busy port, and remove the
    container on every failure after ``docker run``.
    """

    def __enter__(self):
        existing = self.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{self.spec.name}$"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if existing.stdout.strip():
            raise llama_server.ServerError(f"container_exists {self.spec.name}")
        if llama_server.port_busy(self.spec.port):
            raise llama_server.ServerError(f"port_busy {self.spec.port}")
        started_at = time.perf_counter()
        self.started = True
        try:
            result = self.run(
                embed_docker_command(self.spec),
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode:
                raise llama_server.ServerError("docker_run_failed")
            self._wait_ready()
        except BaseException:
            self.stop()
            raise
        self.load_s = time.perf_counter() - started_at
        return self


class LlamaEmbedArm:
    """E2: Qwen3-Embedding-4B Q8_0 through one evaluation llama-server container."""

    name = "E2"
    dimensions = GGUF_DIMENSIONS

    def __init__(self, spec, *, server_factory=EmbedServer, client=None, seconds=120.0):
        self.spec = spec
        self.server_factory = server_factory
        self.client = client
        self.seconds = seconds
        self.server = None
        self.prefix = query_prefix()
        self.manifest = None

    async def start(self):
        if self.server is not None:
            return
        self.manifest = await asyncio.to_thread(
            llama_server.verify_manifest, self.spec.model_dir, [self.spec.model_file]
        )
        if self.manifest["files"][self.spec.model_file] != GGUF_SHA256:
            raise ArmError("embed_model_pin_mismatch")
        server = self.server_factory(self.spec)
        await asyncio.to_thread(server.__enter__)
        self.server = server
        if self.client is None:
            self.client = httpx.AsyncClient(
                base_url=server.base_url,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(self.seconds, connect=5),
            )
        try:
            reply = await self.client.post(
                "/tokenize", json=dict(content="x", add_special=True)
            )
            tokens = reply.json().get("tokens")
            if not isinstance(tokens, list) or not tokens or tokens[-1] != QWEN_EOS_ID:
                raise ArmError("embed_eos_missing")
        except BaseException:
            await self.close()
            raise

    async def encode(self, role, texts):
        """Unit vectors; llama-server reports no per-input token count (None)."""
        await self.start()
        vectors = []
        try:
            for start in range(0, len(texts), 8):
                vectors.extend(await self._batch(role, texts[start : start + 8]))
        except BaseException:
            await self.close()
            raise
        return vectors, [None] * len(vectors)

    async def _batch(self, role, texts):
        inputs = [(self.prefix if role == "query" else "") + text for text in texts]
        try:
            reply = await self.client.post(
                "/v1/embeddings", json=dict(model=self.spec.alias, input=inputs)
            )
            data = reply.json().get("data") if reply.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            raise ArmError("embed_reply_invalid") from None
        if not isinstance(data, list) or len(data) != len(inputs):
            raise ArmError("embed_reply_invalid")
        if not all(isinstance(item, dict) for item in data):
            raise ArmError("embed_reply_invalid")
        rows = sorted(data, key=lambda item: item.get("index", -1))
        if [item.get("index") for item in rows] != list(range(len(inputs))):
            raise ArmError("embed_reply_invalid")
        return [unit(item.get("embedding") or [], self.dimensions) for item in rows]

    async def close(self):
        client, self.client = self.client, None
        if client is not None:
            await client.aclose()
        server, self.server = self.server, None
        if server is not None:
            await asyncio.to_thread(server.__exit__, None, None, None)


def gguf_spec(models_root=ROOT / "models", port=DEFAULT_PORT):
    return EmbedServerSpec(
        name=f"{NAME_PREFIX}qwen3-4b",
        model_dir=Path(models_root) / GGUF_DIR.removeprefix("models/"),
        port=port,
    )


def timed(clock=time.monotonic):
    """A tiny stopwatch: ``with timed() as t: ...; t.seconds``."""

    class Watch:
        def __enter__(self):
            self.start = clock()
            self.seconds = None
            return self

        def __exit__(self, *exc):
            self.seconds = clock() - self.start
            return False

    return Watch()
