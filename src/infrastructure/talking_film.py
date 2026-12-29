"""Film a spoken clip so that the mouths follow the voices, with LongCat-Video-Avatar 1.6 (ADR-245).

It takes the place of the silent Wan2.2 film in DialogueVideoBackend and changes nothing else: the
script, the voices, the pictures, the owner's approval card, the safety review and the final MP4 stay
those of ADR-235. The app writes the shots and the finished sound of the clip into the job directory;
the host broker pauses CORE and starts scripts/video_job_run.py, which checks the request again and
becomes scripts/talk_video_worker.py in the sandbox built here.

The model runs in ComfyUI, a separate program under GPL-3.0 whose Python files are pinned by one
digest. The sandbox has no network, no view of the home directory and a memory limit of its own: the
program plans how much of the weights it keeps in RAM by that limit.

With ASSISTANT_TALKING_FILM_ENABLED unset only the flag is read, and spoken clips are filmed as before.
"""

import hashlib
import logging
import subprocess
from functools import cached_property
from pathlib import Path

from src.application.ports.media_generation import GenerationError
from src.infrastructure import video_generation as video
from src.infrastructure.lipsync import nvidia_devices, tools_present
from src.infrastructure.model_store import store_root

LOGGER = logging.getLogger(__name__)
FLAG = "ASSISTANT_TALKING_FILM_ENABLED"
MODEL_ID = "longcat-avatar-1.6"
CONFIG_NAME = f"video-model-{MODEL_ID}.json"
WORKER = video.ROOT / "scripts" / "talk_video_worker.py"
CODE_DIR = Path(".cache") / "aevra" / "comfyui"
TOOLS = ("/usr/bin/bwrap", "/usr/bin/systemd-run")
ENV_SECONDS = 20
SANDBOX_TMP_BYTES = 4 * 1024**3
SWAP_MAX_MIB = 2048
ROW_KEYS = {"prompt", "frames", "seed", "speaking"}
RECEIPT_KEYS = {
    *("ok", "device", "width", "height", "frames", "fps", "steps"),
    *("seconds", "peak_cuda_reserved_mib", "peak_rss_mib"),
}
READINESS_REASONS = (
    "talking_film_disabled",
    "talking_film_config_invalid",
    "talking_film_weights_missing",
    "talking_film_program_missing",
    "talking_film_environment_missing",
    "talking_film_sandbox_missing",
)


def flag_enabled(environ):
    """Read the opt-in flag; only exactly "1" turns the talking film on."""
    return environ.get(FLAG, "0") == "1"


def check_config(value):
    """Return the validated config with its pinned program; raise ConfigError otherwise."""

    def refuse(good, name):
        if not good:
            raise video.ConfigError(name)

    keys = {"schema", "model_id", "name", "license"}
    keys |= {"model", "program", "sampling", "envelope"}
    refuse(type(value) is dict and set(value) == keys, "keys")
    refuse(value["schema"] == 1 and value["model_id"] == MODEL_ID, "model_id")
    model, program = value["model"], value["program"]
    refuse(set(model) == {"repository", "revision", "dir", "files"}, "model")
    refuse(video.REVISION.fullmatch(model["revision"]), "revision")
    refuse(video.DIR_NAME.fullmatch(model["dir"]), "dir")
    video.check_files(model["files"])
    refuse(
        set(program) == {"repository", "commit", "python_files", "python_sha256"}
        and video.REVISION.fullmatch(program["commit"])
        and video.SHA256.fullmatch(program["python_sha256"]),
        "program",
    )
    sampling, envelope = value["sampling"], value["envelope"]
    refuse(
        set(sampling) == {"steps", "strength"}
        and sampling["steps"] in (4, 8)
        and video.finite(sampling["strength"], 0, 2),
        "sampling",
    )
    whole = {
        "fps": (25, 25),
        # One take of the model, or two that share some frames (talk_video_worker.takes).
        "shot_frames": (5, 173),
        "max_frames": (5, video.MAX_SHOT_FRAMES_TOTAL),
        "min_free_vram_mib": (1, 65536),
        "min_available_mib": (1, 131072),
        "memory_max_mib": (1, 131072),
        "base_seconds": (1, 1200),
        "threads": (1, 32),
    }
    refuse(
        set(envelope) == {*whole, "frame_seconds", "sizes", "first_frame_sizes"}
        and all(
            type(envelope[name]) is int and low <= envelope[name] <= high
            for name, (low, high) in whole.items()
        )
        and video.finite(envelope["frame_seconds"], 0.1, 20)
        and (envelope["shot_frames"] - 1) % 4 == 0,
        "envelope",
    )
    names = {f"{width}x{height}" for width, height in envelope["sizes"]}
    refuse(names and names == set(envelope["first_frame_sizes"]), "sizes")
    return video.VideoModelConfig(
        MODEL_ID,
        model["revision"],
        {"model": model, "program": program},
        {},
        sampling,
        envelope,
    )


