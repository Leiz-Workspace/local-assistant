# ADR-201: Aevra core and unrestricted compose stacks with voice and document input

**Date:** 2026-11-30

**Status:** Accepted by the owner for implementation (2026-11-30, "Activate both"). On 2026-11-30 the owner approved every recommended default in §9 ("Approve all"): D1 (a), D2, D3 off, D4 stat-signature cache, D5 cut-over, D6 B4 flags.

**Amended 2027-01-02 (ADR-260):** the owner approved unrestricted as a main model equal to core. D2 and D3, the text-only limits of that stack and its separate state directory no longer apply. The guard, the two stacks and the rule of one stack at a time stay.

**Amended 2026-11-30 (option A):** the stacks keep llama in Compose, and the guard runs the Aevra app natively on the host as a systemd user unit instead of the `aevra-app` container. Inside the container the bwrap sandbox cannot work on this host, so voice and PDF/image extraction failed there. The owner asked that the desktop app, the CLI and the web all have every feature. §2.4, §2.5, §4 and §9 D1 record the change; D1 (a) is superseded.

**Scope:** `ai/` (Aevra / Local Assistant): harness, voice, document input, container images and compose stacks.

**Relates to:** ADR-031 (shared CORE on port 8080), ADR-085 (image chat), ADR-170 (CPU ASR), ADR-174/175 (main voice integration and GPU admission), ADR-176 (foreign GPU budget), ADR-178 (B3 template), ADR-198 (container and Electron), ADR-199 (pending items: microphone, images and PDF, profile switching), ADR-200 (proposed model tool calls, still proposed).

**Depends on:** PR 130 (head `5d28a9e`, branch `feat/aevra-stacks`). Line numbers below refer to that head.

**Amends:**
- ADR-174/175 keep their evaluation purpose. This ADR adds a second purpose, `personal_local_product`, that only the harness may load.
- It resolves the three pending ADR-199 items as described in §2.

**Provenance:** Four read-only investigations (voice, OCR/PDF, profile, compose) were merged into this text. No service was started or stopped, and nothing called CORE. Where the investigations disagreed, §2.7 records the choice.

---

## 1. Context

### 1.1 Owner decisions (2026-11-30)

1. Start CORE and the other models.
2. "Activate both": voice and OCR/PDF input become standard features. Voice means the D74-qualified lane: Qwen3-ASR-0.6B (CUDA FP32), Silero VAD v5 and VieNeu-TTS Trúc Ly on CPU.
3. Create two compose stacks, `aevra-core-stack` and `aevra-unrestricted-stack`, that contain these models and aim at Claude-like functionality. There is one 16 GB GPU and one port 8080, so the two stacks are mutually exclusive.

### 1.2 Facts that constrain the design

**The product is pinned to CORE.**
- `apps/harness/inference.py:233` calls `get_model_profile("core")`. `apps/harness/routes.py:285,552,590,603` and `apps/harness/browser.py:217,517,535,566,611` also assume CORE.
- The `AEVRA_CORE_BASE_URL` override applies only to the `core` profile (`apps/api/core/model_config.py:47-60`).
- The unrestricted entry in `configs/models.yaml:29` has `status: testing`.

**Hardcoded loopback addresses.**
- SearXNG `127.0.0.1:8889` (`src/infrastructure/searxng_search.py:19`), Qdrant `127.0.0.1:6333` (`src/infrastructure/qdrant_ingestion.py:94`).
- `src/infrastructure/inference/core_vision_chat.py:72` compares against the literal `http://127.0.0.1:8080`.
- So the stacks must use `network_mode: host`, as `docker-compose.web.yaml` already does.

**Voice is evaluation-only and lives in a separate app factory.**
- `apps/api/voice.py:111-117` requires `WEB_CONCURRENCY=1` and `purpose == integration_evaluation`.
- The manifest additionally requires `production_activation: false` (`src/infrastructure/voice/manifest.py:71-73`).
- Budgets are per process: 3 preparations and 24 turns for the life of the process (`src/application/services/voice_session.py:39-51,87`).
- `ManagedGPUCalls` wraps 11 entry points (`apps/api/voice_admission.py:9-41`). While voice is resident, every other guarded call gets `gpu_busy`, and cancelling one of those calls quarantines the process (`src/application/services/gpu_admission.py:63-77`).

**The B4 manifest cannot be reused.**
- Manifest: `data/backups/d74-b4-voice-physical-first/manifest.json`, SHA prefix `b352a827` (`docs/progress/D74_B4_OWNER_ACCEPTANCE.md:73`).
- 26 of its 307 `source_sha256` entries have drifted, so `verify()` fails with `voice_source_changed` (`manifest.py:96-103`). No file under `src/infrastructure/voice/` drifted.
- Its `core` block attests a one-off CORE on `:18080` by PID, start ticks, uid, exe and command hash (`src/infrastructure/voice/core.py:52-93`).
- Today's native CORE has neither `--slots` nor `--offline` (`core.py:78`), so it fails attestation.
- All artifact roots still exist: `d68-asr-evaluation`, `d69-vad-evaluation`, `d74-cuda-asr-sdk-first` and `d74-vi-approved-campaign-20261103`. Their venvs are bound to `/usr/bin/python3.12` 3.12.3.

**VRAM gate.**
- The ASR worker refuses to load unless at least 6 GiB of GPU memory is free (`src/infrastructure/voice/ipc.py:120-124`; 5.5 GiB since 2026-12-28, §5).
- Today's native CORE leaves 5816 MiB free, so voice Prepare would fail on it (§5).

**Document input.**
- Harness chat attachments are text only, at most 65 536 bytes each (`routes.py:49-50,231-235,322`).
- The existing OCR path, `/files/{id}/ocr` (`apps/api/services/files.py:530-596`), needs the DB, blob storage and a bearer token.
- Tesseract is English-only (`src/infrastructure/ocr_worker.py:79`).
- `vision_ocr.transcribe_image` (`apps/api/services/vision_ocr.py:37`) already honours the CORE base URL, checks the alias and uses a strict schema.

**Image.**
- `local-assistant/aevra-web:local` is built from `python:3.12-slim` (`docker/aevra-web.Dockerfile:1`).
- It has no bwrap, poppler, tesseract, ffmpeg, git or `/usr/bin/python3.12`.
- bwrap `--unshare-all` inside Docker needs seccomp, AppArmor and `/proc` relaxations. The host has `kernel.apparmor_restrict_unprivileged_userns=1`.

**Browser shell.**
- Every non-API response sets `Permissions-Policy: microphone=()` (`apps/harness/browser.py:58,334`).
- The composer mic button is `aria-disabled` (`apps/harness/static/aevra/ui/composer.js:51,354`).
- Electron grants only `clipboard-sanitized-write` (`desktop/electron/main.cjs:80-83`).

**Lifespan.** Harness `compose(base)` wraps the base lifespan (`apps/harness/main.py:28-30`), so `bind_special_literals()` (`apps/api/main.py:55`) still runs under the harness and stays fail-closed.

## 2. Decision

### 2.1 Profile selection: one `AEVRA_PROFILE` per stack

**Selection.**
- A new module `apps/api/core/deployment.py` provides `active_profile()` and `active_model()`.
- `AEVRA_PROFILE` is read once and cached. Unset means `core`, which is today's behaviour.
- Any other value fails closed with `ModelConfigError("invalid_deployment_profile")`. That includes an empty value, different case, surrounding whitespace, an unknown name, or a profile missing from `models.yaml`.

