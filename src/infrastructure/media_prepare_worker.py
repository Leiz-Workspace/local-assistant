"""Look at one recording or video and take its sound and chosen pictures out, inside the sandbox.

Runs as ``python3 -S -B -m src.infrastructure.media_prepare_worker <spec-json>`` under bubblewrap
(src/infrastructure/media_prepare.py): the file is read-only at /in/source, the only writable place
is the empty /out directory, there is no network and no host environment. Modes:

- ``probe``: whether the file has sound and moving pictures, and how long it is;
- ``prepare``: the first sound track as /out/audio.pcm (16 kHz, mono, s16le) and, for a video,
  chosen pictures as /out/frames/<milliseconds>.jpg; ``broken_at`` is where the sound of a file
  that was cut off ends.

The content decides what a file is, never its name. The module is standard library only, so the
host imports its limits too. It writes one JSON receipt or ``{"error": code}`` to stdout and never
prints paths, tags or decoder messages.
"""

import json
import math
import os
import resource
import signal
import subprocess
import sys
import time

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
SOURCE = "/in/source"
AUDIO = "/out/audio.pcm"
MIB = 1024 * 1024
MAX_AUDIO_SECONDS = 120 * 60
MAX_VIDEO_SECONDS = 30 * 60
MAX_FRAMES = 60
AUDIO_RATE = 16000
PCM_BYTES_PER_SECOND = 2 * AUDIO_RATE
# Sound past the probed length that is still written down.
SPARE_SECONDS = 5
# Sound that ends so long before its track does is missing from the file.
BROKEN_SECONDS = 10
PROBE_SECONDS = 60
PREPARE_SECONDS = 15 * 60
PROBE_BYTES = 1 * MIB
# Pictures before the alike ones are dropped; the least time between two follows from it.
RAW_FRAMES = 400
FRAME_BYTES = 20 * MIB
FRAME_WIDTH = 1600
# A picture at least this often, however little changes.
FRAME_EVERY_SECONDS = 30
FRAME_GAP_SECONDS = 2
SCENE_CHANGE = 0.3
# The small grey copy each picture is compared by, and how many of its cells must differ by how
# much to make it another. A mean over all cells does not see the text of a slide change.
GREY_SIDE = 32
CELL_DIFFERENCE = 8
CHANGED_CELLS = 8
# The demuxers of the kinds of file the upload routes accept.
FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,mpeg,mpegts,"
    "mp3,wav,ogg,aac,flac,amr,aiff,caf"
)
# Raw streams: the length in their header is missing or guessed from the bit rate.
GUESSED_LENGTH = frozenset({"mp3", "aac", "amr"})
# Photos of a phone (HEIC, AVIF) lie in the same container as a video.
PHOTO_BRANDS = frozenset(
    {"avif", "avis", "mif1", "msf1", "heic", "heix", "heim", "heis", "hevc", "hevx"}
)
ERRORS = frozenset(
    {
        "media_too_long",
        "media_unreadable",
        "media_empty",
        "media_timeout",
        "media_sandbox_failed",
        "media_disk_full",
    }
)


class WorkerError(Exception):
    """Carry one finite worker failure code."""

    def __init__(self, code):
        """Keep the code."""
        self.code = code
        super().__init__(code)


def run(command, deadline, *, file_bytes=PROBE_BYTES, capture=False):
    """Run one FFmpeg tool until the deadline, bounding every file it writes; return its output."""
    # Only this process holds the hard limit, so each tool gets its own.
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    resource.setrlimit(resource.RLIMIT_FSIZE, (min(file_bytes, hard), hard))
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(0.1, deadline - time.monotonic()),
            # Every thread would otherwise reserve its own 64 MiB of the address space.
            env={"PATH": "/usr/bin", "LANG": "C.UTF-8", "MALLOC_ARENA_MAX": "2"},
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WorkerError("media_timeout") from None
    except OSError:
        raise WorkerError("media_sandbox_failed") from None
    if result.returncode == -signal.SIGKILL:
        raise WorkerError("media_sandbox_failed")
    if result.returncode:
        raise WorkerError("media_unreadable")
    return result.stdout


def ffmpeg(threads):
    """The start of every FFmpeg command: quiet, no stdin, only this one local file."""
    return [
        FFMPEG,
        "-nostdin",
        "-v",
        "error",
        "-threads",
        str(threads),
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        FORMATS,
    ]


