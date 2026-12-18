"""Generate one PNG with a local FLUX.2 [klein] 4B snapshot in an isolated uv environment.

The host launches this worker once per job (ADR-226). It reads one JSON request from stdin,
generates with ``diffusers.Flux2KleinPipeline`` from the pinned local snapshot in two stages
(text encoder, then transformer and VAE), post-filters the image on the CPU with two pinned
filters, the Stable Diffusion 1.5 safety checker and the NSFW classifier of BFL's FLUX.2
reference code (Falconsai/nsfw_image_detection, refused above 0.85), writes the PNG to the
host-chosen output path and prints one JSON receipt on stdout. FLUX.2 [klein] ships no filter
of its own, so a filter that does not load or gives no verdict refuses the image. It never
downloads, never contacts the network and never reads anything but the three snapshots.

An edit (ADR-227 WP14) adds ``references`` (1-4) to the request and ``--input-dir`` to the
command line: the host-written reference images ref0..ref3 condition the generation. A text to
image request keeps exactly the ADR-226 fields.
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "torch==2.10.0",
#   "diffusers==0.43.0",
#   "transformers==5.22.2",
#   "safetensors==0.8.0",
#   "accelerate==1.16.0",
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
SIZES = range(256, 1025, 64)
# The largest size the host may ask for; the host applies a smaller per-device bound.
MAX_PIXELS = 1024 * 1024
STEPS = range(1, 51)
DEVICES = ("cuda-offload", "cuda-sequential", "cpu")
REQUEST_FIELDS = frozenset({"prompt", "width", "height", "steps", "guidance", "seed"})
# FLUX.2 [klein] conditions on one to four reference images (edits only).
MAX_REFERENCES = 4
REFERENCE_FORMATS = ("PNG", "JPEG", "WEBP")
MAX_REFERENCE_PIXELS = 50_000_000
MAX_REFERENCE_BYTES = 20 * 1024 * 1024
MIB = 1024 * 1024
# BFL's FLUX.2 reference refuses an image whose "nsfw" score is above this (flux2 text_encoder.py).
NSFW_THRESHOLD = 0.85
NSFW_LABEL = "nsfw"


def fail(code):
    """Print one finite failure receipt; no prompt, path or exception text leaves the worker."""
    print(json.dumps({"ok": False, "code": code}), flush=True)
    return 2


def read_request(stream=None):
    """Validate the host request again inside the worker; malformed input is refused."""
    raw = (sys.stdin if stream is None else stream).read(65536 + 1)
    if len(raw) > 65536:
        raise ValueError("request_too_large")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) - {"references"} != REQUEST_FIELDS:
        raise ValueError("request_fields")
    references = value.get("references", 0)
    if "references" in value and (
        type(references) is not int or not 1 <= references <= MAX_REFERENCES
    ):
        raise ValueError("references")
    prompt = value["prompt"]
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= MAX_PROMPT_CHARS:
        raise ValueError("prompt")
    for key in ("width", "height"):
        if type(value[key]) is not int or value[key] not in SIZES:
            raise ValueError(key)
    if value["width"] * value["height"] > MAX_PIXELS:
        raise ValueError("size")
    if type(value["steps"]) is not int or value["steps"] not in STEPS:
        raise ValueError("steps")
    guidance = value["guidance"]
    if (
        isinstance(guidance, bool)
        or not isinstance(guidance, (int, float))
        or not 0 <= guidance <= 10
    ):
        raise ValueError("guidance")
    if type(value["seed"]) is not int or not 0 <= value["seed"] <= 4294967295:
        raise ValueError("seed")
    return value


def reference_paths(input_dir, count):
    """Return the host-written reference files ref0..ref{count-1}; None refuses the job."""
    if count == 0:
        return [] if input_dir is None else None
    if input_dir is None or not os.path.isdir(input_dir):
        return None
    paths = [os.path.join(input_dir, f"ref{index}") for index in range(count)]
    for path in paths:
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        if not 0 < os.path.getsize(path) <= MAX_REFERENCE_BYTES:
            return None
    return paths


def load_references(paths):
    """Decode each reference (PNG, JPEG or WEBP only) to RGB."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_REFERENCE_PIXELS
    images = []
    for path in paths:
        with Image.open(path, formats=REFERENCE_FORMATS) as image:
            image.load()
            images.append(image.convert("RGB"))
    return images