def program_digest(root):
    """Return (count, SHA-256 over the digests) of every Python file of the program."""
    names = sorted(
        str(path.relative_to(root))
        for path in Path(root).rglob("*.py")
        if path.is_file()
    )
    total = hashlib.sha256()
    for name in names:
        digest = hashlib.sha256((Path(root) / name).read_bytes()).hexdigest()
        total.update(f"{digest}  {name}\n".encode())
    return len(names), total.hexdigest()


class TalkingFilm(video.WanVideoBackend):
    """The film of spoken clips: the shared limits, disk checks and muxing over another model."""

    # The plan also writes the voices, and says for every shot whether somebody speaks in it.
    hears = True

    def __init__(
        self,
        *,
        worker=WORKER,
        lock=None,
        code_dir=None,
        environment=None,
        devices=nvidia_devices,
        tools=lambda: tools_present(TOOLS),
        **options,
    ):
        """Bind host-fixed paths and injectable seams; nothing is read or started here."""
        worker = Path(worker)
        lock = lock or worker.with_name(worker.name + ".lock")
        super().__init__(worker=worker, lock=lock, **options)
        self.code_dir, self.environment = code_dir, environment
        self.devices, self.tools = devices, tools

    @cached_property
    def pinned(self):
        """Return the pinned config, read once."""
        try:
            return check_config(video.read_config(self.config_dir / CONFIG_NAME))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise video.ConfigError("config") from None

    def config(self):
        """Return the pinned config; raise ConfigError when it is not valid."""
        return self.pinned

    def find_files(self, config):
        """Return the folder of the weights and of the pinned program, or None when one differs."""
        model = config.components["model"]
        for root in (store_root(self.environ), self.models_root):
            folder = None if root is None else video.component_dir(root, model["dir"])
            if folder is None:
                continue
            try:
                whole = all(
                    video.file_matches(folder / name, item["bytes"], item["sha256"])
                    for name, item in model["files"].items()
                )
            except (OSError, ValueError):
                # An incomplete copy: look under the next root.
                whole = False
            if whole:
                code = self.find_code(config)
                return None if code is None else {"model": folder, "program": code}
        return None

    def find_code(self, config):
        """Return the directory of the program when no Python file of it differs, or None."""
        program = config.components["program"]
        home = Path(self.environ.get("HOME") or Path.home())
        root = Path(self.code_dir or home / CODE_DIR / program["commit"])
        try:
            found = program_digest(root)
        except OSError:
            return None
        pinned = (program["python_files"], program["python_sha256"])
        return root if found == pinned else None

    def find_environment(self):
        """Return the locked uv environment of the worker, or None before it was installed."""
        if self.environment and (Path(self.environment) / "pyvenv.cfg").is_file():
            return Path(self.environment)
        command = self.uv()
        if not command:
            return None

        def ask(*words):
            """Run one offline uv question about the worker's script."""
            return subprocess.run(
                [command, *words, "--offline", "--script", str(self.worker)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=ENV_SECONDS,
                check=False,
            )

        try:
            # An install that stopped half way also leaves an environment behind.
            if ask("sync", "--check", "--frozen").returncode != 0:
                return None
            result = ask("python", "find")
        except (OSError, subprocess.TimeoutExpired):
            return None
        root = Path(result.stdout.strip()).parent.parent
        # Without an environment uv names the interpreter of the system.
        self.environment = root if (root / "pyvenv.cfg").is_file() else None
        return self.environment

    def readiness(self):
        """Report the first unmet prerequisite; with the flag off only the flag is read."""
        if not flag_enabled(self.environ):
            return video.VideoReadiness(False, "talking_film_disabled")
        try:
            config = self.config()
        except video.ConfigError:
            return video.VideoReadiness(False, "talking_film_config_invalid")
        try:
            found = self.find_files(config)
            if found is None:
                code = self.find_code(config)
                missing = "weights" if code is not None else "program"
                return video.VideoReadiness(False, f"talking_film_{missing}_missing")
        except (OSError, ValueError):
            return video.VideoReadiness(False, "talking_film_weights_missing")
        if (
            not video.worker_present(self.worker, self.lock_file)
            or self.find_environment() is None
        ):
            return video.VideoReadiness(False, "talking_film_environment_missing")
        if not self.tools() or not self.mux_tools():
            return video.VideoReadiness(False, "talking_film_sandbox_missing")
        return video.VideoReadiness(True, "configured")

    def shots_body(self, config, width, height, shots):
        """Build the worker request of a clip; refuse one outside the envelope.

        ``shots`` are {"prompt", "frames", "seed", "speaking"} rows. The app and
        scripts/video_job_run.py both build it, so the host accepts exactly what the app may write.
        """
        envelope, sampling = config.envelope, config.sampling
        rows = list(shots) if type(shots) in (list, tuple) else []
        if (
            (width, height) not in config.sizes()
            or not 1 <= len(rows) <= video.MAX_SHOTS
            or any(
                type(row) is not dict
                or set(row) != ROW_KEYS
                or type(row["prompt"]) is not str
                or not 1 <= len(row["prompt"].strip())
                or len(row["prompt"]) > video.MAX_SHOT_PROMPT_CHARS
                or type(row["frames"]) is not int
                or not 5 <= row["frames"] <= envelope["shot_frames"]
                or (row["frames"] - 1) % 4
                or type(row["seed"]) is not int
                or not 0 <= row["seed"] < 2**32
                or type(row["speaking"]) is not bool
                for row in rows
            )
            or sum(row["frames"] for row in rows) > envelope["max_frames"]
        ):
            raise GenerationError("video_request_invalid")
        return dict(
            model=MODEL_ID,
            steps=sampling["steps"],
            strength=sampling["strength"],
            width=width,
            height=height,
            fps=envelope["fps"],
            frames=sum(row["frames"] for row in rows),
            shots=[dict(row) for row in rows],
        )

    def check_receipt(self, path, body):
        """Accept one exact success receipt of the worker, else raise its finite failure."""
        value = video.read_receipt(path)
        if value is None or value.get("ok") is False:
            # Either raises the worker's own code or the general one.
            return video.parse_receipt(value, 0, body, "cuda")
        counts = ("width", "height", "frames", "fps", "steps")
        if (
            set(value) != RECEIPT_KEYS
            or value["ok"] is not True
            or value["device"] != "cuda"
            or any(value[name] != body[name] for name in counts)
            or not video.finite(value["seconds"], 0, 1e7)
            or any(
                type(value[name]) is not int or value[name] < 0
                for name in ("peak_cuda_reserved_mib", "peak_rss_mib")
            )
        ):
            raise GenerationError("video_output_invalid")
        return value

    def sandbox(self, dirs, config, job_dir, gpu):
        """Return the command line of one run; only host-chosen paths appear in it."""
        environment, devices = self.find_environment(), self.devices(gpu)
        if environment is None or devices is None:
            raise GenerationError("video_unavailable")
        envelope = config.envelope
        # A scope keeps the process in the broker's own process group, so its kill still reaches it.
        command = ["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect"]
        command += ["-p", f"MemoryMax={envelope['memory_max_mib']}M"]
        command += ["-p", f"MemorySwapMax={SWAP_MAX_MIB}M", "--"]
        # Not --unshare-all: in a cgroup namespace of its own the program cannot see that limit.
        command += [
            "/usr/bin/bwrap",
            "--unshare-user",
            "--unshare-ipc",
            "--unshare-pid",
        ]
        command += ["--unshare-net", "--unshare-uts", "--die-with-parent"]
        command += ["--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr"]
        for name in ("bin", "lib", "lib64"):
            command += ["--symlink", f"usr/{name}", f"/{name}"]
        command += ["--proc", "/proc", "--dev", "/dev"]
        for node in devices:
            command += ["--dev-bind", node, node]
        # The program reads its memory limit from /sys/fs/cgroup.
        command += ["--ro-bind", "/sys", "/sys"]
        command += ["--size", str(SANDBOX_TMP_BYTES), "--tmpfs", "/tmp"]
        for source, target in (
            # The interpreter of a virtual environment knows its own place.
            (environment, environment),
            (dirs["program"], "/opt/comfyui"),
            (self.worker, "/opt/talk_video_worker.py"),
            (dirs["model"], "/models"),
        ):
            command += ["--ro-bind", str(source), str(target)]
        command += ["--bind", str(job_dir), "/job", "--chdir", "/tmp"]
        for name, value in dict(
            PATH="/usr/bin",
            HOME="/tmp",
            # torch asks for a user name, and the sandbox has none.
            USER="aevra",
            LANG="C.UTF-8",
            HF_HUB_OFFLINE="1",
            PYTHONDONTWRITEBYTECODE="1",
            CUDA_DEVICE_ORDER="PCI_BUS_ID",
            CUDA_VISIBLE_DEVICES=str(gpu),
            OMP_NUM_THREADS=str(envelope["threads"]),
        ).items():
            command += ["--setenv", name, value]
        command += ["--remount-ro", "/", "--", f"{environment}/bin/python3", "-B", "-s"]
        return [*command, "/opt/talk_video_worker.py"]


def create_talking_film(environ=None, **options):
    """Return (film or None, readiness); with the flag off only the flag is read."""
    film = TalkingFilm(environ=environ, **options)
    readiness = film.readiness()
    LOGGER.info(
        "talking_film_readiness ready=%s reason=%s", readiness.ready, readiness.reason
    )
    return (film if readiness.ready else None), readiness
