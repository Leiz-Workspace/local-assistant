"""Generate the raw frames of one image-to-video clip with pinned Wan2.2-I2V-A14B weights (ADR-227 WP15).

The host launches this worker once per job in an isolated, offline uv environment. It reads one
JSON request from stdin, loads one component at a time so host RAM and VRAM never hold two large
models together, and writes exactly width*height*3*frames bytes of rgb24 frames to the host-chosen
output path. The stages are:

1. the umT5 text encoder encodes the prompt, then is freed;
2. the Wan VAE encodes the first frame into the conditioning latents, then leaves the GPU;
3. the high-noise expert (GGUF, lightx2v 4-step LoRA) runs the steps at or above the boundary
   timestep, then is freed;
4. the low-noise expert (GGUF, its LoRA loaded with ``load_into_transformer_2``) runs the rest,
   then is freed;
5. the VAE decodes the latents with tiling and the frames are written.

A request may instead hold ``shots`` (ADR-235): up to MAX_SHOTS short scenes, each with its own
prompt, frame count and seed, and one ``--first-frame`` per shot. Every stage then runs over all
shots before the next one starts, so each model still loads once; the frames of all shots are
written one after another into the one output file.

stdout carries small JSON lines: progress events ``{"event": "progress", ...}`` and one final
receipt. No prompt, path or exception text is ever printed. The worker never downloads and never
reads anything but the paths the host passes.
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "torch==2.10.0",
#   "diffusers==0.43.0",
#   "transformers==5.22.2",
#   "safetensors==0.8.0",
#   "accelerate==1.16.0",
#   "peft==0.22.0",
#   "gguf==0.19.0",
#   "ftfy==6.3.1",
#   "pillow==12.1.0",
#   "numpy==2.4.1",
# ]
# [tool.uv.sources]
# torch = { index = "pytorch-cu128" }
# [[tool.uv.index]]
# name = "pytorch-cu128"
# url = "https://download.pytorch.org/whl/cu128"
# explicit = true
# ///

import argparse
import gc
import json
import os
import resource
import sys
import time

MAX_PROMPT_CHARS = 6000
REQUEST_BYTES = 65536
REQUEST_FIELDS = frozenset(
    {
        "prompt",
        "width",
        "height",
        "frames",
        "fps",
        "steps",
        "guidance",
        "shift",
        "sigmas",
        "boundary_ratio",
        "seed",
        "max_sequence_length",
    }
)
LONG_SIDE = 1280
SHORT_SIDE = 720
MIN_SIDE = 256
MAX_FRAMES = 121
SHOT_FIELDS = frozenset({"prompt", "frames", "seed"})
MAX_SHOTS = 24
# Wan's VAE compresses time by 4: a clip has 4k+1 frames.
TEMPORAL_STRIDE = 4
DEVICES = ("cuda",)
# A first frame larger than this many pixels is refused before it is decoded.
MAX_INPUT_PIXELS = 4096 * 4096
INPUT_FORMATS = ("PNG", "JPEG", "WEBP")
MIB = 1024 * 1024
# Finite failure codes this worker prints; the host maps anything else to video_worker_failed.
CODES = frozenset(
    {
        "video_request_invalid",
        "video_worker_paths_invalid",
        "video_first_frame_invalid",
        "video_vram_insufficient",
        "video_worker_failed",
    }
)


def emit(value, stream=None):
    """Write one compact JSON line and flush it so the host sees progress at once."""
    out = sys.stdout if stream is None else stream
    out.write(json.dumps(value, separators=(",", ":")) + "\n")
    out.flush()


def fail(code, stream=None):
    """Print one finite failure receipt; no prompt, path or exception text leaves the worker."""
    emit(
        {"ok": False, "code": code if code in CODES else "video_worker_failed"}, stream
    )
    return 2


def progress(phase, step=None, total=None, stream=None):
    """Report one progress event; step and total are optional counts."""
    value = {"event": "progress", "phase": phase}
    if step is not None:
        value.update(step=step, total=total)
    emit(value, stream)


def number(value, low, high):
    """Return a finite int or float within [low, high], else raise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("number")
    if not low <= value <= high:
        raise ValueError("range")
    return float(value)