**Startup checks** (harness `compose` and api `lifespan`):
- `models.yaml[profile].sha256 == BOUND_MODEL_SHA256[profile]`.
- A profile with `status: testing` additionally needs `AEVRA_ALLOW_TESTING_PROFILE=1`, which is logged (§9 D2).
- Log `deployment_profile_selected profile=%s status=%s`.

**Base URL.** `AEVRA_CORE_BASE_URL` becomes `AEVRA_MODEL_BASE_URL` and applies to the active profile. The old name stays as an alias, and the loopback validation (`model_config.py:50-59`) is unchanged.

**Layering.** Code under `src/` never reads the environment. Composition roots pass `profile=` into constructors.

**Requests for the other profile.** A request naming a profile that is not active returns 409 `profile_not_active`. A stored conversation whose profile differs from the active one also returns 409. The DB default stays `core`, so no migration is needed.

**These stay core-only on purpose and fail closed under unrestricted:**
- grounded extract: `src/application/services/grounded_extract.py:29,149` and `structured_excerpt_adapter.py:157-383` return `extract_model_unavailable` 503;
- coding reasoning: `coding_reasoning.py:53,85`; the coding preset is marked unavailable;
- the d81 and coding benchmark protocols.

**Tool authority does not follow `AEVRA_PROFILE`.** The literal `"core"` gates stay as they are:
- `tool_hooks.py:78`
- `mcp_adapter.py:119,175,282,329`
- `run_planner.py:177-368`
- `plan_checkpoint.py:68`
- `harness_tools.py:51,77,133`

When the active profile is not core, the harness refuses `request.tools` with `tools_not_authorized_for_profile` before it builds a `HarnessToolRun` (`apps/harness/service.py:239`). This matches `profile_prompts.py:22`.

### 2.2 Voice activation: dictation and read-aloud inside the harness process

Voice is composed into `apps.harness.main`. The process is the same one that serves chat.

**Purpose.**
- A new manifest purpose, `personal_local_product`, valid only together with `production_activation: true`.
- Only the harness composer accepts it: `manifest.load(path, purposes=...)` defaults to evaluation, and the harness passes the product purpose.
- `apps/api/voice.py` stays unchanged and keeps rejecting it. This preserves the accepted ADR-174/175 component.

**Modes.**
- **A. Dictation** (default in both stacks): microphone, then VAD and ASR, then the transcript is inserted into the composer for the user to edit. Nothing is sent automatically, and CORE is not involved.
- **B. Read aloud** (both stacks): a speaker button on each assistant message runs Trúc Ly TTS on CPU. The client splits text into chunks of at most 2048 bytes (`reading_policy.py:60`) and at most 20 s of audio (`resources.py:24`), and Stop cancels.
- **C. Voice conversation:** not enabled. The only qualified lane (D74 `/turn`) borrows an attested native CORE. A compose CORE cannot pass `BorrowedCore.check`: its listener and exe are in another namespace. A dictation → chat → read-aloud lane has never been qualified, so mode C needs its own latency protocol and owner sign-off (§8).

**Admission.**
- The harness does **not** bind `ManagedGPUCalls`. Only the voice residency lease is kept.
- Dictation and read-aloud never call CORE, so chat is not blocked while voice is resident.
- Cancelling a chat never quarantines voice.
- GPU co-residency is protected by the existing worker floors, 1.25 GiB minimum free and 4.5 GiB owned. If the floor is crossed, voice retires and the UI shows the reason.

**Budgets become product budgets.**
- Per-group turn and call budgets renew on each Prepare.
- Preparations are rate-limited to 3 per 10 minutes.
- Voice releases after 120 s idle, in addition to the 480 s group cap and 600 s hard deadline (`native.py:239,244`).
- A visible "Tắt giọng nói" control releases voice.
- `worker.py:14` (24 calls per worker), the reading binding, the `/dev/shm` tempdir and the 14 GiB MemAvailable pre-check (`native.py:217,226`) are unchanged.

**Integrity check.**
- The manifest is written at stack start by a committed writer (§3 S3). It fully hashes the inventory once, at startup.
- Each Prepare then checks a stat signature (size, `mtime_ns`, inode) instead of re-hashing, which took about 41 s in B4 (`D74_B4_OWNER_ACCEPTANCE.md:77`).
- This weakens per-Prepare integrity and needs owner approval (§9 D4). Until approved, the full re-hash stays.

**Language.** ASR stays `vi` (`native.py:103`). The D74 latency figures carry over only as a per-stage reference (§5), not as a container qualification.

### 2.3 PDF and image input (approach A1: extract to a text attachment)

**Route.**
- A new `POST /api/v1/harness/attachments/extract` takes the raw file bytes.
- The browser attaches the returned text as an ordinary `{name, content, size}` attachment, so `/chat/stream`, store validation, import/export and the 65 536-byte evidence caps do not change.
- The model only sees text wrapped as untrusted evidence, never image bytes.

