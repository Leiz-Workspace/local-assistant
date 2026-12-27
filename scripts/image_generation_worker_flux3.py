"""Generate or edit one PNG with the local FLUX 3 Image Klein snapshot in an isolated uv environment.

The host launches this worker once per job (ADR-226 §13, ADR-227 WP14). It reads one JSON request
from stdin and runs ``diffusers``' modular ``Flux3DistilledAutoBlocks`` from the pinned local
snapshot in two stages, so the two large components never share memory:

1. the Qwen3-VL 4B text encoder (bf16) turns the prompt into embeddings and is freed;
2. the fp8r transformer (``variants/fp8r/model.safetensors``, loaded through
   ``BFLQuantizationConfig``; FP8 GEMMs on sm_89 and newer) and the VAE denoise for 16 steps,
   conditioned on up to ten reference images for an edit.

The snapshot's prompt upsampler block is removed: the host (CORE, media_prompt) upsamples the
prompt with the pinned BFL system prompts before the job, so no further model is loaded here.
Every output is post-filtered on the CPU by two pinned filters, the Stable Diffusion 1.5 safety
checker and the NSFW classifier of BFL's reference code (refused above 0.85); a filter that does
not load or gives no verdict refuses the image. The worker writes the PNG to the host-chosen
path and prints one JSON receipt. It never downloads, never contacts the network and never
reads anything but the three snapshots and the host-written reference files.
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
MAX_PIXELS = 1024 * 1024
# The step-distilled (flow-map) checkpoint is trained for 16 steps; fewer are allowed for smoke runs.
STEPS = range(1, 33)
# "cuda": both stages on the GPU (exclusive residency); "cuda-encoder-cpu": the text encoder runs
# on the CPU and only the transformer and VAE use the GPU (the smaller-VRAM candidate).
# "cuda-blocks": both models stay in host memory and their blocks visit the GPU one at a time, so
# the job fits beside CORE (shared residency).
DEVICES = ("cuda", "cuda-encoder-cpu", "cuda-blocks")
REQUEST_FIELDS = frozenset({"prompt", "width", "height", "steps", "seed", "references"})
# FLUX 3 Image Klein takes up to ten reference images.
MAX_REFERENCES = 10
REFERENCE_FORMATS = ("PNG", "JPEG", "WEBP")
# Largest reference raster decoded; uploads are already bounded by the host normalizer.
MAX_REFERENCE_PIXELS = 50_000_000
MAX_REFERENCE_BYTES = 20 * 1024 * 1024
MIB = 1024 * 1024
NSFW_THRESHOLD = 0.85
NSFW_LABEL = "nsfw"
TRANSFORMER_FILE = "variants/fp8r/model.safetensors"
# Qwen3-VL text encoder defaults of the distilled text step (diffusers 0.43.0 encoders.py).
MAX_SEQUENCE_LENGTH = 8192
PAD_MULTIPLE = 80
HIDDEN_LAYERS = (4, 8, 12, 16, 20, 24, 28, 32)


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
    if not isinstance(value, dict) or set(value) != REQUEST_FIELDS:
        raise ValueError("request_fields")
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
    if type(value["seed"]) is not int or not 0 <= value["seed"] <= 4294967295:
        raise ValueError("seed")
    references = value["references"]
    if type(references) is not int or not 0 <= references <= MAX_REFERENCES:
        raise ValueError("references")
    return value


def reference_paths(input_dir, count):
    """Return the host-written reference files ref0..ref{count-1}; refuse anything else."""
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
    """Decode each reference (PNG, JPEG or WEBP only) to RGB; any other file is refused."""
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
    """Map the checker's per-image verdict to a refusal code, or None when the image may be kept."""
    if (
        not isinstance(nsfw_content_detected, (list, tuple))
        or len(nsfw_content_detected) != 1
        or type(nsfw_content_detected[0]).__name__ not in ("bool", "bool_")
    ):
        return "image_safety_unavailable"
    return "image_safety_refused" if bool(nsfw_content_detected[0]) else None


def nsfw_code(score):
    """Map the reference classifier's nsfw probability to a refusal code, or None to keep."""
    if (
        isinstance(score, bool)
        or not isinstance(score, float)
        or not 0.0 <= score <= 1.0
    ):
        return "image_safety_unavailable"
    return "image_safety_refused" if score > NSFW_THRESHOLD else None


def load_nsfw(nsfw_dir):
    """Load BFL's reference NSFW classifier (ViT, safetensors) in float32 on the CPU."""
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


def filter_image(args, image, stats):
    """Run both post-filters, each fail-closed; unavailability wins over a refusal."""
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