def check_shot(shot):
    """Check one scene's prompt, frame count (4k+1) and seed; raise ValueError otherwise."""
    if not isinstance(shot, dict) or set(shot) != SHOT_FIELDS:
        raise ValueError("shot_fields")
    prompt, frames, seed = shot["prompt"], shot["frames"], shot["seed"]
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= MAX_PROMPT_CHARS:
        raise ValueError("prompt")
    if (
        type(frames) is not int
        or not 5 <= frames <= MAX_FRAMES
        or (frames - 1) % TEMPORAL_STRIDE
    ):
        raise ValueError("frames")
    if type(seed) is not int or not 0 <= seed <= 4294967295:
        raise ValueError("seed")


def shot_list(request):
    """Return the scenes of a checked request; a plain request is one scene."""
    if "shots" in request:
        return request["shots"]
    return [{key: request[key] for key in SHOT_FIELDS}]


def read_request(stream=None):
    """Validate the host request again inside the worker; malformed input is refused."""
    raw = (sys.stdin if stream is None else stream).read(REQUEST_BYTES + 1)
    if len(raw) > REQUEST_BYTES:
        raise ValueError("request_too_large")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("request_fields")
    if "shots" in value:
        # Shots replace the prompt and the seed; ``frames`` is their sum.
        if set(value) != (REQUEST_FIELDS - {"prompt", "seed"}) | {"shots"}:
            raise ValueError("request_fields")
        shots = value["shots"]
        if not isinstance(shots, list) or not 1 <= len(shots) <= MAX_SHOTS:
            raise ValueError("shots")
    elif set(value) == REQUEST_FIELDS:
        shots = [{key: value[key] for key in SHOT_FIELDS}]
    else:
        raise ValueError("request_fields")
    for shot in shots:
        check_shot(shot)
    if type(value["frames"]) is not int or value["frames"] != sum(
        shot["frames"] for shot in shots
    ):
        raise ValueError("frames")
    for key in ("width", "height", "fps", "steps"):
        if type(value[key]) is not int:
            raise ValueError(key)
    width, height = value["width"], value["height"]
    if (
        width % 32
        or height % 32
        or min(width, height) < MIN_SIDE
        or max(width, height) > LONG_SIDE
        or min(width, height) > SHORT_SIDE
    ):
        raise ValueError("size")
    if not 1 <= value["fps"] <= 24:
        raise ValueError("fps")
    if not 1 <= value["steps"] <= 50:
        raise ValueError("steps")
    number(value["guidance"], 1.0, 10.0)
    number(value["shift"], 1.0, 20.0)
    sigmas = value["sigmas"]
    if (
        not isinstance(sigmas, list)
        or len(sigmas) != value["steps"]
        or any(not 0.0 < number(item, 0.0, 1.0) for item in sigmas)
        or any(b >= a for a, b in zip(sigmas, sigmas[1:]))
    ):
        raise ValueError("sigmas")
    ratio = number(value["boundary_ratio"], 0.0, 1.0)
    if not 0.0 < ratio < 1.0:
        raise ValueError("boundary_ratio")
    if (
        type(value["max_sequence_length"]) is not int
        or not 64 <= value["max_sequence_length"] <= 512
    ):
        raise ValueError("max_sequence_length")
    return value


def split_steps(timesteps, boundary):
    """Split the step indices at the boundary: (high-noise indices, low-noise indices).

    Wan2.2 runs the high-noise expert while ``t >= boundary`` and the low-noise expert after; the
    timesteps must be strictly decreasing, so each expert gets one contiguous run of steps.
    """
    values = [float(value) for value in timesteps]
    if not values or any(b >= a for a, b in zip(values, values[1:])):
        raise ValueError("timesteps_not_decreasing")
    high = [index for index, value in enumerate(values) if value >= boundary]
    low = [index for index, value in enumerate(values) if value < boundary]
    return high, low


