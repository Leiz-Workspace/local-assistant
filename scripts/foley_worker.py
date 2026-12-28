"""Make the sounds of one finished clip with HunyuanVideo-Foley XXL (ADR-241).

The host starts this once per clip in a bubblewrap sandbox without a network. It reads
/in/request.json and /in/video.mp4, watches every shot of the clip on its own, makes the sound of all
shots in one batch and writes /out/sounds.wav (s16, 48 kHz, mono, exactly as long as the clip) and
/out/receipt.json. The blocks of the model stay in the mapped weight file and come to the GPU one at a
time, so CORE keeps its place. Nothing it prints is kept.
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "torch==2.10.0",
#   "torchvision==0.25.0",
#   "torchaudio==2.10.0",
#   "transformers==4.57.3",
#   "diffusers==0.35.2",
#   "accelerate==1.16.0",
#   "timm==1.0.32",
#   "descript-audiotools==0.7.2",
#   "av==19.1.0",
#   "einops==0.8.2",
#   "omegaconf==2.4.0",
#   "easydict==1.15",
#   "loguru==0.8.0",
#   "tqdm==4.70.2",
#   "pyyaml==6.0.5",
#   "argbind==0.3.9",
#   "sentencepiece==0.2.3",
#   "pillow==13.0.0",
#   "numpy==2.5.5",
#   "scipy==1.18.1",
#   "setuptools==80.10.2",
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

import gc
import json
import math
import resource
import sys
import time
import wave

CODE, MODELS, IN, OUT = "/opt/foley", "/models", "/in", "/out"
RATE = 48000
SEE_FPS, MOVE_FPS = 8, 25
# Every shot sounds this much longer than its picture and fades into the next one.
OVERLAP_SECONDS = 0.25
SEE_BATCH, MOVE_BATCH = 4, 2

sys.path.insert(0, CODE)
import av  # noqa: E402
import numpy as np  # noqa: E402
import torch  # noqa: E402
import transformers  # noqa: E402
from hunyuanvideo_foley.models.hifi_foley import HunyuanVideoFoley  # noqa: E402
from hunyuanvideo_foley.utils import model_utils  # noqa: E402
from hunyuanvideo_foley.utils.schedulers import (  # noqa: E402
    FlowMatchDiscreteScheduler,
)

plain_load = torch.load


def tensors_only(path, *_args, **_options):
    """Read a .pth file as tensors only and leave it mapped; it can run no code."""
    return plain_load(path, map_location="cpu", mmap=True, weights_only=True)


torch.load = tensors_only


class Local:
    """Give from_pretrained() of a hub name the local copy of that model."""

    places = {
        "google/siglip2-base-patch16-512": f"{MODELS}/siglip2",
        "laion/larger_clap_general": f"{MODELS}/clap",
    }

    def __init__(self, kind):
        """Bind the real class."""
        self.kind = kind

    def from_pretrained(self, name, **options):
        """Load the local copy."""
        return self.kind.from_pretrained(
            self.places[name], local_files_only=True, **options
        )


for name in ("AutoTokenizer", "AutoModel", "ClapTextModelWithProjection"):
    setattr(model_utils, name, Local(getattr(transformers, name)))


def stream(module, device):
    """Keep a block in the mapped file and bring it to the GPU only for its own turn."""
    home = {name: value.data for name, value in module.named_parameters()}

    def enter(_module, _arguments):
        """Copy the weights in."""
        for name, value in module.named_parameters():
            value.data = home[name].to(device, non_blocking=True)

    def leave(_module, _arguments, _result):
        """Drop the copy."""
        for name, value in module.named_parameters():
            value.data = home[name]

    module.register_forward_pre_hook(enter)
    module.register_forward_hook(leave)


def places(count, fps, wanted_fps, seconds):
    """Return the frame shown at every tick of another rate; the last frame stays to the end."""
    ticks = max(1, math.ceil(seconds * wanted_fps))
    return [min(count - 1, math.ceil(tick * fps / wanted_fps)) for tick in range(ticks)]


def shots_of(path, counts):
    """Yield the RGB frames of one shot after the other."""
    with av.open(path) as container:
        frames = container.decode(video=0)
        for count in counts:
            shot = [
                frame.to_ndarray(format="rgb24")
                for _, frame in zip(range(count), frames)
            ]
            if len(shot) != count:
                raise ValueError("frames")
            yield shot


def watch(manager, path, counts, fps, seconds, device):
    """Return what is seen and how it moves, for all shots at once."""
    from PIL import Image

    model, prepare = manager.get_siglip2_components()
    seen = []
    for shot in shots_of(path, counts):
        chosen = places(len(shot), fps, SEE_FPS, seconds)
        ready = {i: prepare(Image.fromarray(shot[i])) for i in sorted(set(chosen))}
        batch = torch.stack([ready[i] for i in chosen])
        parts = [
            model.get_image_features(pixel_values=part.to(device))
            for part in batch.split(SEE_BATCH)
        ]
        seen.append(torch.cat(parts))
    del model
    manager._unload_model("siglip2")
    model, prepare = manager.get_syncformer_components()
    moved = []
    for shot in shots_of(path, counts):
        chosen = places(len(shot), fps, MOVE_FPS, seconds)
        ready = prepare(
            torch.from_numpy(np.stack([shot[i] for i in sorted(set(chosen))])).permute(
                0, 3, 1, 2
            )
        )
        order = {i: n for n, i in enumerate(sorted(set(chosen)))}
        frames = ready[[order[i] for i in chosen]]
        parts = torch.stack(
            [frames[i : i + 16] for i in range(0, len(frames) - 15, 8)]
        ).unsqueeze(1)
        out = []
        for part in parts.split(MOVE_BATCH):
            with torch.autocast("cuda", dtype=torch.half):
                out.append(model(part.to(device)))
        moved.append(torch.cat(out).flatten(0, 2))
    del model
    manager._unload_model("syncformer")
    return torch.stack(seen), torch.stack(moved)


def read_words(manager, texts, limit, device):
    """Return the text features of [what to avoid, what is heard]."""
    model, tokenizer = manager.get_clap_components()
    inputs = tokenizer(
        texts, padding=True, truncation=True, max_length=limit, return_tensors="pt"
    ).to(device)
    result = model(
        **inputs, output_hidden_states=True, return_dict=True
    ).last_hidden_state
    del model
    manager._unload_model("clap")
    return result


def load_model(cfg, device):
    """Return the sound model with its blocks still in the mapped file."""
    model = HunyuanVideoFoley(cfg, dtype=torch.bfloat16, device="cpu").to(
        torch.bfloat16
    )
    state = torch.load(f"{MODELS}/hunyuan-foley/hunyuanvideo_foley.pth")
    missing, extra = model.load_state_dict(state, strict=False, assign=True)
    if (
        missing
        or extra
        or any(value.dtype != torch.bfloat16 for value in state.values())
    ):
        raise ValueError("weights")
    model.eval().requires_grad_(False)
    blocks = list(model.triple_blocks) + list(model.single_blocks)
    inside = {id(value) for block in blocks for value in block.parameters()}
    for block in blocks:
        stream(block, device)
    for value in model.parameters():
        if id(value) not in inside:
            value.data = value.data.to(device)
    for module in model.modules():
        for name, value in list(module._buffers.items()):
            if value is not None:
                module._buffers[name] = value.to(device)
    return model


def imagine(model, cfg, seen, moved, words, seconds, request, device):
    """Return the latent sound of every shot."""
    count, settings = len(seen), cfg.diffusion_config
    scheduler = FlowMatchDiscreteScheduler(
        shift=settings.sample_flow_shift,
        reverse=settings.flow_reverse,
        solver=settings.flow_solver,
        use_flux_shift=settings.sample_use_flux_shift,
        flux_base_shift=settings.flux_base_shift,
        flux_max_shift=settings.flux_max_shift,
    )
    scheduler.set_timesteps(request["steps"], device=device)
    shape = cfg.model_config.model_kwargs
    generator = torch.Generator(device).manual_seed(request["seed"])
    latents = torch.randn(
        (count, shape.audio_vae_latent_dim, int(seconds * shape.audio_frame_rate)),
        generator=generator,
        dtype=torch.bfloat16,
        device=device,
    )
    no_sight = model.get_empty_clip_sequence(bs=count, len=seen.shape[1]).to(device)
    no_move = model.get_empty_sync_sequence(bs=count, len=moved.shape[1]).to(device)
    given = dict(
        cond=words.repeat_interleave(count, dim=0),
        clip_feat=torch.cat([no_sight, seen]),
        sync_feat=torch.cat([no_move, moved]),
    )
    for step in scheduler.timesteps:
        doubled = scheduler.scale_model_input(torch.cat([latents] * 2), step)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            result = model(
                x=doubled, t=step.repeat(2 * count), return_dict=True, **given
            )["x"]
        plain, led = result.float().chunk(2)
        latents = scheduler.step(
            plain + request["guidance"] * (led - plain),
            step,
            latents,
            return_dict=False,
        )[0]
    return latents


def joined(sounds, counts, fps):
    """Return one track: every shot at its place, each fading into the next."""
    total = round(sum(counts) * RATE / fps)
    overlap = round(OVERLAP_SECONDS * RATE)
    track = np.zeros(total + 2 * overlap, np.float32)
    ramp = np.sin(np.linspace(0, np.pi / 2, overlap, dtype=np.float32))
    start = 0
    for index, (sound, count) in enumerate(zip(sounds, counts)):
        length = round(count * RATE / fps) + overlap
        part = np.zeros(length, np.float32)
        kept = min(length, len(sound))
        part[:kept] = sound[:kept]
        if index:
            part[:overlap] *= ramp
        part[-overlap:] *= ramp[::-1]
        place = round(start * RATE / fps)
        track[place : place + length] += part
        start += count
    return track[:total]


def main():
    """Watch the clip, make its sounds and write them with a receipt."""
    started = time.monotonic()
    with open(f"{IN}/request.json", encoding="utf-8") as source:
        request = json.load(source)
    device = torch.device("cuda:0")
    total = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(
        min(1.0, request["max_vram_mib"] * 2**20 / total)
    )
    counts, fps = request["shots"], request["fps"]
    seconds = max(counts) / fps + OVERLAP_SECONDS
    manager = model_utils.OffloadModelManager(
        f"{MODELS}/hunyuan-foley",
        f"{CODE}/configs/hunyuanvideo-foley-xxl.yaml",
        device,
        True,
    )
    cfg = manager.cfg
    with torch.inference_mode():
        seen, moved = watch(manager, f"{IN}/video.mp4", counts, fps, seconds, device)
        limit = cfg.model_config.model_kwargs.text_length
        words = read_words(
            manager, [request["avoid"], request["sounds"]], limit, device
        )
        gc.collect()
        torch.cuda.empty_cache()
        watched = time.monotonic()
        model = load_model(cfg, device)
        latents = imagine(model, cfg, seen, moved, words, seconds, request, device)
        del model
        gc.collect()
        torch.cuda.empty_cache()
        decoder = manager.get_dac_model()
        sounds = [
            decoder.decode(one[None].float()).float().cpu().numpy().reshape(-1)
            for one in latents
        ]
    track = joined(sounds, counts, fps)
    if not np.isfinite(track).all():
        raise ValueError("sound")
    pcm = np.round(np.clip(track, -1, 1) * 32767).astype("<i2")
    with wave.open(f"{OUT}/sounds.wav", "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(RATE)
        target.writeframes(pcm.tobytes())
    receipt = dict(
        frames=len(pcm),
        watch_seconds=round(watched - started, 1),
        seconds=round(time.monotonic() - started, 1),
        peak_cuda_reserved_mib=torch.cuda.max_memory_reserved() >> 20,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 10,
    )
    with open(f"{OUT}/receipt.json", "w", encoding="utf-8") as target:
        json.dump(receipt, target)


if __name__ == "__main__":
    main()
