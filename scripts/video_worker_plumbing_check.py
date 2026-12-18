"""Check the video worker's stage plumbing on the CPU with tiny random models (no weights, no GPU).

It imports scripts/video_generation_worker.py from the same locked uv environment and runs its
real stage functions (first-frame cover crop, VAE conditioning, the two-expert step split and
denoising loop, tiled VAE decode, frame writing) with a randomly initialised tiny Wan VAE and two
tiny Wan transformers instead of the pinned weights. With ``--lora-config DIR --lora FILE...`` it
also converts each pinned lightx2v LoRA with diffusers' Wan loader and checks every target module
exists in a weightless (meta) transformer built from the pinned config (about 1 GB RAM per file).
What it cannot check: the umT5 encoder, the GGUF expert load and the LoRA on GGUF layers, which
need the real experts (MODEL-EVAL-VID-001).

    uv run --offline --frozen --script scripts/video_worker_plumbing_check.py
    uv run --offline --frozen --script scripts/video_worker_plumbing_check.py \
        --lora-config models/candidates/video/wan22-i2v-a14b-diffusers/transformer \
        --lora models/candidates/video/wan22-lightx2v-i2v-loras/<high>.safetensors \
        --lora models/candidates/video/wan22-lightx2v-i2v-loras/<low>.safetensors

It prints one JSON line and exits 0 when every check passed.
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
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

WORKER = Path(__file__).resolve().parent / "video_generation_worker.py"
WIDTH, HEIGHT, FRAMES = 64, 48, 9


def load_worker():
    """Import the worker module by path, exactly as uv runs it."""
    spec = importlib.util.spec_from_file_location("video_generation_worker", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tiny_vae(torch):
    """A randomly initialised Wan VAE with the real latent layout (z_dim 16, 4x time, 8x space)."""
    from diffusers import AutoencoderKLWan

    torch.manual_seed(0)
    return AutoencoderKLWan(base_dim=8, dim_mult=[1, 1, 1, 1], num_res_blocks=1)


def tiny_transformer(torch, seed):
    """A randomly initialised Wan I2V transformer (36 input channels) with two small blocks."""
    from diffusers import WanTransformer3DModel

    torch.manual_seed(seed)
    return WanTransformer3DModel(
        num_attention_heads=2,
        attention_head_dim=8,
        in_channels=36,
        out_channels=16,
        text_dim=32,
        freq_dim=32,
        ffn_dim=32,
        num_layers=2,
    ).eval()


def lora_targets(worker, config_dir, path):
    """Convert and filter one LoRA exactly like the worker; check every kept target exists."""
    from accelerate import init_empty_weights
    from diffusers import WanImageToVideoPipeline, WanTransformer3DModel

    config = WanTransformer3DModel.load_config(config_dir, local_files_only=True)
    with init_empty_weights():
        model = WanTransformer3DModel.from_config(config)
    modules = {name for name, _ in model.named_modules()}
    state = WanImageToVideoPipeline.lora_state_dict(path, local_files_only=True)
    kept, dropped = worker.filter_lora(state, modules)
    targets = {worker.lora_target(key) for key in kept}
    return dict(
        tensors=len(state),
        kept_tensors=len(kept),
        targets=len(targets),
        dropped_targets=dropped,
        missing=len(targets - modules),
    )


def main(argv=None):
    import torch
    from PIL import Image

    options = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    options.add_argument("--lora-config")
    options.add_argument("--lora", action="append", default=[])
    args_cli = options.parse_args(argv)
    torch.set_num_threads(2)
    worker = load_worker()
    checks = {}
    loras = []
    started = time.monotonic()
    for path in args_cli.lora:
        found = lora_targets(worker, args_cli.lora_config, path)
        loras.append(found)
        checks[f"lora_{len(loras)}_targets_present"] = (
            found["targets"] > 0 and found["missing"] == 0
        )
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as root:
        base = Path(root) / "base"
        tiny_vae(torch).save_pretrained(base / "vae", safe_serialization=True)
        picture = Path(root) / "first.png"
        Image.new("RGB", (100, 40), (200, 30, 30)).save(picture)
        request = dict(
            prompt="a red square",
            width=WIDTH,
            height=HEIGHT,
            frames=FRAMES,
            fps=16,
            steps=4,
            guidance=1.0,
            shift=5.0,
            sigmas=[1.0, 0.75, 0.5, 0.25],
            boundary_ratio=0.9,
            seed=7,
            max_sequence_length=64,
        )
        args = SimpleNamespace(base_dir=str(base), frames_out=str(Path(root) / "f.rgb"))
        image = worker.load_first_frame(str(picture), WIDTH, HEIGHT)
        checks["first_frame_size"] = image.size == (WIDTH, HEIGHT)
        from diffusers import FlowMatchEulerDiscreteScheduler

        scheduler = FlowMatchEulerDiscreteScheduler(num_train_timesteps=1000, shift=5.0)
        device = torch.device("cpu")
        vae, latents, condition = worker.condition_latents(
            args, request, torch, device, scheduler, image
        )
        latent_frames = (FRAMES - 1) // 4 + 1
        checks["latents_shape"] = tuple(latents.shape) == (
            1,
            16,
            latent_frames,
            HEIGHT // 8,
            WIDTH // 8,
        )
        checks["condition_channels"] = condition.shape[1] == 20
        scheduler.set_timesteps(sigmas=request["sigmas"], device=device)
        high, low = worker.split_steps(scheduler.timesteps.tolist(), 900.0)
        checks["step_split"] = (high, low) == ([0, 1], [2, 3])
        embeds = torch.randn(1, 64, 32)
        state = [latents, condition, embeds, None]
        out = io.StringIO()
        for seed, steps in ((1, high), (2, low)):
            model = tiny_transformer(torch, seed)
            state[0] = worker.denoise(
                model, torch, request, scheduler, steps, state, 4, out
            )
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        checks["progress_steps"] = [event["step"] for event in events] == [1, 2, 3, 4]
        frames = worker.decode_frames(vae, torch, device, state[0])
        checks["decoded_frames"] = len(frames) == FRAMES
        total = worker.write_frames(args.frames_out, frames, FRAMES, WIDTH * HEIGHT * 3)
        checks["frames_bytes"] = (
            total == os.path.getsize(args.frames_out) == WIDTH * HEIGHT * 3 * FRAMES
        )
        checks["frames_mode_0600"] = os.stat(args.frames_out).st_mode & 0o777 == 0o600
    ok = all(checks.values())
    print(
        json.dumps(
            dict(
                ok=ok,
                checks=checks,
                loras=loras,
                seconds=round(time.monotonic() - started, 3),
            )
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
