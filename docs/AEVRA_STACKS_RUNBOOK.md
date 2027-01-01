# Aevra stacks runbook

**Design:** ADR-201 (sections 2.4, 2.5, 5, 6 and 9), amended by option A on 2026-11-30. **Slice:** S7. **Audience:** the operator running Aevra on the Home Server.

Aevra runs as one of two stacks. Only one can run at a time: there is one 16 GB GPU and one port 8080.

| Stack | Model (`configs/models.yaml`) | Tools | Document input | Voice |
|---|---|---|---|---|
| `aevra-core-stack` | `qwen3.5-9b-core` | existing core tool gates (ADR-181) | native PDF text, plus scanned pages and images through CORE vision | dictation and read-aloud |
| `aevra-unrestricted-stack` | `qwen3.5-9b-unrestricted` | the same as core (ADR-260) | the same as core | dictation and read-aloud |

Both are main models: they have the same powers and share chats, files, memory and unfinished answers (ADR-260). Switch whenever you like; only the model that answers changes. Data that an older version left in `<AEVRA_STATE_DIR>/aevra-unrestricted-stack/harness*` is no longer read: while the app is stopped, copy what you want to keep into the core directory and delete the rest.

Each stack has two parts:
- **llama** runs in Compose as the container `aevra-llama` (same name in both stacks): llama.cpp at commit 5c8854fd8 on `127.0.0.1:8080` with the B4 flags (D6) and the projector. It uses host networking, so no port is published.
- **The Aevra app** runs **natively on the host** as the transient systemd user unit `aevra-app-<stack>.service` (`aevra-app-core.service` or `aevra-app-unrestricted.service`) on `127.0.0.1:7090`. It runs `uv run --no-sync python -m apps.cli.main serve --port 7090` from the checkout.

**Why the app is not a container (option A).** Inside a container the bwrap sandbox cannot work on this host:
- the host sets `kernel.apparmor_restrict_unprivileged_userns=1`, so writing `uid_map` in a new user namespace fails;
- the NVIDIA container toolkit overmounts `/proc/driver/nvidia/params`, so the kernel refuses a fresh `/proc` mount in a user namespace.

On the host, bwrap works through the `bwrap-userns-restrict` AppArmor profile. A container app therefore lost voice (VAD/ASR/TTS workers) and PDF/image extraction. Running the app natively gives the web, the desktop app (Electron, `AEVRA_WEB_URL`, default `http://127.0.0.1:7090`) and the CLI (`--url`, default `http://127.0.0.1:7090`) every feature.

Never start, stop or switch a stack with plain `docker compose` or `systemctl`. Always use the guard, `stacks/bin/aevra-stack`, which does the following:
- holds a lock;
- runs the preflight;
- writes the voice manifest;
- starts llama before the app;
- reads free VRAM and says whether dictation has to wait for it;
- starts the app unit with a clean environment and waits for `/healthz`;
- stops the app before llama.

## 1. Files

| File | In git | Purpose |
|---|---|---|
| `stacks/base/compose.base.yaml` | yes | shared `llama` service template (hardening, healthcheck) |
| `stacks/aevra-core-stack/compose.yaml`, `stacks/aevra-unrestricted-stack/compose.yaml` | yes | one project each: model, projector, alias; `--ctx-size` comes from the guard (section 15) |
| `stacks/stack.env.example` | yes | template for the guard's non-secret values |
| `stacks/common.env.example` | yes | template for optional app secrets, switches and settings |
| `stacks/bin/aevra-stack`, `scripts/aevra_stack.py` | yes | the guard |
| `~/.config/aevra/stacks/stack.env` | **no** | owner paths, uid and gid (non-secret), mode 0600 |
| `<AEVRA_SECRETS_DIR>/common.env` | **no** | app secrets, switches and settings, mode 0600, outside the repo |
| `<AEVRA_STATE_DIR>/<stack>/harness/` | **no** | chat history (`ASSISTANT_HARNESS_STATE_DIR`); both stacks use the one of `aevra-core-stack` (ADR-260), and so they do for the four rows below |
| `<AEVRA_STATE_DIR>/<stack>/harness-pages/` | **no** | private text read from the scanned pages and pictures of kept files, the transcripts of recordings (ADR-257) and the notes on long files (ADR-256), mode 0700, made by the app beside `harness/`. Back it up, move it or erase it together with `harness/`. Deleted while the app is stopped, pages and notes are read again, but **the transcripts are lost for good**: the sound is not kept. After a rollback it stays on disk and the older code never cleans it |
| `<AEVRA_STATE_DIR>/<stack>/harness-turns/` | **no** | answers that are still being written (ADR-259, section 8.6), mode 0700, made by the app beside `harness/`. It may be deleted while the app is stopped |
| `<AEVRA_STATE_DIR>/<stack>/harness-media/` | **no** | sent recordings and videos (ADR-257), mode 0700, made by the app beside `harness/`: `uploads/` holds files that are still arriving, `<owner>/<digest>/` those being heard. It may be deleted while the app is stopped; a recording that was not finished is then told as not heard. An ordinary document needs 2 GiB that stay free, a larger file 45 GiB. `--no-voice` turns recordings off: new ones are refused with `media_unavailable`, and those not finished wait for a start with voice |
| `<AEVRA_STATE_DIR>/<stack>/harness-chats/` | **no** | conversations that people save on the server (ADR-255), one `<account>/chats.db` each, directory 0700, file 0600. **Sensitive: whole conversations, not encrypted.** The app of either main model opens it, and an account has a file only after it turned the switch on in a browser. Back it up, move it or erase it together with `harness/`, while the app is stopped. Without a file the browsers turn the saving off and keep the chats they have |
| `<AEVRA_STATE_DIR>/<stack>/voice/manifest.json` | **no** | written by the guard at each start |
| `<AEVRA_STATE_DIR>/<stack>/attachment-spool/` | **no** | raw PDF/image uploads (up to 50 MiB) while they are extracted (`ASSISTANT_ATTACHMENTS_SPOOL_DIR`); each file is unlinked from the start, so the directory stays empty. The app refuses an upload with `attachment_spool_full` (507) when less than 2 GiB would stay free after it |
| `$XDG_RUNTIME_DIR/aevra-app-<stack>.env` | **no** | the unit's EnvironmentFile, mode 0600; it exists only while `systemd-run` starts the unit and is deleted right after |

`.gitignore` ignores `stacks/**/.env` and `stacks/**/*.env`; only `stacks/*.env.example` is tracked.

## 2. One-time setup

The paths below are examples. Every value in `stack.env` must be absolute and plain: no quotes, spaces or `$`.

```bash
cd ~/Workspace/Server/ai
install -d -m 0700 ~/.config/aevra/stacks ~/.local/state/aevra-stacks
install -m 0600 stacks/stack.env.example ~/.config/aevra/stacks/stack.env
install -m 0600 /dev/null ~/.config/aevra/stacks/common.env
${EDITOR} ~/.config/aevra/stacks/stack.env      # replace every <owner> placeholder
```

**Rules the guard enforces for `stack.env`:**
- `AEVRA_ROOT` must equal this checkout. The app unit runs from it.
- `AEVRA_UID` and `AEVRA_GID` must equal `id -u` and `id -g`. The voice manifest and the principals file are owner-only.
- `AEVRA_STATE_DIR` and `AEVRA_SECRETS_DIR` must be outside the repository.
- Unknown keys and leftover `<owner>` placeholders are refused.

**`common.env`** may stay empty: chat, document input and voice need no secret. Section 2.1 lists every key it may hold.

systemd, not compose, now delivers these values, so they are **literal**: one `KEY=VALUE` per line, no quotes and no `${VAR}` expansion. The guard refuses:
- keys the stack sets itself: `AEVRA_*`, `ASSISTANT_VOICE_*`, `ASSISTANT_HARNESS_*`, `ASSISTANT_AUTH_FILE`, `ASSISTANT_ATTACHMENTS_SPOOL_DIR`, `WEB_CONCURRENCY`, `PATH`, `HOME`, `TMPDIR`, and the `LD_`, `PYTHON`, `NVIDIA_`, `CUDA_` and `UV_` prefixes (`common_env_locked_key`);
- a key without `=` or a value with control bytes (`common_env_invalid_value`);
- a value that starts with a quote (`common_env_quoted_value`).

It names the key, never the value. The guard reads `common.env` again right before it starts the app, so an edit during the llama wait is checked too.

**Principals.** The app reads `AEVRA_PRINCIPALS_FILE` directly as `ASSISTANT_AUTH_FILE`; the file must be mode 0600. Create it with `uv run --no-sync python -m apps.cli.main init` if it does not exist.

**Host tools.** The app uses the host's `/usr/bin/bwrap`, `pdftoppm`, `tesseract`, `ffmpeg` and `/usr/bin/python3.12`, and `uv` on the `PATH` the guard runs with (the preflight refuses with `uv_missing` otherwise). The user's systemd manager must be running (`systemctl --user is-system-running`).

**User lingering.** The app unit lives in the owner's systemd user manager. Without lingering, logind stops that manager when the owner's last session ends (closing the last SSH or desktop session), and the app unit stops with it; the `aevra-llama` container keeps running and keeps about 9 GB of VRAM. `status` then shows `aevra-llama:running:healthy` with `app_unit=…:inactive`, and the web, the desktop app and the CLI fail until `down` and `up` are run again from a new session. `preflight` and `up` check this with `loginctl show-user <uid> --property=Linger` and log a warning, not a refusal: `aevra_stack_user_linger_off linger=no` (or `linger=unknown` when logind cannot answer). The fix is a one-time host setting that the owner runs, the guard never changes it:

```bash
loginctl enable-linger <user>        # run by the owner; check with: loginctl show-user <user> --property=Linger
```

**After a reboot.** The stack itself does not come back: llama has `restart: "no"` and the app unit is transient (`Restart=no`). On the owner's machine the user service `aevra-boot.service` starts it (since 2027-01-01; needs lingering). On a machine without that service the operator runs `stacks/bin/aevra-stack up <stack>` again.

The unit and its script `~/.local/bin/aevra-boot` belong to that machine and are not in this repository. What they do:

- **Wait, at most 10 minutes,** until Docker answers, `vault`, `postgres`, `qdrant` and `local-assistant-searxng` are healthy, `https://127.0.0.1:8200/v1/sys/health` answers 200 and `nvidia-smi` works. Ask that address and not the container's health: the `vault` container reports healthy while it is still sealed. On 2027-01-01 Vault was opened about 85 seconds after the computer started.
- **Leave a running stack alone,** whichever it is. Otherwise run `aevra-shell start core --no-open`.
- **Try again** 60 seconds after a failure, four times in all. The unit is `Type=exec`, so the login screen does not wait for it.

An answer that was cut off goes on by itself when the app is back within 24 hours (section 8.6). Not tried yet with a real reboot.

```bash
journalctl --user -u aevra-boot.service -b          # what happened at the last start
systemctl --user disable aevra-boot.service         # do not start by itself any more
```

The stack never runs Alembic.

### 2.1 `common.env` keys

Since ADR-248 (2026-12-29) most features have no switch: they are part of the app and come on when what they need is on this machine. A switch exists only for a cost (GPU, RAM, disk), a choice about privacy or access, or a trial that is not finished; a trial switch has an end date. The one list of switches, of removed switches and of what an old line means is `src/application/services/switches.py`; the app and the guard both read it.

- **Values.** A switch is on only when its value is exactly `1`; unset, empty or `0` is off. The two Google switches refuse an empty value. The value is literal, so a trailing comment (`=1 # on`) becomes part of it.
- **When it applies.** The app reads `common.env` once at start: every change needs `aevra-stack down <stack>` and then `up <stack>`. Run `preflight <stack> --features` after the edit and **before** `down`: `down` does not read the file, so with a refused line the app would be stopped and `up` would not start it. While the stack runs, `preflight` also names the running stack itself (`stack_already_running`, `app_unit_present`, `port_busy`) and what it occupies (`vram_insufficient`, `foreign_gpu_over_budget`, sometimes `memory_insufficient`); those are expected, so stop nothing because of them. Fix every refusal that names a line, a file or a feature before `down`.
- **Old lines** of removed switches may stay in the file. A line that says what the app does anyway is accepted, and the guard names it once: `aevra_stack_switches_without_effect stack=… keys=…`. A line that asks for something else (for example `ASSISTANT_AGENT_LOOP=off` or `ASSISTANT_RAG_HYBRID=1`) is refused by `preflight`, `up` and `switch`: `removed_switch_unsafe key=…`. `preflight` and `switch` refuse before anything stops; `up` after a `down` refuses with the app already stopped. Keep the old lines as long as going back to the previous commit must stay possible (section 11).

`preflight <stack> --features` and `up <stack> --features` also check the prerequisites below, so a missing one is a named refusal (section 5.1) instead of an app that dies during start.

**Switches**