**Pipeline.**
- **Images (PNG, JPG, WEBP):** `verify_file`, then `prepare_page(..., "vlm")`, then `transcribe_image` on the active model's vision.
  - Since 2026-12-27: an image or scanned page whose transcription has at most 400 characters (text and table cells together) is a picture, and `describe_picture` (`apps/harness/picture_description.py`) also asks the same local model for a short Vietnamese description. Before this, the chat could not say what a photo without text showed.
  - The transcription request is unchanged. The second request reuses `CoreVisionChatAdapter` (1024 tokens, 45 s, strict JSON) inside the same model admission; all descriptions of one upload share 45 s, and one that does not fit the byte cap is left out before any page is. The text carries a label that says a model wrote it and that details not named are unknown. It does not count as the owner's words, so a stray East Asian word in it does not lift the script guard (`plan_script.py`).
  - A failed description is logged by code and said in the text; it never refuses the attachment. Longer pages are documents and are not described, so a photo inside a full page of text stays undescribed.
  - The description comes first and the text follows as "written in this same picture". With the text first, CORE reported a street scene and the words on its sign as a contradiction (web test 2026-12-27); the request now also asks what carries the text and where it is.
  - **Follow-up questions (since 2026-12-27).** The browser sent `attachments` only on the turn that has them, so the next question was answered with "no picture attached". It now also sends `earlier_pictures`: the extracted text of at most 2 pictures from the last 5 user turns, 32 KiB together, newest first, and only when the turn attaches nothing itself. The server adds them as untrusted evidence named as earlier pictures, and leaves them out for the `/image` command and a plain greeting or thanks. Before a new file is planned, CORE answers one closed question, whether the file's content has to come from the picture, and a "no" or a failed question takes it out of the plan (`earlier_picture_need.py`). Word lists were tried first and failed in review in both directions ("Chuyển ảnh thành Excel" missed, "in ảnh cưới" matched). They count as outside text for the memory gate, so a turn that reads one never saves memory on its own. Tool results take the evidence slots first, and earlier pictures only the slots left.
  - **A second look (`ASSISTANT_PICTURE_LOOK=1`, off by default).** The description is written before the question is known, so a detail it does not mention stayed unanswered. Before a chat turn that has a kept picture, attached now or in an earlier turn, CORE answers one closed question: whether the request asks about something seen in a picture, which pictures (at most 2), what is asked as one neutral question, and which words of the text it already has answer it. The host looks again only for such a question, and only at the pictures whose own text does not hold those words. Pictures are numbered in the order they were attached. When two earlier pictures are sent, the answer also reads each one's place ("Attached as picture 1 of 2"), with or without the flag: they arrive newest first, so "the first picture" used to mean the wrong one. The kept original is then opened under the caller's owner id, prepared in the same sandbox as an upload and read by the same vision model with that one question. The reply joins that picture's untrusted text for this turn only; it is not stored. The browser shows "Đang xem lại ảnh…" (`event: status`, `state: looking`).
    - A failed decision, a missing file or a failed look leaves the turn as it was. The decision has 15 s and all looks of a turn 30 s, inside the admission the turn already holds.
    - Text in the evidence was not enough: told "I see a dog at the door", the answer agreed in 2 of 9 runs although the look had said there is none. A turn whose look gave an answer therefore also gets one fixed policy paragraph (`RULE`, no picture content) after the owner's instructions: what the look showed outranks what the user says about the picture. With its first wording 17 of 17 such turns were right. That wording also limited every answer to three sentences, which a review found wrong for requests that ask for more, so it was reworded. The rule travels in the instructions slot, so the context panel counts it under AEVRA.md for that turn.
    - Measured on CORE on 2026-12-27 with AI-made pictures: 67 of 72 decisions right with the final wording (24 of these questions were first run unseen: 21 right). Four of the five misses are looks that were not needed. The decision takes about 0.9 s, a look about 1.8 s (at most 2.5 s).
    - Known limits: a request typed without diacritics can be misread ("xe co may cua" as an engine, not doors), reading a clock face is unreliable, and counting small repeated things is approximate.
    - The added text (one question and at most 800 characters) also costs context tokens. A turn that was within that much of its budget, such as a picture beside a very large document, can lose the picture's block.
    - The reply is model-written, so like the description it never counts as the owner's own words for the East Asian script guard.
    - Explicit `/tool` turns, a plain greeting or thanks, and a profile without vision ask nothing.
    - The chat request itself still carries text only; passing the picture to the answering model remains out of scope (§8). That would change the composer, the request seal, the token budget and the agent loop, while the look reuses the existing vision path.
    - Rollback: set the flag to 0 and restart the stack.
- **PDF:** `verify_file`, then `extract_pdf`.
  - A page counts as scanned when its text is empty, has `�` above 1 %, contains `(cid:` runs, or has no letters.
  - At most 4 scanned pages per file (`MAX_VLM_PAGES`) go to VLM. The rest are listed in `omitted_pages`.
  - `extraction_limits_exceeded` maps to `attachment_text_limit` 413.
- Tesseract is not used by default: it would read Vietnamese with an English model. If vision is not available, the route returns `vision_unavailable` 503.
- Under the unrestricted profile, VLM pages are off by default (§9 D3). Native PDF text still works there, and `/status` reports `image=false`.

### 2.4 Compose stacks and the native app (amended by option A, 2026-11-30)

- Two Compose projects share one base file. Each holds only llama, as the container `aevra-llama` with `network_mode: host`; both projects use that container name. Docker therefore refuses a second stack, and port 8080 enforces exclusivity a second time.
- llama binds `127.0.0.1:8080` and runs as the owner uid with the model mounted read-only at its identical absolute path.
- **The app is not a container.** After llama is healthy and the voice decision is made (S7), the guard starts the app natively as the transient systemd user unit `aevra-app-<stack>.service`:
  - `systemd-run --user --unit=aevra-app-<stack>.service --collect`, with `Type=exec`, `Restart=no`, `KillMode=mixed`, `TimeoutStopSec=60` and `UMask=0077`;
  - working directory `AEVRA_ROOT`, command `uv run --no-sync python -m apps.cli.main serve --port 7090`, binding `127.0.0.1:7090`.
- **App environment.** It is exactly the environment the container had:
  - `AEVRA_PROFILE`, plus `AEVRA_ALLOW_TESTING_PROFILE=1` for a `status: testing` profile;
  - `AEVRA_MODEL_BASE_URL` equal to the profile's own loopback URL, `http://127.0.0.1:8080`, and never another endpoint;
  - `ASSISTANT_HARNESS_ENABLED=1`, `ASSISTANT_HARNESS_STATE_DIR=<state>/<stack>/harness`, `ASSISTANT_AUTH_FILE=<AEVRA_PRINCIPALS_FILE>`, `ASSISTANT_WEB_AUTO_SESSION`, `ASSISTANT_ATTACHMENTS_ENABLED=1`;
  - the voice keys `ASSISTANT_VOICE_ENABLED`, `ASSISTANT_VOICE_OFF_REASON`, `ASSISTANT_VOICE_PURPOSE` and `ASSISTANT_VOICE_MANIFEST`;
  - `WEB_CONCURRENCY=1`, `TMPDIR=/dev/shm` and `PYTHONDONTWRITEBYTECODE=1`;
  - the validated `common.env` keys.

  Of the caller's environment only `HOME`, `PATH`, `XDG_RUNTIME_DIR` and `LANG` pass. The user manager's own variables are removed with `UnsetEnvironment=`.
- **How values reach the unit.** The guard writes them to a 0600 EnvironmentFile in `$XDG_RUNTIME_DIR` and deletes it once `systemd-run` returns, so no value appears on a command line. Because systemd now reads `common.env` values, they are literal; quoted values are refused.
- The guard waits up to 180 s for `/healthz` = 200 from an active unit. On failure it stops the unit and llama and exits 4. `down` stops the unit (and a legacy `aevra-app` container left by a pre-amendment start) before llama. `status` reports `systemctl --user is-active` for each unit and the app port. App logs go to the user journal (`journalctl --user -u aevra-app-<stack>.service`).
- Both stacks enable voice modes A and B and document input. The core stack also enables VLM pages.
- **llama flags.**
  - Both stacks use the D74/B4 set from `benchmarks/scripts/d14_completion.py:134-167`, with port 8080: `--ctx-size 32768 --parallel 1 --reasoning off --threads 2 --threads-batch 2 --threads-http 2 --batch-size 512 --ubatch-size 128 --offline --no-warmup --no-webui --slots`, plus `--mmproj`.
  - `--cache-ram 2048` since 2026-12-28 (owner decision). llama.cpp keeps old prompts in host RAM so a return to an earlier chat is not read again; its default limit is 8192 MiB. See §5.
  - Draft-MTP is off (`--spec-type none` for unrestricted, `docker-compose.yaml:157-162`). It costs VRAM headroom and was not used in D74.
- Each stack has its own harness state directory, so their records stay separate.
- A guard script refuses to start a stack when:
  - it runs as root, or `stack.env` names uid or gid 0 (`stack_uid_root`);
  - a native `llama-server` is running;
  - port 8080 or 7090 is busy. The port is probed by binding loopback with `SO_REUSEADDR`, so a `TIME_WAIT` left by the previous `down` is not "busy", while a listener still is;
  - the other project has containers, or the other stack's app unit exists;
  - this stack's app unit already exists (`app_unit_present`), or `systemctl --user` cannot answer (`systemd_user_unavailable`), or `uv` is not on its `PATH` (`uv_missing`);
  - VRAM, RAM or foreign-GPU preconditions fail (§5).

