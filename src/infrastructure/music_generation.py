"""Make one song per job with ACE Music V1 Flash through a pinned audio.cpp build (ADR-234).

The CLI is the one scripts/build_audio_cpp.sh --model-set ace_music installs. It runs once per job
in the bubblewrap sandbox lip sync already uses: no network, no host environment, the build and
the GGUF read-only, only the NVIDIA device nodes and a fresh /out. It runs beside CORE under the
short GPU lease, which is never waited for. The finished WAV loses its silent end and becomes an
MP3 in a second sandbox without a GPU, after the lease went back; the WAV is removed with the job
directory. A clip that wants background music gets the WAV itself (ADR-235 §3).

Style, lyrics and paths never reach logs; audio.cpp takes the words as arguments, so its output,
which may repeat them, is discarded.
"""

import asyncio
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path

from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services.media_audio import PCM, pcm16_wav, sounding, wav_info
from src.infrastructure.image_generation import LocalImageBackend, available_memory_mib
from src.infrastructure.lipsync import (
    CONFIG_BYTES,
    CONFIG_DIR,
    MIB,
    MODELS_ROOT,
    OPEN_FLAGS,
    ConfigError,
    check_model,
    check_runtime,
    model_path,
    nvidia_devices,
    read_json,
    runtime_bin,
    sandbox_prefix,
    tools_present,
    whole,
)
from src.infrastructure.media_mux import (
    DISK_FLOOR_BYTES,
    MediaMuxError,
    default_work_root,
    joined,
    private_dir,
    run_cancellable,
)
from src.infrastructure.media_mux_worker import disclosure_description
from src.infrastructure.model_store import store_root

LOGGER = logging.getLogger(__name__)
MUSIC_FLAG = "ASSISTANT_MUSIC_GENERATION_ENABLED"
MODEL_ID = "ace-music-v1-flash"
MODEL_SET = "ace_music"
CONFIG_NAME = f"music-model-{MODEL_ID}.json"
# candidates/tts is where the download tool put the first copy.
MODEL_SUBDIRS = ("music", "candidates/music", "candidates/tts")
RUNTIME_DIR = Path(".cache") / "aevra" / "audio-cpp-music"
TOOLS = ("/usr/bin/bwrap", "/usr/bin/ffmpeg", "/usr/bin/prlimit")
READINESS_REASONS = (
    "music_disabled",
    "music_config_invalid",
    "music_weights_missing",
    "music_runtime_missing",
    "music_mux_unavailable",
)
CODES = frozenset(
    {
        "music_unavailable",
        "music_busy",
        "music_request_invalid",
        "music_gpu_unavailable",
        "music_vram_insufficient",
        "music_memory_insufficient",
        "music_disk_insufficient",
        "music_workdir_unavailable",
        "music_worker_failed",
        "music_timeout",
        "music_output_invalid",
    }
)
STYLE_CHARS = 600
# The CLI refuses a prompt over 4096 characters: style, lyrics and 21 of its own.
LYRICS_CHARS = 4096 - 21 - STYLE_CHARS
LANGUAGE = re.compile(r"auto|[a-z]{2,3}")
SAMPLE_RATE, CHANNELS, BITS = 48000, 2, 16
WAV_SECOND_BYTES = SAMPLE_RATE * CHANNELS * BITS // 8
# The model may end a song early; below this it is a failed take, not a song.
MIN_SONG_SECONDS = 5
# Kept after the last sound: long songs ended in seconds of silence (measured, ADR-234 §4).
TAIL_SECONDS = 1
# The CLI unpacks about 49 MB of tokenizers from the GGUF into /tmp under the same file-size limit.
SIDECAR_BYTES = 64 * MIB
MP3_KBPS = 192
MP3_SECOND_BYTES = MP3_KBPS * 1000 // 8
MP3_SECONDS = 30
# Hashing the build, two nvidia-smi waits of 10 s and the file checks around the two sandboxes.
OVERHEAD_SECONDS = 40


@dataclass(frozen=True)
class MusicRequest:
    """Describe one song: English style, lyrics ("" is instrumental), their language and length."""

    style: str
    lyrics: str
    language: str
    seconds: int
    seed: int | None = None


@dataclass(frozen=True)
class MusicReadiness:
    """Say whether songs can be made, else the first unmet prerequisite."""

    ready: bool
    reason: str | None


@dataclass(frozen=True)
class MusicConfig:
    """Hold the validated pinned model, audio.cpp build and resource envelope."""

    model: dict
    runtime: dict
    envelope: dict

    @property
    def revision(self):
        """Return the short weight and runtime revisions kept with every song."""
        return f"{self.model['revision'][:12]}+audiocpp-{self.runtime['commit'][:12]}"