| Switch (`ASSISTANT_…`) | What it turns on | Why it is a switch, until when |
|---|---|---|
| `ASSISTANT_IMAGE_GENERATION_ENABLED` | pictures: `/image`, plain requests, `POST /generations` with `kind=image`, and picture edits with a FLUX.2 model | uses the GPU beside CORE |
| `ASSISTANT_VIDEO_GENERATION_ENABLED` | clips: silent, longer (6 to 30 s) and spoken, with voices, matching mouths, sounds and music when those parts are here; also the exclusive GPU jobs of sections 8.2 and 8.3 | stops chat and voice while a clip is filmed |
| `ASSISTANT_MUSIC_GENERATION_ENABLED` | songs: `/music`, plain requests, background music of a clip | uses the GPU beside CORE |
| `ASSISTANT_IMAGE_MODEL` | a choice, not on/off: `flux2-klein-4b` (default, also when empty) or `flux3-klein` | speed, memory and licence differ |
| `ASSISTANT_VOICE_ENABLED` | dictation and read-aloud. Set by the guard, never in `common.env` (`ASSISTANT_VOICE_*` is locked); `up --no-voice` starts without it | memory, and the microphone |
| `ASSISTANT_CODE_RUN` | the agent may run Python it wrote, in a sandbox without network (`code.run`, ADR-209), and edit files with it | runs code |
| `ASSISTANT_CONNECTOR_GOOGLE_ENABLED` | the Google connection: reading, and creating or changing files, drafts and events. Every create or change waits for the owner's card in the chat | reaches the owner's Google account |
| `ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED` | with the switch above: sending mail, deleting an event, moving a file to the trash. Each waits for its own card | cannot be undone |
| `ASSISTANT_TAILNET_ACCESS` | the web UI from the owner's other devices (ADR-220) | lets other machines in |
| `ASSISTANT_API_KEYS` | outside apps with `aevra-` keys (ADR-229) | lets other programs in |
| `ASSISTANT_API_KEYS_DOCS` | the API pages at `/docs`, on this machine and through a tunnel, and signing in to the web UI with a key through the tunnel | also decides who can come in through the tunnel |
| `ASSISTANT_WEB_AUTO_SESSION` | the web UI on this machine opens without signing in. Set with `AEVRA_WEB_AUTO_SESSION` in `stack.env` (default `1`) | who may open the UI |
| `ASSISTANT_WORKSPACE_CODING` | explanations and diagnoses of the code in the owner's workspaces (core profile only). `--features` refuses its write half, see below | off by default; reads the owner's code and may later change it |
| `ASSISTANT_SEARCH_OPEN_SOURCES` | web search by topic (ADR-246): the public sites that know a subject first, then Yandex, then Mwmbl. Off, only the search engines are asked | trial, ends 2027-01-15 |
| `ASSISTANT_RAG_AUTO_INDEX` | an uploaded file that can be indexed is indexed by itself, while CORE is idle | trial, ends 2027-02-28. ADR-221 D2 allows it only with the next switch on |
| `ASSISTANT_RAG_TOOL_GUARD` | the checks of ADR-221 PR 4 on passages that `file.search` and `knowledge.search` return | trial, ends 2027-02-28 |

When a trial ends, the feature either becomes part of the app or is deleted, and its switch goes in the same change.

**Settings with a value**

| Key | Meaning | Checked |
|---|---|---|
| `DATABASE_URL` | PostgreSQL: conversations, file storage, memory, and the base for ingestion. Read it from Vault and never paste it into a tracked file. Use the app's least-privilege runtime role, never the migration role | must start with `postgresql+psycopg://`; any other value stops the app at start |
| `ASSISTANT_FILES_ROOT` | blob root for file storage; default `<checkout>/data/files` | *App:* an absolute path whose parent exists and has no symlink ancestor; the last directory is created 0700 if missing and must stay 0700. Never move a root that has allocations |
| `ASSISTANT_INGESTION_CONFIG_FILE` | document index: the Qdrant key and the owner of the collection | absolute path to a regular file (not a symlink) owned by you, mode 0600 or stricter, one hard link, 1 to 16 384 bytes, JSON with exactly `owner_id` (a UUID) and `api_key` (32 to 512 characters, no whitespace); outside the repository |
| `ASSISTANT_WORKSPACE_CONFIG_FILE` | the workspaces: read-only catalogue, plans, approvals | absolute path to a regular file (not a symlink) owned by you, mode exactly 0600, one hard link, 1 to 32 768 bytes. Write it with `uv run --no-sync python scripts/aevra_workspace_config.py --owner-id <principal id> --root <absolute dir> --label "<name>" --output <file>` (atomic, 0600, validated by the real loader; one trailing `/` is dropped, while `..`, `.` and `//` are refused with `root_not_normalized`; `--replace` keeps the existing `workspace_id` and refuses to drop other entries). *App:* every root must open, else the app stops at start |
| `ASSISTANT_MCP_CONFIG_FILE` | the pinned MCP servers | *App:* one private JSON file (ADR-213) |
| `ASSISTANT_MODEL_STORE` | a second place for large weights, laid out like `models/` (`image/…`, `video/…`, `music/…`, `voice/…`, `audio/…`), for example on another drive (ADR-226 §16). Looked at first, then `models/`, before every job, with the same pinned manifest, so an unmounted drive falls back to a local copy without a restart. Chat, embedding, read-aloud and the picture filters never use it | a relative path or one with `..` is refused (`feature_flag_invalid key=ASSISTANT_MODEL_STORE`); a missing directory is not |
| `ASSISTANT_MEDIA_JOB_DIR` | working directory of media jobs; default `~/.cache/aevra/media-jobs`, never `/tmp`. Clips and songs need 42 GiB free there | *App* |
| `ASSISTANT_IMAGE_EDIT_PEOPLE` | `consent` (default): a consented edit may change the person in the photo. `off`: an edit of any person who could be real is refused | `consent`, `off` or empty |
| `ASSISTANT_VIDEO_MODEL` | the pinned video model; `wan22-i2v-a14b` is the only one | that name or empty |
| `ASSISTANT_SEARCH_CONTACT` | a public page or an address, sent to Wikipedia only, which asks every program to name one. Without it Wikipedia is skipped | *App* |
| `ASSISTANT_OCR_LANGS`, `ASSISTANT_OCR_ENGINE`, `ASSISTANT_OCR_OVISOCR3_URL` | page reading: the Tesseract languages (default `vie+eng`), and the engine of the vision mode (default `core_vlm`, that is CORE) | *App* |
| `ASSISTANT_EDITION` | which document templates are offered: `ca_nhan` (personal, default) or `hanh_chinh` (administrative) | *App* |
| `ASSISTANT_RAG_QUERY_PREWARM`, `ASSISTANT_RAG_QUERY_IDLE_SECONDS` | the search encoder: `0` stops it from starting early (default on), and how long it stays loaded (default 1800 s) | *App* |
| `ASSISTANT_PUBLIC_ORIGINS`, `ASSISTANT_TAILNET_LOGINS` | with `ASSISTANT_TAILNET_ACCESS=1` (below) | always |
| `ASSISTANT_API_KEYS_FILE` | with `ASSISTANT_API_KEYS=1` (below) | always |
| `ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE`, `ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE`, `ASSISTANT_CONNECTOR_VAULT_ADDR`, `ASSISTANT_CONNECTOR_VAULT_CA_FILE` | with the Google connection (below) | always |

**Changed in the app, not here.** Two choices moved to the web UI, **Cài đặt › Internet và tệp**: "Cho Aevra ra mạng" (web search, opening pages, the web checks while a file is written) and "Giữ tệp đã tải lên". Both are on until the owner changes them. They hold for the whole installation, apps with an API key included, and only a session of the owner may change them, not a key. They are kept in one file for all stacks, `<AEVRA_STATE_DIR>/settings.json` (0600), so `switch` keeps them, and are read on every call, so no restart is needed. A file the app cannot read or trust turns both off until the owner saves again; the log says `harness_settings_unreadable` or `harness_settings_invalid`. The Google connection has its own switch and does not follow "Cho Aevra ra mạng".

**What each always-on part needs on this machine**

A part whose prerequisite is missing stays off and says so in `/status` or the start log; nothing else has to be set.

| Part | Comes on when | Without it |
|---|---|---|
| Agent loop in chat, creating, converting and editing files, the document templates | core profile and a CORE that can call tools and write a plan | a plain answer, and one warning `agent_loop_unavailable reason=missing_prerequisite` |
| Web search and opening pages | SearXNG on `127.0.0.1:8889` (`infras/searxng-server`; check with `curl -fsS http://127.0.0.1:8889/healthz`) and "Cho Aevra ra mạng" | the search answers that the search service is unavailable. The app does not contact SearXNG at start |
| File storage | `DATABASE_URL`; Alembic revision `0002` to `0007`. *App:* the blob root must match existing allocations | `/files` answers 503; a wrong revision stops the app at start |
| Database memory API | `DATABASE_URL`; revision `0006` or `0007`; a runtime role that may UPDATE only `memories.text` and `memory_consents.revoked_at` and may not TRUNCATE `memories` | 503; a wrong revision or role stops the app at start |
| Ingestion, retrieval and grounded answers of the storage API | file storage, `ASSISTANT_INGESTION_CONFIG_FILE`, revision `0004` to `0007` with the ingestion grants, Qdrant on `127.0.0.1:6333`, the approved embedding selection (`configs/embedding-selected.json` and its approval record) and the owned collection | 503; with the file set, a missing part stops the app at start |
| Document index of the chat (`/index`, `/kb`, `file.search`, `knowledge.search`; no database), log line `harness_rag_readiness ready=… reasons=…` | `ASSISTANT_INGESTION_CONFIG_FILE`, the provisioning record, the approved selection, the Qwen weights under `models/embedding/qwen3-embedding-0.6b-bf16-cpu/`, Qdrant, and MemAvailable of at least 8.5 GiB per encode. While an extraction runs, `POST /index` answers `index_busy` (429) and a search hit that needs one answers `retrieval_busy` (429, `/kb` shows `kb_busy`); try again after it. Details below | `not_ready`, with the reasons in `/status` `rag.reasons`; there is no Vault fallback |
| Workspace catalogue, plans, approvals | `ASSISTANT_WORKSPACE_CONFIG_FILE`; plans also need the harness state directory (0700), which the guard makes. A `plans` directory or `plans/signing.key` that is not private is refused: `chmod go-rwx …/harness/plans`, `chmod 0600 …/plans/signing.key` | off, and no clip can be made: its approval card is kept here |
| Picture edits | pictures on, with `flux2-klein-4b` (up to 4 reference pictures); `flux3-klein` cannot edit beside CORE and answers `image_exclusive_required` | the form is not offered |
| Safety checks of all media | the SD 1.5 checker and the Falconsai classifier (below), and a CORE that can write a plan | pictures, edits and clips are refused, never made unchecked |

**Pictures** (ADR-204, ADR-226). One PNG of at most 1024×1024 per job, made in its own `uv` process group while the turn holds the CORE slot.

- *Model files:* `models/image/flux2-klein-4b/` matching `configs/image-model-flux2-klein-4b.json`, or for FLUX 3 `models/image/flux3-image-klein-fp8r/` matching `configs/image-model-flux3-klein.json`. Both also need the SD 1.5 snapshot `models/image/stable-diffusion-v1-5` (its safety checker, `configs/image-model-selected.json`) and `models/image/falconsai-nsfw-image-detection/` (`configs/image-filter-falconsai-nsfw.json`). `sd15` itself was retired on 2026-12-26.
- *Programs:* `uv` on the app's `PATH`, and the workers' environments already in `~/.cache/uv`; nothing is downloaded at run time.
- *Memory:* FLUX.2 starts only with 5 120 MiB of free VRAM and 7 936 MiB MemAvailable (`image_vram_insufficient`, `image_memory_insufficient`). One job is bounded by 930 s, the `/image` tool by 960 s. FLUX 3 draws beside CORE up to 1024 px (`cuda-blocks`, ADR-226 §17). The measured limits are in `configs/image-envelope-*.json`.
- `image_generation_readiness ready=… reason=…` at start and `/status` `image_capability.reason` name what is missing. `image_weights_found source=store|local` says which copy was used.
- **Licence of FLUX 3.** Its licence asks to tell people that a picture was made by AI where the law requires it. The app writes no AI mark into any file (ADR-248), so before sharing a FLUX 3 picture, add the notice by hand.

**Safety checks** run on every picture, on both ends of an edit, and on 8 frames of every clip, in an isolated CPU worker (`scripts/media_safety_worker.py`, no GPU, at least 4 GiB MemAvailable, 240 s). Before that, CORE reads the request, refuses what may not be made and writes the English description; quoted text is kept word for word. Edits and clips are then looked at by CORE vision. An edit or a clip from an own picture needs `consent=true`. A check that cannot give an answer refuses. The FLUX writing rules (`models/image/flux3-klein-pup-prompts/system_prompts.json`, pinned) are used when they are there. Codes: `media_prompt_refused`, `media_prompt_failed`, `media_safety_refused`, `media_safety_unavailable`, `media_review_refused`, `media_review_unavailable`, `media_input_refused`, `media_consent_required`.

**Clips** (ADR-227, ADR-235). Section 8.4 has the steps on the host.

