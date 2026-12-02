"""Generate one PNG with a local Stable Diffusion 1.5 snapshot in an isolated uv environment.

The host launches this worker once per job. It reads one JSON request from stdin, writes
the PNG to the host-chosen output path and prints one JSON receipt on stdout. It never
downloads, never contacts the network and never reads anything but the pinned snapshot.
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "torch==2.10.0",
#   "diffusers==0.36.0",
#   "transformers==4.57.6",
#   "safetensors==0.7.0",
#   "accelerate==1.12.0",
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
import json
import os
import resource
import sys
import time

MAX_PROMPT_CHARS = 6000
SIZES = range(256, 1025, 64)
# Only sizes up to 512x512 pixels are measured (time, VRAM, RAM); larger ones are refused.
MAX_PIXELS = 512 * 512
STEPS = range(1, 51)


def fail(code):
    """Print one finite failure receipt; no prompt, path or exception text leaves the worker."""
    print(json.dumps({"ok": False, "code": code}), flush=True)
    return 2


def read_request():
    """Validate the host request again inside the worker; malformed input is refused."""
    raw = sys.stdin.read(65536 + 1)
    if len(raw) > 65536:
        raise ValueError("request_too_large")
    value = json.loads(raw)
    expected = {
        "prompt",
        "negative_prompt",
        "width",
        "height",
        "steps",
        "guidance",
        "seed",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("request_fields")
    prompt, negative = value["prompt"], value["negative_prompt"]
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= MAX_PROMPT_CHARS:
        raise ValueError("prompt")
    if not isinstance(negative, str) or len(negative) > MAX_PROMPT_CHARS:
        raise ValueError("negative_prompt")
    for key in ("width", "height"):
        if type(value[key]) is not int or value[key] not in SIZES:
            raise ValueError(key)
    if value["width"] * value["height"] > MAX_PIXELS:
        raise ValueError("size")
    if type(value["steps"]) is not int or value["steps"] not in STEPS:
        raise ValueError("steps")
    if (
        not isinstance(value["guidance"], (int, float))
        or not 1 <= value["guidance"] <= 15
    ):
        raise ValueError("guidance")
    if type(value["seed"]) is not int or not 0 <= value["seed"] <= 4294967295:
        raise ValueError("seed")
    return value


def checker_code(pipe):
    """Fail closed when the loaded pipeline has no safety checker; None means it is present."""
    if getattr(pipe, "safety_checker", None) is None:
        return "image_safety_unavailable"
    return None


def verdict_code(nsfw_content_detected):
    """Map the checker's per-image verdict to a refusal code, or None when the image may be kept.

    A missing or malformed verdict means the checker did not run, so the image is refused.
    """
    if (
        not isinstance(nsfw_content_detected, (list, tuple))
        or len(nsfw_content_detected) != 1
        # diffusers reports Python bools; a NumPy bool is accepted, anything else is not a verdict.
        or type(nsfw_content_detected[0]).__name__ not in ("bool", "bool_")
    ):
        return "image_safety_unavailable"
    return "image_safety_refused" if bool(nsfw_content_detected[0]) else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--device", choices=("cuda", "cuda-offload", "cpu"), required=True
    )
    # Coarse runaway guard only: torch with CUDA libraries reserves far more address space
    # than it touches (CPU run measured at 7.3 GB RSS); the host checks MemAvailable first.
    parser.add_argument("--memory-bytes", type=int, default=48 * 1024**3)
    args = parser.parse_args()
    # Bound address space and keep every library offline before anything is imported.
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
    if os.path.lexists(args.output) or not os.path.isdir(args.model_dir):
        return fail("image_worker_paths_invalid")
    started = time.monotonic()
    try:
        import torch
        from diffusers import StableDiffusionPipeline

        dtype = torch.float32 if args.device == "cpu" else torch.float16
        pipe = StableDiffusionPipeline.from_pretrained(
            args.model_dir,
            torch_dtype=dtype,
            # Only the fp16 safetensors are on disk; CPU loads them and upcasts to float32.
            variant="fp16",
            use_safetensors=True,
            local_files_only=True,
        )
        # Never run without the safety checker: a pipeline loaded without it fails closed.
        code = checker_code(pipe)
        if code is not None:
            return fail(code)
        if args.device == "cuda":
            pipe = pipe.to("cuda")
        elif args.device == "cuda-offload":
            pipe.enable_model_cpu_offload()
        pipe.set_progress_bar_config(disable=True)
        generator = torch.Generator(
            device="cpu" if args.device == "cpu" else "cuda"
        ).manual_seed(request["seed"])
        with torch.inference_mode():
            result = pipe(
                prompt=request["prompt"],
                negative_prompt=request["negative_prompt"] or None,
                width=request["width"],
                height=request["height"],
                num_inference_steps=request["steps"],
                guidance_scale=float(request["guidance"]),
                generator=generator,
            )
        # The pipeline's safety checker blacks out flagged images; never hand one back, and
        # refuse when no verdict was produced at all.
        code = verdict_code(result.nsfw_content_detected)
        if code is not None:
            return fail(code)
        image = result.images[0]
        descriptor = os.open(
            args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "wb") as stream:
            image.save(stream, format="PNG")
    except torch.cuda.OutOfMemoryError:  # type: ignore[name-defined]
        return fail("image_vram_insufficient")
    except Exception:
        return fail("image_worker_failed")
    print(
        json.dumps(
            {
                "ok": True,
                "width": image.width,
                "height": image.height,
                "seconds": round(time.monotonic() - started, 3),
                "device": args.device,
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