def check_envelope(item):
    """Validate the song length bounds, VRAM, RAM, run bound and threads."""
    if (
        not isinstance(item, dict)
        or set(item)
        != {
            "measured",
            "min_free_vram_mib",
            "min_available_mib",
            "min_seconds",
            "max_seconds",
            "worker_seconds",
            "threads",
        }
        or type(item["measured"]) is not bool
        or not whole(item["min_free_vram_mib"], 1, 65536)
        # ADR-226: no media job starts with less than 5 GiB of free RAM.
        or not whole(item["min_available_mib"], 5120, 131072)
        or not whole(item["max_seconds"], MIN_SONG_SECONDS, 600)
        or not whole(item["min_seconds"], MIN_SONG_SECONDS, item["max_seconds"])
        or not whole(item["worker_seconds"], 30, 900)
        or not whole(item["threads"], 1, 16)
    ):
        raise ConfigError("envelope")


def load_config(path):
    """Read and validate the pinned config without following a symlink; raise ConfigError."""
    try:
        value = read_json(path, CONFIG_BYTES)
    except (OSError, ValueError):
        raise ConfigError("config_file") from None
    if (
        not isinstance(value, dict)
        or set(value)
        != {"schema", "model_id", "name", "license", "model", "runtime", "envelope"}
        or value["schema"] != 1
        or value["model_id"] != MODEL_ID
    ):
        raise ConfigError("keys")
    check_model(value["model"])
    check_runtime(value["runtime"])
    check_envelope(value["envelope"])
    return MusicConfig(value["model"], value["runtime"], value["envelope"])


def clean_text(value, limit):
    """Return the stripped text; refuse other types, long text and controls except newlines."""
    if (
        type(value) is not str
        or len(value) > limit
        or any(
            char != "\n" and unicodedata.category(char) in ("Cc", "Cs")
            for char in value
        )
    ):
        raise GenerationError("music_request_invalid")
    return value.strip()


def check_request(request, envelope):
    """Return the (style, lyrics) the CLI gets; refuse anything outside the bounds."""
    if type(request) is not MusicRequest:
        raise GenerationError("music_request_invalid")
    # A leading dash would read as an option of the CLI.
    style = clean_text(request.style, STYLE_CHARS).lstrip("- ")
    lyrics = clean_text(request.lyrics, LYRICS_CHARS)
    if (
        not style
        or type(request.language) is not str
        or LANGUAGE.fullmatch(request.language) is None
        or not whole(request.seconds, envelope["min_seconds"], envelope["max_seconds"])
        or not (request.seed is None or whole(request.seed, 0, 2**32 - 1))
    ):
        raise GenerationError("music_request_invalid")
    return style, lyrics


def wav_limit(seconds):
    """Return the largest WAV a song of this length may be: one second and a header of slack."""
    return WAV_SECOND_BYTES * (seconds + 1) + 4096


def song_command(
    *, bin_dir, model, out, devices, gpu_index, envelope, style, lyrics, request, seed
):
    """Return the fixed sandboxed audio.cpp command of one song."""
    threads = envelope["threads"]
    command = sandbox_prefix(
        bin_dir=bin_dir,
        model=model,
        devices=devices,
        gpu_index=gpu_index,
        threads=threads,
        cpu_seconds=envelope["worker_seconds"] * threads,
        max_file_bytes=max(SIDECAR_BYTES, wav_limit(request.seconds)),
        binds=(("--bind", out, "/out"),),
        workdir="/out",
        model_target="/model/music.gguf",
    )
    command += ["--task", "gen", "--family", MODEL_SET, "--model", "/model/music.gguf"]
    command += ["--backend", "cuda", "--threads", str(threads), "--text", style]
    command += ["--request-option", f"duration_sec={request.seconds}"]
    if lyrics:
        # The CLI refuses an empty value, so an instrumental names neither option.
        command += ["--request-option", f"lyrics={lyrics}"]
        command += ["--request-option", f"language={request.language}"]
    command += ["--session-option", "ace_music.mem_saver=aggressive"]
    return command + ["--seed", str(seed), "--out", "/out/music.wav"]