- *Film:* every file of `configs/video-model-wan22-i2v-a14b.json` under `video/` of the model store or `models/`, `scripts/video_generation_worker.py.lock`, `uv`, `/usr/bin/bwrap`, `ffmpeg`, `ffprobe`; a FLUX picture model for a clip from words; `ASSISTANT_WORKSPACE_CONFIG_FILE` with a workspace of the owner, for the approval card; the host broker. After CORE is stopped the worker needs 14 336 MiB of free VRAM (`video_exclusive_required`) and 20 GiB MemAvailable (`video_memory_insufficient`). Sizes 832×480 or 480×832 at 16 frames a second, at most 5 s a shot. `video_generation_readiness` names what is missing.
- *Spoken clips* (`kind=dialogue`): also need picture edits with FLUX.2 and the voice lane; otherwise `/status` `video.dialogue.reason` names the missing part. At most 6 people, 12 lines and 75 s. The approved time is 420 s plus 1.6 s per frame, at most 2 340 s.
- *Voices with feeling* (ADR-244): the GGUF pinned by `configs/voice-model-voxcpm2.json` in `voice/` of the model store or `models/`; `scripts/build_audio_cpp.sh --model-set voxcpm2` (build in `~/.cache/aevra/audio-cpp-voice/<commit>/`); at least 8 GiB MemAvailable. Missing or failing, the plain reading is kept (`expressive_voices_skipped`, `expressive_voices_failed`).
- *Mouths that follow the voices* (ADR-245): the weights pinned by `configs/video-model-longcat-avatar-1.6.json` in `video/longcat-avatar-1.6/`; ComfyUI, a separate GPL-3.0 program, in `~/.cache/aevra/comfyui/<commit>/` (`git archive <commit>`; every Python file is part of one pinned digest); `uv sync --locked --script scripts/talk_video_worker.py` in the folder the app starts from; `/usr/bin/bwrap`, `systemd-run`. The approved time is 420 s plus 1.7 s per frame. `talking_film_readiness` names what is missing, and Wan2.2 then films without matching mouths, as it does for a talk longer than 48 s.
- *Sounds* (ADR-241): the files pinned by `configs/sound-model-hunyuanvideo-foley-xxl.json` in `audio/`; the pinned program in `~/.cache/aevra/hunyuan-foley/<commit>/` (`git archive <commit> hunyuanvideo_foley configs LICENSE NOTICE`); `uv sync --locked --script scripts/foley_worker.py` in the folder the app starts from (`uv` names an environment after the path of its script, so one made in another checkout does not count); `/usr/bin/bwrap`, `prlimit`, `ffmpeg`; 2.9 GiB of free VRAM and 12 GiB MemAvailable per job. `sound_effects_readiness` names what is missing, and the clip is then made without sounds. **The licence does not cover the European Union, the United Kingdom and South Korea: do not install these files there.** Without them the feature stays off.
- *Music in a clip* follows `ASSISTANT_MUSIC_GENERATION_ENABLED`; a clip whose music fails goes on without it.
- *Worker list:* `max_seconds` of the `video` worker in `~/.config/aevra/gpu-workers.json` is `2700`; a spoken clip is stopped after the time written there, and clips of 6 to 30 s need at least 1500.

**Songs** (ADR-234). The GGUF pinned by `configs/music-model-ace-music-v1-flash.json` in `music/`, `candidates/music/` or `candidates/tts/` of the model store, then of `models/`; the build of `scripts/build_audio_cpp.sh --model-set ace_music` in `~/.cache/aevra/audio-cpp-music/<commit>/`; `/usr/bin/bwrap`, `ffmpeg`, `prlimit`. A job needs 4 608 MiB of free VRAM, 8 192 MiB MemAvailable (`music_vram_insufficient`, `music_memory_insufficient`) and 42 GiB of free disk (`music_disk_insufficient`). A song is 15 to 300 s; one job is bounded by 370 s. A loaded voice group makes it answer `music_busy`. The style and the lyrics are arguments of the sandboxed process, so local users of the host can see them in the process list while it runs. `music_generation_readiness` names what is missing.

**Code runs** (ADR-209). The locked environment that `scripts/setup_code_venv.py` makes in `~/.local/share/aevra/code-venv`, or the one `ASSISTANT_CODE_VENV` names. `code_runner_ready ready=… reason=…` reports the check at start.

**Document index.** Make the record once, before the first use:

```bash
uv run --no-sync python scripts/provision_harness_rag.py --state-dir <AEVRA_STATE_DIR>/<stack dir>/harness --ingestion-config <file> --apply
```

- Without `--apply` it is a dry run. It creates or verifies the owner-tagged collection, writes `<harness dir>/index/rag_namespace.json`, never deletes, and never replaces a record bound to another owner. `ASSISTANT_RAG_OWNER_ID` is an optional pin that must match the record.
- Indexed types: `txt`, `md`, `csv`, `json`, `html` (read directly, at most 1 MiB, larger is `index_source_too_large`) and `pdf` (native text layer), `docx`, `xlsx`, `pptx` through the sandboxed readers of `/read`. Document text over 1 MiB is cut at a page, sheet, slide or line and marked `text_truncated: true` (log `harness_index_text_cut suffix=…`); text past the cut is not found. A file with no extractable text is `index_source_empty`. A scan is indexed from the text the page worker saved, once every page it reads by itself is settled; before that, one without typed text is `index_pages_unread`, and a page store that does not answer is `index_pages_unavailable`. A row indexed before its pages were read shows `stale_reason: pages_added` and stays searchable; one whose saved pages were lost or damaged shows `pages_changed` and is left out until it is indexed again.
- Reasons for `not_ready`: `namespace_record_missing`, `namespace_record_invalid`, `namespace_record_stale`, `namespace_owner_mismatch`, `owner_missing_or_invalid`, `ingestion_config_missing`, `ingestion_config_invalid`, `qwen_model_approval_invalid`, `qwen_selection_invalid`, `qwen_selection_not_approved`, `qwen_artifacts_missing`, `state_dir_missing`, `artifact_store_missing`, `rag_configuration_unavailable`.
- **`namespace_record_stale`** means the approved selection changed its collection or model fingerprint after the record was written. Stop the app first (in an authorized window), then run the same command with `--apply --rebind-stale`. It replaces only a well-formed record of the same owner, keeps the old collection and its points, and marks that owner's rows in `<harness dir>/index/journal.json` as `stale` (count in `journal_rows_rebound`; a bad journal refuses the whole step with `index_journal_invalid`, `index_journal_too_large` or `index_journal_unavailable`). After the start, `GET /index/status` counts those files under `stale`, and `POST /index` with each file id embeds it again; until then they are not found. A row written before rows recorded their binding shows `stale_reason: binding_unverified`; `POST /index` records it and reuses its points when nothing changed.
- `ASSISTANT_RAG_VAULT_SECRET_PATH` was removed on 2026-12-17 and does nothing; the guard names it in `aevra_stack_switches_without_effect`. Delete the line when going back is no longer wanted.

**Coding tools.** `ASSISTANT_WORKSPACE_CODING=1` with a workspace file turns on explanations and diagnoses. The write half needs more: `ASSISTANT_CHECKPOINT_ROOT` (an existing 0700 directory outside every workspace) for patches, which always make a checkpoint first, and the six `ASSISTANT_CHECKS_*` paths and hashes for checks and the coding workflow. **Leave those unset** until the web UI can approve each step; `--features` refuses them (`feature_needs_ui_approval`).

**The tailnet** (ADR-220). `ASSISTANT_PUBLIC_ORIGINS=https://<machine>.<tailnet>.ts.net:7443` and `ASSISTANT_TAILNET_LOGINS=<login>`: up to 4 origins and 8 logins, comma-separated, lowercase; the origin names the serve port unless it is 443 (on this host 443 belongs to Forgejo).

- Run `tailscale serve --bg --https=7443 http://127.0.0.1:7090` only after an `up` with the switch on, never Funnel. To go back, set `0`, restart, and run `tailscale serve --https=7443 off`.
- A request that names another Host or carries a proxy or `Tailscale-*` header is admitted only from the local proxy, for a listed Host, with the headers `tailscale serve` sets and a listed login. It reaches only the web UI, `/pair/`, the `/ui/*` session routes and the cookie-session API, never `/docs`, `/openapi.json`, bearer routes, voice or `/stack/switch`. The session cookie is `Secure` there.

**API keys** (ADR-229, guide `docs/AEVRA_API_KEYS_GUIDE.md`). `ASSISTANT_API_KEYS_FILE` is an absolute path, mode 0600, made by `aevra keys create --name <app>`; keys are listed, rotated and revoked with `aevra keys list|rotate|revoke`, effective on the next request. Each key is its own principal: it sees only its own data and never the owner's MCP servers, workspaces, index or Google account.

- With `ASSISTANT_API_KEYS_DOCS=1`, `http://127.0.0.1:7090/docs` shows a read-only page of the whole API: the schema is embedded, the page runs in a sandbox without network, and its request buttons are off. Through a tunnel, and with `ASSISTANT_API_KEYS=1`, `/docs` and `/openapi.json` show the key endpoints only, with working request buttons, and the owner can sign in to the web UI with a key. Swagger UI comes from `cdn.jsdelivr.net`, so the page stays blank without internet.

**Google** (ADR-213; setup in `docs/ops/vault/README.md`). Every preflight checks `ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE` (the "web" OAuth client JSON: absolute, regular, not a symlink, one hard link, yours, mode exactly 0600, at most 8 KiB, pinned Google endpoints), `ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE` (`{role_id, secret_id}`, same rules, at most 2 KiB), `ASSISTANT_CONNECTOR_VAULT_ADDR` (optional, default `https://127.0.0.1:8200`) and `ASSISTANT_CONNECTOR_VAULT_CA_FILE` (optional, default `../infras/vault-server/tls/ca.crt` beside the checkout). The refresh token lives in Vault, never on disk.

- Every create, change, send or delete stops on a card in the chat and runs once, only after the owner presses "Duyệt". Before a change or a delete a fresh read confirms that the target is still the same (`connector_action_stale`). Cards live 15 minutes in memory. At most 10 recipients per message; deleting an event does not tell its guests; a file only goes to the trash.
- A refused file keeps the app up, logs `product_connector_disabled code=…`, and the connector routes answer 503 `connector_disabled`. With the switch off they answer 404 `connector_not_enabled`.
- Before turning it off, disconnect in the panel, which revokes the grant at Google and deletes the Vault record.

**Alembic.** The guard and the app never migrate. The guard only reads `assistant.alembic_version` and the grants, read-only, as the app's runtime role. Upgrades follow the reviewed process of ADR-021 (render the SQL offline, review, apply with the migration credential from Vault), in a separate authorized window.

**Turn a part off:** set its switch to `0` or remove the line; for a part without a switch, remove what it needs (for example the `ASSISTANT_INGESTION_CONFIG_FILE` line). An old line that still asks for that part is then refused, so remove it too or set it to `0`:

- without `ASSISTANT_INGESTION_CONFIG_FILE`: `ASSISTANT_INGESTION_ENABLED`, `ASSISTANT_RETRIEVAL_ENABLED`, `ASSISTANT_GROUNDED_ENABLED`, `ASSISTANT_RAG_DEPLOYMENT_ENABLED`;
- without `DATABASE_URL`: `ASSISTANT_FILES_ENABLED`, `ASSISTANT_MEMORY_ENABLED`, `ASSISTANT_INGESTION_ENABLED`, `ASSISTANT_RETRIEVAL_ENABLED`, `ASSISTANT_GROUNDED_ENABLED`;
- without `ASSISTANT_WORKSPACE_CONFIG_FILE`: `ASSISTANT_WORKSPACE_ENABLED`, `ASSISTANT_APPROVAL_ENABLED`, `ASSISTANT_PLANNING_ENABLED`, and any old line of the coding tools;
- with `ASSISTANT_API_KEYS_DOCS` off: `ASSISTANT_API_DOCS`.

Put these lines back before a rollback to the commit before ADR-248 (section 11). Then `preflight <stack> --features`, `down` and `up`. The guard never deletes data: files, pictures, clips, Qdrant points, memories and the schema revision stay as they are.

## 3. Images (S8, operator)

The guard never pulls or builds; compose runs with `pull_policy: never`.

**`local-assistant/llama-cuda:5c8854fd8`.** Required. It is already present. Its build file is `docker/llama.Dockerfile`, at the same commit as the native runtime.

**`local-assistant/aevra-stack:local`.** **Optional, not used by the stacks.** It is only needed for a container app, and a container app cannot sandbox on this host (see the top of this runbook). The build file `docker/aevra-stack.Dockerfile` and the audit `scripts/audit_stack_image.sh` stay in the repository for a host without these restrictions; the guard does not check for the image.

## 4. Validate without starting

```bash
stacks/bin/aevra-stack status              # read-only: containers, app units, ports, native CORE, VRAM, RAM
stacks/bin/aevra-stack config core         # docker compose config --quiet with the guard's values
stacks/bin/aevra-stack preflight core      # every start refusal, nothing changes
stacks/bin/aevra-stack preflight core --features   # plus the prerequisites of section 2.1
```

`status` prints one line per stack, for example:

```
aevra_stack_status stack=aevra-core-stack containers=aevra-llama:running:healthy app_unit=aevra-app-core.service:active app_port=7090
```

The unit state is what `systemctl --user is-active` reports (`active`, `activating`, `inactive`, `failed`, or `unknown` when systemd cannot answer). A stack counts as active when its llama container runs or its app unit is alive.

## 5. Preflight refusals

`up` and `preflight` report every refusal at once and exit 3. Nothing is written and no container or unit changes.

