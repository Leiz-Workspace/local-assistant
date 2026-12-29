"""Encode and validate generated media with system FFmpeg inside the credential-free media namespace.

Runs as ``python3 -S -B -m src.infrastructure.media_mux_worker <spec-json>`` under bubblewrap
(src/infrastructure/media_mux.py): inputs are read-only under /in, the only writable place is the
empty /out directory, there is no network and no host environment. Modes:

- ``mux``: raw rgb24 frames (/in/frames.rgb) plus optional WAV (/in/audio.wav) to H.264/AAC MP4
  (/out/video.mp4) with faststart and no comment, then ffprobe validation; ``subtitles`` burns
  the host's /in/lines.ass into the picture and ``music`` mixes the host's /in/music.wav under
  the sound, or alone (ADR-235);
- ``sounds``: a finished MP4 (/in/source) with its picture copied and the host's /in/sounds.wav
  mixed into its sound, or as its only sound (ADR-241);
- ``probe``: the same ffprobe validation of an existing MP4 (/in/video.mp4).

The module is standard library only, so the host imports its spec checks too. It writes one JSON
receipt or ``{"error": code}`` to stdout and never prints paths, tags or decoder messages.
"""

import hashlib
import json
import math
import os
import resource
import signal
import subprocess
import sys
from fractions import Fraction

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
MP4_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2"
WAV_FORMATS = "wav"
WAV_INPUT_CODECS = frozenset({"pcm_s16le", "pcm_s24le", "pcm_f32le"})
MIB = 1024 * 1024
MAX_MP4_BYTES = 48 * MIB
MAX_SIDE = 1920
MAX_PIXELS = 1920 * 1080
MAX_FRAMES = 1200
# A spoken clip of several shots (ADR-235) is the longest video.
MAX_VIDEO_SECONDS = 75
FONTS = "/usr/share/fonts"
MAX_FPS = 30
PRESETS = ("ultrafast", "veryfast", "faster", "fast", "medium")
PROBE_BYTES = 256 * 1024
SPEC_BYTES = 4096
ENCODE_SECONDS = 900
PROBE_SECONDS = 120
TRANSCODE_SECONDS = 120
AUDIO_RATE = 48000
# Background music: soft under a voice and softer still while someone speaks, fuller on its own.
MUSIC_UNDER_VOICE, MUSIC_ALONE = 0.35, 0.8
MUSIC_FADE_SECONDS = 1.5
MUSIC_DUCK = "sidechaincompress=threshold=0.03:ratio=6:attack=50:release=500"
# The sounds of what is seen: as they are on their own, softer beside music, and under a voice
# softer still while someone speaks (ADR-241).
SOUNDS_FADE_SECONDS = 0.5
# With both, the music would hold them down all the time, so nothing ducks and they start softer.
SOUNDS_BESIDE = {"alone": 1.0, "music": 0.8, "voice": 0.5, "voice_music": 0.35}
OUTPUTS = {"mux": "video.mp4", "sounds": "video.mp4"}
STREAM_KEYS = (
    "codec_type",
    "codec_name",
    "width",
    "height",
    "pix_fmt",
    "nb_frames",
    "sample_rate",
    "channels",
)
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
        "subtitles",
        "music",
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
    if Fraction(frames, fps) > MAX_VIDEO_SECONDS:
        raise ValueError("duration")
    if any(type(spec[key]) is not bool for key in ("audio", "subtitles", "music")):
        raise ValueError("audio")
    if spec["preset"] not in PRESETS:
        raise ValueError("preset")
    integer(spec["crf"], 14, 30)
    integer(spec["threads"], 1, 8)
    integer(spec["max_av_drift_ms"], 20, 200)
    integer(spec["max_bytes"], 1, MAX_MP4_BYTES)
    return dict(spec)


def check_sounds_spec(spec):
    """Return the normalized spec of a job that adds sounds to a clip, or raise ValueError."""
    if type(spec) is not dict or set(spec) != {
        "mode",
        "beside",
        "threads",
        "max_bytes",
    }:
        raise ValueError("spec_keys")
    if spec["mode"] != "sounds":
        raise ValueError("mode")
    if type(spec["beside"]) is not str or spec["beside"] not in SOUNDS_BESIDE:
        raise ValueError("beside")
    integer(spec["threads"], 1, 8)
    integer(spec["max_bytes"], 1, MAX_MP4_BYTES)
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
    """Require one PCM WAV stream that covers the whole video and is not much longer.

    Return its channel count.
    """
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
        return int(stream["channels"])
    except (KeyError, TypeError, ValueError):
        raise WorkerError("media_audio_invalid") from None


