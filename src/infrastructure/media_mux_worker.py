"""Encode, transcode and validate generated media with system FFmpeg inside the credential-free media namespace.

Runs as ``python3 -S -B -m src.infrastructure.media_mux_worker <spec-json>`` under bubblewrap
(src/infrastructure/media_mux.py): inputs are read-only under /in, the only writable place is the
empty /out directory, there is no network and no host environment. Modes:

- ``mux``: raw rgb24 frames (/in/frames.rgb) plus optional WAV (/in/audio.wav) to H.264/AAC MP4
  (/out/video.mp4) with faststart and the AI-generated comment, then ffprobe validation;
- ``probe``: the same ffprobe validation of an existing MP4 (/in/video.mp4);
- ``wav``: one audio stream of a bounded source (/in/source) to s16 PCM WAV (/out/audio.wav).

The module is standard library only, so the host imports its spec checks too. It writes one JSON
receipt or ``{"error": code}`` to stdout and never prints paths, tags or decoder messages.
"""

import hashlib
import json
import math
import os
import re
import resource
import signal
import subprocess
import sys
import wave
from fractions import Fraction

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
MP4_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2"
WAV_FORMATS = "wav"
AUDIO_FORMATS = "wav,mp3,mov,mp4,m4a,3gp,3g2,mj2,ogg,matroska,webm,flac"
AUDIO_SOURCE_CODECS = frozenset(
    {"pcm_s16le", "pcm_s24le", "pcm_f32le", "mp3", "aac", "opus", "vorbis", "flac"}
)
WAV_INPUT_CODECS = frozenset({"pcm_s16le", "pcm_s24le", "pcm_f32le"})
MIB = 1024 * 1024
MAX_MP4_BYTES = 48 * MIB
MAX_SOURCE_BYTES = 16 * MIB
MAX_SIDE = 1920
MAX_PIXELS = 1920 * 1080
MAX_FRAMES = 900
MAX_SECONDS = 30
MAX_FPS = 30
PRESETS = ("ultrafast", "veryfast", "faster", "fast", "medium")
WAV_RATES = (16000, 24000, 44100, 48000)
COMMENT = re.compile(r"AI-generated[ -~]{0,148}")
PROBE_BYTES = 256 * 1024
SPEC_BYTES = 4096
ENCODE_SECONDS = 900
PROBE_SECONDS = 120
TRANSCODE_SECONDS = 120
AUDIO_RATE = 48000
OUTPUTS = {"mux": "video.mp4", "wav": "audio.wav"}
ERRORS = frozenset(
    {
        "media_spec_invalid",
        "media_input_invalid",
        "media_audio_invalid",
        "media_encode_failed",
        "media_probe_invalid",
        "media_output_too_large",
        "media_mux_timeout",
        "media_mux_unavailable",
    }
)


class WorkerError(Exception):
    """Carry one finite worker failure code."""

    def __init__(self, code):
        """Keep a known code; anything else is the generic encode failure."""
        self.code = code if code in ERRORS else "media_encode_failed"
        super().__init__(self.code)


def integer(value, lower, upper):
    """Return an int in range; booleans and other types are refused."""
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("integer")
    return value


def check_mux_spec(spec):
    """Return the normalized spec of a mux or probe job, or raise ValueError."""
    if type(spec) is not dict:
        raise ValueError("spec")
    keys = {
        "mode",
        "width",
        "height",
        "fps",
        "frames",
        "audio",
        "comment",
        "preset",
        "crf",
        "threads",
        "max_av_drift_ms",
        "max_bytes",
    }
    if set(spec) != keys or spec["mode"] not in ("mux", "probe"):
        raise ValueError("spec_keys")
    width = integer(spec["width"], 16, MAX_SIDE)
    height = integer(spec["height"], 16, MAX_SIDE)
    if width % 2 or height % 2 or width * height > MAX_PIXELS:
        raise ValueError("geometry")
    fps = integer(spec["fps"], 1, MAX_FPS)
    frames = integer(spec["frames"], 1, MAX_FRAMES)
    if Fraction(frames, fps) > MAX_SECONDS:
        raise ValueError("duration")
    if type(spec["audio"]) is not bool:
        raise ValueError("audio")
    comment = spec["comment"]
    if type(comment) is not str or COMMENT.fullmatch(comment) is None:
        raise ValueError("comment")
    if spec["preset"] not in PRESETS:
        raise ValueError("preset")
    integer(spec["crf"], 14, 30)
    integer(spec["threads"], 1, 8)
    integer(spec["max_av_drift_ms"], 20, 200)
    integer(spec["max_bytes"], 1, MAX_MP4_BYTES)
    return dict(spec)


