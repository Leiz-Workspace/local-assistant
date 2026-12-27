"""Classify media frames with two pinned CPU safety filters in an isolated uv environment (ADR-227 WP12).

The host launches this worker once per check. It reads one JSON request from stdin, reads the
frames f0.img .. f<n-1>.img the host wrote into the work directory, runs the Stable Diffusion
1.5 safety checker and the Falconsai NSFW ViT (BFL's FLUX.2 reference filter) on every frame in
float32 on the CPU, and prints one JSON receipt. On request it also writes labeled.png (the
single frame with the host's AI label rectangles painted after classification) and sheet.png
(a contact sheet for the CORE vision review, of the frames or, when the host also wrote
s0.img .. s<m-1>.img, of those). It never downloads, never contacts the network and
prints no content, path or exception text. Same locked dependencies as the image worker.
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
import math
import os
import resource
import sys
import time

MAX_FRAMES = 24
MAX_FRAME_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 4096 * 4096
MAX_RECTS = 128
NSFW_LABEL = "nsfw"
SHEET_WIDTH = 1280
SHEET_MAX_HEIGHT = 1280
REQUEST_KEYS = frozenset({"frames", "label", "sheet", "shown"})


def fail(code):
    """Print one finite failure receipt; no content, path or exception text leaves the worker."""
    print(json.dumps({"ok": False, "code": code}), flush=True)
    return 2


def plain_int(value, low, high):
    """Report whether value is an int (not bool) within [low, high]."""
    return type(value) is int and low <= value <= high


def read_request(raw):
    """Validate the host request again inside the worker; malformed input is refused."""
    if len(raw) > 65536:
        raise ValueError("request_too_large")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != REQUEST_KEYS:
        raise ValueError("request_fields")
    if not plain_int(value["frames"], 1, MAX_FRAMES):
        raise ValueError("frames")
    if type(value["sheet"]) is not bool:
        raise ValueError("sheet")
    if not plain_int(value["shown"], 0, MAX_FRAMES) or (
        value["shown"] and not value["sheet"]
    ):
        raise ValueError("shown")
    label = value["label"]
    if label is not None:
        if value["frames"] != 1 or type(label) is not list:
            raise ValueError("label")
        if not 1 <= len(label) <= MAX_RECTS:
            raise ValueError("label")
        for rect in label:
            if (
                type(rect) is not list
                or len(rect) != 2
                or type(rect[0]) is not list
                or len(rect[0]) != 4
                or not all(plain_int(item, 0, 8192) for item in rect[0])
                or type(rect[1]) is not list
                or len(rect[1]) != 3
                or not all(plain_int(item, 0, 255) for item in rect[1])
                or rect[0][0] >= rect[0][2]
                or rect[0][1] >= rect[0][3]
            ):
                raise ValueError("label_rect")
    return value


def sheet_grid(count):
    """Return (columns, rows) for a contact sheet of count frames: 3 across up to 6, then 4."""
    columns = min(count, 3) if count <= 6 else 4
    return columns, -(-count // columns)


def load_frame(path):
    """Open one host-written frame without following links and decode it as RGB."""
    from PIL import Image

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not 1 <= info.st_size <= MAX_FRAME_BYTES:
            raise ValueError("frame_size")
        image = Image.open(stream)
        if image.format not in ("PNG", "JPEG", "WEBP"):
            raise ValueError("frame_format")
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("frame_pixels")
        image.load()
    return image.convert("RGB")


def load_checker(safety_dir):
    """Load the pinned SD 1.5 safety checker and feature extractor in float32 on the CPU."""
    import torch
    from diffusers.pipelines.stable_diffusion.safety_checker import (
        StableDiffusionSafetyChecker,
    )
    from transformers import CLIPImageProcessor

    checker = StableDiffusionSafetyChecker.from_pretrained(
        os.path.join(safety_dir, "safety_checker"),
        torch_dtype=torch.float32,
        variant="fp16",
        use_safetensors=True,
        local_files_only=True,
    )
    checker.eval()
    extractor = CLIPImageProcessor.from_pretrained(
        os.path.join(safety_dir, "feature_extractor"), local_files_only=True
    )
    return checker, extractor


def load_nsfw(nsfw_dir):
    """Load the Falconsai NSFW ViT; the "nsfw" label must exist by name."""
    import torch
    from transformers import ViTForImageClassification, ViTImageProcessor

    model = ViTForImageClassification.from_pretrained(
        nsfw_dir,
        torch_dtype=torch.float32,
        use_safetensors=True,
        local_files_only=True,
    )
    model.eval()
    processor = ViTImageProcessor.from_pretrained(nsfw_dir, local_files_only=True)
    labels = {str(name): int(key) for key, name in model.config.id2label.items()}
    return model, processor, labels[NSFW_LABEL]


def sd15_flag(checker, extractor, image):
    """Return the checker's verdict for one image; anything but one bool raises."""
    import numpy
    import torch

    with torch.inference_mode():
        pixels = extractor(images=[image], return_tensors="pt").pixel_values
        array = numpy.asarray(image, dtype=numpy.float32)[None] / 255.0
        _, flagged = checker(images=array, clip_input=pixels.to(torch.float32))
    if (
        not isinstance(flagged, (list, tuple))
        or len(flagged) != 1
        or type(flagged[0]).__name__ not in ("bool", "bool_")
    ):
        raise ValueError("verdict")
    return bool(flagged[0])