def cover_box(source_width, source_height, width, height):
    """Return (resize width, resize height, left, top) to scale a picture to cover W x H and crop the centre."""
    if min(source_width, source_height, width, height) < 1:
        raise ValueError("size")
    scale = max(width / source_width, height / source_height)
    resized_width = max(width, round(source_width * scale))
    resized_height = max(height, round(source_height * scale))
    return (
        resized_width,
        resized_height,
        (resized_width - width) // 2,
        (resized_height - height) // 2,
    )


def load_first_frame(path, width, height):
    """Open the host's first frame without following links, check it, and return an RGB W x H picture."""
    from PIL import Image

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        with Image.open(stream, formats=list(INPUT_FORMATS)) as picture:
            if picture.width * picture.height > MAX_INPUT_PIXELS:
                raise ValueError("first_frame_pixels")
            picture.load()
            rgb = picture.convert("RGB")
    resized_width, resized_height, left, top = cover_box(
        rgb.width, rgb.height, width, height
    )
    rgb = rgb.resize((resized_width, resized_height), Image.Resampling.LANCZOS)
    return rgb.crop((left, top, left + width, top + height))


def write_frames(path, frames, count, frame_bytes):
    """Write exactly ``count`` frames of ``frame_bytes`` each to a new private file; return the total."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    written = 0
    with os.fdopen(descriptor, "wb") as stream:
        for frame in frames:
            if len(frame) != frame_bytes or written >= count:
                raise ValueError("frame_bytes")
            stream.write(frame)
            written += 1
    if written != count:
        raise ValueError("frame_count")
    return written * frame_bytes


def peak_rss_mib():
    """Return this process's peak resident set size in MiB (Linux reports KiB)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


class Stages:
    """Collect per-stage seconds and the CUDA peak of the whole run (prompt-free numbers only)."""

    def __init__(self, torch):
        self.torch = torch
        self.values = {}
        self.peak = 0

    def mark(self, name, started):
        """Record a stage's seconds and fold its CUDA peak into the run peak."""
        self.values[name] = round(time.monotonic() - started, 3)
        try:
            peak = self.torch.cuda.max_memory_reserved() // MIB
            self.peak = max(self.peak, int(peak))
            self.torch.cuda.reset_peak_memory_stats()
        except Exception:
            pass


class FirstFrameInvalid(Exception):
    """The first frame could not be opened, decoded or checked."""


def free(torch):
    """Collect dropped stage objects and return cached CUDA blocks so the next stage starts clean."""
    gc.collect()
    torch.cuda.empty_cache()


def encode_prompts(args, request, prompts, torch, device, scheduler):
    """Stage 1: umT5 on the GPU encodes each prompt (and the empty negative under CFG), then is freed."""
    from diffusers import WanImageToVideoPipeline
    from transformers import AutoTokenizer, UMT5EncoderModel

    base = args.base_dir
    tokenizer = AutoTokenizer.from_pretrained(
        os.path.join(base, "tokenizer"), local_files_only=True
    )
    encoder = UMT5EncoderModel.from_pretrained(
        os.path.join(base, "text_encoder"),
        dtype=torch.bfloat16,
        use_safetensors=True,
        local_files_only=True,
    ).to(device)
    encoder.eval()
    pipe = WanImageToVideoPipeline(
        tokenizer=tokenizer,
        text_encoder=encoder,
        vae=None,
        scheduler=scheduler,
        boundary_ratio=request["boundary_ratio"],
    )
    with torch.inference_mode():
        encoded = [
            pipe.encode_prompt(
                prompt=prompt,
                negative_prompt="",
                do_classifier_free_guidance=request["guidance"] > 1.0,
                max_sequence_length=request["max_sequence_length"],
                device=device,
                dtype=torch.bfloat16,
            )
            for prompt in prompts
        ]
    pipe = encoder = tokenizer = None
    free(torch)
    return encoded


