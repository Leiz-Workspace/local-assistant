"""Measure the sandboxed FFmpeg mux on synthetic frames at a real generation size (ADR-227 WP11).

Writes moving synthetic rgb24 frames (and an optional sine WAV) into a private directory under the
media work root, runs mux, probe and the review sampler, and prints one JSON line with wall times,
output size and the peak RSS of child processes. No model, GPU, CORE or app is used; only CPU
and disk. Example (the 1280x704, 121-frame Wan envelope with audio, 4 encoder threads):

    uv run --no-sync python scripts/media_mux_smoke.py --width 1280 --height 704 \
        --fps 24 --frames 121 --audio --threads 4
"""

import argparse
import asyncio
import json
import math
import os
import resource
import shutil
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.infrastructure.media_mux import (  # noqa: E402
    MediaMux,
    MuxSpec,
    default_work_root,
    private_dir,
    review_frames,
)


def write_frames(path, width, height, frames):
    """Write a moving gradient so the encoder does real work."""
    row = bytes(range(256)) * (width * 3 // 256 + 1)
    with open(path, "wb") as stream:
        for index in range(frames):
            shift = (index * 7) % 256
            line = row[shift : shift + width * 3]
            stream.write(line * height)


def write_wav(path, seconds):
    """Write a 48 kHz mono sine of the given length."""
    count = int(seconds * 48000)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(48000)
        writer.writeframes(
            b"".join(
                struct.pack("<h", int(3000 * math.sin(index / 20)))
                for index in range(count)
            )
        )


async def measure(arguments):
    """Run mux, probe and review once and return the measured numbers."""
    root = Path(arguments.work_root) if arguments.work_root else default_work_root()
    os.close(private_dir(root))
    staging = Path(tempfile.mkdtemp(prefix="smoke-", dir=root))
    try:
        frames = staging / "frames.rgb"
        write_frames(frames, arguments.width, arguments.height, arguments.frames)
        audio = None
        if arguments.audio:
            audio = staging / "audio.wav"
            write_wav(audio, arguments.frames / arguments.fps)
        spec = MuxSpec(
            arguments.width,
            arguments.height,
            arguments.fps,
            arguments.frames,
            audio=arguments.audio,
        )
        mux = MediaMux(root, threads=arguments.threads)
        started = time.monotonic()
        result = await mux.mux(frames, audio, spec)
        mux_seconds = time.monotonic() - started
        video = staging / "video.mp4"
        video.write_bytes(result.content)
        started = time.monotonic()
        await mux.probe(video, spec)
        probe_seconds = time.monotonic() - started
        started = time.monotonic()
        sample = await review_frames(result.content, arguments.frames, arguments.fps)
        review_seconds = time.monotonic() - started
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return dict(
        width=arguments.width,
        height=arguments.height,
        fps=arguments.fps,
        frames=arguments.frames,
        audio=arguments.audio,
        threads=arguments.threads,
        mux_seconds=round(mux_seconds, 3),
        probe_seconds=round(probe_seconds, 3),
        review_seconds=round(review_seconds, 3),
        review_frames=len(sample.frames),
        mp4_bytes=len(result.content),
        children_max_rss_mib=round(
            resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1
        ),
    )


def main(argv=None):
    """Parse the size, run once and print one JSON line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--width", type=int, default=832)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--fps", type=int, default=24)
    parser.add_argument("--frames", type=int, default=121)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--audio", action="store_true")
    parser.add_argument("--work-root", default="")
    arguments = parser.parse_args(argv)
    print(json.dumps(asyncio.run(measure(arguments)), sort_keys=True))


if __name__ == "__main__":
    main()