| Code | Meaning | Fix |
|---|---|---|
| `native_core_running` | a `llama-server` process outside any container | stop native CORE (section 6) |
| `port_busy port=8080` or `port=7090` | something listens on the port (probed by binding with `SO_REUSEADDR`, never contacted; a `TIME_WAIT` left by the last `down` does not count) | stop the holder, for example the old `local-assistant` compose llama, another web, or an app started by hand |
| `other_stack_present` | the other stack has containers (even stopped ones) or its app unit exists | `aevra-stack down <other>` |
| `stack_already_running` | this stack's containers are running | nothing to do, or `down` first |
| `app_unit_present unit=aevra-app-<stack>.service` | the app unit is loaded or not inactive (running, failed, or a unit file of that name) | `aevra-stack down <stack>`; remove a hand-made unit file of that name |
| `systemd_user_unavailable` | `systemctl --user` cannot answer | run from a login session with the user manager running |
| `uv_missing` | no `uv` on the guard's `PATH` | install uv or fix `PATH` |
| `container_name_in_use` | a non-stack container is named `aevra-llama` or `aevra-app` | remove or rename it |
| `image_missing` | the llama image is not built | section 3 |
| `vram_insufficient` | less than 14 336 MiB GPU memory free | stop other GPU users |
| `foreign_gpu_over_budget` | GPU compute processes hold more than 1024 MiB (ADR-176) | stop them |
| `memory_insufficient` | MemAvailable under 14 GiB | free RAM |
| `voice_root_missing` | one of the four voice roots under `data/backups` is missing | restore it (read-only artifacts) |
| `model_missing` | model or projector from `models.yaml` missing | restore the GGUF |
| `common_env_*`, `principals_*`, `secrets_dir_*`, `state_dir_*`, `stack_env_*`, `stack_root_mismatch`, `stack_uid_mismatch` | file location, ownership, mode or content | section 2 |
| `stack_uid_root` | the guard runs as root, or `AEVRA_UID`/`AEVRA_GID` is 0 | run as the owner and set the owner's uid and gid (section 2) |
| `stack_lock_busy` | another `aevra-stack up`/`down` is running | wait |
| `runtime_dir_missing` | no absolute `XDG_RUNTIME_DIR` for the lock | run from a login session |
| `measurement_lock_held stack=… owner=… purpose=… pid=… until=… overdue=…` | `up`, `down` or `switch` while a live benchmark run holds a measurement lock (section 8.1) | wait for the run, or ask the session named in `owner`; only the owner may pass `--override-measurement-lock` |
| `measurement_lock_foreign stack=… owner=… pid=…` | the lock was taken in another pid namespace (a runner under `bwrap --unshare-pid` or in a container), or the guard itself runs in one; its pid cannot be checked (section 8.1) | ask the session named in `owner`; once sure no runner is alive, remove the file |
| `measurement_lock_invalid stack=…` | a `measurement.lock` that cannot be read as a lock (section 8.1) | check no runner is alive, then remove the file |
| `voice_manifest_failed reason=voice_*` | the writer refused (drifted artifact or source, protected or shared output directory) | fix the cause, or start with `--no-voice` |
| `context_size_invalid` | `CONTEXT_SIZE` in `apps/api/runtime/presets.py` is not a plain integer literal assigned once, or is not a key of `CONTEXT_LADDER` | restore the file from git (section 15) |
| `removed_switch_unsafe key=…` | an old line of a switch that ADR-248 removed asks for something the app no longer does: a part that is always on set to `0`, `ASSISTANT_AGENT_LOOP` other than `auto`, or a deleted feature set to `1`. Checked by every preflight and again right before the app starts; the app itself stops on the same lines with `removed_switch_unsafe keys=…` | delete the line. If the part must be off, see section 2.1 for what turns it on. Two old lines name features that still exist behind another switch, and deleting them goes without the feature: for `ASSISTANT_API_DOCS=1` set `ASSISTANT_API_KEYS_DOCS=1` (it also opens the key sign-in through a tunnel); for `ASSISTANT_WORKSPACE_EXPLAIN_ENABLED=1` or `ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED=1` set `ASSISTANT_WORKSPACE_CODING=1` |
| `tailnet_access_flag_invalid key=ASSISTANT_TAILNET_ACCESS`, `tailnet_origins_invalid key=ASSISTANT_PUBLIC_ORIGINS`, `tailnet_logins_invalid key=ASSISTANT_TAILNET_LOGINS` | the ADR-220 flag is not `1`, `0` or empty, or it is `1` and the origin list is not 1 to 4 distinct `https://<machine>.<tailnet>.ts.net[:port]` values (port 1 to 65535, not 443, no leading zero), or the login list is not 1 to 8 distinct lowercase `name@domain` values; the app would stop at start | fix the value or set the flag to `0` (section 2.1) |
| `api_keys_flag_invalid key=ASSISTANT_API_KEYS`, `api_keys_file_missing\|relative\|permissions\|invalid key=ASSISTANT_API_KEYS_FILE` | the ADR-229 flag is not `1`, `0` or empty, or it is `1` and the key file is unset, relative, missing, not a private regular file of yours with mode exactly 0600, or not `{"version": 1, "keys": [...]}`; the app would stop at start | create the file with `aevra keys create`, fix its mode, or set the flag to `0` (section 2.1) |
| `api_keys_docs_flag_invalid key=ASSISTANT_API_KEYS_DOCS` | the ADR-229 appendix 3 flag is not `1`, `0` or empty; the app would stop at start | set it to `1` or `0` (section 2.1) |
| `connector_google_flag_invalid key=ASSISTANT_CONNECTOR_GOOGLE_ENABLED` | the value is not `0` or `1` (empty included); the app would stop at start. Also checked again right before the app starts | write `0` or `1`, or remove the line |
| `connector_destructive_flag_invalid key=ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED` | the value is not `0` or `1` (empty included); the app would stop at start | write `0` or `1`, or remove the line |
| `google_oauth_client_missing\|relative\|permissions\|invalid key=ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE`, `connector_approle_missing\|relative\|permissions\|invalid key=ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE` | with the Google connector on, the file is unset, relative, missing, a symlink, not yours, not mode 0600, has another hard link, is too large, or does not have the JSON the app accepts (a "web" client with the pinned Google endpoints, printable client id and secret of at most 512 characters, and at least one redirect URI on `/api/v1/harness/connectors/google/callback` over https or loopback http, without query or fragment); the app would leave the connector off (503) | fix the file (`chmod 0600`, `docs/ops/vault/README.md`) or set the flag to `0` |
| `connector_vault_addr_invalid`, `connector_vault_ca_relative`, `connector_vault_ca_missing` (`key=` the variable) | with the Google connector on, the Vault address is not `https://host[:port]`, or the CA file is relative or missing | fix the value or remove it to use the default |
| `harness_state_permissions` | `<AEVRA_STATE_DIR>/<stack>/harness` exists but is not a real directory of yours with mode exactly 0700 (for example restored with `cp -r` or created with `chmod 755`); the chat history store refuses it and the app would stop at start | `chmod 0700 <AEVRA_STATE_DIR>/<stack>/harness` |
| `context_size_mismatch app=… models=… profile=…` | the profile's `inference.context_size` in `configs/models.yaml` differs from the app's `CONTEXT_SIZE` (`models=invalid` when it is not an integer) | make both the same rung (section 15) |

### 5.1 Feature refusals (`--features` only)

They name the key or the feature, never a value or a path. The database is reached only when `DATABASE_URL` is set, read-only, as the app's runtime role from `DATABASE_URL`; SearXNG (always) and Qdrant (with the ingestion file) are only probed by binding their loopback port, never contacted.

| Code | Meaning | Fix |
|---|---|---|
| `feature_flag_invalid key=…` | a switch or a choice has a value the app would read as off or not know, often because of a trailing comment. On/off: `ASSISTANT_IMAGE_GENERATION_ENABLED`, `ASSISTANT_VIDEO_GENERATION_ENABLED`, `ASSISTANT_MUSIC_GENERATION_ENABLED`, `ASSISTANT_CODE_RUN`, `ASSISTANT_WORKSPACE_CODING`, `ASSISTANT_SEARCH_OPEN_SOURCES`, `ASSISTANT_RAG_AUTO_INDEX`, `ASSISTANT_RAG_TOOL_GUARD` take `1`, `0` or empty. Choices: `ASSISTANT_IMAGE_MODEL` (`flux2-klein-4b`, `flux3-klein` or empty), `ASSISTANT_VIDEO_MODEL` (`wan22-i2v-a14b` or empty), `ASSISTANT_IMAGE_EDIT_PEOPLE` (`consent`, `off` or empty). `ASSISTANT_MODEL_STORE` must be an absolute path without `..` | write the plain value alone on the line |
| `feature_requires key=ASSISTANT_WORKSPACE_CODING requires=ASSISTANT_WORKSPACE_CONFIG_FILE` | the coding tools are on without a workspace; the app would stop at start | add the workspace file or turn the switch off |
| `feature_needs_ui_approval key=…` | with the coding tools on, `ASSISTANT_CHECKPOINT_ROOT` or an `ASSISTANT_CHECKS_*` setting would turn on their write half, which has no approval page yet | remove those lines |
| `database_url_invalid` | `DATABASE_URL` does not start with `postgresql+psycopg://`; the app would stop at start | fix the value from Vault |
| `database_unreachable` | connection, authentication or the read-only query failed | check Postgres and the credential |
| `database_schema_incompatible feature=… revision=… accepted=…` | the Alembic revision is not one the feature accepts (`revision=unknown` when it is not a plain four-digit value) | migrate in an authorized window (section 2.1, Alembic) |
| `database_grants_unexpected feature=…` | the runtime role's grants differ from the reviewed ones (ingestion or memory) | restore the reviewed grants; never run the app as the migration role |
| `ingestion_config_missing`, `ingestion_config_relative`, `ingestion_config_permissions`, `ingestion_config_invalid` | `ASSISTANT_INGESTION_CONFIG_FILE` names a file that is absent, relative, not an owner-only single-link regular file of 1 to 16 384 bytes, or not the expected JSON | section 2.1 |
| `workspace_config_missing`, `workspace_config_relative`, `workspace_config_permissions` | the same for `ASSISTANT_WORKSPACE_CONFIG_FILE` (mode exactly 0600, at most 32 768 bytes) | section 2.1 |
| `searxng_unavailable port=8889` | nothing listens on 8889, so web search would answer that it is unavailable | start SearXNG, or run without `--features` |
| `qdrant_unavailable port=6333` | `DATABASE_URL` and `ASSISTANT_INGESTION_CONFIG_FILE` are set and nothing listens on 6333 | start Qdrant, or remove the ingestion file line together with its old lines (section 2.1, "Turn a part off") |

On success the guard logs `aevra_stack_features stack=… enabled=…` with the names of the switches that are on (or `enabled=none`).

## 6. Cut-over

### 6.1 From the container app (a stack started before option A)

A stack started by the earlier guard still runs the `aevra-app` container. The new guard stops it as a legacy app container, in the same order. This needs one authorized window, because it restarts the running stack.

1. `stacks/bin/aevra-stack status` shows `containers=aevra-app:running:healthy,aevra-llama:running:healthy` and `app_unit=…:inactive`.
2. `stacks/bin/aevra-stack down core`: `docker stop --time 60 aevra-app`, the voice result from its container log, then llama, then `docker compose down --remove-orphans`, which also removes the old app container.
3. `stacks/bin/aevra-stack preflight core` must exit 0.
4. `stacks/bin/aevra-stack up core`.
5. `stacks/bin/aevra-stack status` must show `aevra-llama:running:healthy` and `app_unit=aevra-app-core.service:active`. Then open `http://127.0.0.1:7090`, or the desktop app, or `uv run --no-sync python -m apps.cli.main status`.

### 6.2 From native CORE (D5)

1. Confirm `status` shows no stack and note the native processes.
2. Stop native CORE. It was started by `uv run --no-sync python scripts/start-model.py --profile core --vision`; stop it in its terminal with Ctrl-C.
3. Stop the 7095 test web the same way, and any web on 7090.
4. `stacks/bin/aevra-stack preflight core` must exit 0.
5. `stacks/bin/aevra-stack up core`. Expect about 40 s for the voice manifest (it hashes about 58 000 artifacts), the llama model load, then the app.
6. `stacks/bin/aevra-stack status` as in 6.1 step 5.

### 6.3 What `up` does, in order

1. Takes the flock on `${XDG_RUNTIME_DIR}/aevra-stack.lock`, then runs the preflight.
2. Creates `<AEVRA_STATE_DIR>/aevra-core-stack/{harness,attachment-spool}` and `<AEVRA_STATE_DIR>/<stack>/voice` with mode 0700.
3. Runs `scripts/voice_manifest.py --purpose product` on the host (D4: full hash now, stat signatures per Prepare).
4. Runs `docker compose up --detach --wait --remove-orphans aevra-llama` with `AEVRA_CTX_SIZE` set to the checked context size (section 15), which waits for `/health` = 200 (start period 300 s, timeout 600 s).
5. Reads free VRAM. Voice is on either way. Below 5632 MiB the log shows `aevra_stack_dictation_waits reason=vram_low free_mib=…`: reading aloud and spoken clips work, and dictation works as soon as enough VRAM is free when it is used, without a restart (ADR-201 §5). If the GPU cannot be read, the app starts with `ASSISTANT_VOICE_ENABLED=0` and `ASSISTANT_VOICE_OFF_REASON=gpu_unknown`.
6. Starts the app unit:
   - It re-reads and validates `common.env`.
   - It writes `${XDG_RUNTIME_DIR}/aevra-app-<stack>.env` (mode 0600) with the app environment.
   - It runs `systemd-run --user --unit=aevra-app-<stack>.service --collect` with `Type=exec`, `Restart=no`, `KillMode=mixed`, `TimeoutStopSec=60`, `UMask=0077`, `EnvironmentFile=` that file, `UnsetEnvironment=` every variable of the user manager's own environment that the app does not need, and the working directory `AEVRA_ROOT`.
   - It deletes the env file as soon as `systemd-run` returns. No value is ever on a command line.
