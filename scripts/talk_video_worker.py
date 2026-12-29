"""Film the shots of one spoken clip with LongCat-Video-Avatar, whose mouths follow the voices (ADR-245).

The host starts this once per clip in a bubblewrap sandbox without a network (scripts/video_job_run.py).
It reads /job/request.json, one /job/first_frame_NN per shot and /job/voices.wav (s16 mono, exactly as
long as the clip), and writes the rgb24 frames of all shots, one after another, to /job/frames.rgb.

The model runs in ComfyUI, which is a separate program under its own licence (GPL-3.0): it is started
as a child on the loopback address of the sandbox and only asked over HTTP, never imported here. Every
shot hears its own part of the voices; a shot in which nobody speaks hears silence, so its mouths stay
closed. A shot longer than the model was trained for is filmed in two parts that share a few frames.

stdout carries small JSON lines: progress events and one final receipt. No prompt, path or exception
text is ever printed.
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "torch==2.10.0",
#   "torchvision==0.25.0",
#   "torchaudio==2.10.0",
#   "torchsde==0.2.6",
#   "numpy==2.5.5",
#   "einops==0.8.2",
#   "transformers==5.27.1",
#   "tokenizers==0.23.3",
#   "sentencepiece==0.2.3",
#   "safetensors==0.8.0",
#   "aiohttp==3.14.5",
#   "yarl==1.25.1",
#   "pyyaml==6.0.5",
#   "pillow==13.0.0",
#   "scipy==1.18.1",
#   "tqdm==4.70.2",
#   "psutil==7.2.2",
#   "alembic==1.20.1",
#   "sqlalchemy==2.1.10",
#   "filelock==4.6.1",
#   "av==19.1.0",
#   "comfy-aimdo==0.6.0",
#   "comfy-kitchen==0.2.41",
#   "requests==2.34.2",
#   "simpleeval==1.0.8",
#   "blake3==1.0.12",
#   "kornia==0.10.0",
#   "spandrel==0.4.2",
#   "pydantic==2.14.4",
#   "pydantic-settings==2.16.4",
#   "markupsafe==3.0.3",
#   "setuptools==78.1.0",
#   "cuda-pathfinder==1.6.0",
# ]
# [tool.uv.sources]
# torch = { index = "pytorch-cu128" }
# torchvision = { index = "pytorch-cu128" }
# torchaudio = { index = "pytorch-cu128" }
# [[tool.uv.index]]
# name = "pytorch-cu128"
# url = "https://download.pytorch.org/whl/cu128"
# explicit = true
# ///

import json
import os
import resource
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave

JOB, MODELS, PROGRAM, WORK = "/job", "/models", "/opt/comfyui", "/tmp/talk"
PORT = 8188
SERVER = f"http://127.0.0.1:{PORT}"
RATE = 48000
FPS = 25
MAX_SHOTS, MAX_FRAMES = 24, 1200
# The longest take of the model, and the frames the second part of a longer shot starts from.
TAKE_FRAMES, SHARED_FRAMES = 93, 13
REQUEST_BYTES = 65536
START_SECONDS, SHOT_SECONDS = 120, 900
FAMILY = "longcat-avatar-1.6"
FOLDERS = ("diffusion_models", "loras", "vae", "text_encoders", "audio_encoders")
AVOID = "blurred, subtitles, low quality, deformed, extra arms, extra hands"
CODES = frozenset(
    {"video_request_invalid", "video_vram_insufficient", "video_worker_failed"}
)


class Refused(Exception):
    """A finite failure; ``code`` is all that leaves the worker."""

    def __init__(self, code):
        """Keep the code."""
        self.code = code
        super().__init__(code)


def emit(value):
    """Write one compact JSON line and flush it, so the host sees progress at once."""
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def whole(value, low, high):
    """Return whether value is an int within the bounds."""
    return type(value) is int and low <= value <= high


def check_request(value):
    """Return the request when it is one the host may write; refuse everything else."""
    keys = {"model", "width", "height", "fps", "frames", "steps", "strength", "shots"}
    if (
        type(value) is not dict
        or set(value) != keys
        or value["model"] != FAMILY
        or not all(
            whole(value[side], 256, 1280) and value[side] % 16 == 0
            for side in ("width", "height")
        )
        or value["fps"] != FPS
        or value["steps"] not in (4, 8)
        or type(value["strength"]) not in (int, float)
        or not 0 <= value["strength"] <= 2
        or type(value["shots"]) is not list
        or not 1 <= len(value["shots"]) <= MAX_SHOTS
    ):
        raise Refused("video_request_invalid")
    for shot in value["shots"]:
        if (
            type(shot) is not dict
            or set(shot) != {"prompt", "frames", "seed", "speaking"}
            or type(shot["prompt"]) is not str
            or not 1 <= len(shot["prompt"].strip()) <= 6000
            or not whole(shot["frames"], 5, 2 * TAKE_FRAMES - SHARED_FRAMES)
            or (shot["frames"] - 1) % 4
            or not whole(shot["seed"], 0, 2**32 - 1)
            or type(shot["speaking"]) is not bool
        ):
            raise Refused("video_request_invalid")
    total = sum(shot["frames"] for shot in value["shots"])
    if total != value["frames"] or total > MAX_FRAMES:
        raise Refused("video_request_invalid")
    return value


def read_voices(path, frames):
    """Return the samples of the whole clip as bytes, checked against its length."""
    with wave.open(path, "rb") as source:
        kind = (source.getnchannels(), source.getsampwidth(), source.getframerate())
        if kind != (1, 2, RATE) or source.getnframes() != frames * RATE // FPS:
            raise Refused("video_request_invalid")
        return source.readframes(source.getnframes())


def write_part(path, voices, start, frames, speaking):
    """Write what one shot hears: its part of the voices, or silence."""
    step = 2 * RATE // FPS
    part = voices[start * step : (start + frames) * step]
    with wave.open(path, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(RATE)
        target.writeframes(part if speaking else bytes(len(part)))


def takes(frames):
    """Return the (first frame, length, frames kept) of every take of a shot."""
    if frames <= TAKE_FRAMES:
        return [(0, frames, frames)]
    offset = TAKE_FRAMES - SHARED_FRAMES
    return [
        (0, TAKE_FRAMES, TAKE_FRAMES),
        (offset, frames - offset, frames - TAKE_FRAMES),
    ]


def graph(request, shot, index):
    """Return the ComfyUI graph of one shot."""

    def node(kind, **inputs):
        return {"class_type": kind, "inputs": inputs}

    def adapter(name):
        file = f"{FAMILY}_{name}_lora_rank128_bf16.safetensors"
        return node(
            "LoraLoaderModelOnly", model=["film", 0], lora_name=file, strength_model=1.0
        )

    short = request["steps"] == 4
    nodes = dict(
        film=node(
            "UNETLoader",
            unet_name=f"{FAMILY}_int8_convrot.safetensors",
            weight_dtype="default",
        ),
        first=adapter("dmd"),
        words=node(
            "CLIPLoader",
            clip_name="umt5_xxl_int8_convrot.safetensors",
            type="wan",
            device="default",
        ),
        wanted=node("CLIPTextEncode", clip=["words", 0], text=shot["prompt"]),
        avoided=node("CLIPTextEncode", clip=["words", 0], text=AVOID),
        vae=node("VAELoader", vae_name="wan_2.1_vae.safetensors"),
        ear=node(
            "AudioEncoderLoader",
            audio_encoder_name="whisper_large_v3_encoder_fp16.safetensors",
        ),
        picture=node("LoadImage", image=f"shot{index:02d}.png"),
        sound=node("LoadAudio", audio=f"shot{index:02d}.wav"),
        heard=node("AudioEncoderEncode", audio_encoder=["ear", 0], audio=["sound", 0]),
        plan=node(
            "BasicScheduler",
            model=["first", 0],
            scheduler="simple",
            steps=request["steps"],
            denoise=1.0,
        ),
        euler=node("KSamplerSelect", sampler_name="euler"),
    )
    if not short:
        # The first adapter makes the movement, the second one the last steps' sharpness.
        nodes["second"] = adapter("opsd")
        nodes["halves"] = node("SplitSigmas", sigmas=["plan", 0], step=4)

    def sampled(name, model, given, latent, sigmas, noise, seed):
        nodes[name] = node(
            "SamplerCustom",
            model=[model, 0],
            add_noise=noise,
            noise_seed=seed,
            cfg=1.0,
            positive=[given, 0],
            negative=[given, 1],
            sampler=["euler", 0],
            sigmas=sigmas,
            latent_image=latent,
        )

    for place, (offset, length, kept) in enumerate(takes(shot["frames"])):
        given, seed = f"given{place}", (shot["seed"] + place) % 2**32
        nodes[given] = node(
            "LongCatAvatarToVideo",
            positive=["wanted", 0],
            negative=["avoided", 0],
            vae=["vae", 0],
            width=request["width"],
            height=request["height"],
            length=length,
            audio_encoder_output_1=["heard", 0],
            mode="single_speaker",
            start_image=["picture", 0],
            video_frame_offset=offset,
            overlap_frames=SHARED_FRAMES,
            ref_frame_index=10,
            ref_mask_frame_range=0,
            # Nobody speaks: there is nothing to turn down, and the full strength costs one pass less.
            audio_strength=request["strength"] if shot["speaking"] else 1.0,
        )
        if place:
            nodes[given]["inputs"]["previous_frames"] = [f"film{place - 1}", 0]
        end = f"noise{place}"
        sampled(
            end,
            "first",
            given,
            [given, 2],
            ["plan", 0] if short else ["halves", 0],
            True,
            seed,
        )
        if not short:
            sampled(
                f"clean{place}", "second", given, [end, 0], ["halves", 1], False, seed
            )
            end = f"clean{place}"
        nodes[f"film{place}"] = node("VAEDecode", samples=[end, 0], vae=["vae", 0])
        # The shared frames of a later part are those the first one already has.
        nodes[f"kept{place}"] = node(
            "ImageFromBatch",
            image=[f"film{place}", 0],
            batch_index=length - kept,
            length=kept,
        )
        nodes[f"saved{place}"] = node(
            "SaveImage",
            images=[f"kept{place}", 0],
            filename_prefix=f"shot{index:02d}/take{place}",
        )
    return nodes


def call(path, body=None):
    """Ask the program; a refused graph is a failure of the worker."""
    request = urllib.request.Request(
        SERVER + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as answer:
        return json.load(answer)


def start_program():
    """Start ComfyUI over the read-only weights and wait until it answers."""
    for name in ("in", "out", "tmp", "user", "front"):
        os.makedirs(f"{WORK}/{name}", exist_ok=True)
    with open(f"{WORK}/front/index.html", "w", encoding="utf-8") as page:
        page.write("-")
    folders = "".join(f"    {name}: {name}\n" for name in FOLDERS)
    with open(f"{WORK}/paths.yaml", "w", encoding="utf-8") as target:
        target.write(f"aevra:\n    base_path: {MODELS}\n{folders}")
    child = subprocess.Popen(
        [
            *(sys.executable, "-B", "-s", "main.py", "--listen", "127.0.0.1"),
            *("--port", str(PORT), "--disable-auto-launch", "--offline"),
            *("--disable-all-custom-nodes", "--disable-metadata"),
            *("--front-end-root", f"{WORK}/front"),
            *("--extra-model-paths-config", f"{WORK}/paths.yaml"),
            *("--input-directory", f"{WORK}/in", "--output-directory", f"{WORK}/out"),
            *("--temp-directory", f"{WORK}/tmp", "--user-directory", f"{WORK}/user"),
            *("--database-url", "sqlite:///:memory:"),
        ],
        cwd=PROGRAM,
        stdin=subprocess.DEVNULL,
        # It writes prompts and paths into its log.
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    until = time.monotonic() + START_SECONDS
    while time.monotonic() < until:
        if child.poll() is not None:
            break
        try:
            call("/system_stats")
            return child
        except (OSError, ValueError):
            time.sleep(0.5)
    child.kill()
    raise Refused("video_worker_failed")


def film(child, request, index):
    """Film one shot and return once its pictures are written."""
    answer = call("/prompt", {"prompt": graph(request, request["shots"][index], index)})
    until = time.monotonic() + SHOT_SECONDS
    while time.monotonic() < until and child.poll() is None:
        found = call(f"/history/{answer['prompt_id']}").get(answer["prompt_id"])
        if found is None:
            time.sleep(0.5)
            continue
        status = found["status"]
        if status["status_str"] == "success":
            return
        full = "OutOfMemory" in json.dumps(status.get("messages", []))
        raise Refused("video_vram_insufficient" if full else "video_worker_failed")
    raise Refused("video_worker_failed")


def write_frames(request, index, target):
    """Append the pictures of one shot to the frame file, then drop them."""
    from PIL import Image

    folder, count = f"{WORK}/out/shot{index:02d}", 0
    for place in range(len(takes(request["shots"][index]["frames"]))):
        prefix = f"take{place}_"
        for name in sorted(n for n in os.listdir(folder) if n.startswith(prefix)):
            with Image.open(f"{folder}/{name}") as picture:
                if picture.size != (request["width"], request["height"]):
                    raise Refused("video_worker_failed")
                target.write(picture.convert("RGB").tobytes())
            count += 1
    if count != request["shots"][index]["frames"]:
        raise Refused("video_worker_failed")
    shutil.rmtree(folder)


class Peak(threading.Thread):
    """Watch how much GPU memory is in use; everything else on the GPU counts too."""

    def __init__(self):
        """Start at nothing."""
        super().__init__(daemon=True)
        self.used, self.done = 0, threading.Event()

    def run(self):
        """Ask the driver every two seconds."""
        import torch

        while not self.done.wait(2):
            free, total = torch.cuda.mem_get_info(0)
            self.used = max(self.used, (total - free) >> 20)


def make(request):
    """Film every shot into the frame file and return the receipt."""
    from PIL import Image

    started, count = time.monotonic(), len(request["shots"])
    voices = read_voices(f"{JOB}/voices.wav", request["frames"])
    emit({"event": "progress", "phase": "loading"})
    child, peak = start_program(), Peak()
    peak.start()
    try:
        first = 0
        with open(f"{JOB}/frames.rgb", "xb") as target:
            for index, shot in enumerate(request["shots"]):
                emit(dict(event="progress", phase="denoising", step=index, total=count))
                with Image.open(f"{JOB}/first_frame_{index:02d}") as picture:
                    picture.convert("RGB").save(f"{WORK}/in/shot{index:02d}.png")
                path = f"{WORK}/in/shot{index:02d}.wav"
                write_part(path, voices, first, shot["frames"], shot["speaking"])
                film(child, request, index)
                write_frames(request, index, target)
                first += shot["frames"]
        emit(dict(event="progress", phase="denoising", step=count, total=count))
    finally:
        peak.done.set()
        child.kill()
        child.wait()
    return dict(
        ok=True,
        device="cuda",
        **{
            name: request[name]
            for name in ("width", "height", "frames", "fps", "steps")
        },
        seconds=round(time.monotonic() - started, 1),
        peak_cuda_reserved_mib=peak.used,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss >> 10,
    )


def main():
    """Film one request; print one finite receipt whatever happens."""
    try:
        with open(f"{JOB}/request.json", "rb") as source:
            raw = source.read(REQUEST_BYTES + 1)
        if len(raw) > REQUEST_BYTES:
            raise Refused("video_request_invalid")
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise Refused("video_request_invalid") from None
        emit(make(check_request(value)))
        return 0
    except Refused as error:
        code = error.code
    except Exception:
        code = "video_worker_failed"
    emit({"ok": False, "code": code if code in CODES else "video_worker_failed"})
    return 2


if __name__ == "__main__":
    sys.exit(main())