def condition_latents(args, request, shots, torch, device, scheduler, images):
    """Stage 2: the VAE encodes each first frame into its I2V condition, then moves to the CPU.

    Returns the VAE and one (latents, condition) pair per shot.
    """
    from diffusers import AutoencoderKLWan, WanImageToVideoPipeline

    vae = AutoencoderKLWan.from_pretrained(
        os.path.join(args.base_dir, "vae"),
        dtype=torch.float32,
        use_safetensors=True,
        local_files_only=True,
    ).to(device)
    vae.eval()
    vae.enable_tiling()
    pipe = WanImageToVideoPipeline(
        tokenizer=None,
        text_encoder=None,
        vae=vae,
        scheduler=scheduler,
        boundary_ratio=request["boundary_ratio"],
    )
    states = []
    for shot, image in zip(shots, images, strict=True):
        # A CPU generator gives the same noise for a seed on every GPU.
        generator = torch.Generator(device="cpu").manual_seed(shot["seed"])
        with torch.inference_mode():
            pixels = pipe.video_processor.preprocess(
                image, height=request["height"], width=request["width"]
            ).to(device, dtype=torch.float32)
            states.append(
                pipe.prepare_latents(
                    pixels,
                    1,
                    vae.config.z_dim,
                    request["height"],
                    request["width"],
                    shot["frames"],
                    torch.float32,
                    device,
                    generator,
                    None,
                    None,
                )
            )
    pipe = pixels = None
    vae.to("cpu")
    free(torch)
    return vae, states


def lora_target(key):
    """Return the module a converted LoRA tensor key targets (prefix and lora_A/lora_B part removed)."""
    return key.split(".lora_")[0].removeprefix("transformer.")


def filter_lora(state, modules):
    """Keep the LoRA tensors whose target module exists; return (kept dict, dropped target count).

    The lightx2v low-noise LoRA also carries Wan2.1 image cross-attention and image-embedder
    targets (attn2.add_k_proj, attn2.add_v_proj, condition_embedder.image_embedder) that the
    Wan2.2 A14B I2V expert does not have (image_dim is null); they are dropped by name, never
    guessed. A LoRA with no matching target at all is refused.
    """
    kept, dropped = {}, set()
    for key, value in state.items():
        if ".lora_" not in key:
            raise ValueError("lora_key")
        target = lora_target(key)
        if target in modules:
            kept[key] = value
        else:
            dropped.add(target)
    if not kept:
        raise ValueError("lora_targets")
    return kept, len(dropped)


def load_expert(args, torch, path, subfolder, lora, second):
    """Load one GGUF expert with its distill LoRA; return (model, dropped LoRA targets).

    The low-noise LoRA goes in through ``load_into_transformer_2``.
    """
    from diffusers import (
        GGUFQuantizationConfig,
        WanImageToVideoPipeline,
        WanTransformer3DModel,
    )

    model = WanTransformer3DModel.from_single_file(
        path,
        quantization_config=GGUFQuantizationConfig(compute_dtype=torch.bfloat16),
        config=args.base_dir,
        subfolder=subfolder,
        dtype=torch.bfloat16,
        local_files_only=True,
    )
    state = WanImageToVideoPipeline.lora_state_dict(lora, local_files_only=True)
    state, dropped = filter_lora(state, {name for name, _ in model.named_modules()})
    if second:
        # The loader inspects ``transformer`` before it loads into ``transformer_2`` (to widen a
        # T2V LoRA for Wan2.1 I2V); with one expert resident both names hold the same module.
        pipe = WanImageToVideoPipeline(
            tokenizer=None,
            text_encoder=None,
            vae=None,
            scheduler=None,
            transformer=model,
            transformer_2=model,
        )
        pipe.load_lora_weights(
            state, adapter_name="lightx2v_2", load_into_transformer_2=True
        )
    else:
        pipe = WanImageToVideoPipeline(
            tokenizer=None,
            text_encoder=None,
            vae=None,
            scheduler=None,
            transformer=model,
        )
        pipe.load_lora_weights(state, adapter_name="lightx2v")
    pipe = state = None
    model.eval()
    return model, dropped


