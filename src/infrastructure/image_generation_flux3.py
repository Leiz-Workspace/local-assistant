"""Run FLUX 3 Image Klein (fp8r) image and edit jobs in their own locked uv worker (ADR-226 §13).

Chosen only with ASSISTANT_IMAGE_MODEL=flux3-klein; the default stays FLUX.2 [klein] 4B.
It is the FLUX.2 backend (process handling, two pinned post-filters, measured envelope, voice
lease, exclusive broker seam, edit inputs and host mask compositing) with these differences:

- the snapshot is pinned by configs/image-model-flux3-klein.json: the Qwen3-VL 4B text encoder
  (bf16), the fp8r transformer under variants/fp8r and the VAE; the prompt upsampler of the
  modular pipeline is never loaded (CORE upsamples through media_prompt, ADR-227 §6);
- the step-distilled model runs 16 steps without guidance, two stages in one worker
  (scripts/image_generation_worker_flux3.py);
- an edit takes up to ten reference images;
- like FLUX.2 it paints no AI label: owner decision O5 (ADR-227 §7, §13.1) reads FLUX Kommunity
  License §2.e(ii) as leaving disclosure to applicable law, so outputs follow
  ASSISTANT_MEDIA_AI_LABEL (off by default) and are labelled only by the media review.

The envelope (configs/image-envelope-flux3-klein.json) was measured by IMG-001 (ADR-226
§10.6) for the exclusive cuda mode; the shared cuda-encoder-cpu run beside CORE was refused
before its first job. The shared cuda-blocks mode was measured in development (ADR-226 §17), up
to 1024 px and for new pictures only: it carries no edit_max_references, so an edit still needs
the exclusive mode and is refused with image_exclusive_required without a broker.
"""

from src.infrastructure.image_generation import ROOT
from src.infrastructure.image_generation_flux import FluxImageBackend

MODEL_ID = "flux3-klein"
MODEL_REPOSITORY = "black-forest-labs/flux-3-image-klein"
MODEL_REVISION = "3b767ff9b5261d71645e2ec49d87d298d955238d"
MODEL_DIR = ROOT / "models/image/flux3-image-klein-fp8r"
MANIFEST = ROOT / "configs/image-model-flux3-klein.json"
ENVELOPE = ROOT / "configs/image-envelope-flux3-klein.json"
WORKER = ROOT / "scripts/image_generation_worker_flux3.py"
WORKER_LOCK = ROOT / "scripts/image_generation_worker_flux3.py.lock"
# Every file the worker loads; the pinned manifest must list each one.
REQUIRED_FILES = (
    "modular_model_index.json",
    "text_encoder/config.json",
    "text_encoder/generation_config.json",
    "text_encoder/model.safetensors.index.json",
    "text_encoder/model-00001-of-00002.safetensors",
    "text_encoder/model-00002-of-00002.safetensors",
    "text_encoder/tokenizer.json",
    "text_encoder/tokenizer_config.json",
    "text_encoder/vocab.json",
    "text_encoder/merges.txt",
    "transformer/config.json",
    "variants/fp8r/model.safetensors",
    "vae/config.json",
    "vae/diffusion_pytorch_model.safetensors",
)
# The flow-map distilled checkpoint: 16 steps, no classifier-free guidance.
STEPS = 16
# "cuda": encoder then transformer on the GPU; "cuda-encoder-cpu": the encoder on the CPU and
# only the fp8r transformer and VAE on the GPU; "cuda-blocks": both models in host memory, one
# block at a time on the GPU (the shared mode beside CORE).
DEVICES = ("cuda", "cuda-encoder-cpu", "cuda-blocks")
MAX_REFERENCES = 10


class Flux3ImageBackend(FluxImageBackend):
    """Generate or edit one PNG per job with the pinned FLUX 3 Image Klein snapshot."""

    model_id = MODEL_ID
    model_revision = MODEL_REVISION
    model_repository = MODEL_REPOSITORY
    model_label = "FLUX 3 Image Klein"
    store_subdir = "image/flux3-image-klein-fp8r"
    # The Qwen3-VL text encoder is multilingual; CORE may still upsample to English (§6).
    prompt_language = "any"
    required_files = REQUIRED_FILES
    devices = DEVICES
    steps = STEPS
    guidance = None
    max_references = MAX_REFERENCES

    def __init__(
        self,
        *,
        model_dir=MODEL_DIR,
        manifest=MANIFEST,
        envelope=ENVELOPE,
        worker=WORKER,
        lock=WORKER_LOCK,
        **options,
    ):
        """Bind the FLUX 3 paths; everything else is the FLUX.2 backend's."""
        super().__init__(
            model_dir=model_dir,
            manifest=manifest,
            envelope=envelope,
            worker=worker,
            lock=lock,
            **options,
        )

    def request_body(self, request, plan, seed, references=0):
        """Build the exact worker request: 16 steps, no guidance, the reference count."""
        return dict(
            prompt=request.prompt,
            width=request.width,
            height=request.height,
            steps=self.steps,
            seed=seed,
            references=references,
        )