def number(value):
    """A finite float above zero from probe text, or None."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def played_seconds(sound, threads, deadline):
    """The length of a file without a trusted one: play its sound, or walk through its pictures."""
    command = [*ffmpeg(threads), "-i", SOURCE]
    command += ["-map", "0:a:0"] if sound else ["-map", "0:V:0", "-c", "copy"]
    # Past the longest length allowed the rest does not matter.
    command += ["-t", str(MAX_AUDIO_SECONDS + 60), "-progress", "pipe:1", "-nostats"]
    output = run([*command, "-f", "null", "-"], deadline, capture=True)
    times = [
        number(line.split(b"=", 1)[1])
        for line in output.splitlines()
        if line.startswith(b"out_time_us=")
    ]
    return (times[-1] or 0) / 1e6 if times else 0


def look(threads, deadline):
    """What the file holds: ``kind``, ``seconds``, ``sound``, ``picture``, and times of its tracks.

    ``begins`` is where its time begins, ``sound_ends`` where the header says that the sound ends
    after that, or None.
    """
    output = run(
        [
            FFPROBE,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            FORMATS,
            "-show_entries",
            "format=format_name,start_time,duration"
            ":stream=codec_type,codec_name,start_time,duration"
            ":stream_disposition=attached_pic:format_tags=major_brand",
            "-of",
            "json",
            SOURCE,
        ],
        deadline,
        capture=True,
    )
    try:
        value = json.loads(output)
        streams = [
            (row["codec_type"], (row.get("disposition") or {}).get("attached_pic"))
            for row in value["streams"]
            # A track no decoder is known for cannot be read.
            if row.get("codec_type") and row.get("codec_name", "unknown") != "unknown"
        ]
        formats = set(value["format"]["format_name"].split(","))
        seconds = number(value["format"].get("duration"))
        begins = float(value["format"].get("start_time", 0))
        brand = (value["format"].get("tags") or {}).get("major_brand", "")
        track = next(
            (row for row in value["streams"] if row.get("codec_type") == "audio"), {}
        )
        sound_begins = number(track.get("start_time")) or 0
        sound_ends = number(track.get("duration"))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise WorkerError("media_unreadable") from None
    if brand.strip() in PHOTO_BRANDS:
        raise WorkerError("media_unreadable")
    sound = any(kind == "audio" for kind, _ in streams)
    # The cover of an album is no video.
    picture = any(kind == "video" and not cover for kind, cover in streams)
    if not sound and not picture:
        raise WorkerError("media_empty")
    if seconds is None or formats & GUESSED_LENGTH:
        seconds = played_seconds(sound, threads, deadline)
    if not seconds:
        raise WorkerError("media_unreadable")
    if seconds > (MAX_VIDEO_SECONDS if picture else MAX_AUDIO_SECONDS):
        raise WorkerError("media_too_long")
    if sound_ends is not None:
        sound_ends = min(seconds, sound_begins + sound_ends - begins)
    elif not picture:
        sound_ends = seconds
    return dict(
        kind="video" if picture else "audio",
        seconds=round(seconds, 3),
        sound=sound,
        picture=picture,
        begins=begins,
        sound_ends=sound_ends,
    )


def take_sound(seconds, threads, deadline):
    """Write the first sound track on the time line of the file; return how many seconds it has."""
    longest = math.ceil(seconds) + SPARE_SECONDS
    command = [*ffmpeg(threads), "-i", SOURCE, "-vn", "-map", "0:a:0"]
    # A track that begins late or has holes gets silence there, or the times would be wrong.
    command += ["-af", "aresample=async=1:first_pts=0", "-ac", "1"]
    command += ["-ar", str(AUDIO_RATE), "-t", str(longest), "-f", "s16le", AUDIO]
    run(command, deadline, file_bytes=(longest + 1) * PCM_BYTES_PER_SECOND)
    heard = os.path.getsize(AUDIO) / PCM_BYTES_PER_SECOND
    if not heard:
        os.unlink(AUDIO)
    return heard


def frame_filter(seconds, begins):
    """Choose a picture when the scene changes, and at least every 30 seconds."""
    # A video full of changes must not use up the raw pictures before its end.
    gap = max(FRAME_GAP_SECONDS, seconds / RAW_FRAMES)
    return (
        f"setpts=PTS-({begins:.6f})/TB,settb=1/1000,select='isnan(prev_selected_t)"
        f"+gt(scene,{SCENE_CHANGE})*gte(t-prev_selected_t,{gap:.3f})"
        f"+gte(t-prev_selected_t,{FRAME_EVERY_SECONDS})'"
    )


def take_frames(folder, found, only_keys, threads, deadline):
    """Write the chosen pictures into ``folder``; return [(milliseconds, small grey copy)]."""
    os.mkdir(folder)
    grey = folder + ".grey"
    # FFmpeg moves the times of a file read by key frames wrongly when its sound begins later.
    command = [*ffmpeg(threads), "-copyts"]
    if only_keys:
        command += ["-skip_frame", "nokey"]
    command += ["-i", SOURCE, "-an", "-sn", "-dn", "-filter_complex"]
    command.append(
        f"[0:V:0]{frame_filter(found['seconds'], found['begins'])},split[a][b];"
        f"[a]scale=w='min({FRAME_WIDTH},iw)':h=-2[big];"
        f"[b]scale={GREY_SIDE}:{GREY_SIDE}:flags=area,format=gray[small]"
    )
    timing = ["-fps_mode", "passthrough", "-enc_time_base", "1/1000"]
    timing += ["-frames:v", str(RAW_FRAMES + 1), "-threads", "1"]
    command += ["-map", "[big]", *timing, "-q:v", "3", "-frame_pts", "1"]
    command.append(f"{folder}/%09d.jpg")
    command += ["-map", "[small]", *timing, "-f", "rawvideo", grey]
    run(command, deadline, file_bytes=FRAME_BYTES)
    times = sorted(int(name.split(".")[0]) for name in os.listdir(folder))
    size = GREY_SIDE * GREY_SIDE
    with open(grey, "rb") as source:
        small = [source.read(size) for _ in times]
    os.unlink(grey)
    if any(len(picture) != size for picture in small):
        raise WorkerError("media_unreadable")
    return list(zip(times, small))


def unlike(frames):
    """Leave out every picture that looks like the last one kept: a slide is read once."""
    kept = []
    for at, small in frames:
        if (
            not kept
            or sum(abs(a - b) >= CELL_DIFFERENCE for a, b in zip(small, kept[-1][1]))
            >= CHANGED_CELLS
        ):
            kept.append((at, small))
    return [at for at, _ in kept]


def thinned(times, most=MAX_FRAMES):
    """Leave out the picture closest in time to the one before it until ``most`` are left."""
    times = list(times)
    while len(times) > most:
        nearest = min(range(1, len(times)), key=lambda n: times[n] - times[n - 1])
        del times[nearest]
    return times


def chosen_frames(found, threads, deadline):
    """The milliseconds of the pictures kept in /out/frames.

    Reading only key frames is fast, also for 4K. A file with hardly any is read whole.
    """
    best, places = None, []
    for name, only_keys in (("/out/keys", True), ("/out/all", False)):
        try:
            pictures = take_frames(name, found, only_keys, threads, deadline)
        except WorkerError as error:
            if best is None or error.code != "media_unreadable":
                raise
            break
        if best is None or len(pictures) > len(places):
            best, places = name, pictures
        if len(places) * 2 * FRAME_EVERY_SECONDS >= found["seconds"]:
            break
    times = thinned(unlike(places))
    os.mkdir("/out/frames")
    for at in times:
        os.rename(f"{best}/{at:09d}.jpg", f"/out/frames/{at}.jpg")
    return times


def prepare(pictures, threads, deadline):
    """Take the sound and, with ``pictures``, the chosen ones out of the file."""
    found = look(threads, deadline)
    heard = found["sound"] and take_sound(found["seconds"], threads, deadline)
    sound, ends = bool(heard), found["sound_ends"]
    broken = found["sound"] and ends is not None and ends - heard >= BROKEN_SECONDS
    frames = []
    if pictures and found["picture"]:
        try:
            frames = chosen_frames(found, threads, deadline)
        except WorkerError as error:
            # What is said in it can still be written down.
            if not sound or error.code != "media_unreadable":
                raise
    if not sound and not frames:
        raise WorkerError("media_empty")
    return dict(sound=sound, frames=frames, broken_at=heard if broken else None)


def main():
    """Set kernel limits, run one job and emit only a receipt or a finite error code."""
    largest = (MAX_AUDIO_SECONDS + SPARE_SECONDS + 2) * PCM_BYTES_PER_SECOND
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (largest, largest))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    started = time.monotonic()
    try:
        spec = json.loads(sys.argv[1])
        if spec["mode"] == "probe":
            result = look(spec["threads"], started + PROBE_SECONDS)
            del result["begins"], result["sound_ends"]
        else:
            deadline = started + PREPARE_SECONDS
            result = prepare(spec["pictures"], spec["threads"], deadline)
    except WorkerError as error:
        result = {"error": error.code}
    except OSError:
        result = {"error": "media_disk_full"}
    except Exception:
        result = {"error": "media_sandbox_failed"}
    sys.stdout.write(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