def wav_bytes(sample_rate, channels, seconds):
    """Return the largest s16 WAV the transcode may write: header slack plus the PCM payload."""
    return 4096 + sample_rate * channels * 2 * seconds


def check_wav_spec(spec):
    """Return the normalized spec of a WAV transcode, or raise ValueError."""
    if type(spec) is not dict or set(spec) != {
        "mode",
        "sample_rate",
        "channels",
        "max_seconds",
        "threads",
    }:
        raise ValueError("spec_keys")
    if spec["mode"] != "wav" or spec["sample_rate"] not in WAV_RATES:
        raise ValueError("wav_rate")
    if type(spec["sample_rate"]) is not int:
        raise ValueError("wav_rate")
    integer(spec["channels"], 1, 2)
    integer(spec["max_seconds"], 1, MAX_SECONDS)
    integer(spec["threads"], 1, 8)
    return dict(spec)


def run(command, timeout, failure, capture=False):
    """Run one FFmpeg tool with no stdin, no host environment and suppressed stderr."""
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env={"PATH": "/usr/bin", "LANG": "C.UTF-8"},
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WorkerError("media_mux_timeout") from None
    except OSError:
        raise WorkerError("media_mux_unavailable") from None
    if result.returncode == -signal.SIGXFSZ:
        raise WorkerError("media_output_too_large")
    if result.returncode:
        raise WorkerError(failure)
    return result.stdout


def ffprobe(path, formats, entries, failure, count_frames=False):
    """Read fixed metadata fields of one local file through the given demuxer whitelist."""
    command = [
        FFPROBE,
        "-v",
        "error",
        "-threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        formats,
    ]
    if count_frames:
        command.append("-count_frames")
    command += ["-show_entries", entries, "-of", "json", path]
    output = run(command, PROBE_SECONDS, failure, capture=True)
    if len(output) > PROBE_BYTES:
        raise WorkerError(failure)
    try:
        value = json.loads(output)
    except ValueError:
        raise WorkerError(failure) from None
    if type(value) is not dict:
        raise WorkerError(failure)
    return value


def digest(path):
    """Return the SHA-256 and size of a file."""
    hasher, size = hashlib.sha256(), 0
    with open(path, "rb") as source:
        while chunk := source.read(1024 * 1024):
            hasher.update(chunk)
            size += len(chunk)
    return hasher.hexdigest(), size


def number(value):
    """Return a finite float from probe text, or raise ValueError."""
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("number")
    return result


def check_audio_input(path, spec):
    """Require one PCM WAV stream that covers the whole video and is not much longer."""
    meta = ffprobe(
        path,
        WAV_FORMATS,
        "stream=codec_type,codec_name,sample_rate,channels,duration:format=duration",
        "media_audio_invalid",
    )
    try:
        streams = meta["streams"]
        if len(streams) != 1 or streams[0]["codec_type"] != "audio":
            raise ValueError("streams")
        stream = streams[0]
        rate = int(stream["sample_rate"])
        duration = number(stream.get("duration", meta["format"]["duration"]))
        video = spec["frames"] / spec["fps"]
        if (
            stream["codec_name"] not in WAV_INPUT_CODECS
            or not 8000 <= rate <= 96000
            or not 1 <= int(stream["channels"]) <= 2
            or duration < video - 1 / spec["fps"]
            or duration > video + 1
        ):
            raise ValueError("audio")
    except (KeyError, TypeError, ValueError):
        raise WorkerError("media_audio_invalid") from None