def mp3_command(wav, out, max_bytes, comment, duration):
    """Return the bubblewrap command that turns the WAV into one MP3; no network and no GPU."""
    command = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    command += ["--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64"):
        command += ["--symlink", f"usr/{name}", f"/{name}"]
    command += ["--proc", "/proc", "--dev", "/dev"]
    command += ["--ro-bind", str(wav), "/in/music.wav", "--bind", str(out), "/out"]
    command += ["--chdir", "/out", "--setenv", "PATH", "/usr/bin"]
    command += ["--setenv", "LANG", "C.UTF-8", "--remount-ro", "/", "--"]
    command += ["/usr/bin/prlimit", f"--cpu={MP3_SECONDS * 2}", "--nofile=256"]
    command += [f"--fsize={max_bytes}", "--core=0", "--", "/usr/bin/ffmpeg"]
    command += ["-nostdin", "-v", "error", "-f", "wav", "-i", "/in/music.wav"]
    command += ["-t", f"{duration:.3f}"]
    command += ["-map", "0:a:0", "-map_metadata", "-1", "-fflags", "+bitexact"]
    command += ["-c:a", "libmp3lame", "-b:a", f"{MP3_KBPS}k"]
    # Without a label the file carries no tag block at all.
    command += (
        ["-id3v2_version", "3", "-metadata", f"comment={comment}"]
        if comment
        else ["-id3v2_version", "0"]
    )
    return command + ["-f", "mp3", "/out/music.mp3"]