def write_stats(path, stats):
    """Write the benchmark-only stats file (never passed by the app host)."""
    if not path:
        return
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(stats, stream, sort_keys=True)


def stage_peak(torch, device):
    """Return and reset torch's peak reserved CUDA memory for one stage (MiB)."""
    try:
        if not torch.cuda.is_available():
            return None
        value = round(torch.cuda.max_memory_reserved() / MIB)
        torch.cuda.reset_peak_memory_stats()
        return value
    except Exception:
        return None


def free(torch):
    """Collect garbage and return cached CUDA blocks after a stage."""
    gc.collect()
    try:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


class TextOnlyProcessor:
    """The two calls the Qwen3-VL text step makes on its processor, served by the tokenizer.

    The prompt is plain text (the references go to the transformer, not the text encoder), so
    the image and video processors, and torchvision with them, are never needed. The chat
    template of tokenizer_config.json equals the snapshot's chat_template.json.
    """

    def __init__(self, tokenizer):
        self.tokenizer = tokenizer

    def apply_chat_template(self, messages, **options):
        return self.tokenizer.apply_chat_template(messages, **options)


def visit_once(module):
    """Copy the module's weights to the GPU for each call and drop the copy afterwards.

    For the text encoder: it runs once per job, so pinning its 8 GiB would cost host memory
    and time without a second pass to win them back.
    """
    tensors = [*module.parameters(), *module.buffers()]
    host = [tensor.data for tensor in tensors]

    def enter(*_):
        for tensor in tensors:
            tensor.data = tensor.data.to("cuda")

    def leave(*_):
        for tensor, kept in zip(tensors, host):
            tensor.data = kept

    module.register_forward_pre_hook(enter)
    module.register_forward_hook(leave)


def visit_every_step(torch, transformer):
    """Keep the transformer's blocks in pinned host memory; each visits the GPU when it runs.

    The next block is copied on its own CUDA stream while the current one computes. The image
    blocks sit in a ModuleDict, which is only searched when it is named.
    """
    from diffusers.hooks import apply_group_offloading

    apply_group_offloading(
        transformer,
        onload_device=torch.device("cuda"),
        offload_device=torch.device("cpu"),
        offload_type="block_level",
        num_blocks_per_group=1,
        use_stream=True,
        record_stream=True,
        block_modules=["mode_blocks"],
    )


def decode_alone(torch, vae, transformer):
    """Release the transformer's GPU memory before the VAE decodes.

    Decoding 1024 px beside it was the job's peak, within 300 MiB of what CORE leaves free.
    Decoding in tiles also fits, but it shifted the colors. The worker makes one image, so
    the transformer is not needed again.
    """
    decode = vae.decode

    def alone(*args, **options):
        for tensor in [*transformer.parameters(), *transformer.buffers()]:
            tensor.data = torch.empty(0)
        free(torch)
        return decode(*args, **options)

    vae.decode = alone


def encode_prompt(args, prompt, stats):
    """Stage 1: Qwen3-VL text encoder only; return CPU prompt embeddings."""
    import torch
    from diffusers.modular_pipelines.flux3.encoders import Flux3TextEncoderStep
    from transformers import AutoTokenizer, Qwen3VLForConditionalGeneration

    started = time.monotonic()
    folder = os.path.join(args.model_dir, "text_encoder")
    target = "cpu" if args.device == "cuda-encoder-cpu" else "cuda"
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    encoder = Qwen3VLForConditionalGeneration.from_pretrained(
        folder, dtype=torch.bfloat16, use_safetensors=True, local_files_only=True
    )
    encoder.eval()
    if args.device == "cuda-blocks":
        # The prompt is text only and only hidden states are read: no vision tower, no logits.
        encoder.model.visual = None
        encoder.lm_head = torch.nn.Identity()
        language = encoder.model.language_model
        layers, language.layers = language.layers, torch.nn.ModuleList()
        language.to("cuda")
        language.layers = layers
        for layer in layers:
            visit_once(layer)
    else:
        encoder.to(target)
    stats["text_load_seconds"] = round(time.monotonic() - started, 3)
    started = time.monotonic()
    with torch.inference_mode():
        embeds = Flux3TextEncoderStep._get_qwen3_vl_prompt_embeds(
            text_encoder=encoder,
            tokenizer=TextOnlyProcessor(tokenizer),
            prompt=prompt,
            device=torch.device(target),
            max_sequence_length=MAX_SEQUENCE_LENGTH,
            pad_multiple=PAD_MULTIPLE,
            hidden_states_layers=HIDDEN_LAYERS,
        )
    embeds = embeds.to("cpu")
    del encoder, tokenizer
    free(torch)
    stats["encode_seconds"] = round(time.monotonic() - started, 3)
    stats["encode_peak_cuda_reserved_mib"] = stage_peak(torch, args.device)
    return embeds


