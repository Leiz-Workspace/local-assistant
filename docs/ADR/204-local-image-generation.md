# ADR-204: Local image generation with Stable Diffusion 1.5

**Date:** 2026-12-03

**Status:** Accepted for local personal use. The owner approved Stable Diffusion 1.5 on 2026-12-03 for local personal use. The flag defaults to off. A first resource and quality measurement on this host was made on 2026-12-03 at 512×512 (section 4.1); a frozen quality corpus is still open (section 9).

**Scope:** `ai/` only: `src/infrastructure/image_generation.py`, `scripts/image_generation_worker.py` and its lock, `apps/harness/generation.py`, `apps/harness/image_tool.py`, the GPU lease in `apps/harness/voice.py` and its injection in `apps/harness/main.py`, the `/image` chat tool, `/status` and the web and CLI surfaces. No model replaces CORE, embedding or voice.

**Relates to:** ADR-181 (harness and admission), ADR-201 (stacks and `common.env`), ADR-202 (explicit chat tools and the artifact store), `docs/GENERATION_CANDIDATE_SCREENING.md` (the 2026-12-01 NO-GO record and acceptance protocol).

---

## 1. Decision

Aevra may generate images locally with **Stable Diffusion 1.5** through an explicit host adapter, `LocalImageBackend`, which implements the existing `GenerationBackend` port. It is reached in two ways:

- the explicit class A chat tool `/image <mô tả>`, which stores one PNG as a new artifact; and
- the existing `POST /api/v1/harness/generations` job route with `kind=image`.

The model never selects the tool, the model, a path or an option. The app process never imports torch or diffusers. Everything stays off unless `ASSISTANT_IMAGE_GENERATION_ENABLED=1` and every readiness check passes.

## 2. Model provenance

| Item | Value |
|---|---|
| Model | Stable Diffusion 1.5 (`stable-diffusion-v1-5`) |
| Pinned revision | `451f4fe16113bff5a5d2269ed5ad43b0592e9a14` |
| Files used | fp16 safetensors for `unet`, `vae`, `text_encoder`, `safety_checker`; `model_index.json`, scheduler, feature extractor, tokenizer and component configs |
| Location | `models/image/stable-diffusion-v1-5/` (git-ignored; never committed) |
| License | CreativeML OpenRAIL-M; its use restrictions apply to the owner's personal use |
| Safety checker | required: a pipeline loaded without it, or a run without a verdict, fails closed (`image_safety_unavailable`); a flagged image is never returned (`image_safety_refused`) |
| Loader | `diffusers.StableDiffusionPipeline.from_pretrained(..., variant="fp16", use_safetensors=True, local_files_only=True)`; no `trust_remote_code` |

Readiness (at startup and again before every job) verifies the snapshot against the pinned manifest `configs/image-model-selected.json`: the manifest must be a regular file naming model `stable-diffusion-v1-5` at the pinned revision and listing every file the fp16 pipeline loads; each listed file must be a regular non-symlink file under non-symlink directories with **exactly** the pinned byte size; and every file except the four `.safetensors` (that is `model_index.json`, scheduler, feature extractor, tokenizer and component configs, about 1.6 MB in total) must also match its pinned SHA-256. The large weights are checked by exact size only; hashing 2.7 GB per job is not done, and their digests were checked when the snapshot was provisioned. Any mismatch, or an absent or malformed manifest, reports `image_weights_missing`.

## 3. Isolation