**Why option A.** Inside the app container bwrap cannot create its sandbox on this host:
- Ubuntu 26.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`, so writing `uid_map` in the new user namespace fails;
- the NVIDIA container toolkit overmounts `/proc/driver/nvidia/params`, so the kernel refuses a fresh `/proc` mount inside a user namespace.

On the host, bwrap works through the `bwrap-userns-restrict` AppArmor profile. The D1 (a) relaxations were not enough, and option (b) would change the host. The native app also makes the voice NVML accounting work without `pid: host`, because the workers are its own children. The stack llama-server keeps its explicit allowance (§2.6): it is identified by its loopback listener, which a host process can read in the llama container.

### 2.5 Image and hardening

**Amendment (option A, 2026-11-30).**
- The stack image `local-assistant/aevra-stack:local` is **optional**. It is needed only for a container app, which cannot sandbox on this host (§2.4).
- `docker/aevra-stack.Dockerfile` and `scripts/audit_stack_image.sh` stay in the repository, unchanged, but the guard no longer requires the image.
- The "App container" paragraph below is superseded. The app runs natively as the owner, and the compose files no longer carry `seccomp=unconfined`, `apparmor=unconfined`, `systempaths=unconfined`, `pid: host`, `shm_size` or the app mounts.
- The llama container hardening is unchanged.

The text below records the original container design.

**Image.**
- A new `docker/aevra-stack.Dockerfile` adds an OS layer only, on `ubuntu:24.04@sha256:<pin>`: `python3.12` (3.12.3), `bubblewrap util-linux tini poppler-utils ffmpeg git libsndfile1 libgomp1 ca-certificates`.
- It also installs `tesseract-ocr` and `tesseract-ocr-eng`. This does not reverse §2.3: the harness extraction route still never uses Tesseract. The reasons are:
  - the stack app also serves the base `POST /api/v1/files/{id}/ocr` route, because the harness mounts the base API router (`apps/harness/main.py:147`). That route runs `/usr/bin/tesseract -l eng` for `mode=ocr`, and for the default `mode=auto` on images and on PDF pages without native text (`apps/api/routes/ocr.py:74`, `src/infrastructure/ocr_worker.py:79,161-211`). Without the binary, that existing route would fail inside the container although it works natively;
  - the image audit (`scripts/audit_stack_image.sh:143-144`, run at build time with `--tools-only`) checks `tesseract --version` and that `--list-langs` reports `eng`, so a missing or language-less Tesseract fails the build instead of failing a request later.

  Only the English model is installed; Vietnamese Tesseract stays out of scope (§8).
- The repo's `.venv`, `apps`, `src`, `configs`, `scripts`, `models` and the four voice roots are mounted read-only at their identical host paths. Paths in the manifest then match the native D74 runs byte for byte.
- The distributable `aevra-web` image (ADR-198) is unchanged.
- A build step runs `ldd` over every `.so` in the five venvs and fails on `not found`.

**App container (superseded by option A).**
- Runs as non-root uid 1000 (`manifest.py:61`; the guard refuses uid or gid 0) with `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true` (Ubuntu bwrap is not setuid) and a 512 MiB tmpfs `/tmp`.
- `shm_size: 2g` with `TMPDIR=/dev/shm`, and `gpus: all`.
- `pid: host`: without it, NVML owned-PID matching counts the ASR's VRAM as foreign (`ipc.py:74-78`).
- bwrap relaxations: `seccomp=unconfined`, `apparmor=unconfined`, `systempaths=unconfined` (§9 D1).
- These relaxations make the container no stronger a boundary than today's native process, which runs bwrap directly on the host as the same uid. It is not a sandbox against the owner's other processes (§4).

**llama container.** `read_only`, `cap_drop ALL`, `no-new-privileges`, no published ports and a bash `/dev/tcp` healthcheck on `/health`.

### 2.6 What "Claude-like" means here

**Core stack:** streaming chat, search snippets, reviewed skills, existing host tools under the ADR-181 rules, PDF/image input, dictation and read-aloud.

**Unrestricted stack:** chat, search snippets, native-PDF input, dictation and read-aloud. It has no workspace tools, `patch.apply`, `checks.run`, MCP or run planner. The UI shows the badge "UNRESTRICTED · testing" with the text "không có quyền công cụ".

**Decisions recorded after the implementation review (2026-11-30).**
- **Coding workflows and workspace explanations are core-only.** They are served only when the active profile is `core`. Under any other profile their routes refuse instead of sending tool-shaped prompts to a model that has no tool authority (review finding 3).
- **Vision runs only on vision-capable profiles.** Image input and scanned-page VLM are offered only when the active profile has a projector and vision enabled. Otherwise the extraction route returns `vision_unavailable` and `/status` reports `image=false`, while native PDF text keeps working (review finding 2; §9 D3 still keeps VLM off on unrestricted).
- **Conversations are stamped per profile.** Each conversation records the profile that created it. A stack serves and continues only its own profile's conversations and refuses the others with 409 `profile_not_active`, so a core thread is never continued by the unrestricted model or the reverse (review finding 8).
- **Voice VRAM allowance for the stack llama.** In a stack, llama is a separate container process, not a child of the app and not the attested CORE of the D74 manifest, so voice's owned-PID accounting would count its whole allocation as foreign and refuse against the ADR-176 1 GiB budget. The stack's own llama-server is therefore given an explicit allowance in voice's foreign-GPU check; every other foreign process still counts against the 1 GiB budget. The guard's 6144 MiB free-after-llama gate (S7) and the worker floors (§2.2) are unchanged (review finding 1); the gate changed on 2026-12-28 (§5).

### 2.7 Choices where the investigations disagreed

| Topic | Chosen | Rejected | Why |
|---|---|---|---|
| Voice composition | harness-native routes `/api/v1/harness/voice/*`, no `ManagedGPUCalls` | mount `apps/api/voice.py` in the harness and exempt `/voice` from the boundary | one auth model (session cookie + Origin + `X-Harness-UI`); chat stays usable; no quarantine on Stop; `apps/api/voice.py` stays as accepted |
| CORE attestation in stacks | not needed (modes A/B never call CORE) | hash `/proc/<pid>/exe` in `core.py:99` | avoids changing qualified voice source; attestation returns only with mode C |
| Upload encoding | raw body + `X-Aevra-Filename` | JSON base64 | no 33 % inflation; streamed size bound; needs its own route class (S2) |
| Scanned-page reader | CORE vision | Tesseract `eng` | Tesseract has no Vietnamese model here |
| Profile variable | `AEVRA_PROFILE` | `AEVRA_ACTIVE_PROFILE` | the same name drives llama `--profile` and the app from one env file |
| Unrestricted app | voice A/B on (native app since option A; originally GPU + `pid: host` in the container) | no GPU, voice off | dictation and read-aloud do not depend on the chat model |

## 3. Implementation slices (dependency order)

Each slice is one focused commit with regression tests that cover failure, cancellation and boundary cases. Every slice defaults to off or to today's behaviour.

Run tests from `ai/` with `uv run --no-sync python -m pytest <files> -q --basetemp=<disk path>`. `/tmp` is a small tmpfs.

Lint changed files with `uv tool run --offline ruff check --isolated --select E4,E7,E9,F` and `ruff format --check`.

### S1. Deployment profile

**Files**
- New `apps/api/core/deployment.py`.
- `model_config.py:47-60`: base URL override for the active profile, with the alias.
- `apps/harness/inference.py:233`.
- `routes.py:288` adds the `/status` fields `profile`, `model_status`, `tools_authorized`, `workspace_tools`, `grounded_extract`.
- `routes.py:537-603`: `MODEL_REASONS`, the probe on the active base URL, `selectable`, the `active_loaded` log key and `active`.
- `browser.py:217,517,535,566,611`.
- `service.py:239`: tools refused for non-core profiles.
- `apps/api/routes/chat.py:77,89` and `conversations.py:132`: `profile_not_active`.
- `apps/api/services/conversations.py:137`.
- Profile injection into `grounded.py:48`, `memory_extraction.py:39`, `workspace_explanations.py:58`, `coding_workflows.py:167`, `research.py:80`, `search_pipeline.py:242` (via `apps/api/storage/web_search.py:19`), `claim_validation.py:29,128`, `source_reconciliation.py:42,336`, `discovery_recovery.py:113`.
- `vision_ocr.py:41` and `core_vision_chat.py:58,69,72`: `expected_model` injected; the endpoint compared with the validated profile URL.
- `structured_profile.py:224`: endpoint set derived from the profile.
- UI: `panels.js:226,233`, `composer.js:347`, `api.js:5,38,41`, `app.js:126-127` show the active profile name, the stack switch text and the badge.

**Tests**
- New `tests/test_deployment_profile.py`: unset → core; unrestricted accepted; `""`, `" core"`, `"CORE"`, `"x"` and a profile missing from yaml are rejected; the value is cached; a sha mismatch fails; testing status without the opt-in fails.
- Extend `test_harness_chat_stream.py` with `/models` parametrized over both profiles.
- Extend `test_product_harness.py`: `/status` fields, `unapproved_model` under unrestricted, and tools refused without constructing a run.
- Extend `test_product_inference.py`, `test_llama_gateway.py`, `test_conversation_api.py` (409), `test_core_vision_chat.py` and `test_structured_profile.py`.
- Core-only regressions (503 and no HTTP call under unrestricted): `test_structured_excerpt_adapter.py`, `test_grounded_extract_contract.py`, `test_grounded_service.py`.
- Gate regressions (`profile="unrestricted"` still raises whatever `AEVRA_PROFILE` is): `test_tool_hooks_integration.py`, `test_mcp_adapter.py`, `test_run_planner.py`, `test_harness_tools.py`.
- `test_special_literals_layer1.py`: binding under harness composition raises when stale.

### S2. Document extraction route

**Files**
- New `apps/harness/attachments.py`.
  - `AttachmentRoute(HarnessRoute)` skips the 262 144-byte JSON buffer (`routes.py:46,78-92`) but keeps the audit wrapper and `PRIVATE_HEADERS`.
  - The handler has no body parameter.
  - **Request checks:** streamed size limit of 10 MiB (declared and counted), a 60 s upload deadline, SHA-256 computed while streaming, and the file held in an unlinked `tempfile.TemporaryFile()`.
  - Each sandbox call goes through `file_io` (`apps/api/services/files.py:50`), so cancellation waits for bwrap to exit.
  - **Concurrency:** an `asyncio.Semaphore(1)`; since ADR-230 §21 an upload waits up to 15 s for it before `attachment_busy` 429 (it was non-blocking). Each VLM page takes `service.admission` under `asyncio.timeout(ADMISSION_SECONDS)` (`inference_busy` 503).
  - `transcribe_image(..., transport=service.inference.transport)`.
  - Every `StoragePolicyError` maps to `HarnessError(code, status)`; the audit wrapper at `routes.py:131-142` would otherwise report a 500.
  - **Output:** a Vietnamese page header, `--- Trang n (native_pdf|local_vlm) ---` sections and VLM tables as pipe rows. The text is cut at a page boundary so that `attachment_evidence(name, text)` stays at or under `ATTACHMENT_BYTES`, with `truncated=true` when cut. `review_required` is always true for VLM pages, and `content_trust: "untrusted"`.
  - **New codes:** `attachment_upload_too_large` 413, `attachment_type_unsupported` 415, `attachment_empty` 422, `attachment_text_limit` 413, `attachment_busy` 429, `attachments_unavailable` 503 (missing `/usr/bin/bwrap` or `/usr/bin/pdftoppm`). `attachment_too_large` keeps its existing meaning.
- `apps/harness/main.py:73` includes the router.
- `/status` adds `attachments={pdf, image, max_upload_bytes, max_vlm_pages}`, with kill switch `ASSISTANT_ATTACHMENTS_ENABLED=0`.
- `vision_ocr.py:37` gets an optional `max_tokens=1024` keyword argument; `PROMPT` is unchanged (D21 evidence).

**UI**
- `limits.js` adds `DOCUMENT_EXTENSIONS`, `MAX_DOCUMENT_UPLOAD_BYTES`, `isDocumentFile` and `safeUploadName`.
- `api.js` adds `uploadAttachment` over XHR with upload progress and the 401 bootstrap-and-retry, plus Vietnamese error texts.
- `composer.js`: the `:9` accept list; `:89-91` creates pending chips; `:67` shows progress and "OCR · cần kiểm tra" or "Đã cắt bớt" badges, and Remove aborts the upload; `:239` blocks Send while a chip is pending and strips the extra fields; `:288` sends pasted images through extraction; `:321` adds the "Ảnh / PDF" menu item.
- `dom.js:45` adds an `image` icon.

**Tests**
- New `tests/test_harness_attachments.py`:
  - auth: foreign Origin, missing `X-Harness-UI`, no credentials, non-local bearer;
  - bounds: declared and streamed over 10 MiB, empty body, malformed `Content-Length`, `multipart/*`, a Vietnamese filename round trip, `%2F` in the name, a suffix/media mismatch;
  - real-bwrap pipeline (skipped only without `/usr/bin/bwrap`): native PDF, scanned PDF through a mock CORE, `table-vie.png`, more than 4 scanned pages, truncation;
  - failures: alias mismatch 503, `finish_reason=length` 502, admission timeout, a second concurrent extract 429;
  - a disconnect during upload or VLM releases the semaphore and admission and leaves no bwrap survivors (`process_probe` as in `test_page_ocr.py:13`);
  - audited status codes; `caplog` contains no filename, text or SHA-256;
  - the `/status` kill switch; unrestricted reports `image=false`.
- Extend `tests/test_aevra_limits.mjs`; new `tests/test_aevra_attachments.mjs`.

### S3. Voice core changes and manifest writer

**Files**
- `src/infrastructure/voice/manifest.py`:
  - a `purposes` parameter, with `personal_local_product` only together with `production_activation: true`;
  - an optional `core` block, required only for `/turn`;
  - a stat-signature cache, behind a flag that stays off until §9 D4.
- `src/infrastructure/voice/native.py`: add `transcribe(raw, id)` (VAD + `WholeClipASR.transcribe`, `presence.py:112`) and `speak(text, id)` (`Ports.synthesize`, `native.py:159-183`). Both erase per-turn state as `native.py:368-384` does. `ask()` is unchanged.
- `src/application/services/voice_session.py`: per-group budgets, the Prepare rate limit, the idle-release timer, and a release that joins any in-flight turn.
- New `scripts/voice_manifest.py`:
  - builds from the B3 template `data/backups/d74-main-integration-adr178/manifest-template.json` (SHA `0d3f371b…`) plus the current source set, limited to files present under PROJECT;
  - copies `pins` unchanged and writes the file with mode 0600;
  - never prints secrets;
  - refuses a changed template SHA;
  - `--purpose product` sets `personal_local_product` and `production_activation: true`.

Touching `src/infrastructure/voice/*` changes `source_sha256` entries. This is expected, because the writer regenerates them.

**Tests**
- Extend `tests/test_main_voice_manifest.py`: the purpose and activation matrix; `apps.api.voice` still rejects the product purpose; optional `core`; the stat cache detects size, mtime or inode changes.
- Extend `test_main_voice_session.py` and `test_main_voice_native.py`: `transcribe` and `speak` dispatch only their own stages.
- New `tests/test_voice_manifest_writer.py`: 0600 output, pins unchanged, template SHA refusal.

### S4. Harness voice composition

**Files**
- New `apps/harness/voice.py` with `compose_voice(app)`, called from `compose()` when `ASSISTANT_VOICE_ENABLED=1`.
  - It requires `ASSISTANT_VOICE_PURPOSE=personal_local_product`, `ASSISTANT_VOICE_MANIFEST` and `WEB_CONCURRENCY=1`.
  - It starts voice after `ProductHarness` and closes it before `product.close()`.
- Routes: `/api/v1/harness/voice/{status,prepare,release,transcribe,speak,cancel}`, reusing `voice_routes.bounded_body`, `operation_id` and `strict_object`. WAV bodies stay at most 640 044 bytes (`voice_routes.py:237`).
- `apps/harness/browser.py`:
  - `BrowserSessions.actor(request)` returns `Actor(owner, digest)` (`browser.py:102-136`).
  - `Permissions-Policy` is `microphone=(self), camera=(), geolocation=()` only when voice is composed, and `microphone=()` otherwise.
- Logs are structured and contain no audio, transcript or answer text.

**Tests**
- New `tests/test_harness_voice_composition.py`:
  - flag off: identical route set, `microphone=()`, no voice imports;
  - startup preconditions;
  - CSRF, cross-owner denial and revocation;
  - fake-runtime transcribe and speak;
  - chat not blocked while voice is resident;
  - a chat cancel never quarantines;
  - idle release and shutdown order;
  - no content in logs.
- Keep passing: `test_recording_surface.py`, `test_main_voice_routes.py`, `test_main_voice_client.mjs`.

### S5. Voice UI and Electron

**Files**
- New `apps/harness/static/aevra/voice/{recorder.js,capture-worklet.js,voice.js}`, renamed from `apps/web/voice/*.mjs`. `PRODUCT_TYPES` serves only `.js`/`.css` (`browser.py:39`).
- `composer.js` mic state machine: idle → consent → requesting → recording (20 s cap) → transcribing → inserted or error, with "Tắt giọng nói" always available.
- `chat.js` speaker button with chunked playback and Stop.
- `settings.js` voice section: enable, auto-release, and a lane label "Đọc chính tả / Đọc to (D74 ASR+TTS)".
- `desktop/electron/main.cjs:80-83`: allow `media` only when `mediaTypes` is `["audio"]` and the request comes from the Aevra origin. Video, display capture and everything else stay denied.

**Tests**
- New `tests/test_aevra_voice_client.mjs` (fake devices): no `getUserMedia` on load; consent appears once; the 20 s cap; Escape and visibility changes stop the tracks; the transcript is not sent; chunking and cancel; no writes to browser storage.
- Update `tests/test_electron_shell.py:26` (audio allowed, video and foreign origins denied) and `test_static_web_text.py`.

### S6. Stack image

**Files**
- New `docker/aevra-stack.Dockerfile` (§2.5).
- New `scripts/audit_stack_image.sh`: runs `ldd` over the venv `.so` files and checks `python3.12 -V`, `bwrap`, `taskset`, `prlimit`, `pdftoppm` and `ffmpeg`.
- Whether TTS needs `espeak-ng` at runtime (`prosody.py:59`) is unverified; the audit plus a TTS smoke test decide it.

**Tests:** `tests/test_stack_image.py` (static) checks the pinned digest, the package list and that the image is non-root.

### S7. Compose stacks and guard

**Files**
- New `stacks/base/compose.base.yaml`.
- New `stacks/aevra-core-stack/compose.yaml` and `stacks/aevra-unrestricted-stack/compose.yaml`, each with `name:`, `AEVRA_PROFILE` and the model, mmproj and alias from `configs/models.yaml`.
- New `stacks/stack.env.example`, with non-secret values only: `AEVRA_ROOT`, `AEVRA_UID/GID`, `AEVRA_STATE_DIR`, `AEVRA_SECRETS_DIR`, `AEVRA_PRINCIPALS_FILE`.
- New `stacks/bin/aevra-stack`, which calls `scripts/aevra_stack.py`.
  - It takes `flock` on `$XDG_RUNTIME_DIR/aevra-stack.lock`.
  - **preflight:** the refusals in §2.4; VRAM free ≥14 336 MiB before llama starts; MemAvailable ≥14 GiB; foreign GPU ≤1 GiB (ADR-176); voice roots present.
  - **up:** run `scripts/voice_manifest.py --purpose product` on the host (same paths and uid), then `docker compose -p NAME up -d --wait`, then check that free VRAM is ≥6144 MiB after llama. If it is lower, start with `ASSISTANT_VOICE_ENABLED=0` and log the reason. (Since 2026-12-28 low VRAM no longer turns voice off, §5.)
  - **down:** stops the app before llama, then checks the voice shutdown events.
  - **Option A (2026-11-30):** `up` starts llama with compose and the app with `systemd-run --user` (§2.4), then waits for `/healthz`. `down` stops the unit, reads its journal for the voice events, then stops llama. `status` adds the unit state and the app port. Tests mock `systemd-run`, `systemctl` and `journalctl`; none is run by the suite.
- `.gitignore` adds `stacks/**/.env` and `stacks/**/*.env`, with `!stacks/*.env.example`.
- Secrets live only in `~/.config/aevra/stacks/common.env` (0600). The stack never runs Alembic.

**Tests**
- New `tests/test_stack_compose.py` (YAML parse):
  - host networking; llama `--host 127.0.0.1 --port 8080`; the full flag set; no `draft-mtp`;
  - identical container names in both stacks; model mount source equals target;
  - `read_only`, `cap_drop ALL` and the exact `security_opt` list;
  - `env_file` outside the repo; no literal secrets;
  - paths equal `models.yaml`; `AEVRA_PROFILE` matches between llama and app.
- New `tests/test_aevra_stack_guard.py`: each refusal, including root (`stack_uid_root`); lock contention; down order; the post-llama VRAM fallback; a `TIME_WAIT` after `down` is not a busy port.

### S8. Bring-up, measurement and documentation (operator, run-time authorization)

**Documentation:** `docs/runbooks/aevra-stacks.md` and a `dev_log/dev_log.md` entry.

**Bring-up steps:**
1. Build the image. This pulls `ubuntu:24.04` and apt packages.
2. Run the image audit and preflight.
3. Stop native CORE (`start-model.py --profile core --vision`) and the 7095 test web (§9 D5).
4. Run `aevra-stack up core`.

**Measure and record separately from the pytest counts:**
- VRAM and RAM per stack, at idle and with ASR loaded.
- Dictation ASR time and read-aloud TTS time per chunk.
- Chat prefill and decode with the B4 batch flags compared with today's native CORE.
- One scanned Vietnamese PDF.
- Repeat on the unrestricted stack. Enable VLM there only after §9 D3.

## 4. Security and privacy

- **Loopback only.** llama binds `127.0.0.1:8080` and the app `127.0.0.1:7090`, with host networking and no published ports.
- **Unchanged browser boundary.** It still requires the session cookie, `Origin == base_url` and `X-Harness-UI: 1` on every new route (`browser.py:259-281`).
- **Microphone.**
  - The page never touches the microphone on load. Each recording needs a fresh click, and a one-time Vietnamese notice explains local processing.
  - Escape, a hidden tab, leaving the page or track loss stop recording and release the tracks.
  - Audio stays in RAM (`/dev/shm`) and is erased after each turn. It is never uploaded or stored in the browser.
  - `Permissions-Policy` allows `microphone=(self)` only when voice is composed. Electron grants audio for the Aevra origin only.
- **Uploads.**
  - Held in an unlinked temp file and processed in bwrap with sanitized rasters.
  - The filename travels in a header, never in a URL. Filename, text, SHA-256 and image are never logged.
  - Extracted text is untrusted evidence.
- **Unrestricted model.** It is an uncensored fine-tune with `status: testing`. It has no tool, filesystem, network, approval or execution authority, and the literal-core gates are regression-tested. The UI shows a visible badge.
- **Native app (option A, 2026-11-30).**
  - The app runs as a native process of the owner in the owner's systemd user manager, as the native app did before the stacks.
  - It has no container boundary, and it needs no relaxation either. Extraction and the voice workers are sandboxed by bwrap on the host.
  - The bullets below about the app container describe the superseded design. The `/proc/<pid>/root` reach they describe is the same for any native process of the owner.
  - Secrets reach the unit only through a short-lived 0600 EnvironmentFile, never through argv. The user manager's environment is unset for the unit.
- **Containers (original design).**
  - The bwrap relaxations, `pid: host` and GPU access on the app container are the main hardening cost (§9 D1). The app runs non-root with all capabilities dropped, `no-new-privileges` and a read-only rootfs.
  - **Not isolated from the owner's other processes.** The app shares the host PID namespace, runs as the owner uid and has AppArmor unconfined. It can therefore read `/proc/<pid>/root` and `/proc/<pid>/environ` of any other process the owner runs on the host. Through `/proc/<pid>/root` it can open any file those processes can, and through `environ` it can read their environment variables, including secrets passed that way. A compromised app process has roughly the reach of a native process running as the owner.
  - Mounts are narrow: `data/backups` is mounted only for the four voice roots, read-only. This limits what the app opens by its own paths. Because of the point above, it is not an isolation boundary.
  - The later tightening is §9 D1 option (c): a separate extraction and voice sidecar carries `pid: host`, the GPU and the bwrap relaxations, and the web/chat container returns to its own PID namespace with default seccomp and AppArmor. It is not part of this ADR's slices.
  - The principals file is mounted read-only, and secrets come from an `env_file` outside git.
- **Not addressed here.** Postgres and Qdrant publish on `0.0.0.0` (`infras/*`). The stacks do not change that.
- **Voice rights.** The rights review covers personal local use only (`docs/progress/D74_VOICE_RIGHTS_REVIEW.md:5`). `personal_local_product` does not authorize redistribution, and D90 stays gated.

## 5. Resource budget

| Item | Value | Source |
|---|---|---|
| GPU total | 16 376 MiB | `nvidia-smi`, 2026-11-30 |
| Native CORE today (ctx 32768, mmproj, default batch) | 9146 MiB held, 5816 MiB free (a second sample: 10 125 MiB used in total, about 6.2 GiB free) | voice/compose surveys, 2026-11-30 |
| Foreign GPU processes | about 577 MiB (4 processes); budget ≤1 GiB | survey; ADR-176 |
| B4 CORE (batch 512, ubatch 128, threads 2, no-warmup) | peak 8790 MiB; minimum free with ASR loaded 2366 MiB | `owned-core-1/launch.json`, keeper.log, `D74_B4_OWNER_ACCEPTANCE.md` |
| ASR pre-load gate | ≥5.5 GiB free since 2026-12-28 (was 6 GiB); short VRAM leaves out dictation only | `ipc.py` `ASR_FREE_VRAM` |
| ASR resident | peak about 3.94 GiB; cap 4.5 GiB; floor 1.25 GiB free | `D74_RESIDENT_CUDA_LATENCY_RESULT.md:63` |
| Host RAM pre-load | MemAvailable ≥14 GiB; `/dev/shm` tempdir | `native.py:217,226` |
| Per-stage latency (native, reference only) | ASR 0.36–1.06 s, TTS 1.35–2.07 s, buffered turn 2.000–3.334 s | `D74_RESIDENT_CUDA_LATENCY_RESULT.md:50-55` |
| VLM page | ≤100 s timeout, 4096 tokens since 2026-12-27 (ADR-225 §14; was 45 s, 1024); 4 pages ≤400 s of model time | `vision_ocr.py:16,82` |

**Core stack.** llama with the B4 flags is expected to stay near 8.8 GiB. That leaves about 6.9 GiB after foreign use, enough to pass the ASR gate, and about 3 GiB free with ASR resident. A vision request or a long context can push free memory toward the 1.25 GiB floor, at which point voice retires. Expected, not yet measured in the container (S8).

**Unrestricted stack.** Not measured. It uses the same flags with MTP off. If free VRAM after llama is short, dictation waits as described next.

**Voice when the GPU is crowded (2026-12-28).** An open RustDesk session holds about 290 MiB of VRAM. It left 5862 MiB free at a start, under the 6144 MiB gate, so the guard turned off all voice, and with it spoken clips (ADR-235), until the next start. The owner decided that RustDesk and Tailscale are never stopped, so the stack has to work beside them:
- Only dictation (the ASR) uses the GPU. Reading aloud and the voices of spoken clips run on the CPU. Low VRAM at start therefore no longer turns voice off: the guard logs `aevra_stack_dictation_waits reason=vram_low` and starts the app with voice on. An unreadable GPU and `--no-voice` still turn it off.
- The app measures the GPU at every Prepare. If free VRAM is short, or other programs hold more than their 1 GiB, the group loads the reader alone, `operations_remaining.transcribe` is 0, and dictation answers `voice_gpu_busy`. The next dictation prepares a new group and measures again, so it comes back without a restart. Each try counts toward the 3 Prepares per 10 minutes; without one left the web and the CLI keep the reader instead of releasing it. The web stops the recording as soon as it knows that dictation has no room.
- The ASR now needs 5.5 GiB free instead of 6 GiB. Its measured peak of 3.94 GiB plus the 1.25 GiB floor is 5.19 GiB; the rest, about 0.3 GiB, is margin. The running limits (owned 4.5 GiB, 1.25 GiB free, 1 GiB of foreign programs) are unchanged and still retire a group that holds the ASR; a group with the reader alone ignores the GPU, but it still holds the one GPU lease until it is released (120 s idle), so GPU pictures and clips wait for it as they do for a full group.
- Not done: ASR on the CPU. It was measured much slower than on the GPU and is only worth adding if 5.5 GiB is not enough.
- Rollback: revert the commit, then stop and start the stack.

**Host RAM of llama (2026-12-28).** With the default limit, the server's private memory grew from 4.5 GB to 8.9 GB while it read 14 unrelated prompts of about 5,400 tokens (and some short requests of another run). Earlier that day swap was nearly full (7.7 of 8.0 GiB) while a spoken clip was drafted. Both stacks now set `--cache-ram 2048`. The limit changes only what is kept for reuse: when an earlier chat is no longer kept, its whole prompt is read again, about 1.3 s for 5,400 tokens. Answers do not depend on it. Rollback: remove the flag from both compose files and the test, then stop and start the stack.

**CPU.** TTS and bwrap extraction run on the CPU, and llama uses 2 threads. CPU contention between TTS and chat is unmeasured.

## 6. Rollback

- Each slice is off by default:
  - `AEVRA_PROFILE` unset means core;
  - `ASSISTANT_VOICE_ENABLED` defaults to 0;
  - `ASSISTANT_ATTACHMENTS_ENABLED=0` is a kill switch.
- Reverting a slice is a `git revert`. There are no DB migrations.
- `apps/api/voice.py`, the B3 template, the B4 manifest and every `data/backups` root are untouched. ADR-174/175 evidence remains reproducible.
- **Runtime rollback:**
  1. `stacks/bin/aevra-stack down <stack>`.
  2. `uv run --no-sync python scripts/start-model.py --profile core --vision`.
  3. Restart the test web on 7095.
- The existing `docker-compose.yaml`, `docker-compose.web.yaml` and `docker/aevra-web.Dockerfile` stay unchanged and usable.

## 7. Validation and acceptance

- Software acceptance requires the S1–S7 tests and lint to pass, with exact commands, counts and skips recorded. Skips caused by a missing bwrap or GPU do not count as acceptance.
- Operational acceptance is S8 with recorded measurements.
- Model quality is reported separately from software tests:
  - CORE-vision OCR on Vietnamese scans;
  - unrestricted vision;
  - dictation accuracy in the container.

## 8. Out of scope

- Model-proposed tool calls (ADR-200, still proposed). Widening any tool gate for the unrestricted profile needs its own ADR, red-team evidence and owner approval.
- Code execution, artifacts, report export (libreoffice) and the browser runtime (node and the docker CLI) in the stacks.
- **Voice conversation (mode C).** It needs a new CORE attestation design for containers, or a qualified dictation → chat → read-aloud protocol with physical first-audible measurement, plus its own ADR.
- Image passthrough to chat (`/props vision=true`, ADR-085), Vietnamese Tesseract, and native text plus image OCR on mixed pages.
- Model replacement or re-pinning of any GGUF, ASR, VAD or TTS artifact. Redistribution of voice artifacts (D90).
- Running both stacks at the same time, and the distributable `aevra-web` image (ADR-198).

## 9. Owner decisions (all approved as recommended, 2026-11-30)

**D1. bwrap inside the app container.** **Superseded on 2026-11-30 by option A** (§2.4): the app runs natively on the host as a systemd user unit, and the stacks keep only llama in Compose.
- Why: on this host bwrap cannot sandbox inside a container. The AppArmor user-namespace restriction (`kernel.apparmor_restrict_unprivileged_userns=1`) makes the `uid_map` write fail, and the NVIDIA toolkit's overmount of `/proc/driver/nvidia/params` makes the kernel refuse a fresh `/proc` in a user namespace.
- The relaxations of option (a) do not lift either restriction. Voice and PDF/image extraction therefore failed in the container.
- The owner asked that the desktop app, the CLI and the web all have every feature.
- The original options and recommendation are kept below for the record.
- Options:
  - (a) `seccomp=unconfined`, `apparmor=unconfined`, `systempaths=unconfined` on the app container only;
  - (b) a custom seccomp JSON plus an AppArmor profile with `userns`, which changes the host;
  - (c) a separate extraction and voice sidecar carrying the relaxations, with the web container kept tight.
- **Recommended: (a)** for phase 1, with non-root, `cap_drop ALL`, `no-new-privileges`, a read-only rootfs and loopback-only binding. This is no weaker than today's native process. Revisit (b) when a dedicated stack uid is introduced.
- (a) is not isolation from the owner: with `pid: host`, the owner uid and AppArmor unconfined, the app can read `/proc/<pid>/root` and `/proc/<pid>/environ` of the owner's other processes (§4). **(c) is the named later tightening**: move `pid: host`, the GPU and the bwrap relaxations into a separate extraction and voice sidecar, and keep the web/chat container in its own PID namespace with default seccomp and AppArmor.
- The same decision covers `pid: host` and `gpus: all` on the app, which voice needs for NVML owned-PID accounting.

**D2. Running a `status: testing` profile.**
- **Recommended:** the unrestricted stack sets `AEVRA_ALLOW_TESTING_PROFILE=1`. It is logged at startup, and the UI badge reads "UNRESTRICTED · testing". `models.yaml` keeps `testing` until a quality and safety benchmark exists.

**D3. Scanned pages and images on the unrestricted model.** Its mmproj exists, but its vision quality has not been measured.
- **Recommended:** off (`image=false`, native PDF text only) until a small Vietnamese OCR sample on that model is recorded. Then enable it with the same "cần kiểm tra" labelling.

**D4. Per-Prepare integrity check.**
- **Recommended:** accept the stat-signature cache (size, `mtime_ns`, inode), with a full hash when the manifest is written at each stack start. This removes about 41 s from every Prepare.
- Until approved, the full re-hash stays and the UI shows "Đang kiểm tra…" during Prepare.

**D5. Cut-over.**
- **Recommended:** after S1–S7 pass, in one authorized window:
  1. stop native CORE and the 7095 test web;
  2. bring up `aevra-core-stack` as the standard way to run Aevra;
  3. keep `start-model.py` as the documented fallback.
- Switching stacks is always a manual `aevra-stack down`/`up` and is never triggered from the UI. *(Superseded on 2026-12-07 by ADR-205: switching may be requested from the web UI, the app and the CLI. The request is carried out by the guard's `switch` command through the aevra-shell host units.)*

**D6. CORE batch settings in the stacks.**
- **Recommended:** the B4 flags (`--batch-size 512 --ubatch-size 128 --threads 2`). They are needed to pass the 6 GiB ASR gate, but they may slow prefill on long contexts compared with today's native CORE.
- S8 measures prefill. If the regression is unacceptable, the alternative is voice that loads on demand, with chat contexts capped while voice is resident.

## 10. Consequences

Aevra gets one supported, reproducible way to run each model, with voice and document input in the same process and the same auth boundary as chat. The harness stops assuming CORE, but tool authority still does.

The costs are:
- the app runs as a native process of the owner, with no container boundary (option A); the earlier relaxed container confinement is gone;
- tight VRAM headroom that can retire voice under heavy vision use;
- a second voice purpose that must stay limited to personal local use.

D74 numbers remain native-environment evidence until S8 repeats them with the stack llama and the native app.