def denoise(model, torch, request, scheduler, steps, state, total, stream=None, done=0):
    """Run one expert over its contiguous run of steps; return the updated latents.

    ``done`` counts the steps of earlier shots, so ``total`` covers the whole job.
    """
    latents, condition, embeds, negative = state
    timesteps = scheduler.timesteps
    guidance = request["guidance"]
    # The scheduler counts its own steps; another shot starts again at this expert's first one.
    scheduler.set_begin_index(steps[0])
    scheduler._step_index = None
    # As the pipeline does: inputs in the expert's compute dtype (bf16 for the GGUF experts).
    dtype = model.dtype
    embeds = embeds.to(dtype)
    negative = None if negative is None else negative.to(dtype)
    for index in steps:
        t = timesteps[index]
        with torch.inference_mode():
            hidden = torch.cat([latents, condition], dim=1).to(dtype)
            timestep = t.expand(latents.shape[0])
            noise = model(
                hidden_states=hidden,
                timestep=timestep,
                encoder_hidden_states=embeds,
                encoder_hidden_states_image=None,
                return_dict=False,
            )[0]
            if guidance > 1.0:
                uncond = model(
                    hidden_states=hidden,
                    timestep=timestep,
                    encoder_hidden_states=negative,
                    encoder_hidden_states_image=None,
                    return_dict=False,
                )[0]
                noise = uncond + guidance * (noise - uncond)
            latents = scheduler.step(noise, t, latents, return_dict=False)[0]
        done += 1
        progress("denoising", done, total, stream)
    return latents


def decode_frames(vae, torch, device, latents):
    """Stage 5: decode with the tiled VAE and yield rgb24 bytes frame by frame."""
    vae.to(device)
    with torch.inference_mode():
        latents = latents.to(device=device, dtype=vae.dtype)
        mean = (
            torch.tensor(vae.config.latents_mean)
            .view(1, vae.config.z_dim, 1, 1, 1)
            .to(latents.device, latents.dtype)
        )
        std = torch.tensor(vae.config.latents_std).view(1, vae.config.z_dim, 1, 1, 1)
        latents = latents * std.to(latents.device, latents.dtype) + mean
        video = vae.decode(latents, return_dict=False)[0]
        video = ((video[0].float().clamp(-1, 1) + 1) * 127.5).round().to(torch.uint8)
        video = video.permute(1, 2, 3, 0).contiguous().cpu()
    vae.to("cpu")
    free(torch)
    return [video[index].numpy().tobytes() for index in range(video.shape[0])]


class RequestInvalid(Exception):
    """The request passed the schema but cannot run (for example an expert would get no step)."""