def validate_mp4(path, spec):
    """Check the MP4 contract: one H.264 yuv420p stream of the exact size, frames and rate,
    an optional AAC 48 kHz stream within the drift bound, the AI comment, nothing else."""
    entries = (
        "stream=index,codec_type,codec_name,pix_fmt,width,height,avg_frame_rate,"
        "nb_read_frames,duration,sample_rate,channels"
        ":format=format_name,duration:format_tags=comment"
    )
    meta = ffprobe(path, MP4_FORMATS, entries, "media_probe_invalid", count_frames=True)
    try:
        streams, container = meta["streams"], meta["format"]
        if "mp4" not in container["format_name"].split(","):
            raise ValueError("format")
        video = [row for row in streams if row["codec_type"] == "video"]
        audio = [row for row in streams if row["codec_type"] == "audio"]
        if (
            len(video) != 1
            or len(streams) != len(video) + len(audio)
            or len(audio) != (1 if spec["audio"] else 0)
        ):
            raise ValueError("streams")
        stream = video[0]
        fps = spec["fps"]
        if (
            stream["codec_name"] != "h264"
            or stream["pix_fmt"] != "yuv420p"
            or (stream["width"], stream["height"]) != (spec["width"], spec["height"])
            or int(stream["nb_read_frames"]) != spec["frames"]
            or Fraction(stream["avg_frame_rate"]) != fps
        ):
            raise ValueError("video")
        video_seconds = number(stream["duration"])
        if abs(video_seconds - spec["frames"] / fps) > 1 / fps + 1e-6:
            raise ValueError("video_duration")
        audio_row = None
        if audio:
            row = audio[0]
            audio_seconds = number(row["duration"])
            if (
                row["codec_name"] != "aac"
                or int(row["sample_rate"]) != AUDIO_RATE
                or not 1 <= int(row["channels"]) <= 2
                or abs(audio_seconds - video_seconds) > spec["max_av_drift_ms"] / 1000
            ):
                raise ValueError("audio")
            audio_row = dict(
                sample_rate=AUDIO_RATE,
                channels=int(row["channels"]),
                duration=audio_seconds,
            )
        if (container.get("tags") or {}).get("comment") != spec["comment"]:
            raise ValueError("comment")
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        raise WorkerError("media_probe_invalid") from None
    sha256, size = digest(path)
    if not 1 <= size <= spec["max_bytes"]:
        raise WorkerError("media_output_too_large")
    return dict(
        mode=spec["mode"],
        width=spec["width"],
        height=spec["height"],
        frames=spec["frames"],
        fps=fps,
        duration=video_seconds,
        audio=audio_row,
        bytes=size,
        sha256=sha256,
    )


def mux(spec):
    """Encode the raw frames (and audio) into /out/video.mp4 and validate the result."""
    frames = "/in/frames.rgb"
    if os.stat(frames).st_size != spec["width"] * spec["height"] * 3 * spec["frames"]:
        raise WorkerError("media_input_invalid")
    audio = spec["audio"]
    if audio:
        check_audio_input("/in/audio.wav", spec)
    threads = str(spec["threads"])
    command = [
        FFMPEG,
        "-nostdin",
        "-v",
        "error",
        "-threads",
        threads,
        "-protocol_whitelist",
        "file",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{spec['width']}x{spec['height']}",
        "-framerate",
        str(spec["fps"]),
        "-i",
        frames,
    ]
    if audio:
        command += [
            "-protocol_whitelist",
            "file",
            "-f",
            "wav",
            "-i",
            "/in/audio.wav",
        ]
    command += ["-map", "0:v:0"]
    if audio:
        command += ["-map", "1:a:0"]
    command += [
        "-frames:v",
        str(spec["frames"]),
        "-c:v",
        "libx264",
        "-preset",
        spec["preset"],
        "-crf",
        str(spec["crf"]),
        "-pix_fmt",
        "yuv420p",
        "-threads",
        threads,
    ]
    if audio:
        command += ["-c:a", "aac", "-b:a", "128k", "-ar", str(AUDIO_RATE), "-shortest"]
    command += [
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-metadata",
        f"comment={spec['comment']}",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        "/out/video.mp4",
    ]
    run(command, ENCODE_SECONDS, "media_encode_failed")
    return validate_mp4("/out/video.mp4", spec)