7. Polls `http://127.0.0.1:7090/healthz` every 2 s for up to 180 s. It accepts only a 200 while the unit is `active`. If the unit fails or goes inactive, it stops at once.

If any step after the manifest fails or is interrupted (Ctrl-C or SIGTERM), the guard stops the app unit, then llama, removes the llama container and exits 4 (or 130).

**The app environment** is exactly what the container had, nothing inherited beyond four variables:
- from the caller: `HOME`, `PATH`, `XDG_RUNTIME_DIR` and `LANG` (default `C.UTF-8`);
- the validated `common.env` keys;
- `AEVRA_PROFILE=<stack>`, plus `AEVRA_ALLOW_TESTING_PROFILE=1` for a `status: testing` profile (none today);
- `AEVRA_MODEL_BASE_URL=http://127.0.0.1:8080`, the profile's own loopback URL. `AEVRA_CORE_BASE_URL` is never set;
- `ASSISTANT_HARNESS_STATE_DIR=<state>/aevra-core-stack/harness` for both stacks (ADR-260), `ASSISTANT_AUTH_FILE=<AEVRA_PRINCIPALS_FILE>`, `ASSISTANT_WEB_AUTO_SESSION` (from `AEVRA_WEB_AUTO_SESSION`, default 1), `ASSISTANT_ATTACHMENTS_SPOOL_DIR=<state>/aevra-core-stack/attachment-spool` (on disk, so a 50 MiB upload never sits in the RAM-backed `TMPDIR`);
- `ASSISTANT_VOICE_ENABLED`, `ASSISTANT_VOICE_OFF_REASON`, `ASSISTANT_VOICE_PURPOSE=personal_local_product`, `ASSISTANT_VOICE_MANIFEST=<state>/<stack>/voice/manifest.json`;
- `WEB_CONCURRENCY=1`, `TMPDIR=/dev/shm` (the voice runtime requires it) and `PYTHONDONTWRITEBYTECODE=1`.

systemd itself adds its usual per-unit variables (`INVOCATION_ID`, `SYSTEMD_EXEC_PID`, `MANAGERPID` and similar). They carry no secrets.

## 7. Switching stacks

Since ADR-205 (2026-12-07), switching can be started from four places. All of them end in the same guard command, which runs under one lock: it checks the target first, downs the other stack (and any leftover of the target), ups the target, and restores the previous stack if the up fails. Exit 3 means nothing was stopped; exit 4 means something changed. An interrupt (exit 130) only cleans up the target: the previous stack is not started again, so check `aevra stack status` (section 13).

```bash
stacks/bin/aevra-stack switch unrestricted --features   # guard directly
aevra stack switch unrestricted                          # CLI (always --features)
aevra-shell switch unrestricted                          # launcher; `aevra-shell` alone starts the default profile
```