def read_output(path, limit):
    """Read one bounded regular file a sandbox wrote, without following a link."""
    try:
        with os.fdopen(os.open(path, OPEN_FLAGS), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= limit:
                raise GenerationError("music_output_invalid")
            return stream.read(limit + 1)
    except OSError:
        raise GenerationError("music_output_invalid") from None


def song_part(path, seconds):
    """Return (WAV bytes, its WavInfo, first and last sample frame to keep) of a finished take.

    The silent end goes, but for a second. Refuse another format and a take that is too short.
    """
    content = read_output(path, wav_limit(seconds))
    try:
        info = wav_info(content)
    except ValueError:
        raise GenerationError("music_output_invalid") from None
    if (info.format_tag, info.sample_rate, info.channels, info.bits) != (
        PCM,
        SAMPLE_RATE,
        CHANNELS,
        BITS,
    ):
        raise GenerationError("music_output_invalid")
    part = sounding(content, info)
    if part is None:
        raise GenerationError("music_output_invalid")
    first, last = part
    last = min(info.frames, last + TAIL_SECONDS * SAMPLE_RATE)
    if last < MIN_SONG_SECONDS * SAMPLE_RATE:
        raise GenerationError("music_output_invalid")
    return content, info, first, last


def song_seconds(path, seconds):
    """Return how much of the finished WAV becomes the song."""
    return song_part(path, seconds)[3] / SAMPLE_RATE


def song_wav(path, seconds):
    """Return (WAV from the first sound to the end, its length) for a clip's background music."""
    content, info, first, last = song_part(path, seconds)
    size = CHANNELS * BITS // 8
    part = content[info.start + first * size : info.start + last * size]
    return pcm16_wav(part, SAMPLE_RATE, CHANNELS), (last - first) / SAMPLE_RATE


def mp3_limit(duration):
    """Return the largest MP3 a song of this length may be."""
    return int(MP3_SECOND_BYTES * duration) + 64 * 1024


def read_mp3(path, duration):
    """Read the MP3 back and check its signature and its size against the song's length."""
    content = read_output(path, mp3_limit(duration))
    signed = content[:3] == b"ID3" or (
        content[:1] == b"\xff" and content[1:2] and content[1] & 0xE0 == 0xE0
    )
    if not signed or len(content) < MP3_SECOND_BYTES * duration * 0.95:
        raise GenerationError("music_output_invalid")
    return content


class AceMusicBackend:
    """Make one MP3 per job with the pinned ACE Music GGUF in a sandboxed audio.cpp."""

    model_label = "ACE Music V1 Flash"
    model_id = MODEL_ID

    def __init__(
        self,
        *,
        environ=None,
        config_path=CONFIG_DIR / CONFIG_NAME,
        models_root=MODELS_ROOT,
        runtime_dir=None,
        gpu_coordinator=None,
        gpu_probe=None,
        memory_probe=available_memory_mib,
        disk_probe=lambda path: shutil.disk_usage(path).free,
        work_root=None,
        label=False,
        devices=nvidia_devices,
        launcher=run_cancellable,
        randbelow=secrets.randbelow,
        tools=partial(tools_present, TOOLS),
    ):
        """Bind host-fixed paths and injectable seams; nothing is read or started here."""
        self.environ = os.environ if environ is None else environ
        self.config_path, self.models_root = config_path, models_root
        self.runtime_dir = runtime_dir
        self.gpu_coordinator = gpu_coordinator
        self.gpu_probe = gpu_probe or LocalImageBackend(environ=self.environ).probe_gpus
        self.memory_probe, self.disk_probe = memory_probe, disk_probe
        self.work_root = work_root
        self.label = label
        self.devices, self.launcher = devices, launcher
        self.randbelow, self.tools = randbelow, tools
        self.admission = asyncio.Lock()

    @cached_property
    def config(self):
        """Return the pinned config, read once; raise ConfigError while it is not valid."""
        return load_config(self.config_path)

    @property
    def model_revision(self):
        """Return the short weight and runtime revisions."""
        return self.config.revision

    @property
    def min_seconds(self):
        """Return the shortest song that may be asked for."""
        return self.config.envelope["min_seconds"]

    @property
    def max_seconds(self):
        """Return the longest song that may be asked for."""
        return self.config.envelope["max_seconds"]

    @property
    def timeout_seconds(self):
        """Return the bound of one whole job, the MP3 step included."""
        return float(
            self.config.envelope["worker_seconds"] + MP3_SECONDS + OVERHEAD_SECONDS
        )

    def find_model(self):
        """Return the GGUF from the model store (ADR-226 §16) or models/, or None."""
        for root in (store_root(self.environ), self.models_root):
            for subdir in MODEL_SUBDIRS if root is not None else ():
                # One directory at a time, so a changed copy does not hide a good one.
                path = model_path(self.config, root, subdirs=(subdir,))
                if path is not None:
                    return path
        return None

    def find_runtime(self, full=False):
        """Return the bin/ directory of the pinned ace_music build, or None."""
        root = self.runtime_dir
        if root is None:
            home = Path(self.environ.get("HOME") or Path.home())
            root = home / RUNTIME_DIR / self.config.runtime["commit"]
        return runtime_bin(self.config, root, full, MODEL_SET)

    def readiness(self):
        """Report the first unmet prerequisite; with the flag off only the flag is read."""
        reason = None
        if self.environ.get(MUSIC_FLAG, "0") != "1":
            reason = "music_disabled"
        else:
            try:
                if self.find_model() is None:
                    reason = "music_weights_missing"
                elif self.find_runtime() is None:
                    reason = "music_runtime_missing"
                elif not self.tools():
                    reason = "music_mux_unavailable"
            except ConfigError:
                reason = "music_config_invalid"
        return MusicReadiness(reason is None, reason)

    def report(self, progress, phase):
        """Forward one progress phase; a failing sink never fails the job."""
        if progress is None:
            return
        try:
            progress(phase, None, None)
        except Exception:
            LOGGER.warning("music_progress_sink_failed")

    def make_job_dir(self, seconds):
        """Create a private job directory after the disk floor check."""
        root = (
            default_work_root(self.environ)
            if self.work_root is None
            else Path(self.work_root)
        )
        try:
            os.close(private_dir(root))
            free = self.disk_probe(root)
        except (MediaMuxError, OSError):
            raise GenerationError("music_workdir_unavailable") from None
        if free < DISK_FLOOR_BYTES + 2 * wav_limit(seconds):
            raise GenerationError("music_disk_insufficient")
        try:
            return Path(tempfile.mkdtemp(prefix="music-", dir=root))
        except OSError:
            raise GenerationError("music_workdir_unavailable") from None

    def release_lease(self, lease):
        """Return a held GPU lease; a coordinator failure is logged, not raised."""
        if lease is None:
            return
        try:
            self.gpu_coordinator.release_image_lease(lease)
            LOGGER.info("music_gpu_lease_released")
        except Exception:
            LOGGER.error("music_gpu_lease_release_failed")

    async def run_sandbox(self, command, timeout):
        """Run one sandbox in a thread; timeout and cancellation retire its namespace first."""
        try:
            returncode = await joined(
                lambda cancel: self.launcher(
                    command,
                    timeout=timeout,
                    cancel=cancel,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={},
                    close_fds=True,
                    start_new_session=True,
                )
            )
        except subprocess.TimeoutExpired:
            raise GenerationError("music_timeout") from None
        except (MediaMuxError, OSError, ValueError):
            raise GenerationError("music_worker_failed") from None
        if returncode != 0:
            LOGGER.warning("music_worker_exit returncode=%s", returncode)
            raise GenerationError("music_worker_failed")

    async def render(self, request, style, lyrics, seed, model, bin_dir, out):
        """Hold the GPU lease for the checks and the audio.cpp run, never longer."""
        envelope, lease = self.config.envelope, None
        if self.gpu_coordinator is not None:
            lease = self.gpu_coordinator.try_image_lease()
            if lease is None:
                raise GenerationError("music_busy")
        try:
            gpus = await self.gpu_probe()
            if not gpus:
                raise GenerationError("music_gpu_unavailable")
            index, free = max(gpus, key=lambda item: (item[1], -item[0]))
            if free < envelope["min_free_vram_mib"]:
                LOGGER.warning("music_refused reason=vram free_mib=%d", free)
                raise GenerationError("music_vram_insufficient")
            available = self.memory_probe()
            if available is None or available < envelope["min_available_mib"]:
                LOGGER.warning("music_refused reason=memory free_mib=%s", available)
                raise GenerationError("music_memory_insufficient")
            devices = self.devices(index)
            if devices is None:
                raise GenerationError("music_gpu_unavailable")
            LOGGER.info(
                "music_started gpu=%d free_mib=%d seconds=%d vocal=%s",
                index,
                free,
                request.seconds,
                bool(lyrics),
            )
            command = song_command(
                bin_dir=bin_dir,
                model=model,
                out=out,
                devices=devices,
                gpu_index=index,
                envelope=envelope,
                style=style,
                lyrics=lyrics,
                request=request,
                seed=seed,
            )
            await self.run_sandbox(command, envelope["worker_seconds"])
        finally:
            self.release_lease(lease)

    async def run_job(self, request, progress, wav_only=False):
        """Make the WAV on the GPU, then the MP3 on the CPU; the job directory never outlives it."""
        style, lyrics = check_request(request, self.config.envelope)
        model = await asyncio.to_thread(self.find_model)
        bin_dir = await asyncio.to_thread(self.find_runtime, True)
        if model is None or bin_dir is None:
            LOGGER.warning("music_refused reason=files")
            raise GenerationError("music_unavailable")
        seed = self.randbelow(2**32) if request.seed is None else request.seed
        workdir = self.make_job_dir(request.seconds)
        try:
            wav, mp3 = workdir / "song" / "music.wav", workdir / "mp3" / "music.mp3"
            for path in (wav, mp3):
                path.parent.mkdir(mode=0o700)
            self.report(progress, "synthesizing")
            await self.render(request, style, lyrics, seed, model, bin_dir, wav.parent)
            if wav_only:
                content, duration = await asyncio.to_thread(
                    song_wav, wav, request.seconds
                )
                return content, duration, seed
            duration = await asyncio.to_thread(song_seconds, wav, request.seconds)
            self.report(progress, "muxing")
            comment = disclosure_description("trained") if self.label else ""
            await self.run_sandbox(
                mp3_command(wav, mp3.parent, mp3_limit(duration), comment, duration),
                MP3_SECONDS,
            )
            content = await asyncio.to_thread(read_mp3, mp3, duration)
        except OSError:
            raise GenerationError("music_worker_failed") from None
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            if workdir.exists():
                LOGGER.warning("music_job_cleanup_incomplete")
        return content, duration, seed

    async def generate(self, request, *, progress=None, wav_only=False):
        """Return one MP3 or raise a finite GenerationError; cancellation retires the sandbox.

        ``wav_only`` returns the WAV without its silent start, for the sound track of a clip.
        """
        if self.admission.locked():
            raise GenerationError("music_busy")
        async with self.admission:
            loop = asyncio.get_running_loop()
            started, code, size = loop.time(), "music_worker_failed", 0
            try:
                state = await asyncio.to_thread(self.readiness)
                if not state.ready:
                    LOGGER.warning("music_refused reason=%s", state.reason)
                    raise GenerationError("music_unavailable")
                content, duration, seed = await self.run_job(
                    request, progress, wav_only
                )
                code, size = "ok", len(content)
            except GenerationError as error:
                code = error.code
                raise
            except asyncio.CancelledError:
                code = "cancelled"
                raise
            finally:
                seconds = round(loop.time() - started, 3)
                LOGGER.info(
                    "music_finished code=%s bytes=%d seconds=%.1f", code, size, seconds
                )
        return GeneratedMedia(
            content,
            "audio/wav" if wav_only else "audio/mpeg",
            self.model_id,
            self.model_revision,
            details=dict(
                duration_seconds=round(duration, 3),
                seed=seed,
                seconds=seconds,
                device="cuda",
            ),
        )


def create_music_backend(*, environ=None, gpu_coordinator=None, **overrides):
    """Return (backend, readiness); the backend is None unless it is ready."""
    backend = AceMusicBackend(
        environ=environ, gpu_coordinator=gpu_coordinator, **overrides
    )
    state = backend.readiness()
    LOGGER.info(
        "music_generation_readiness ready=%s reason=%s", state.ready, state.reason
    )
    return (backend if state.ready else None), state