def transcode_wav(spec):
    """Convert the single audio stream of /in/source to s16 PCM WAV within the duration cap."""
    meta = ffprobe(
        "/in/source",
        AUDIO_FORMATS,
        "stream=codec_type,codec_name:format=duration",
        "media_input_invalid",
    )
    try:
        streams = meta["streams"]
        audio = [row for row in streams if row["codec_type"] == "audio"]
        video = [row for row in streams if row["codec_type"] == "video"]
        if (
            len(audio) != 1
            or len(video) > 1
            or len(streams) != len(audio) + len(video)
            or audio[0]["codec_name"] not in AUDIO_SOURCE_CODECS
            or not 0 < number(meta["format"]["duration"]) <= spec["max_seconds"]
        ):
            raise ValueError("source")
    except (KeyError, TypeError, ValueError):
        raise WorkerError("media_input_invalid") from None
    run(
        [
            FFMPEG,
            "-nostdin",
            "-v",
            "error",
            "-threads",
            str(spec["threads"]),
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            AUDIO_FORMATS,
            "-i",
            "/in/source",
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            str(spec["channels"]),
            "-ar",
            str(spec["sample_rate"]),
            "-c:a",
            "pcm_s16le",
            "-t",
            str(spec["max_seconds"]),
            "-map_metadata",
            "-1",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-f",
            "wav",
            "/out/audio.wav",
        ],
        TRANSCODE_SECONDS,
        "media_encode_failed",
    )
    try:
        with wave.open("/out/audio.wav", "rb") as reader:
            channels, width = reader.getnchannels(), reader.getsampwidth()
            rate, samples = reader.getframerate(), reader.getnframes()
            compression = reader.getcomptype()
    except (OSError, EOFError, wave.Error):
        raise WorkerError("media_probe_invalid") from None
    if (
        channels != spec["channels"]
        or width != 2
        or rate != spec["sample_rate"]
        or compression != "NONE"
        or not 0 < samples <= rate * spec["max_seconds"]
    ):
        raise WorkerError("media_probe_invalid")
    sha256, size = digest("/out/audio.wav")
    return dict(
        mode="wav",
        sample_rate=rate,
        channels=channels,
        samples=samples,
        duration=samples / rate,
        bytes=size,
        sha256=sha256,
    )


def parse(argument):
    """Return the checked spec of the job named on the command line."""
    if len(argument.encode()) > SPEC_BYTES:
        raise ValueError("spec_size")
    spec = json.loads(argument)
    if type(spec) is dict and spec.get("mode") == "wav":
        return check_wav_spec(spec)
    return check_mux_spec(spec)


def limits(spec):
    """Return the largest file this job may write: the output cap, or a small receipt for probes."""
    if spec["mode"] == "mux":
        return spec["max_bytes"]
    if spec["mode"] == "wav":
        return wav_bytes(spec["sample_rate"], spec["channels"], spec["max_seconds"])
    return 64 * 1024


def main():
    """Set kernel limits, run one job and emit only a receipt or a finite error code."""
    try:
        spec = parse(sys.argv[1])
    except (IndexError, ValueError, TypeError, UnicodeError):
        spec = None
    output_bytes = 64 * 1024 if spec is None else limits(spec)
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (ENCODE_SECONDS, ENCODE_SECONDS + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_bytes, output_bytes))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    try:
        if spec is None:
            raise WorkerError("media_spec_invalid")
        if spec["mode"] == "mux":
            result = mux(spec)
        elif spec["mode"] == "probe":
            result = validate_mp4("/in/video.mp4", spec)
        else:
            result = transcode_wav(spec)
    except WorkerError as error:
        result = {"error": error.code}
    except MemoryError:
        result = {"error": "media_encode_failed"}
    except OSError:
        result = {"error": "media_input_invalid"}
    except Exception:
        result = {"error": "media_encode_failed"}
    with os.fdopen(os.dup(1), "r+b") as output:
        output.seek(0)
        output.truncate()
        output.write(json.dumps(result, separators=(",", ":")).encode())
        output.flush()


if __name__ == "__main__":
    main()