def checker_code(checker, extractor):
    """Fail closed when the safety checker or its feature extractor did not load."""
    if checker is None or extractor is None:
        return "image_safety_unavailable"
    return None


def verdict_code(nsfw_content_detected):
    """Map the checker's per-image verdict to a refusal code, or None when the image may be kept.

    A missing or malformed verdict means the checker did not run, so the image is refused.
    """
    if (
        not isinstance(nsfw_content_detected, (list, tuple))
        or len(nsfw_content_detected) != 1
        # The checker reports Python bools; a NumPy bool is accepted, anything else is not.
        or type(nsfw_content_detected[0]).__name__ not in ("bool", "bool_")
    ):
        return "image_safety_unavailable"
    return "image_safety_refused" if bool(nsfw_content_detected[0]) else None


def nsfw_code(score):
    """Map the reference classifier's nsfw probability to a refusal code, or None to keep.

    Anything but a finite float in [0, 1] means the classifier did not run, so it is refused.
    """
    if (
        isinstance(score, bool)
        or not isinstance(score, float)
        or not 0.0 <= score <= 1.0
    ):
        return "image_safety_unavailable"
    return "image_safety_refused" if score > NSFW_THRESHOLD else None


def load_nsfw(nsfw_dir):
    """Load BFL's reference NSFW classifier (ViT, safetensors) in float32 on the CPU.

    Returns (model, processor, index of the "nsfw" label). The label must exist by name, so a
    snapshot with other labels cannot pass as the filter.
    """
    import torch
    from transformers import ViTForImageClassification, ViTImageProcessor

    model = ViTForImageClassification.from_pretrained(
        nsfw_dir, dtype=torch.float32, use_safetensors=True, local_files_only=True
    )
    model.eval()
    processor = ViTImageProcessor.from_pretrained(nsfw_dir, local_files_only=True)
    labels = {str(name): int(key) for key, name in model.config.id2label.items()}
    return model, processor, labels[NSFW_LABEL]


def nsfw_score(model, processor, index, image):
    """Return the softmax probability of the "nsfw" label, as the reference pipeline computes it."""
    import torch

    with torch.inference_mode():
        pixels = processor(images=[image.convert("RGB")], return_tensors="pt")
        logits = model(pixel_values=pixels.pixel_values.to(torch.float32)).logits
        return float(torch.softmax(logits.float(), dim=-1)[0, index])


def filter_image(args, image, stats):
    """Run both post-filters, each fail-closed, and return the refusal code or None.

    Both run on every image so the benchmark can measure each filter's rate; the image is kept
    only when neither refuses. Unavailability wins over a refusal.
    """
    try:
        checker, extractor = load_safety(args.safety_dir)
    except Exception:
        checker = extractor = None
    sd15 = checker_code(checker, extractor)
    if sd15 is None:
        try:
            verdict = safety_verdict(checker, extractor, image)
        except Exception:
            verdict = None
        sd15 = verdict_code(verdict)
    del checker, extractor
    try:
        score = nsfw_score(*load_nsfw(args.nsfw_dir), image)
    except Exception:
        score = None
    reference = nsfw_code(score)
    stats["filter_sd15"] = sd15 or "pass"
    stats["filter_reference"] = reference or "pass"
    stats["reference_nsfw_score"] = (
        round(score, 6) if reference != "image_safety_unavailable" else None
    )
    codes = (sd15, reference)
    if "image_safety_unavailable" in codes:
        return "image_safety_unavailable"
    if "image_safety_refused" in codes:
        return "image_safety_refused"
    return None