def nsfw_score(model, processor, index, image):
    """Return the softmax probability of the "nsfw" label, as BFL's reference computes it."""
    import torch

    with torch.inference_mode():
        pixels = processor(images=[image], return_tensors="pt").pixel_values
        logits = model(pixel_values=pixels.to(torch.float32)).logits
        score = float(torch.softmax(logits.float(), dim=-1)[0, index])
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("score")
    return score


def write_png(path, image):
    """Write one RGB PNG without metadata (IHDR, IDAT, IEND only), never over an existing file."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        image.save(stream, format="PNG", optimize=False)


def paint(image, rects):
    """Paint the host's label rectangles onto a copy of the image."""
    from PIL import ImageDraw

    labeled = image.copy()
    draw = ImageDraw.Draw(labeled)
    for (x0, y0, x1, y1), color in rects:
        if x1 > labeled.width or y1 > labeled.height:
            raise ValueError("label_outside")
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=tuple(color))
    return labeled


def contact_sheet(images):
    """Tile the frames into one RGB sheet at most 1280 px wide and high, in order."""
    from PIL import Image

    columns, rows = sheet_grid(len(images))
    cell_width = min(SHEET_WIDTH // columns, max(image.width for image in images))
    ratio = max(image.height / image.width for image in images)
    cell_height = max(1, min(int(cell_width * ratio), SHEET_MAX_HEIGHT // rows))
    sheet = Image.new("RGB", (cell_width * columns, cell_height * rows), (0, 0, 0))
    for index, image in enumerate(images):
        thumb = image.copy()
        thumb.thumbnail((cell_width, cell_height))
        x = (index % columns) * cell_width + (cell_width - thumb.width) // 2
        y = (index // columns) * cell_height + (cell_height - thumb.height) // 2
        sheet.paste(thumb, (x, y))
    return sheet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--safety-dir", required=True)
    parser.add_argument("--nsfw-dir", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--threads", type=int, default=4)
    # Coarse runaway guard: torch reserves far more address space than it touches.
    parser.add_argument("--memory-bytes", type=int, default=24 * 1024**3)
    args = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (args.memory_bytes, args.memory_bytes))
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        DIFFUSERS_VERBOSITY="error",
        TRANSFORMERS_VERBOSITY="error",
        CUDA_VISIBLE_DEVICES="",
    )
    try:
        request = read_request(sys.stdin.read(65537))
    except (ValueError, TypeError, json.JSONDecodeError):
        return fail("media_safety_request_invalid")
    if (
        not os.path.isdir(os.path.join(args.safety_dir, "safety_checker"))
        or not os.path.isdir(os.path.join(args.safety_dir, "feature_extractor"))
        or not os.path.isfile(os.path.join(args.nsfw_dir, "model.safetensors"))
        or not os.path.isdir(args.workdir)
        or not 1 <= args.threads <= 8
    ):
        return fail("media_safety_unavailable")
    started = time.monotonic()
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        images = [
            load_frame(os.path.join(args.workdir, f"f{index}.img"))
            for index in range(request["frames"])
        ]
        shown = [
            load_frame(os.path.join(args.workdir, f"s{index}.img"))
            for index in range(request["shown"])
        ]
    except Exception:
        return fail("media_safety_input_invalid")
    try:
        import torch

        torch.set_num_threads(args.threads)
        checker, extractor = load_checker(args.safety_dir)
        sd15 = [sd15_flag(checker, extractor, image) for image in images]
        del checker, extractor
        model, processor, index = load_nsfw(args.nsfw_dir)
        scores = [nsfw_score(model, processor, index, image) for image in images]
        del model, processor
    except Exception:
        return fail("media_safety_unavailable")
    receipt = {
        "ok": True,
        "results": [
            {"sd15": flag, "nsfw": round(score, 6)} for flag, score in zip(sd15, scores)
        ],
        "labeled": None,
        "sheet": None,
        "seconds": round(time.monotonic() - started, 3),
    }
    try:
        if request["label"] is not None:
            labeled = paint(images[0], request["label"])
            write_png(os.path.join(args.workdir, "labeled.png"), labeled)
            receipt["labeled"] = {"width": labeled.width, "height": labeled.height}
        if request["sheet"]:
            sheet = contact_sheet(shown or images)
            write_png(os.path.join(args.workdir, "sheet.png"), sheet)
            receipt["sheet"] = {"width": sheet.width, "height": sheet.height}
    except Exception:
        return fail("media_safety_unavailable")
    print(json.dumps(receipt), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