def validate_mp4(path, spec):
    """Check the MP4 contract: one H.264 yuv420p stream of the exact size, frames and rate,
    an optional AAC 48 kHz stream within the drift bound, no comment, nothing else."""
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
            or len(audio) != (1 if spec["audio"] or spec["music"] else 0)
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
        if "comment" in (container.get("tags") or {}):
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


def music_filter(seconds, voice_channels):
    """Return the filter graph of a clip with music; ``voice_channels`` is None without a voice.

    The voice keeps its level in both channels, the music ducks under it, and only the music
    fades, at once in and slowly out.
    """
    start = max(0, seconds - MUSIC_FADE_SECONDS)
    shape = f"aresample={AUDIO_RATE},aformat=channel_layouts=stereo"
    # The music may be cut in the middle of a sound; a very short fade keeps it from clicking.
    fade = f"afade=t=in:d=0.03,afade=t=out:st={start:.3f}:d={MUSIC_FADE_SECONDS}"
    if voice_channels is None:
        return f"[1:a]{shape},volume={MUSIC_ALONE},{fade}[a]"
    pan = "pan=stereo|c0=c0|c1=" + ("c0" if voice_channels == 1 else "c1")
    return (
        f"[2:a]{shape},volume={MUSIC_UNDER_VOICE},{fade}[m];"
        f"[1:a]aresample={AUDIO_RATE},{pan},asplit=2[v][k];"
        f"[m][k]{MUSIC_DUCK}[d];"
        "[v][d]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:level=false[a]"
    )