- **Separate environment.** `scripts/image_generation_worker.py` is a PEP 723 uv script with its own lock (`scripts/image_generation_worker.py.lock`: torch 2.10.0 cu128, diffusers 0.36.0, transformers 4.57.6, safetensors, accelerate, Pillow, NumPy). None of these enter the app's `pyproject.toml`.
- **Offline.** The host runs `uv run --offline --frozen --script ...` with `UV_OFFLINE=1`, `UV_FROZEN=1`, `UV_PYTHON_DOWNLOADS=never`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `HF_HUB_DISABLE_IMPLICIT_TOKEN=1`. The worker sets the Hugging Face offline flags again before importing anything. Nothing is downloaded during a request.
- **Minimal environment.** The child receives only `PATH`, `HOME`, `LANG`, `TMPDIR` and `HF_HOME` (both inside the job's private directory), the uv and Hugging Face flags above, `CUDA_DEVICE_ORDER=PCI_BUS_ID` and `CUDA_VISIBLE_DEVICES` (the chosen GPU, or empty for CPU). No proxy variables, tokens or credentials are passed.
- **Safety checker fails closed.** After loading, the worker refuses with `image_safety_unavailable` when `pipe.safety_checker` is `None`; after generation it refuses with the same code when `nsfw_content_detected` is missing or is not exactly one boolean verdict. A flagged image (`[True]`) is `image_safety_refused`. In every case no PNG is written.
- **Per-job process.** One worker per image, `start_new_session=True`, `cwd` = repository root. The host writes exactly one JSON request `{prompt, negative_prompt, width, height, steps, guidance, seed}` to stdin; the worker validates it again. stdout is read to at most 4 KiB; stderr is discarded. On a timeout or cancellation the host kills the whole process group with SIGKILL and waits for the child to be reaped.
- **Output.** The worker writes the PNG with `O_EXCL | O_NOFOLLOW`, mode 0600, into a private 0700 temporary directory the host creates per job and always deletes. The host accepts the image only if the receipt is exactly `{"ok":true,width,height,seconds,device}` with the requested size and the chosen device, the file is a regular file of at most 8 MiB, starts with the PNG signature, passes Pillow `verify()` and has the requested dimensions.
- **Logs.** Device, GPU index, free MiB, size, steps, codes and durations only; never the prompt.

## 4. Resource envelope and device fallback

| Device | Chosen when (free VRAM on the GPU with the most free memory, from `nvidia-smi`) | Host RAM floor (`MemAvailable`) | Precision | Steps | Worker bound |
|---|---|---|---|---|---|
| `cuda` | at least 4 608 MiB (`CUDA_MIN_FREE_MIB`) | 5 120 MiB | fp16 | 25 | 180 s |
| `cuda-offload` | at least 3 072 MiB (`OFFLOAD_MIN_FREE_MIB`) | 5 120 MiB | fp16, model CPU offload | 25 | 300 s |
| `cpu` | less, no GPU, or `nvidia-smi` fails | 9 216 MiB | fp32 (upcast) | 15 | 900 s |

Defaults: 512×512, guidance 7.5, empty negative prompt, a random 32-bit seed unless the job request gives one. Before launching, the host reads `MemAvailable` from `/proc/meminfo`; below the floor of the chosen device (or when it cannot be read) the job is refused with `image_memory_insufficient` and no worker starts.

**Size bound.** `GenerationRequest` keeps its schema (256 to 1024 per side, multiples of 64), but until larger sizes are measured the adapter accepts only `width × height ≤ 512 × 512` pixels (for example 512×512, 576×448, 1024×256); anything larger is `image_request_invalid` before readiness, probe or launch. The worker enforces the same bound again.

**Address-space guard.** The CPU worker sets `RLIMIT_AS` to 48 GiB; core dumps are disabled on every device. This is a coarse runaway guard, not a memory budget: a 12 GiB limit made the CPU run fail because the CUDA build of torch reserves far more virtual address space than it touches, while the measured resident set was 7.3 GB. The real protection is the `MemAvailable` floor above. GPU modes set no `RLIMIT_AS` (the CUDA driver's reservations would trip it).

CORE stays resident on the GPU; the thresholds leave room for it rather than unloading it.

### 4.1 Measured facts (2026-12-03, RTX 4070 Ti SUPER, 512×512)

| Device | Steps | Time | Memory |
|---|---|---|---|
| `cuda` | 25 | about 10 s per job including pipeline load | VRAM +4.1 GB |
| `cuda-offload` | 25 | 5.6 s | VRAM +2.8 GB |
| `cpu` | 15 | 45 s | RSS 7.3 GB; fails under `RLIMIT_AS` 12 GiB, hence 48 GiB |

The thresholds above are these peaks plus margin. The sample images were good and followed their prompts. These are single-run measurements on one host with CORE resident, not a frozen benchmark; other sizes are not measured and are refused.

## 5. Admission

Image generation shares the single CORE admission lock:

- `/image` runs inside the chat route, which already holds the admission while any tool runs, so the tool calls the backend directly. Going through `GenerationJobs` from there would wait for the same lock and deadlock.
- `GenerationJobs` waits up to 120 s for the admission (`generation_busy` after that), then runs the backend under its whole-job bound: the backend's `timeout_seconds`, capped at 930 s. For this backend that is `TOTAL_SECONDS` = 930 s: the longest worker bound (900 s, CPU) plus 2 × 10 s for the GPU probe and 10 s for readiness, PNG read and verification.
- `/image` applies the same 930 s whole-job bound around the backend call itself (`image_timeout` when it expires), since it does not go through `GenerationJobs`.
- The backend also has its own non-queuing lock (`image_busy`) as a second guard.

While an image is being generated no chat answer runs. The `/image` chat tool bound (`IMAGE_TOOL_SECONDS` in `apps/harness/chat_tools.py`) is 960 s (the 930 s whole-job bound plus 30 s for the artifact write), so a `/chat` call can hold the slot for up to 120 s + 960 s.

### 5.1 GPU lease shared with voice

When voice is composed (`ASSISTANT_VOICE_ENABLED=1`), `apps/harness/main.py` injects the voice residency admission (`HarnessGPUAdmission` in `apps/harness/voice.py`, a subclass of `GPUAdmission`) into `LocalImageBackend` as its `gpu_coordinator`. The lease is non-blocking and single-process (the harness runs one worker):

- Before the GPU probe, the job calls `try_image_lease()`. It returns a lease only when voice has no residency, no voice inference is counted and the admission is not quarantined; it never waits.
- **Lease granted:** the probe runs and the device is chosen as in section 4. If the probe still picks `cpu`, the lease is returned at once so voice is not blocked by a CPU job. For `cuda` or `cuda-offload` the lease is held until the worker's process group has been killed (if needed) and reaped, and is returned on every exit path: success, worker failure, RAM refusal, timeout, cancellation (including cancellation during the probe). While it is held, voice Prepare's `acquire()` raises the existing `AdmissionBusy("gpu_busy")`, which the voice route returns as `409 voice_gpu_busy` ("GPU không đủ chỗ để nạp nhận dạng giọng nói."); no voice state changes and no model loads.
- **Lease refused** (voice is resident, busy or quarantined): no probe runs and the job uses the `cpu` device with `CUDA_VISIBLE_DEVICES` empty. If `MemAvailable` is below the CPU floor (9 216 MiB) or unreadable, the job is refused with `image_busy` (the GPU is busy and the CPU has no room) and no worker starts.
- Without voice there is no coordinator: the factory is called exactly as before and the device choice is the probe alone. Voice decisions while no image lease is held are exactly those of `GPUAdmission`.

**Remaining limitation.** The lease coordinates voice and image only inside this process. Other GPU users (CORE's llama server, other processes) are still seen only through the free-VRAM probe and the `MemAvailable` check, which are time-of-check: memory can shrink between the check and the worker's allocations, in which case the worker fails with `image_vram_insufficient` (CUDA out of memory) or the job is slower in `cuda-offload`, rather than being refused up front. A resident voice group sends image jobs to the CPU (about 45 s at 512×512 instead of about 10 s) until voice is released ("Tắt giọng nói" or the 120 s idle release).

## 6. Failure codes

Finite codes only; prompts, paths and exception text never leave the adapter.

| Code | Meaning | HTTP (chat tool) |
|---|---|---|
| `image_unavailable` | backend not wired or readiness failed at job time (for example the snapshot no longer matches the manifest) | 503 |
| `image_busy` | another image job holds the backend, or voice holds the GPU and `MemAvailable` is below the CPU floor (section 5.1) | 429 |
| `image_request_invalid` | the request is larger than 512×512 pixels, not an image request, or the worker refused it | 422 |
| `image_worker_paths_invalid` | model directory or output path refused by the worker | 502 |
| `image_safety_refused` | the safety checker flagged the image | 422 |
| `image_safety_unavailable` | the pipeline loaded without a safety checker, or the run produced no safety verdict; nothing is returned | 503 |
| `image_vram_insufficient` | CUDA out of memory | 503 |
| `image_memory_insufficient` | `MemAvailable` below the floor of the chosen device (5 120 MiB for `cuda`/`cuda-offload`, 9 216 MiB for `cpu`), or unreadable; no worker started | 503 |
| `image_worker_failed` | the worker failed, uv could not start it offline, or it exited without a valid failure receipt | 502 |
| `image_timeout` | the device bound or the 930 s whole-job bound expired; the process group was killed | 504 |
| `image_output_invalid` | malformed receipt, oversize output, bad PNG or wrong dimensions | 502 |

`GenerationJobs` keeps the adapter's code in the job row (`error.code`), plus `generation_busy`, `generation_timeout` and `generation_failed` for its own failures. Storing the `/image` result can also fail with artifact store codes, notably `artifact_quota_exceeded` (413, see section 7). Readiness reasons in `/status` `image_capability.reason`: `image_generation_disabled`, `image_weights_missing` (missing files, or any size or digest mismatch with `configs/image-model-selected.json`), `image_worker_missing`, `uv_missing`, or `configured`.

## 7. Product surfaces

- `/status`: `image_generation` is true only with a wired backend; `image_capability` is `{enabled, reason, chat}`, where `chat` says `/image` can run now.
- Chat: `/image <mô tả>` is listed in the web slash menu and the CLI (`aevra image ...`). The artifact is named `anh-<slug>.png`, carries tool `image.generate`, appears as an artifact card and previews as an image. The evidence tells the answer model it has not seen the picture and must not describe it.
- Artifact quota: a tool write (`source="tool"`: `/image` and the creation tools) may evict only the owner's least recently used earlier tool-made artifacts. It never evicts the owner's kept uploads (`files/`). When evicting tool artifacts cannot make room under the byte quota or the per-owner item count, the write is refused with `artifact_quota_exceeded` and nothing is deleted. Uploads keep the earlier behaviour (least recently used item of any kind).
- Pre-router: rule `create_image` suggests `/image <draft>` for "tạo ảnh/hình", "vẽ ..." (not charts or diagrams) and "draw/generate an image" drafts without attachments. It is a suggestion chip only.

## 8. Rollback

1. Set `ASSISTANT_IMAGE_GENERATION_ENABLED=0` (or remove the line) and restart the stack. `/status` reports `image_generation_disabled`, `/image` disappears, `/generations` returns `generation_capability_unavailable`.
2. Artifacts already created stay in the artifact store until the owner deletes them or quota eviction removes them.
3. To remove the capability completely, delete `models/image/` and the worker's uv environment from the uv cache. CORE, embedding and voice are untouched by any of these steps.

## 9. Acceptance protocol status

Against the protocol in `docs/GENERATION_CANDIDATE_SCREENING.md` section 4:

| Step | Status |
|---|---|
| 1. Candidate, provenance, license | done: SD 1.5 at the pinned revision, CreativeML OpenRAIL-M, safety checker required; owner approval 2026-12-03; snapshot verified against `configs/image-model-selected.json` at every readiness check |
| 2. Isolated runtime | done: separate locked uv script environment, offline at run time |
| 3. Resource preflight | measured 2026-12-03 at 512×512 (section 4.1); thresholds and RAM floors set from it; sizes above 512×512 pixels refused until measured; GPU lease shared with voice (section 5.1) |
| 4. Sandbox and policy boundary | implemented: host-fixed paths, minimal env, per-job process group, bounded I/O, safety checker fail-closed, cancellation and cleanup; covered by software tests with fakes |
| 5. Artifact contract | implemented: PNG signature, Pillow verify, exact dimensions, 8 MiB cap, provenance (model id, revision, seed, steps, device); tool writes never evict uploads |
| 6. Quality and reliability | first samples good and prompt-faithful (2026-12-03); a frozen corpus with safety false-positive/negative rates is not done |
| 7. Staged activation | flag off by default; accepted for local personal use, the owner enables it |
| 8. Rollback | documented above |

Software tests use fake processes and fake PNGs only; they say nothing about image quality or resource use. The measurements in section 4.1 are separate, single-run observations on this host.

## Amendment 2026-12-03: English prompts

SD 1.5's CLIP text encoder only understands English; Vietnamese descriptions produced unrelated pictures on the live web UI. `/image` and `image.generate` now send any non-ASCII description to CORE once (`ProductInference.plan`, schema `{"prompt": string}`, 60 s) to rewrite it as a short English prompt, drop diacritics from place names and check that it is ASCII and at most 80 words. Any failure ends with `image_prompt_failed` (503); the raw text is never sent to the image model. ASCII requests skip the rewrite. The evidence shows the English prompt and tells the answer model not to write Markdown image links (the UI shows the artifact card).

## Sửa đổi 2026-12-17 (ADR-227)

Quyết định của chủ dự án ngày 2026-12-17, ghi đầy đủ ở `docs/ADR/227-proposed-media-generation-v2.md` §1. Nội dung ở trên giữ nguyên làm lịch sử; các điểm sau thay đổi cách đọc:

- **Trạng thái và §1:** SD 1.5 **phải được thay** (ADR-227 D3). Model chính mới được chọn bằng MODEL-EVAL-IMG-001 (ADR-227 §11.3) và chủ dự án duyệt. Cho tới lúc đó SD 1.5 vẫn là backend mặc định (`ASSISTANT_IMAGE_MODEL` unset hoặc `sd15`); sau đó SD 1.5 chỉ còn là **rollback**, snapshot và lock của nó không bị xóa cho tới khi chủ dự án duyệt.
- **§4, câu "CORE stays resident on the GPU":** không còn đúng cho job độc quyền. Theo ADR-227 D6, job nặng (ảnh 1024 px theo envelope, sửa ảnh, video, lip sync) được phép chạy trong cửa sổ GPU độc quyền, khi chỉ container llama bị tạm dừng (ADR-228). Job SD 1.5 vẫn chạy ở chế độ chung như mô tả ở §4.
- **§5 Admission:** thêm trạng thái `core_paused`. Khi CORE đang tạm dừng vì job khác, lối vào admission (chat, `/image`) trả ngay `core_paused` 503 kèm `retry_after` thay vì xếp hàng (ADR-228). Khi `ASSISTANT_GPU_EXCLUSIVE_JOBS=0` (mặc định) hành vi §5 và §5.1 giữ nguyên.
- **Sửa đổi 2026-12-03 (prompt tiếng Anh):** được tổng quát hóa thành chính sách dịch cho mọi backend media (ADR-227 §6): host luôn dịch mô tả tiếng Việt bằng CORE, trước mọi lần tạm dừng. Riêng đường SD 1.5 giữ đúng schema `{"prompt"}`, đúng trần ASCII và 80 từ, và đúng byte gửi model như hiện tại; chữ cần xuất hiện trong ảnh được giữ nguyên văn trong ngoặc kép với các backend khác.
- **Bộ lọc an toàn (§2, §3):** `StableDiffusionSafetyChecker` trở thành một phần của lớp L2 trong cơ chế an toàn năm lớp L0–L4 (ADR-227 §7), dùng chung cho mọi backend, ghép với `Falconsai/nsfw_image_detection`. Với SD 1.5, hành vi fail-closed hiện tại không đổi.
- **§9 Acceptance:** các model mới đi theo quy tắc đăng ký trước ở ADR-227 §11.1, không theo bảng §9 này.

## Amendment 2026-12-17: image model selector (ADR-226)

`ASSISTANT_IMAGE_MODEL` now chooses the backend. Unset, empty or `sd15` builds this ADR's SD 1.5 backend exactly as before: same class, same worker request, same evidence. `flux2-klein-4b` builds the FLUX.2 [klein] 4B backend of ADR-226 instead. That backend keeps sections 3 and 6 of this ADR (isolation, finite codes, a fail-closed safety checker: this snapshot's checker run as a post-filter, together with the NSFW classifier of BFL's FLUX.2 reference code), but replaces sections 4 and 5 for its own jobs:

- device modes, VRAM and RAM floors, sizes and worker bounds come from a measured envelope;
- there is no CPU fallback;
- a mode that needs CORE off the GPU is refused with `image_exclusive_required` until an exclusive GPU broker exists.

Any other value, with generation on, reports `image_model_invalid`.