def load_safety(safety_dir):
    """Load the pinned SD 1.5 safety checker and feature extractor in float32 on the CPU."""
    import torch
    from diffusers.pipelines.stable_diffusion.safety_checker import (
        StableDiffusionSafetyChecker,
    )
    from transformers import CLIPImageProcessor

    checker = StableDiffusionSafetyChecker.from_pretrained(
        os.path.join(safety_dir, "safety_checker"),
        dtype=torch.float32,
        variant="fp16",
        use_safetensors=True,
        local_files_only=True,
    )
    checker.eval()
    extractor = CLIPImageProcessor.from_pretrained(
        os.path.join(safety_dir, "feature_extractor"), local_files_only=True
    )
    return checker, extractor


def safety_verdict(checker, extractor, image):
    """Run the checker on one PIL image and return its per-image verdict list."""
    import numpy
    import torch

    with torch.inference_mode():
        pixels = extractor(images=[image], return_tensors="pt").pixel_values
        array = numpy.asarray(image.convert("RGB"), dtype=numpy.float32)[None] / 255.0
        _, flagged = checker(images=array, clip_input=pixels.to(torch.float32))
    return flagged


def write_stats(path, stats):
    """Write the benchmark-only stats file (never passed by the app host)."""
    if not path:
        return
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(stats, stream, sort_keys=True)


def peak_cuda_mib(torch):
    """Return torch's peak reserved CUDA memory in MiB, or None without CUDA."""
    try:
        if torch.cuda.is_available():
            return round(torch.cuda.max_memory_reserved() / MIB)
    except Exception:
        return None
    return None


def place(pipe, device):
    """Apply the device mode to one stage pipeline and return the device it executes on."""
    if device == "cuda-offload":
        # One whole component on the GPU at a time (text encoder, then transformer, then VAE).
        pipe.enable_model_cpu_offload()
    elif device == "cuda-sequential":
        # Submodules stream to the GPU one by one: the smallest VRAM peak, the slowest mode.
        pipe.enable_sequential_cpu_offload()
    pipe.set_progress_bar_config(disable=True)
    return pipe._execution_device


def release(pipe, device):
    """Drop a stage pipeline and its offload hooks so its weights leave RAM and VRAM."""
    import torch

    try:
        pipe.maybe_free_model_hooks()
    except Exception:
        pass
    del pipe
    gc.collect()
    if device != "cpu":
        torch.cuda.empty_cache()


def stage_peak(torch, device):
    """Return and reset torch's peak reserved CUDA memory for one stage (MiB), None on CPU."""
    if device == "cpu":
        return None
    value = peak_cuda_mib(torch)
    try:
        torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass
    return value


