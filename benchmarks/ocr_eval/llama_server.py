"""Start and stop the on-demand OvisOCR3 llama-server of ADR-225 §5 (A4/A5).

The server is a second container from the pinned CORE image on its own loopback port.
It never touches the live CORE container: a different name, port and read-only model
mount, and the runner removes it on every exit path (success, error, cancel).
"""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

IMAGE = "local-assistant/llama-cuda:5c8854fd8"
SERVER_BIN = "/opt/llama.cpp/build/bin/llama-server"
NAME_PREFIX = "aevra-ocr-eval-"
DEFAULT_PORT = 18091
MOUNT = "/models"


class ServerError(RuntimeError):
    """The OCR server could not be started, verified or reached."""


@dataclass(frozen=True)
class ServerSpec:
    """Registered launch parameters of one OvisOCR3 GGUF arm."""

    name: str
    model_dir: Path
    model_file: str
    mmproj_file: str
    alias: str
    port: int = DEFAULT_PORT
    ctx_size: int = 8192
    image_min_tokens: int = 64
    image_max_tokens: int = 4096
    threads: int = 2
    uid: str = "1000:1000"

    def __post_init__(self):
        if not self.name.startswith(NAME_PREFIX):
            raise ValueError("container name must use the evaluation prefix")
        if not 1024 < self.port < 65536 or self.port == 8080:
            raise ValueError("port must be a free loopback port other than CORE's 8080")
        for name in (self.model_file, self.mmproj_file):
            if "/" in name or name.startswith("."):
                raise ValueError("model files are plain names inside model_dir")


def docker_command(spec: ServerSpec, image: str = IMAGE) -> list[str]:
    """Return the exact docker run argv: GPU, loopback only, read-only rootfs and model mount."""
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
        f"{Path(spec.model_dir).resolve()}:{MOUNT}:ro",
        "--entrypoint",
        SERVER_BIN,
        image,
        "--model",
        f"{MOUNT}/{spec.model_file}",
        "--mmproj",
        f"{MOUNT}/{spec.mmproj_file}",
        "--alias",
        spec.alias,
        "--host",
        "127.0.0.1",
        "--port",
        str(spec.port),
        "--n-gpu-layers",
        "99",
        "--ctx-size",
        str(spec.ctx_size),
        "--parallel",
        "1",
        "--temp",
        "0",
        "--image-min-tokens",
        str(spec.image_min_tokens),
        "--image-max-tokens",
        str(spec.image_max_tokens),
        "--reasoning",
        "off",
        "--threads",
        str(spec.threads),
        "--threads-batch",
        str(spec.threads),
        "--threads-http",
        "2",
        "--offline",
        "--no-webui",
    ]


def verify_manifest(model_dir: Path, files) -> dict:
    """Check each named file's bytes and sha256 against the directory's MANIFEST.json."""
    model_dir = Path(model_dir)
    manifest_path = model_dir / "MANIFEST.json"
    if not manifest_path.is_file():
        raise ServerError(f"manifest_missing {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    entries = {entry["file"]: entry for entry in manifest.get("files", [])}
    checked = {}
    for name in files:
        entry = entries.get(name)
        if entry is None:
            raise ServerError(f"manifest_has_no_entry {name}")
        path = model_dir / name
        if not path.is_file() or path.stat().st_size != entry["bytes"]:
            raise ServerError(f"model_file_size_mismatch {name}")
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 22), b""):
                digest.update(block)
        if digest.hexdigest() != entry["sha256"]:
            raise ServerError(f"model_file_sha256_mismatch {name}")
        checked[name] = entry["sha256"]
    return {
        "repository": manifest.get("repository"),
        "revision": manifest.get("revision"),
        "files": checked,
    }


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


class OcrServer:
    """Context manager: start the container, wait until the alias answers, always remove it."""

    def __init__(
        self,
        spec: ServerSpec,
        run=subprocess.run,
        client=None,
        ready_seconds: float = 180.0,
    ):
        self.spec, self.run = spec, run
        self.client = client
        self.ready_seconds = ready_seconds
        self.load_s = None
        self.started = False
        self.base_url = f"http://127.0.0.1:{spec.port}"

    def __enter__(self):
        existing = self.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{self.spec.name}$"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if existing.stdout.strip():
            raise ServerError(f"container_exists {self.spec.name}")
        if port_busy(self.spec.port):
            raise ServerError(f"port_busy {self.spec.port}")
        started_at = time.perf_counter()
        # The container may exist as soon as `docker run` is called (a timeout or Ctrl-C
        # can land after creation), and the name was checked free above, so every failure
        # from here on removes it.
        self.started = True
        try:
            result = self.run(
                docker_command(self.spec), capture_output=True, text=True, timeout=120
            )
            if result.returncode:
                raise ServerError("docker_run_failed")
            self._wait_ready()
        except BaseException:
            self.stop()
            raise
        self.load_s = time.perf_counter() - started_at
        return self

    def _http(self):
        return self.client or httpx.Client(
            base_url=self.base_url,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(5, connect=2),
        )

    def _wait_ready(self):
        deadline = time.monotonic() + self.ready_seconds
        client = self._http()
        try:
            while time.monotonic() < deadline:
                if not self.alive():
                    raise ServerError("container_exited")
                try:
                    health = client.get("/health")
                    if health.status_code == 200:
                        models = client.get("/v1/models").json()
                        ids = [
                            item.get("id")
                            for item in models.get("data", [])
                            if isinstance(item, dict)
                        ]
                        if self.spec.alias not in ids:
                            raise ServerError("alias_mismatch")
                        return
                except (httpx.HTTPError, ValueError):
                    pass
                time.sleep(0.5)
        finally:
            if client is not self.client:
                client.close()
        raise ServerError("server_not_ready")

    def alive(self) -> bool:
        result = self.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.spec.name],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"

    def pids(self) -> list[int]:
        """Host pids of the container's processes (nvidia-smi reports host pids)."""
        result = self.run(
            ["docker", "top", self.spec.name, "-eo", "pid"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode:
            return []
        return [int(x) for x in result.stdout.split() if x.isdigit()]

    def stop(self):
        if self.started:
            self.run(
                ["docker", "rm", "-f", self.spec.name],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.started = False

    def __exit__(self, *exc):
        self.stop()
        return False