def generate(args, request, stream=None):
    """Run the five stages and return the prompt-free receipt fields; raise on any failure."""
    import torch
    from diffusers import FlowMatchEulerDiscreteScheduler

    if not torch.cuda.is_available():
        raise RuntimeError("cuda_unavailable")
    device = torch.device("cuda")
    stages = Stages(torch)
    scheduler = FlowMatchEulerDiscreteScheduler(
        num_train_timesteps=1000, shift=float(request["shift"])
    )
    # The distill LoRAs were trained on a fixed sigma list (lightx2v: t = 1000, 750, 500, 250
    # before the shift); the scheduler applies the shift to it.
    scheduler.set_timesteps(sigmas=request["sigmas"], device=device)
    boundary = request["boundary_ratio"] * scheduler.config.num_train_timesteps
    high, low = split_steps(scheduler.timesteps.tolist(), boundary)
    if not high or not low:
        raise RequestInvalid()
    shots = shot_list(request)
    total = request["steps"] * len(shots)
    try:
        # Checked before any model loads, so a bad picture costs nothing.
        images = [
            load_first_frame(path, request["width"], request["height"])
            for path in args.first_frame
        ]
    except Exception:
        raise FirstFrameInvalid() from None
    started = time.monotonic()
    progress("encoding_prompt", stream=stream)
    encoded = encode_prompts(
        args, request, [shot["prompt"] for shot in shots], torch, device, scheduler
    )
    stages.mark("text_seconds", started)

    started = time.monotonic()
    progress("loading", stream=stream)
    vae, prepared = condition_latents(
        args, request, shots, torch, device, scheduler, images
    )
    stages.mark("condition_seconds", started)

    states = [[*pair, *texts] for pair, texts in zip(prepared, encoded, strict=True)]
    prepared = encoded = None
    dropped, done = {}, 0
    for name, path, subfolder, lora, steps, second in (
        ("high", args.high_noise, "transformer", args.high_lora, high, False),
        ("low", args.low_noise, "transformer_2", args.low_lora, low, True),
    ):
        # One expert at a time: load, denoise its steps, free it before the next one loads.
        started = time.monotonic()
        progress("loading", stream=stream)
        model, dropped[name] = load_expert(args, torch, path, subfolder, lora, second)
        model.to(device)
        for state in states:
            state[0] = denoise(
                model, torch, request, scheduler, steps, state, total, stream, done
            )
            done += len(steps)
        model = None
        free(torch)
        stages.mark(f"{name}_seconds", started)

    started = time.monotonic()
    progress("decoding", stream=stream)
    frames = (
        frame
        for state in states
        for frame in decode_frames(vae, torch, device, state[0])
    )
    frame_bytes = request["width"] * request["height"] * 3
    write_frames(args.frames_out, frames, request["frames"], frame_bytes)
    stages.mark("decode_seconds", started)
    return dict(
        stages.values,
        high_steps=len(high),
        low_steps=len(low),
        high_lora_dropped=dropped["high"],
        low_lora_dropped=dropped["low"],
        peak_cuda_reserved_mib=stages.peak,
    )


def paths_valid(args):
    """Check every host path: inputs are regular files or directories, the output does not exist."""
    files = (args.high_noise, args.low_noise, args.high_lora, args.low_lora)
    return (
        not os.path.lexists(args.frames_out)
        and os.path.isdir(args.base_dir)
        and not os.path.islink(args.base_dir)
        and all(os.path.isfile(path) and not os.path.islink(path) for path in files)
        and all(
            os.path.isfile(path) and not os.path.islink(path)
            for path in args.first_frame
        )
    )


def parser():
    """Return the fixed command line: host-chosen paths and the device only."""
    value = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    value.add_argument("--base-dir", required=True)
    value.add_argument("--high-noise", required=True)
    value.add_argument("--low-noise", required=True)
    value.add_argument("--high-lora", required=True)
    value.add_argument("--low-lora", required=True)
    # One per shot, in order; a plain request has one.
    value.add_argument("--first-frame", action="append", required=True)
    value.add_argument("--frames-out", required=True)
    value.add_argument("--device", choices=DEVICES, required=True)
    return value


def main(argv=None, stdin=None, stdout=None):
    args = parser().parse_args(argv)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        DIFFUSERS_VERBOSITY="error",
        TRANSFORMERS_VERBOSITY="error",
    )
    try:
        request = read_request(stdin)
    except (ValueError, TypeError, json.JSONDecodeError):
        return fail("video_request_invalid", stdout)
    if len(args.first_frame) != len(shot_list(request)):
        return fail("video_request_invalid", stdout)
    if not paths_valid(args):
        return fail("video_worker_paths_invalid", stdout)
    started = time.monotonic()
    try:
        import torch
    except Exception:
        return fail("video_worker_failed", stdout)
    try:
        stats = generate(args, request, stdout)
    except FirstFrameInvalid:
        return fail("video_first_frame_invalid", stdout)
    except RequestInvalid:
        return fail("video_request_invalid", stdout)
    except torch.cuda.OutOfMemoryError:
        return fail("video_vram_insufficient", stdout)
    except Exception:
        return fail("video_worker_failed", stdout)
    emit(
        dict(
            ok=True,
            width=request["width"],
            height=request["height"],
            frames=request["frames"],
            fps=request["fps"],
            steps=request["steps"],
            device=args.device,
            seconds=round(time.monotonic() - started, 3),
            peak_rss_mib=peak_rss_mib(),
            **stats,
        ),
        stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