def image_pipeline(args):
    """Stage 2 pipeline: fp8r transformer and VAE in the distilled blocks, no upsampler or encoder."""
    import torch
    from diffusers import (
        AutoencoderKLFlux2,
        BFLQuantizationConfig,
        Flux3Transformer2DModel,
    )
    from diffusers.modular_pipelines import Flux3DistilledAutoBlocks

    transformer = Flux3Transformer2DModel.from_single_file(
        os.path.join(args.model_dir, TRANSFORMER_FILE),
        # A local config: the default would resolve the hub repository.
        config=str(args.model_dir),
        subfolder="transformer",
        quantization_config=BFLQuantizationConfig(compute_dtype=torch.bfloat16),
        torch_dtype=torch.bfloat16,
        local_files_only=True,
    )
    vae = AutoencoderKLFlux2.from_pretrained(
        args.model_dir,
        subfolder="vae",
        torch_dtype=torch.bfloat16,
        use_safetensors=True,
        local_files_only=True,
    )
    blocks = Flux3DistilledAutoBlocks()
    blocks.sub_blocks.pop("prompt_upsampler")
    blocks.sub_blocks.pop("text_encoder")
    pipe = blocks.init_pipeline()
    if args.device == "cuda-blocks":
        visit_every_step(torch, transformer)
        vae.to("cuda")
        decode_alone(torch, vae, transformer)
        pipe.update_components(transformer=transformer, vae=vae)
    else:
        pipe.update_components(transformer=transformer, vae=vae)
        pipe.to("cuda")
    return pipe


def generate(args, request, references, stats):
    """Encode, free the encoder, then denoise from the embeddings (and the references)."""
    import torch

    embeds = encode_prompt(args, request["prompt"], stats)
    started = time.monotonic()
    pipe = image_pipeline(args)
    stats["image_load_seconds"] = round(time.monotonic() - started, 3)
    started = time.monotonic()
    # A CPU generator gives the same noise for a seed whatever the device mode.
    generator = torch.Generator(device="cpu").manual_seed(request["seed"])
    options = dict(
        prompt_embeds=embeds.to("cuda", dtype=torch.bfloat16),
        height=request["height"],
        width=request["width"],
        num_inference_steps=request["steps"],
        generator=generator,
    )
    if references:
        options["image"] = references if len(references) > 1 else references[0]
    with torch.inference_mode():
        images = pipe(**options, output="images")
    image = images[0] if isinstance(images, (list, tuple)) else images
    del pipe, images, embeds
    free(torch)
    stats["generate_seconds"] = round(time.monotonic() - started, 3)
    stats["generate_peak_cuda_reserved_mib"] = stage_peak(torch, args.device)
    peaks = [
        value
        for value in (
            stats.get("encode_peak_cuda_reserved_mib"),
            stats["generate_peak_cuda_reserved_mib"],
        )
        if value is not None
    ]
    stats["peak_cuda_reserved_mib"] = max(peaks) if peaks else None
    return image


def paths_invalid(args):
    """Refuse a present output, missing snapshots or an existing stats path."""
    return (
        os.path.lexists(args.output)
        or not os.path.isdir(args.model_dir)
        or not os.path.isfile(os.path.join(args.model_dir, TRANSFORMER_FILE))
        or not os.path.isdir(os.path.join(args.safety_dir, "safety_checker"))
        or not os.path.isdir(os.path.join(args.safety_dir, "feature_extractor"))
        or not os.path.isfile(os.path.join(args.nsfw_dir, "model.safetensors"))
        or (args.bench_stats is not None and os.path.lexists(args.bench_stats))
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--safety-dir", required=True)
    parser.add_argument("--nsfw-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--device", choices=DEVICES, required=True)
    # Host-written reference images ref0..ref9 of an edit; absent for text to image.
    parser.add_argument("--input-dir", default=None)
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
    try:
        request = read_request()
    except (ValueError, TypeError, json.JSONDecodeError):
        return fail("image_request_invalid")
    paths = reference_paths(args.input_dir, request["references"])
    if paths is None or paths_invalid(args):
        return fail("image_worker_paths_invalid")
    try:
        references = load_references(paths)
    except Exception:
        return fail("image_request_invalid")
    stats = {
        "device": args.device,
        "width": request["width"],
        "height": request["height"],
        "references": len(references),
    }
    started = time.monotonic()
    code = "ok"
    try:
        import torch

        try:
            image = generate(args, request, references, stats)
            if image.size != (request["width"], request["height"]):
                code = "image_worker_failed"
                return fail(code)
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