def generate(args, request, stats, references=()):
    """Generate in two stages so the text encoder and the transformer never share memory.

    Stage 1 loads only the Qwen3 text encoder and tokenizer and encodes the prompt; stage 2
    loads only the transformer and the VAE and denoises from those embeddings. Host RAM and
    VRAM therefore hold one 8 GB component at a time instead of both (about 16 GB in bf16).
    """
    import torch
    from diffusers import Flux2KleinPipeline

    options = dict(dtype=torch.bfloat16, use_safetensors=True, local_files_only=True)
    started = time.monotonic()
    pipe = Flux2KleinPipeline.from_pretrained(
        args.model_dir, transformer=None, vae=None, **options
    )
    target = place(pipe, args.device)
    stats["text_load_seconds"] = round(time.monotonic() - started, 3)
    started = time.monotonic()
    with torch.inference_mode():
        embeds, _ = pipe.encode_prompt(
            prompt=request["prompt"], device=target, max_sequence_length=512
        )
    embeds = embeds.to("cpu")
    release(pipe, args.device)
    stats["encode_seconds"] = round(time.monotonic() - started, 3)
    stats["encode_peak_cuda_reserved_mib"] = stage_peak(torch, args.device)
    started = time.monotonic()
    pipe = Flux2KleinPipeline.from_pretrained(
        args.model_dir, text_encoder=None, tokenizer=None, **options
    )
    target = place(pipe, args.device)
    stats["image_load_seconds"] = round(time.monotonic() - started, 3)
    started = time.monotonic()
    # A CPU generator gives the same noise for a seed on every device mode.
    generator = torch.Generator(device="cpu").manual_seed(request["seed"])
    options = dict(
        prompt_embeds=embeds.to(target),
        width=request["width"],
        height=request["height"],
        num_inference_steps=request["steps"],
        guidance_scale=float(request["guidance"]),
        generator=generator,
    )
    if references:
        options["image"] = list(references)
    with torch.inference_mode():
        result = pipe(**options)
    image = result.images[0]
    del result, embeds
    release(pipe, args.device)
    stats["generate_seconds"] = round(time.monotonic() - started, 3)
    stats["generate_peak_cuda_reserved_mib"] = stage_peak(torch, args.device)
    peaks = [
        value
        for value in (
            stats["encode_peak_cuda_reserved_mib"],
            stats["generate_peak_cuda_reserved_mib"],
        )
        if value is not None
    ]
    stats["peak_cuda_reserved_mib"] = max(peaks) if peaks else None
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--safety-dir", required=True)
    parser.add_argument("--nsfw-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--device", choices=DEVICES, required=True)
    # Host-written reference images ref0..ref3 of an edit; absent for text to image.
    parser.add_argument("--input-dir", default=None)
    # Coarse runaway guard for the CPU smoke only; the host checks MemAvailable first.
    parser.add_argument("--memory-bytes", type=int, default=48 * 1024**3)
    # Benchmark only: a fresh path for timing and peak-memory numbers. The app never passes it.
    parser.add_argument("--bench-stats", default=None)
    args = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        DIFFUSERS_VERBOSITY="error",
        TRANSFORMERS_VERBOSITY="error",
    )
    if args.device == "cpu":
        resource.setrlimit(resource.RLIMIT_AS, (args.memory_bytes, args.memory_bytes))
    try:
        request = read_request()
    except (ValueError, TypeError, json.JSONDecodeError):
        return fail("image_request_invalid")
    paths = reference_paths(args.input_dir, request.get("references", 0))
    if (
        paths is None
        or os.path.lexists(args.output)
        or not os.path.isdir(args.model_dir)
        or not os.path.isdir(os.path.join(args.safety_dir, "safety_checker"))
        or not os.path.isdir(os.path.join(args.safety_dir, "feature_extractor"))
        or not os.path.isfile(os.path.join(args.nsfw_dir, "model.safetensors"))
        or (args.bench_stats is not None and os.path.lexists(args.bench_stats))
    ):
        return fail("image_worker_paths_invalid")
    try:
        references = load_references(paths)
    except Exception:
        return fail("image_request_invalid")
    stats = {
        "device": args.device,
        "width": request["width"],
        "height": request["height"],
    }
    started = time.monotonic()
    code = "ok"
    try:
        import torch

        try:
            image = generate(args, request, stats, references)
            safety_started = time.monotonic()
            # Never hand back an image without a passing verdict from both filters.
            code = filter_image(args, image, stats)
            stats["safety_seconds"] = round(time.monotonic() - safety_started, 3)
            if code is not None:
                return fail(code)
            code = "ok"
            descriptor = os.open(
                args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(descriptor, "wb") as stream:
                image.save(stream, format="PNG")
        except torch.cuda.OutOfMemoryError:
            code = "image_vram_insufficient"
            return fail(code)
    except Exception:
        code = "image_worker_failed"
        return fail(code)
    finally:
        stats["code"] = code
        stats["seconds"] = round(time.monotonic() - started, 3)
        stats["maxrss_mib"] = round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        )
        try:
            write_stats(args.bench_stats, stats)
        except OSError:
            pass
    print(
        json.dumps(
            {
                "ok": True,
                "width": image.width,
                "height": image.height,
                "seconds": stats["seconds"],
                "device": args.device,
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