- From the web UI or the desktop app, use the profile panel.
  - The app only writes `$XDG_RUNTIME_DIR/aevra-switch/request.json`.
  - The `aevra-switch.path` systemd user unit from aevra-shell then runs `aevra-shell handle-request`, outside the app's cgroup.
  - Without aevra-shell installed, the route answers 409 `switch_unavailable`.
  - A `request.json` older than 120 s means the handler is not running: `GET /api/v1/harness/stack/switch` reports `stale_request: true` (not pending), the panel offers the switch again, and the next request replaces it. If the handler starts later, it refuses such a request as `request_expired`, so nothing switches late.
  - Before calling the guard, `handle-request` reads `aevra-stack status --json` like `aevra-shell switch`: Docker not answering fails with `docker_unavailable`, and port 7090 held while no Aevra app unit runs (for example aevra-desktop running its own backend) fails with `port_7090_busy`. Both exit 3 with nothing changed.
  - `aevra-switch.service` has `TimeoutStartSec=3600`: a failed switch plus the restore of the previous stack can exceed 25 minutes in the worst case. A stop of the service or that timeout sends SIGTERM; the guard cleans up the target and exits 130, and `handle-request` records `interrupted`. A SIGKILL after `TimeoutStopSec` (300 s) or an OOM kill is recorded as `interrupted` by `finish-request` (ExecStopPost). In both cases the previous stack is not restarted.
  - The page stops waiting with "not picked up" after 60 s in the queue, "unreachable" after 15 minutes with neither `/healthz` nor the switch route answering (a typical switch takes one to two minutes; the guard's limits allow a slow good switch about 14 minutes, plus up to 15 more for the voice manifest), and "timeout" after 25 minutes. After "unreachable" or "timeout" the switch or a restore may still be running on the host; aevra-shell's desktop notification reports the final result.
- Read the outcome:
  - `$XDG_RUNTIME_DIR/aevra-switch/state.json` holds `running`, `done` or `failed`, with the guard's exit code, `request_invalid`, `request_expired` (the request was more than 120 s old or ahead of the clock; nothing changed), `config_invalid`, `docker_unavailable`, `port_7090_busy` (nothing changed) or `interrupted` (the target was cleaned up if the guard got to it; the previous stack may not be running: check `aevra-shell status`);
  - the journal shows the `aevra_stack_switch from=… to=… state=… code=… restored=…` line.
- The two-step manual form still works: `stacks/bin/aevra-stack down core`, then `up unrestricted`.

Either app logs `deployment_profile_selected profile=<profile> status=approved`. Chats, files, memory and settings are the same after a switch, and any chat can go on (ADR-260). The old `/api/v1/chat` and conversation routes still answer 409 `profile_not_active` for a stored conversation of the other profile. The desktop app and the CLI need no change when you switch: both talk to `127.0.0.1:7090`.

## 8. Stopping

`stacks/bin/aevra-stack down <stack>` does the following:
1. Stops the app unit with `systemctl --user stop aevra-app-<stack>.service` and then runs `reset-failed`. SIGTERM goes to uv, which forwards it to the app; voice joins its workers before chat closes. Whatever is still in the unit's cgroup after 60 s gets SIGKILL, so no voice or bwrap worker survives.
2. Reads the latest invocation's journal for the voice lifecycle events. It reports only the result, never the log text: `voice=clean`, `quarantined`, `not_started` or `unknown`. `quarantined` or `unknown` (also when the journal cannot be read) is logged as a warning.
3. If a legacy `aevra-app` container exists (a stack started before option A), stops it with `docker stop --time 60` and reads its container log the same way.
4. Stops `aevra-llama` (30 s), then runs `docker compose down --remove-orphans`.

Stopping a stack that is not running is a no-op. If `systemctl --user` cannot answer, `down` still stops llama and exits 4 with `aevra_stack_app_unit_unknown`.

### 8.1 Measurement lock (ADR-222 section 8.8)

On 2026-12-17 the pre-registered file-code r1 run lost its last 17 cases because another session ran `aevra-stack down core` in the middle of it. A live benchmark run now holds a per-stack lock file, and the guard refuses to change any stack while it is held.

- File: `<AEVRA_STATE_DIR>/<stack dir>/measurement.lock` (for example `~/.local/state/aevra-stacks/aevra-core-stack/measurement.lock`), mode 0600, one JSON object: `owner` (short label: session or runner name), `purpose` (free text, up to 160 characters), `pid`, `pid_ns` (the runner's pid namespace, `pid:[inode]` from `/proc/self/ns/pid`), `pid_start` (the process start time from `/proc`, so a reused pid is not taken for the runner), `started_at`, `expected_end` (ISO-8601 UTC), `stack` and a random `token`.
- `up`, `down` and `switch` of **either** stack check both lock files under the guard's flock, before any host command. Both stacks share the GPU and the container names, so changing either disturbs a measurement. This covers every path that ends in the guard: `aevra stack switch|stop`, `aevra-shell switch`, and the web/desktop profile panel through `aevra-switch.service`. The guard has no `restart`; a restart is a `down` plus an `up`, and both refuse. `status`, `preflight` and `config` change nothing and ignore the lock.
- Live lock (the pid runs and is still the same process): exit 3, nothing changed, and one line names the holder and the end time:
  `aevra_stack_refused command=down code=measurement_lock_held overdue=0 owner="bench-r2" pid=12345 purpose="ADR-222 §8 r2" stack=aevra-core-stack started_at="…" until="2026-12-18T02:00:00+00:00"`.
  `overdue=1` means `expected_end` has passed while the runner still lives; it still refuses. Ask the session named in `owner` before doing anything.
- Stale lock (the pid is gone or now belongs to another process): logged as `aevra_stack_measurement_lock_stale … effect=ignored` and the command goes on. The guard never deletes the file; the next runner that takes the lock removes it.
- Foreign lock (`pid_ns` differs from the guard's own pid namespace, or the guard cannot read its own, for example under `bwrap --unshare-pid`): a pid only names a process inside one namespace, so the guard cannot tell whether the runner lives. It refuses with `measurement_lock_foreign` (same holder labels, exit 3) and never calls such a lock stale, even after the runner died; remove the file by hand once you are sure.
- Invalid lock (not a small regular JSON object of yours with a pid between 1 and 4194304 and a `pid_ns` label, or a symlink): `measurement_lock_invalid stack=…`, exit 3. Nobody can tell whether a measurement still runs, so check `ps` and remove the file by hand once you are sure.
- `llama-pause` (section 8.2) refuses on a measurement lock like `down`, with one exception (ADR-228): a runner that measures an exclusive GPU job passes `--measurement-token <token>` (the `token` its `MeasurementLock` wrote), and the pause goes on only when every live lock on both stacks is that runner's own (`aevra_stack_measurement_lock_pause_allowed …`, the token is never logged). Another live lock (for example ADR-221 S0), a foreign or invalid lock, a stale own lock or a wrong token still refuse (`measurement_lock_held`, `measurement_lock_foreign`, `measurement_lock_invalid`, `measurement_token_unmatched`, `measurement_token_invalid`). An app job never has a token.
- `llama-resume` never refuses on a lock: it only gives back CORE, which cannot hurt a measurement more than leaving it stopped. It logs `aevra_stack_measurement_lock_resume_allowed command=llama-resume code=… owner=… pid=…` and goes on.
- `--override-measurement-lock` (on `up`, `down`, `switch` and `llama-pause` only) is **for the owner only**: it goes on despite a live, foreign or invalid lock, logs `aevra_stack_measurement_lock_overridden command=… code=… owner=… pid=…` and leaves the file in place. The measurement is then broken; record that in its ADR. Agents and other sessions never pass this flag.

Runners take the lock with `benchmarks/measurement_lock.py`:

```python
from benchmarks.measurement_lock import MeasurementLock, MeasurementLockRefused, probe_app, probe_core

with MeasurementLock("core", owner="file-code-r2", purpose="ADR-222 §8 r2", expected_seconds=3 * 3600) as lock:
    for case in cases:
        health = probe_core().as_record()  # GET 127.0.0.1:8080/health, about 1 ms
        ...                                # run the case; store health next to its result
        if not lock.held():                # the owner overrode or removed the lock
            ...
```

- `MeasurementLock` holds the guard's flock (`$XDG_RUNTIME_DIR/aevra-stack.lock`) while it checks the old lock and creates the new one with `O_EXCL`, so a guard command either finishes before the lock exists or sees it. It refuses (`MeasurementLockRefused`, finite `code`) with `measurement_lock_held` (holder labels in `details`), `measurement_lock_foreign` (a lock from another pid namespace; it is never removed as stale), `measurement_lock_invalid`, `pid_namespace_unknown` (the runner's own `/proc` is not its own, so the guard could not check its pid), `stack_operation_in_progress` (an `up`/`down`/`switch`/`llama-pause`/`llama-resume` is running), `core_paused` (the guard's CORE pause record `$XDG_RUNTIME_DIR/aevra-gpu-state.json` exists, readable or not: CORE is down for an exclusive GPU job, section 8.2), `runtime_dir_missing`, `state_root_unknown` (no `AEVRA_STATE_DIR` in stack.env and none passed), `stack_state_missing`/`stack_state_permissions`, or an argument code (`owner_invalid`, `purpose_invalid`, `expected_seconds_invalid` above 7 days, `stack_unknown`). A stale lock is removed and logged as `measurement_lock_stale_removed`.
- Leaving the `with` block, also on an exception or Ctrl-C, removes the file only if it still carries this runner's token. A SIGKILL leaves a stale lock, which the guard ignores.
- `probe_core()` and `probe_app()` (`127.0.0.1:7090/healthz`) never raise for network errors; they return `ok`, `status`, `reason` (`ok`, `http_<status>`, `connection_refused`, `timeout`, `unreachable`), `latency_ms` and `checked_at`, and accept loopback `http` URLs only. llama answers 503 while it loads the model.

### 8.2 Pausing llama for an exclusive GPU job (ADR-228, draft)

`llama-pause` and `llama-resume` stop and restart **only** the `aevra-llama` container, so one GPU job (a clip) can use the whole card while the app unit keeps running and answers `core_paused`. Both run under the guard's flock. `llama-pause` is refused unless clips or songs are on (`ASSISTANT_VIDEO_GENERATION_ENABLED=1` or `ASSISTANT_MUSIC_GENERATION_ENABLED=1`). The GPU job broker (section 8.3) calls them for approved app jobs; by hand they are for recovery and measurement. **Both stop CORE: do not run them while another session measures, and never on the owner's host without an owner-scheduled window.**

```bash
stacks/bin/aevra-stack llama-pause core --job <job id> [--seconds 1..2700] [--measurement-token <token>]
stacks/bin/aevra-stack llama-resume core [--job <job id>] [--worker-pid <pid>] [--timeout 1..900]
```

`llama-pause <stack> --job <id>`:
1. Collects every refusal before changing anything (exit 3, all codes logged): `pause_job_invalid` (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`), `pause_seconds_invalid`, `exclusive_jobs_disabled keys=…` (neither switch is `1` in `common.env`), `app_flag_not_loaded keys=…` / `app_environment_unreadable` (the running app was not started with one of them, so it would not fail fast; restart the stack), `core_already_paused`, `gpu_state_invalid`, `switch_in_progress` (an ADR-205 `processing.json`, or a `request.json` younger than 120 s), `core_not_running` (llama not `running`+`healthy`), `other_stack_present`, `app_unit_not_active`, `systemd_user_unavailable`, `app_gpu_resident` (the app unit's cgroup holds GPU memory: voice ASR resident or a short image lease), `foreign_gpu_over_budget`, `gpu_attribution_unavailable`, `gpu_probe_failed`, and the measurement-lock codes of section 8.1.
2. Writes the record `$XDG_RUNTIME_DIR/aevra-gpu-state.json` (0600, atomic) with `state=pausing`, `job`, `started_at`, `expected_end` (now + `--seconds`, default 2700; the app turns it into `Retry-After`). From now on the app answers `core_paused`.
3. `docker compose stop --timeout 30 aevra-llama`. The app unit is not touched.
4. Waits up to 60 s until llama is stopped, free VRAM is at least 14336 MiB and foreign GPU use at most 1024 MiB, then writes `state=paused`.
- If the stop fails, the GPU is not released in time, or the command is interrupted, the record becomes `state=failed` with `code` (`llama_stop_failed`, `gpu_release_unverified`, `interrupted`) and exit 4/130. llama stays down; two models never share the card. Recover with `llama-resume`.

`llama-resume <stack>`:
1. Refuses on bad arguments (`pause_job_invalid`, `resume_seconds_invalid`, `worker_pid_invalid`) or a record it cannot act on: `core_not_paused` (no record, without `--job`), `gpu_state_invalid`, `gpu_state_stack_mismatch`, `llama_already_running` (llama runs but is not healthy), `other_stack_present`.
   With `--job <id>` (the broker and its dead-man timer always pass it) a missing record or a record of another job is a **no-op**, exit 0, logged as `aevra_stack_llama_resume_skipped stack=… job=… reason=core_not_paused|pause_job_mismatch`: a late timer never touches a newer job's pause.
2. A record beside a llama that already runs **healthy** is stale (a pause or resume died after llama came back, or llama was started by hand): it is removed, `aevra_stack_gpu_state_stale_cleared stack=… state=… job=…` is logged, exit 0.
3. Polls every 2 s, up to `--timeout` (default 180 s), until all gates pass: the job's worker (`--worker-pid`, pinned by its start time) has exited (`worker_running`), no native llama (`native_core_running`), port 8080 free (`port_busy`), image present (`image_missing`), free VRAM at least 14336 MiB (`gpu_release_unverified`), foreign GPU use at most 1024 MiB (`foreign_gpu_over_budget`, for example lustra), MemAvailable at least 14 GiB (`memory_insufficient`, `memory_probe_failed`). At the deadline it refuses with every code (exit 3), keeps `state` and writes the first code into the record: CORE stays down rather than oversubscribe the GPU.
4. Writes `state=resuming`, then `docker compose up --detach --wait --wait-timeout 600 --no-recreate --no-deps --pull never --no-build aevra-llama`: the container created by `up` starts again, so its B4 command is unchanged.
5. If the start fails or llama is not healthy: llama is stopped again, the record becomes `state=failed` with `llama_start_failed`/`llama_unhealthy`/`interrupted`, exit 4/130.
6. Re-reads free VRAM (dictation needs 5632 MiB) and logs `voice_headroom=ok` or the reason (a warning only: the app measures again when dictation is used), then removes the record. The app serves chat again on its next request.
- `--lock-wait 0..1200` (only on `llama-resume`, default 0): wait up to that many seconds for another guard command's flock (logged once as `aevra_stack_lock_waiting seconds=…`) instead of refusing `stack_lock_busy` at once. The broker's dead-man passes `--lock-wait 960`, so it still gets its retry when it fires while the handler's own resume holds the flock. Out of range: `lock_wait_invalid`.

While a record exists, `up` and `switch` of either stack refuse with `core_paused stack=… state=…` (resume or `down` first). `down <stack>` removes that stack's record (or an unreadable one) after the stack stopped. While the GPU broker's handler runs a job (`$XDG_RUNTIME_DIR/aevra-gpu/processing.json` exists and a process holds `handler.lock`), `up`, `down` and `switch` refuse with `gpu_job_active`: cancel the job in the web UI or run `systemctl --user stop aevra-gpu.service` (its handler stops the worker and still resumes CORE) first. A leftover `processing.json` whose `handler.lock` nobody holds does not block. `status`, `preflight` and `config` ignore it. A reboot clears it (`$XDG_RUNTIME_DIR` is a tmpfs). The app reads an unreadable record as paused (fail closed), and the record of the other stack as not paused.

Not measured: pause-to-healthy-resume time on the real host (ADR-228 §7, 10 runs warm and 10 cold page cache, owner window, CI runners paused).

### 8.3 GPU job broker (ADR-228 §5, draft)

The app never runs the guard or a worker. For an approved exclusive GPU job it writes `$XDG_RUNTIME_DIR/aevra-gpu/request.json` (`{id, job_kind, stack, eta_seconds, requested_at}`, never a command; `eta_seconds` 1..2700 is the bound printed on the owner's approval card); the user units `aevra-gpu.path` / `aevra-gpu.service` run `stacks/bin/aevra-gpu-broker handle-request`, which: takes `handler.lock`, validates the request (`request_invalid`, `request_expired` after 120 s), refuses before any change (`config_invalid`, `job_kind_unavailable`, `worker_unavailable`, `job_dir_invalid`, `deadman_unavailable`), arms a dead-man timer `aevra-gpu-deadman-<id>` that runs `llama-resume <stack> --job <id> --timeout 180 --lock-wait 960`, runs `llama-pause`, runs the worker the owner listed for that job kind in its own process group for at most `min(eta_seconds, max_seconds)`, stops the whole group (TERM, 10 s, KILL), **always** runs `llama-resume <stack> --job <id> --timeout 180`, disarms the dead-man after a successful resume, and writes `state.json` (`pausing`, `running`, `resuming`, then `done`, `failed` with a code, or `cancelled`). `ExecStopPost` runs `finish-request`: after a killed handler it resumes CORE and records `interrupted`. **Do not install or start it while another session measures, and never without an owner-scheduled window.**

Install (owner):

```bash
stacks/bin/aevra-gpu-broker install-units            # writes 3 units into ~/.config/systemd/user (0644)
systemctl --user daemon-reload
systemctl --user enable --now aevra-gpu.path
```

Worker list `~/.config/aevra/gpu-workers.json` (owner-only file, mode 0600, at most 16 KiB; no entry means the kind is refused with `job_kind_unavailable`); `stacks/gpu-workers.json.example` shows the format:

```json
{"version": 1, "workers": {"image": {"argv": ["/abs/path/to/worker", "--job", "{job_dir}"], "max_seconds": 120, "mem_floor_mib": 2048}}}
```

- `argv[0]` is absolute and executable; `{job_dir}` may only be a whole argument and becomes `~/.local/state/aevra/gpu-jobs/<id>` (0700, created by the app with the job's inputs; the worker writes its outputs and `worker.log` there).
- `max_seconds` 1..2700: the host's ceiling for that kind. The worker is stopped (`gpu_job_timeout`) after `min(eta_seconds, max_seconds)`, so it never runs longer than the approval card said. `mem_floor_mib` 0..65536 (default 2048): below it MemAvailable stops the worker (`gpu_job_memory_floor`).
- The worker gets only `HOME`, `PATH=/usr/local/bin:/usr/bin:/bin`, `LANG=C.UTF-8`, `CUDA_VISIBLE_DEVICES=0`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `PYTHONNOUSERSITE=1`, stdin `/dev/null`, cwd = the job dir.

App side (clips or songs on): `POST /api/v1/harness/gpu/jobs {job_kind, eta_seconds}` (host only, not over the tailnet; not for `video`, which starts only through `POST /generations`, section 8.4) opens an approval card; the web UI shows it in the GPU strip, and only after "Đồng ý, chạy ngay" or "Đồng ý, chờ lúc không ai dùng" does the job queue (FIFO, 1 running and 3 waiting; a person has at most 4 unfinished jobs, and one that waits for a quiet time counts only for its owner). `POST /gpu/jobs/{id}/decision` takes `"when": "quiet"` (default `"now"`): the job then begins once nobody has used CORE for 15 minutes, or at once with `POST /gpu/jobs/{id}/start` ("Chạy ngay" in the strip; host only, like all of `/gpu/jobs`); after 12 hours without a quiet time it fails with `gpu_job_never_quiet`. A job that waits for a quiet time does not block `POST /stack/switch`, and a restart of the app loses it. While CORE is down the UI shows a banner with the expected return time and locks the composer and voice. `POST /stack/switch` answers `409 gpu_job_active` while a job is queued or running. Before it pauses chat, the app reads every stack's measurement lock (read-only, the #245 rules) and fails the job with `measurement_lock_held`, `measurement_lock_foreign`, `measurement_lock_invalid` or `measurement_lock_unverified` (no guard state root in `ASSISTANT_HARNESS_STATE_DIR`), so a registered run never sees `core_paused`. A job directory is deleted only after the host is done with it; one left by an app restart mid-job is swept by the next job while the host is idle. Codes the app adds: `gpu_broker_unavailable` (units not installed), `gpu_broker_not_running` (nobody took the request within 60 s; it is withdrawn), `gpu_broker_lost`, `gpu_broker_busy`, `gpu_job_admission_timeout` (the chat turns did not leave CORE within 240 s; a job for a quiet time waits for the next one instead), `gpu_job_timeout`, `approval_unavailable` (no workspace catalog).

Check and recover:

```bash
systemctl --user status aevra-gpu.path aevra-gpu.service
journalctl --user -u aevra-gpu.service -n 50        # aevra_gpu_broker_state id=… kind=… state=… code=…
systemctl --user list-timers 'aevra-gpu-deadman-*'  # empty after every successful job
stacks/bin/aevra-gpu-broker finish-request          # by hand only while aevra-gpu.service is inactive or failed
```

A `failed` job with `core_resume_failed` leaves the guard record and the dead-man in place: chat stays `core_paused` and the dead-man tries once more (waiting for the flock if needed); if that also fails, chat stays paused until the owner acts. Fix the cause (section 8.2 step 3 codes in the journal), then `stacks/bin/aevra-stack llama-resume core --job <id>`, or `down`/`up`.

Remove: `systemctl --user disable --now aevra-gpu.path`, delete `aevra-gpu-dir.service`, `aevra-gpu.path`, `aevra-gpu.service` from `~/.config/systemd/user/`, `systemctl --user daemon-reload`.

Exit codes of `aevra-gpu-broker`: 0 done or cancelled (or nothing to do), 2 usage, 3 refused before any change, 4 failed after CORE was touched, 130 interrupted. Log lines start with `aevra_gpu_broker_` (`request`, `state`, `deadman_armed`, `deadman_disarmed`, `worker_started`, `worker_finished`, `resume_failed`, `recovered`, `refused code=…`); they carry ids, kinds, states and codes only, never argv, paths or worker output.

### 8.4 Turning on video (ADR-227 §17)

`POST /generations` with `kind: "video"`, or `kind: "dialogue"` for a spoken clip (ADR-235), is the only way to start a clip. Each one waits for its own approval card. The card can be answered only on the host itself (`/gpu/jobs` is not served over the tailnet) and expires after 5 minutes. Chat and voice are away from the approval until CORE is back: 13 minutes at most by the card for a silent clip of up to 5 seconds (the longest measured worker took 293 s), 28 minutes for a silent clip of 30 seconds, up to 42 minutes for the longest spoken clip; the card shows the time of that clip. The registered run failed its memory gate G3 (ADR-227 §11.5.1: VRAM 44 MiB over, swap growth 5 096 MiB); the owner accepted that on 2026-12-27.

Do this in an owner-scheduled window, with no measurement running, from the production checkout:

1. Check the 31 GB of weights once (reads everything; `<models>` is `ASSISTANT_MODEL_STORE`, or `models` in the checkout):

   ```bash
   uv run --no-sync python scripts/video_model_verify.py --models-root <models>
   ```

2. Name the worker for the broker. Copy the example, replace the three placeholders with absolute paths (drop the `--model-store` pair when `ASSISTANT_MODEL_STORE` is not set), and close the file:

   ```bash
   install -m 600 stacks/gpu-workers.json.example ~/.config/aevra/gpu-workers.json
   "${EDITOR:-nano}" ~/.config/aevra/gpu-workers.json
   ```

   `/<checkout>` is this checkout, `/<home>/.local/bin/uv` is the output of `command -v uv`, `/<drive>/Aevra-models` is the value of `ASSISTANT_MODEL_STORE`. The broker passes neither `common.env` nor `~/.local/bin` to the worker, so both paths must be written here.

3. Install the broker units (section 8.3). They carry this checkout's path; run `install-units` again after moving it.

   ```bash
   stacks/bin/aevra-gpu-broker install-units
   systemctl --user daemon-reload
   systemctl --user enable --now aevra-gpu.path
   ```

4. Turn on clips and pictures in `common.env`, then restart the stack:

   ```bash
   # ASSISTANT_IMAGE_GENERATION_ENABLED=1
   # ASSISTANT_VIDEO_GENERATION_ENABLED=1
   stacks/bin/aevra-stack preflight core --features
   stacks/bin/aevra-stack down core && stacks/bin/aevra-stack up core
   ```

   `ASSISTANT_WORKSPACE_CONFIG_FILE` must also be set, with a workspace of the owner: the approval card of a clip is kept in the workspace catalogue, and without it every clip is refused with `approval_unavailable`. No other switch is needed. Longer clips, spoken clips, voices with feeling, matching mouths, sounds and music come with clips when their parts are on this machine (section 2.1, **Clips**). Write `"max_seconds": 2700` for the `video` worker in step 2 for spoken clips, and at least 1500 for silent clips of 6 to 30 seconds.

5. Open `/api/v1/harness/status` in the web session: `video.available` must be `true`. Otherwise `video.reason` names the missing part (`video_weights_missing`, `generation_capability_unavailable`, `approval_unavailable`, `gpu_broker_unavailable`, …). The worker list of step 2 is read only by the broker, so a mistake there shows as `config_invalid`, `job_kind_unavailable` or `worker_unavailable` after the approval, before CORE is touched.
6. Make one clip and watch the host side. RAM is the first thing to check: the worker needs 20 GiB MemAvailable once llama has stopped.

   ```bash
   journalctl --user -fu aevra-gpu.service
   systemctl --user list-timers 'aevra-gpu-deadman-*'   # empty after the job
   ```

The host starts `scripts/video_job_run.py`, which checks the request, the pinned files, VRAM and RAM again and then becomes `uv run scripts/video_generation_worker.py` in the same process group. The job directory holds `request.json` (with the prompt), `first_frame` (or `first_frame_00`, `first_frame_01`, … for a clip of several shots and, at the end, `sound.wav` and `lines.ass` for a spoken clip), `frames.rgb`, `receipt.jsonl` and `worker.log`; it is deleted when the job ends. If the app stops in the middle, the directory stays until the next job sweeps it.

Cancelling a clip withdraws its card or stops the worker, and answers only after CORE is back. If CORE does not come back (`core_resume_failed`), the clip is lost and section 8.3 applies.

Switch off: set `ASSISTANT_VIDEO_GENERATION_ENABLED=0` and restart the stack. Kept clips stay. To remove the host side too, remove the units (section 8.3) and `~/.config/aevra/gpu-workers.json`.

### 8.5 Several answers at once (ADR-258)

llama runs with 4 places that share one memory of 32,768 tokens (`--parallel "4"` and `--kv-unified` in both compose files). When that memory runs full, llama.cpp ends **every** answer that is being written, so the app books the room of each call before it sends it (`apps/harness/core_pool.py`). Hence:

- `PLACES` in `apps/harness/core_pool.py` and `--parallel` in both compose files are the same number; `tests/test_stack_compose.py` checks it.
- The booking lives in one app process. Two apps on one llama do not know each other's calls: use a trial app, a measurement script or the load test only while nobody uses the live app.
- The app and llama may be changed in either order. New app with the old llama: calls wait inside llama. Old app with the new llama: one answer at a time, as before.
- With 4 places a turn may work with tools for 480 s, with one place 300 s. The tools of the MCP servers serve one turn at a time: the next one waits 20 s and then answers without them.
- An exclusive GPU job (section 8.3) waits until all places are empty.

App log lines (counts only):

| Line | Meaning |
|---|---|
| `core_room_waited ms=… tokens=… free=… behind=…` | a call waited for room; `behind=True` is background work. Many long waits mean the machine is full |
| `core_room_uncounted` | CORE did not count the prompt, so the call booked everything and ran alone |
| `core_room_short booked=… used=…` | **an alarm**: the prompt was longer than booked. Report it |
| `core_room_broken tokens=…` | **an alarm**: llama ran full before the answer began and the call was sent once more. Something else used this llama, or the booking is wrong |

In `docker logs aevra-llama` the line `Context size has been exceeded.` means the same as the last row. `failed to find free space in the KV cache` alone is no fault: llama then clears idle places first.

Measured 2027-01-01 with 4 places: 9,737 MiB used, 6,205 MiB free, at least 5,646 MiB free under load. Dictation needs 5,632 MiB free. With less, use 3 places (saves about 50 MiB).

**Back to one place:** `PLACES = 1` in `apps/harness/core_pool.py`; `--parallel "1"` and no `--kv-unified` in both compose files; the same in `tests/test_stack_compose.py`; then `stacks/bin/aevra-stack down core` and `up core`. With `PLACES = 1` the app books nothing. No stored data changes.

**Load test** (how many people one machine carries; steps of 1, 2, 4, 8 and 16 made people, 3 minutes each):

```bash
uv run --no-sync python -m benchmarks.load_many_people --stop-file <file> --out report.json
uv run --no-sync python -m benchmarks.load_many_people --stop-file <file> --out report.json \
    --app http://127.0.0.1:7199 --tokens <file> --app-log <file>   # a trial app that runs already
```

- Without `--app` it starts its own app from this checkout, with an empty state and the web search off, and removes both at the end. `--app` never takes port 7090; it needs one token a person (a line each) and "Cho Aevra ra mạng" turned off in the trial app.
- It takes the measurement lock (section 8.1), so `up`, `down` and `switch` refuse meanwhile. It begins only when the live app called the model for the last time at least 5 minutes ago and all places are idle.
- It ends at once with exit code 3, and keeps the steps that are done, when the stop file appears or the live app calls the model.
- `serves: true` means that no message failed and that 95 % of the first words came within 15 s. `--dry` uses a made CORE and says nothing about the real speed.

### 8.6 Answers that go on after an interruption (ADR-259)

An answer asked from the web page runs without its page and is kept in `<AEVRA_STATE_DIR>/<stack>/harness-turns/` until it is done. After a restart of the app or of llama it goes on by itself. Hence:

- `down` and `up` no longer lose an unfinished answer, if `up` comes within 24 hours. After a crash the app does not start by itself (`Restart=no`); the answer waits for the next `up`.
- `down` may take longer: up to 20 s for open streams and 15 s to put the turns away. The unit allows 60 s.
- **The two stacks share their turns** (ADR-260). An answer that was broken off by a switch goes on with the model that runs now.
- Each account has one folder, each answer one file (`.jsonl` while it is written, `.done` for at most 6 hours after that). They hold questions and results of tools: treat them like chats. The folder may be deleted while the app is stopped; only unfinished answers are lost.
- **Before an update:** nothing to do. A changed prompt makes CORE answer that step again; an answer that can no longer go on ends with `turn_changed` and shows the files it had made.
- `/status` shows "Làm tiếp câu trả lời sau khi gián đoạn". It is off when the folder cannot be opened; answers then live in their stream as before.

| Log line | Meaning |
|---|---|
| `turns_started kept=… durable=…` | how many answers the app found; `durable=False`: the folder could not be opened |
| `turn_interrupted reason=core_lost` | llama was gone; the answer waits for it |
| `turn_waits … unclean=…` | waits for its turn to go on. After two unclean ends it stops with `turn_gave_up` |
| `turn_leftovers_removed count=…` | files half made before a crash were removed; they are made again |
| `turn_drifted` | the second run wanted another file than the first; nothing was made |
| `turn_record_dropped code=…` | no room or too large: the answer goes on but would not survive a restart |
| `turns_closed kept=… late=…` | the stop; `late` above 0 means some did not end in time |

## 9. Logs and troubleshooting

**App logs** go to the user journal:

```bash
journalctl --user -u aevra-app-core.service -f          # follow the running app
journalctl --user -u aevra-app-core.service -I          # the latest run only
journalctl --user -u aevra-app-unrestricted.service --since -1h
systemctl --user status aevra-app-core.service          # state, main PID, cgroup
```

The unit is transient and started with `--collect`, so it disappears after it stops, but its journal stays. **llama logs**: `docker logs aevra-llama`.

| Symptom | Check |
|---|---|
| `up` fails with `app_unit_start_failed` | `systemd-run` refused: a unit of that name exists, or uv cannot be executed. Check `systemctl --user status aevra-app-<stack>.service` and that `uv` is on the guard's `PATH`. |
| `up` fails with `app_unit_failed` | the app exited during start. Read `journalctl --user -u aevra-app-<stack>.service -I`, for example an invalid profile, a principals file problem or port 7090 taken after the preflight. |
| `up` fails with `app_health_timeout` | the app ran for 180 s without answering `/healthz` with 200. Read the journal. |
| `up` fails with `common_env_*` after llama started | `common.env` was edited during the start; fix it and run `up` again. |
| Microphone or PDF/image upload says unavailable | look for `attachments_unavailable` or a voice reason in the journal; check `/usr/bin/bwrap` and `pdftoppm` exist and that `bwrap --unshare-all --ro-bind / / true` works as the owner. |
| `preflight` says `app_unit_present` after a crash | `stacks/bin/aevra-stack down <stack>` clears it (stop and reset-failed). |

## 10. Voice

- Dictation and read-aloud only. Voice conversation (mode C) is not enabled.
- The groups load on the first microphone or speaker click. They release after 120 s idle, at the 480 s group cap, or on "Tắt giọng nói".
- To start without voice: `stacks/bin/aevra-stack up core --no-voice` (reason `operator_disabled`). Sent recordings and videos use the same speech model, so they are off too (`/status` `attachments.media` is null).
- The manifest is rewritten at every start. Any edit under the `apps/` or `src/` voice sources after the start makes Prepare fail with `voice_source_changed` until the next `down`/`up`. The app now runs straight from the checkout, so a `git checkout` or edit in `apps/` or `src/` while the stack runs has this effect too, and can break other workers as well; section 11 has the order for an update.
- `data/backups` is never written.
- The voice workers are children of the app, so NVML owned-PID accounting works without a shared PID namespace. The stack's llama-server in its container is recognised by its loopback 8080 listener and gets its own allowance (ADR-201 §2.6, review finding 1).

### 10.1 Quick Tunnel for outside apps (ADR-229 appendix 1)

The container `aevra-quick-tunnel` gives `aevra-` keys a public HTTPS address without a domain. It is not part of `aevra-stack`: `down`/`up` of the core stack leaves it running and keeps its address. Outside app authors read `docs/AEVRA_API_KEYS_REMOTE_GUIDE.md`; send them the current base URL and a key from `aevra keys create --name <app>`.

Start (needs `ASSISTANT_API_KEYS=1` and app `c7a8710` or later):

```bash
docker run -d --name aevra-quick-tunnel --restart unless-stopped --network host \
  --log-opt max-size=5m --log-opt max-file=2 \
  cloudflare/cloudflared:2026.11.0 tunnel --no-autoupdate \
  --metrics 127.0.0.1:20241 --url http://127.0.0.1:7090
```

Keep `--metrics 127.0.0.1:20241`. In a container, cloudflared otherwise opens its metrics port on every address of the host, and with `--network host` other machines on the network can read it. Check: `ss -ltn | grep 20241` shows `127.0.0.1:20241` only.

Current address (the base URL is this plus `/api/v1/harness`):

```bash
docker logs aevra-quick-tunnel 2>&1 | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1
```

The address changes whenever the container restarts: a host reboot, a Docker restart, `docker restart`, or a crash. Send the new one to the apps. The host's local resolver may cache NXDOMAIN for a new name, so check from the host through public DNS; `403` is the expected answer without a key:

```bash
H=<name>.trycloudflare.com; curl -s --resolve $H:443:$(dig +short $H @1.1.1.1 | head -1) -o /dev/null -w '%{http_code}\n' https://$H/
```

With `ASSISTANT_API_KEYS_DOCS=1`, `<address>/docs` shows the Swagger page of the key endpoints, with Try it out, and `<address>/openapi.json` is the same schema for Postman or Insomnia.

Stop: `docker rm -f aevra-quick-tunnel`. Outside apps lose access at once; keys and their data stay. To cut off one app only, run `aevra keys revoke <id>`; the tunnel can keep running.

## 11. Update and rollback

**Putting a new commit into the live checkout.** The app starts its workers (picture safety filter, clip encoder, voice) from the files on disk, so new files under a running app do not fit it. With the commit of ADR-248 the running app then refuses every picture, and a clip that is already filmed is lost at the last step. Always in this order:

1. Run `nvidia-smi`. If it reports a driver/library version mismatch, the system has replaced the NVIDIA driver: do not stop CORE, because it cannot start again until the host is restarted.
2. Check that no clip, picture or song is being made.
3. `stacks/bin/aevra-stack down core`.
4. Put the new commit into the checkout.
5. `stacks/bin/aevra-stack preflight core --features`, and fix what it names.
6. `stacks/bin/aevra-stack up core --features`.

**A part of the app:** section 2.1, "Turn a part off".

**To the commit before ADR-248** (the clean-up of the switches): that code needs the old lines, because there an unset switch means off.

1. Put the old lines back into `common.env`. They were removed on the live host on 2026-12-30; the saved copy is `common.env.bak-before-cleanup-20261230` beside that file.
2. `stacks/bin/aevra-stack down core`. The older code does not read `<AEVRA_STATE_DIR>/settings.json`: the two choices of **Internet và tệp** follow the old lines again, so a choice that was turned off there must be written as `ASSISTANT_KEEP_UPLOADS=0` or `ASSISTANT_WEB_SEARCH_ENABLED=0` and `ASSISTANT_WEB_FETCH_ENABLED=0`; with the internet off also set `ASSISTANT_SEARCH_OPEN_SOURCES=0`, or the older guard refuses the start. An app started without aevra-stack keeps `settings.json` in its own state directory, which the older code refuses: move that file away first.
3. Check out the previous commit and run `up core`.

**To native CORE:**

```bash
stacks/bin/aevra-stack down core            # or unrestricted
uv run --no-sync python scripts/start-model.py --profile core --vision
# then restart the 7095 test web as before
```

**To the container app** (not recommended on this host: voice and PDF/image extraction fail): restore the `app` service in the compose files from git history, build `local-assistant/aevra-stack:local` (section 3) and use the earlier guard.

The existing `docker-compose.yaml`, `docker-compose.web.yaml` and `docker/aevra-web.Dockerfile` are unchanged.

## 12. Security notes

- **Loopback only.** llama binds `127.0.0.1:8080` with host networking and no published port; the app binds `127.0.0.1:7090`.
- **The app is a native process of the owner.** It runs as the owner uid in the owner's user manager, exactly like the native app before the stacks. It has no container boundary, but it no longer needs the D1 relaxations either: no `seccomp=unconfined`, no `apparmor=unconfined`, no `systempaths=unconfined` and no `pid: host` anywhere. Its sandboxing is bwrap on the host (through `bwrap-userns-restrict`) for extraction and the voice workers.
- **Unit settings.** `UMask=0077`, `Restart=no`, `KillMode=mixed` with a 60 s stop timeout. `NoNewPrivileges` is not set, so that bwrap's AppArmor profile transition behaves as for a native process.
- **llama container hardening.** Non-root owner uid, read-only rootfs, `cap_drop: [ALL]`, `no-new-privileges`, default seccomp and AppArmor, only the model and projector mounted read-only.
- **Never root.** The guard refuses to run as root and refuses a `stack.env` with `AEVRA_UID` or `AEVRA_GID` set to 0 (`stack_uid_root`).
- **Secrets.** They come only from `common.env` (mode 0600, outside git):
  - the guard copies the validated values into a 0600 EnvironmentFile in `${XDG_RUNTIME_DIR}` and deletes it once the unit has started, so no value is on a command line;
  - inherited shell variables such as `DATABASE_URL`, `PYTHONPATH` or `AEVRA_CORE_BASE_URL` never reach the app;
  - the user manager's environment (for example `SSH_AUTH_SOCK` or `DISPLAY`) is unset for the unit;
  - compose runs with a clean environment and `--env-file /dev/null`, and never sees `common.env`.
- **Readable by the owner.** `systemctl --user show aevra-app-<stack>.service` and `/proc/<pid>/environ` show the app's environment to the owner uid. This is the same exposure as any native process of the owner.
- **Not changed by the stacks.** Postgres and Qdrant still publish on `0.0.0.0`.

## 13. Exit codes and log lines

| Exit | Meaning |
|---|---|
| 0 | done; for `switch` also `already_active` |
| 2 | usage error |
| 3 | refused before any change (preflight, settings, lock, manifest); for `switch`, nothing was stopped |
| 4 | failed after the stack started changing (rolled back where possible), docker or systemd unavailable, or a command timeout; for `switch`, also a target refusal after a stack was already stopped (the `refused` lines are still logged) |
| 130 | interrupted by Ctrl-C, SIGTERM or SIGHUP. An `up` or the target of a `switch` is rolled back (a second signal waits until that rollback has finished). A `switch` never restarts the previous stack after an interrupt, so it may not be running: check `aevra stack status` |

`switch` details:
- It runs the target's preflight before it stops anything. Only what the downs free is ignored there: the other stack or the target's own leftovers (`other_stack_present`, `stack_already_running`, `app_unit_present`), and, while an Aevra stack is alive, `memory_insufficient`. `port_busy` is ignored only for a port an alive Aevra component holds (7090: an app unit or a legacy app container; 8080: an Aevra llama container), so a foreign holder such as aevra-desktop's own backend refuses with exit 3. The GPU checks count the memory of Aevra's own GPU processes (attributed by cgroup: an app unit or a running stack container) as free; when nothing can be attributed the guard logs `gpu_attribution_unavailable … effect=gpu_checked_after_downs` and leaves `vram_insufficient` and `foreign_gpu_over_budget` to the up. Any other refusal exits 3 with the running stack untouched.
- A target counts as healthy, and is kept, only when its unit is `active`, its `aevra-llama` runs with health `healthy` (or `none`) and `/healthz` answers within about 6 s. Any other trace of the target is a leftover: it is downed and the target started again.
- A failed down of the previous stack exits 4 with `code=stack_stop_failed restored=no`; nothing more is tried.
- An interrupt logs `code=interrupted restored=no` once the previous stack may have been stopped (`restored=n/a` only when nothing was stopped or the previous stack was the target). The target is rolled back; the previous stack is not started again.
- `status --json` prints one object even without docker: `"docker": "unavailable"`, `containers: null` per stack, `active` from the units, exit 0. Plain `status` then logs `containers=unknown` and `docker=unavailable` and exits 4.

All guard lines start with `aevra_stack_`:
- `refused code=…`
- `up stack=… profile=… voice=on|off reason=… app_unit=… port=7090 context_size=…`
- `features stack=… enabled=…` (with `--features`; one `common.env` serves both stacks)
- `switches_without_effect stack=… keys=…` (a warning that names the old lines that change nothing, section 2.1)
- `user_linger_off linger=no|unknown effect=app_unit_stops_at_logout fix=…` (a warning from `preflight` and `up`, never a refusal; section 2, user lingering)
- `dictation_waits stack=… reason=vram_low free_mib=… required_mib=…` (a warning; voice stays on) and `voice_disabled … reason=gpu_unknown`
- `rollback` and `rollback_failed`
- `gpu_attribution_unavailable target=… effect=gpu_checked_after_downs` (a warning from a `switch` whose GPU use could not be attributed to Aevra before the downs)
- `restore_refused stack=… code=…` and `restore_failed stack=… code=…` (the restore of the previous stack after a failed switch)
- `app_unit_unknown`
- `measurement_lock_stale command=… stack=… owner=… pid=… effect=ignored` and `measurement_lock_overridden command=… code=…` (warnings, section 8.1)
- `down … voice=…`
- `llama_paused stack=… job=… seconds=… expected_end=…`, `llama_resume_skipped stack=… job=… reason=…`, `measurement_lock_pause_allowed command=llama-pause stack=… owner=… pid=…`, `measurement_lock_resume_allowed command=llama-resume code=…`, `llama_pause_failed stack=… job=… code=… effect=llama_down_until_resume`, `gpu_release_unverified stack=… code=…`, `llama_resumed stack=… job=… seconds=… voice_headroom=…`, `llama_resume_failed stack=… job=… code=… effect=llama_stopped`, `voice_headroom stack=… state=low reason=…`, `gpu_state_stale_cleared stack=… state=… job=…`, `gpu_state_cleared stack=… reason=down state=…` (section 8.2)
- `switch from=<stack|none> to=<stack> state=done|already_active|failed code=… restored=yes|no|n/a` (`code` is the first refusal or failure code, or `interrupted`; `restored=n/a` when nothing of the previous stack was stopped or the stack that ran before was the target itself; `restored=no` when the previous stack was stopped and not started again: a down failed, the restore failed, or the switch was interrupted after the downs began)
- `status … app_unit=…:<state> app_port=7090` (`containers=unknown` without docker)
- `host active=… native_core=… port_8080=… port_7090=… gpu_free_mib=… mem_available_mib=…` (plus `docker=unavailable` without docker)

They carry codes, counts, ports, unit names, key names and voice-root names only, plus the `owner`, `purpose` and time labels a runner wrote into a measurement lock (quoted, control characters replaced). They never contain values, paths from `common.env` or log text.

## 14. Not yet measured (S8)

None of the following has been measured with the native app yet:
- VRAM and RAM with ASR loaded. The VRAM of the core stack without it was measured on 2027-01-01 (section 8.5).
- Dictation and read-aloud latency.
- B4 prefill and decode compared with native CORE.
- A real scanned Vietnamese PDF. Made scans were measured on 2026-12-31 (ADR-254 section 5).
- That uv forwards SIGTERM so the app's voice shutdown is clean. The first `down` after the cut-over reports `voice=` from the journal.

## 15. Context size and the ladder (prepared, not applied)

**Today: 32 768 tokens, f16 KV cache, unchanged.** Owner decision QĐ-20 (2026-11-30): lower nothing until S8 measures VRAM; if it is short, step to 24K first, then a q8_0 KV cache. Every step needs that measurement, a D14 and TPE-2 S/M rerun, and the owner's approval (AGENTS.md).

**One parameter.** `CONTEXT_SIZE` in `apps/api/runtime/presets.py` is the stack's context size:
- The app plans every request with it, and the finite preset budgets come from `CONTEXT_LADDER[CONTEXT_SIZE]`. A value that is not a rung stops the app at import.
- The guard parses that file (it never imports or runs it), requires the profile's `inference.context_size` in `configs/models.yaml` to be the same integer, and passes it to compose as `AEVRA_CTX_SIZE`. Both compose files use `--ctx-size "${AEVRA_CTX_SIZE:?set by aevra-stack}"`, so a hand-run compose without it, or with it empty, fails instead of letting llama pick the model's full training context.
- `stack.env` (unknown key), `common.env` (locked `AEVRA_` prefix) and the caller's environment cannot set it.
- `up`, `preflight` and `config` refuse a broken or mismatched value (section 5). `stop` and `down` never do: they give compose the placeholder `unread`, which no llama ever receives, so a half-applied change can always be stopped.
- The `up` log line ends with `context_size=…`.

**The ladder.** KV sizes are the plan's estimates (section 3.7 of `docs/AEVRA_AGENT_CAPABILITY_PLAN.md`: 32 KiB per token at f16; q8_0 stores 34 bytes per 32 values, about 53 % of f16). None of them has been measured.

| Step | Context | KV cache | KV estimate | Saved vs today | fast output | balanced reasoning / output | deep reasoning / output |
|---|---|---|---|---|---|---|---|
| 0 (today) | 32 768 | f16 | ~1024 MiB | — | 4096 | 1024 / 8192 | 8192 / 16384 |
| 1 | 24 576 | f16 | ~768 MiB | ~256 MiB | 3072 | 768 / 6144 | 6144 / 12288 |
| 2 | 24 576 | q8_0 (K and V) | ~408 MiB | ~616 MiB | 3072 | 768 / 6144 | 6144 / 12288 |
| (3, only if 2 is still short) | 16 384 | f16 | ~512 MiB | ~512 MiB | 2048 | 512 / 4096 | 4096 / 8192 |

Unlimited keeps reasoning `-1` and uses the remaining context at every step. Balanced reasoning is a quarter of its output since 2026-12-08 (ADR-215: build b11557 cuts thinking at exactly the budget sent, and the model fills it). Rung 3 is in `CONTEXT_LADDER` but is not part of QĐ-20; with q8_0 it would save more than step 2.

**Apply step 1** (after S8 and approval), in one change:
1. Set `CONTEXT_SIZE = 24576` in `apps/api/runtime/presets.py`, and `context_size: 24576` for both profiles in `configs/models.yaml`.
2. Update the literal copies that `tests/test_stack_compose.py::test_context_size_mirrors_equal_the_stack_parameter` lists: the native voice checks in `src/infrastructure/voice/core.py` (two), `src/infrastructure/voice/native.py` and `apps/voice_trial/native.py`, and the fallback label in `apps/harness/static/aevra/ui/composer.js`. The tests also pin today's value (`CONTEXT_SIZE == 32768`); change those assertions in the same change.
3. Run `tests/test_runtime_presets.py`, `tests/test_stack_compose.py`, `tests/test_aevra_stack_guard.py` and the harness and context suites.
4. `stacks/bin/aevra-stack preflight core`, then `down core` and `up core`; the log must show `context_size=24576`.
5. Run S8, D14 and TPE-2 S/M again and record them.

**Apply step 2** on top of step 1: add `--cache-type-k q8_0 --cache-type-v q8_0` to the llama command in both compose files and to `B4_FLAGS` in `tests/test_stack_compose.py`. The preset budgets do not change. In the pinned llama.cpp (5c8854fd8), `--flash-attn` defaults to `auto` and a quantized V cache switches flash attention on (`src/llama-context.cpp`); llama refuses to start if flash attention cannot be used, so check the start log. The quality cost is unknown until D14 and TPE-2 run.

**Rollback:** revert the change in git and run `down`/`up`. Nothing is migrated. Conversation history is kept; after a smaller step a long conversation may exceed the new input limit and is shortened by the history policy or refused, as at any other limit. Recorded benchmark results stay as they are: they were measured at 32 768.

**Other context-related limits are not tied to this parameter:** the 64/192 KiB attachment text limits (`apps/harness/routes.py`), the `max_tokens` request caps (`le=32768`), and the CLI. `calculate_budget(context_size=…)` still takes its budgets from the live `CONTEXT_SIZE`, not from the size it is given.