def mux(spec):
    """Encode the raw frames (and audio) into /out/video.mp4 and validate the result."""
    frames = "/in/frames.rgb"
    if os.stat(frames).st_size != spec["width"] * spec["height"] * 3 * spec["frames"]:
        raise WorkerError("media_input_invalid")
    # The sound inputs in the order the filter graph names them.
    tracks = [f"/in/{key}.wav" for key in ("audio", "music") if spec[key]]
    channels = [check_audio_input(path, spec) for path in tracks]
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
    for path in tracks:
        command += ["-protocol_whitelist", "file", "-f", "wav", "-i", path]
    command += ["-map", "0:v:0"]
    if spec["music"]:
        graph = music_filter(
            spec["frames"] / spec["fps"], channels[0] if spec["audio"] else None
        )
        command += ["-filter_complex", graph, "-map", "[a]"]
    elif tracks:
        command += ["-map", "1:a:0"]
    if spec["subtitles"]:
        # The path and the font directory are fixed; the text is only in the file.
        command += ["-vf", f"ass=/in/lines.ass:fontsdir={FONTS}/truetype/noto"]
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
    if tracks:
        command += ["-c:a", "aac", "-b:a", "128k", "-ar", str(AUDIO_RATE), "-shortest"]
    command += [
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    command += ["-movflags", "+faststart", "-f", "mp4", "/out/video.mp4"]
    run(command, ENCODE_SECONDS, "media_encode_failed")
    return validate_mp4("/out/video.mp4", spec)


def stream_rows(meta):
    """Return the comparable fields of every stream of one probe, in stream order."""
    return [
        tuple(str(row.get(key, "")) for key in STREAM_KEYS) for row in meta["streams"]
    ]


def check_streams(rows):
    """Require one H.264 video, at most one AAC sound and nothing else."""
    video = [row for row in rows if row[0] == "video"]
    audio = [row for row in rows if row[0] == "audio"]
    if (
        len(video) != 1
        or len(audio) > 1
        or len(rows) != len(video) + len(audio)
        or video[0][1] != "h264"
        or any(row[1] != "aac" for row in audio)
    ):
        raise ValueError("streams")


def sounds_filter(beside, seconds, channels):
    """Return the filter that lays the sounds of a clip under the sound it already has."""
    fade = max(0.0, seconds - SOUNDS_FADE_SECONDS)
    # A layout change alone would make a mono track 3 dB softer on the way to stereo.
    wide = f"aresample={AUDIO_RATE},pan=stereo|c0=c0|c1=c{channels - 1}"
    chain = (
        f"[1:a]aresample={AUDIO_RATE},pan=stereo|c0=c0|c1=c0,"
        f"volume={SOUNDS_BESIDE[beside]},apad,atrim=end={seconds:.6f},"
        f"afade=t=out:st={fade:.6f}:d={SOUNDS_FADE_SECONDS}"
    )
    if beside == "alone":
        return chain + "[out]"
    main = f"[0:a]{wide},apad,atrim=end={seconds:.6f}"
    mix = "amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=0[out]"
    if beside != "voice":
        return f"{chain}[low];{main}[main];[main][low]{mix}"
    return (
        f"{chain}[soft];{main},asplit[main][key];"
        f"[soft][key]{MUSIC_DUCK}[low];[main][low]{mix}"
    )


def add_sounds(spec):
    """Copy the picture of /in/source, mix /in/sounds.wav into its sound and read it back."""
    source, output = "/in/source", "/out/video.mp4"
    entries = (
        "stream="
        + ",".join(STREAM_KEYS)
        + ",duration:format=duration:format_tags=comment"
    )
    before = ffprobe(source, MP4_FORMATS, entries, "media_input_invalid")
    try:
        rows = stream_rows(before)
        check_streams(rows)
        video = next(row for row in before["streams"] if row["codec_type"] == "video")
        seconds = number(video["duration"])
        if (len(rows) == 2) is not (spec["beside"] != "alone"):
            raise ValueError("beside")
        if not 0 < seconds <= MAX_VIDEO_SECONDS + 0.1:
            raise ValueError("duration")
        channels = 1
        for row in before["streams"]:
            if row["codec_type"] == "audio":
                channels = integer(int(row["channels"]), 1, 2)
    except (KeyError, IndexError, StopIteration, TypeError, ValueError):
        raise WorkerError("media_input_invalid") from None
    check_audio_input("/in/sounds.wav", dict(frames=round(seconds * 1000), fps=1000))
    threads = str(spec["threads"])
    command = [FFMPEG, "-nostdin", "-v", "error", "-threads", threads]
    for formats, path in ((MP4_FORMATS, source), (WAV_FORMATS, "/in/sounds.wav")):
        command += ["-protocol_whitelist", "file", "-format_whitelist", formats]
        command += ["-i", path]
    command += ["-filter_complex", sounds_filter(spec["beside"], seconds, channels)]
    command += ["-map", "0:v:0", "-map", "[out]", "-c:v", "copy"]
    command += ["-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE)]
    command += ["-map_metadata", "0", "-map_chapters", "-1", "-fflags", "+bitexact"]
    command += ["-movflags", "+faststart", "-f", "mp4", output]
    run(command, TRANSCODE_SECONDS, "media_encode_failed")
    after = ffprobe(output, MP4_FORMATS, entries, "media_probe_invalid")
    try:
        written = stream_rows(after)
        check_streams(written)
        audio = next(row for row in after["streams"] if row["codec_type"] == "audio")
        picture = [row for row in rows if row[0] == "video"]
        if (
            picture != [row for row in written if row[0] == "video"]
            or abs(number(audio["duration"]) - seconds) > 0.1
            or (before["format"].get("tags") or {}).get("comment")
            != (after["format"].get("tags") or {}).get("comment")
        ):
            raise ValueError("sounds")
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError):
        raise WorkerError("media_probe_invalid") from None
    sha256, size = digest(output)
    if not 1 <= size <= spec["max_bytes"]:
        raise WorkerError("media_output_too_large")
    return dict(mode="sounds", beside=spec["beside"], bytes=size, sha256=sha256)


def parse(argument):
    """Return the checked spec of the job named on the command line."""
    if len(argument.encode()) > SPEC_BYTES:
        raise ValueError("spec_size")
    spec = json.loads(argument)
    if type(spec) is dict and spec.get("mode") == "sounds":
        return check_sounds_spec(spec)
    return check_mux_spec(spec)


def limits(spec):
    """Return the largest file this job may write: the output cap, or a small receipt for probes."""
    if spec["mode"] in OUTPUTS:
        return spec["max_bytes"]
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
        elif spec["mode"] == "sounds":
            result = add_sounds(spec)
        else:
            result = validate_mp4("/in/video.mp4", spec)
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
