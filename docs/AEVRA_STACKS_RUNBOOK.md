# Aevra stacks runbook

**Design:** ADR-201 (sections 2.4, 2.5, 5, 6 and 9), amended by option A on 2026-11-30. **Slice:** S7. **Audience:** the operator running Aevra on the Home Server.

Aevra runs as one of two stacks. Only one can run at a time: there is one 16 GB GPU and one port 8080.

| Stack | Model (`configs/models.yaml`) | Tools | Document input | Voice |
|---|---|---|---|---|
| `aevra-core-stack` | `qwen3.5-9b-core` | existing core tool gates (ADR-181) | native PDF text, plus scanned pages and images through CORE vision | dictation and read-aloud |
| `aevra-unrestricted-stack` | `qwen3.5-9b-unrestricted` (`status: testing`) | none (`tools_not_authorized_for_profile`) | native PDF text only (D3) | dictation and read-aloud |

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
| `stacks/common.env.example` | yes | template for optional app secrets and feature flags |
| `stacks/bin/aevra-stack`, `scripts/aevra_stack.py` | yes | the guard |
| `~/.config/aevra/stacks/stack.env` | **no** | owner paths, uid and gid (non-secret), mode 0600 |
| `<AEVRA_SECRETS_DIR>/common.env` | **no** | app secrets and flags, mode 0600, outside the repo |
| `<AEVRA_STATE_DIR>/<stack>/harness/` | **no** | per-stack chat history (`ASSISTANT_HARNESS_STATE_DIR`) |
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
- keys the stack sets itself: `AEVRA_*`, `ASSISTANT_VOICE_*`, `ASSISTANT_HARNESS_*`, `ASSISTANT_AUTH_FILE`, `ASSISTANT_ATTACHMENTS_ENABLED`, `ASSISTANT_ATTACHMENTS_SPOOL_DIR`, `WEB_CONCURRENCY`, `PATH`, `HOME`, `TMPDIR`, and the `LD_`, `PYTHON`, `NVIDIA_`, `CUDA_` and `UV_` prefixes (`common_env_locked_key`);
- a key without `=` or a value with control bytes (`common_env_invalid_value`);
- a value that starts with a quote (`common_env_quoted_value`).

It names the key, never the value. The guard reads `common.env` again right before it starts the app, so an edit during the llama wait is checked too.

**Principals.** The app reads `AEVRA_PRINCIPALS_FILE` directly as `ASSISTANT_AUTH_FILE`; the file must be mode 0600. Create it with `uv run --no-sync python -m apps.cli.main init` if it does not exist.

**Host tools.** The app uses the host's `/usr/bin/bwrap`, `pdftoppm`, `tesseract`, `ffmpeg` and `/usr/bin/python3.12`, and `uv` on the `PATH` the guard runs with (the preflight refuses with `uv_missing` otherwise). The user's systemd manager must be running (`systemctl --user is-system-running`).

**User lingering.** The app unit lives in the owner's systemd user manager. Without lingering, logind stops that manager when the owner's last session ends (closing the last SSH or desktop session), and the app unit stops with it; the `aevra-llama` container keeps running and keeps about 9 GB of VRAM. `status` then shows `aevra-llama:running:healthy` with `app_unit=…:inactive`, and the web, the desktop app and the CLI fail until `down` and `up` are run again from a new session. `preflight` and `up` check this with `loginctl show-user <uid> --property=Linger` and log a warning, not a refusal: `aevra_stack_user_linger_off linger=no` (or `linger=unknown` when logind cannot answer). The fix is a one-time host setting that the owner runs, the guard never changes it:

```bash
loginctl enable-linger <user>        # run by the owner; check with: loginctl show-user <user> --property=Linger
```

Nothing restarts by itself after a reboot either: llama has `restart: "no"` and the app unit is transient (`Restart=no`), so after a reboot the operator runs `stacks/bin/aevra-stack up <stack>` again.

The stack never runs Alembic.

### 2.1 `common.env` keys

Every opt-in feature of the app is a `common.env` key. A flag is on only when its value is exactly `1`; unset, empty or `0` is off. Two exceptions: `ASSISTANT_AGENT_LOOP` takes `off`, `propose` or `auto` and never `0` or `1`, and `ASSISTANT_WEB_FETCH_ENABLED` and `ASSISTANT_KEEP_UPLOADS` default on and take exactly `0` or `1`. `ASSISTANT_AGENT_LOOP` and `ASSISTANT_API_DOCS` stop the app on any other value, so every preflight checks them, with or without `--features`. Write each value alone on its line: the value is literal, so a trailing comment (`=1 # bật`) becomes part of it. The app reads them once at start, so every change needs `aevra-stack down <stack>` and then `up <stack>`. The guard passes any key it does not lock (section 2) to the app unchanged.

`preflight <stack> --features` and `up <stack> --features` check the prerequisites below before anything starts, so a missing one is a named refusal (section 5.1) instead of an app that dies during start (`apps/api/storage/lifecycle.py`). Without `--features` the guard behaves as before.

None of these features uses the GPU, except `ASSISTANT_IMAGE_GENERATION_ENABLED`, `ASSISTANT_MUSIC_GENERATION_ENABLED` and `ASSISTANT_SOUND_EFFECTS_ENABLED` (one short-lived worker per image, song or clip, below). The usual RAM floor (MemAvailable of at least 14 GiB, `memory_insufficient`) applies with or without them. The RAM of the stage 3 CPU embedder has not been measured.

| Key | Effect in the stack today | Prerequisites (checked by `--features` unless marked *app*) | Rollback |
|---|---|---|---|
| `ASSISTANT_WEB_SEARCH_ENABLED=1` | builds the SearXNG search service. On the core stack chat uses it: the explicit `/search` tool and the O2 agent's `web.search` step, and `/status` reports `web_search` with `chat: true`, reason `explicit_tool` ("bật, chat dùng được" in the UI). On the unrestricted stack (no tool rights) it stays `not_wired`. Turning it on or off changes chat answers on core. **Recommended on (QĐ-13).** | SearXNG listening on `127.0.0.1:8889` (`infras/searxng-server`); no database. The app itself never contacts SearXNG at start | remove the line or set `0`; `/search` and the agent's `web.search` then stop working on core |
| `ASSISTANT_SEARCH_OPEN_SOURCES=1` | search by topic (ADR-246): CORE names the topic of the words, the public sites of that topic are asked first (no key, no account), then Yandex through SearXNG when they are not enough, Mwmbl only when Yandex fails or has nothing, and one ranking orders all results. Off, only SearXNG is asked | `ASSISTANT_WEB_SEARCH_ENABLED=1`. *App:* `ASSISTANT_SEARCH_CONTACT` (a public page or an address, sent to Wikipedia only) for Wikipedia, which is skipped without it; the site ranks of `scripts/build_source_ranks.py` (`~/.cache/aevra/source-ranks/ranks.sqlite`, a 2.3 GB download read once); without the table unknown sites share one low rank | set `0` |
| `DATABASE_URL` | opens the app's Postgres pool; needed by every database feature below. Read it from Vault and never paste it into a tracked file | must start with `postgresql+psycopg://` (any other value stops the app at start); the app's least-privilege runtime role, not the migration role | remove the line; every database feature turns off |
| `ASSISTANT_FILES_ENABLED=1` | file storage (`/files` API); `/status` `files` becomes `not_wired` | `DATABASE_URL`; Alembic revision `0002` to `0006`. *App:* the blob root must match existing allocations | set `0`; stored files and rows stay |
| `ASSISTANT_FILES_ROOT` | blob root for file storage; default `<checkout>/data/files` | *App:* an absolute path whose parent exists and has no symlink ancestor; the last directory is created 0700 if missing and must stay 0700 | remove the line to go back to the default; never move a root that has allocations |
| `ASSISTANT_INGESTION_ENABLED=1` | ingestion worker into Qdrant (stage 3, QĐ-3: keep off for now) | `ASSISTANT_FILES_ENABLED=1`; Alembic `0004` to `0006` with the ingestion grants; Qdrant listening on `127.0.0.1:6333`; `ASSISTANT_INGESTION_CONFIG_FILE`. *App:* the approved embedding selection (`configs/embedding-selected.json` and its approval record) | set `0`; points already in Qdrant stay |
| `ASSISTANT_INGESTION_CONFIG_FILE` | private ingestion credentials | absolute path to a regular file (not a symlink) owned by you, mode 0600 or stricter, one hard link, 1 to 16 384 bytes, JSON with exactly `owner_id` (a UUID) and `api_key` (32 to 512 characters, no whitespace); outside the repository | remove with the ingestion flag |
| `ASSISTANT_RETRIEVAL_ENABLED=1` | read-only retrieval over ingested chunks | `ASSISTANT_INGESTION_ENABLED=1`. *App:* the owned Qdrant collection exists | set `0` |
| `ASSISTANT_GROUNDED_ENABLED=1` | grounded answers over retrieval | `ASSISTANT_RETRIEVAL_ENABLED=1` | set `0` |
| `ASSISTANT_RAG_DEPLOYMENT_ENABLED=1` | database-free harness indexing (`/index`) and the agent `retrieval` tool over the harness Qwen/Qdrant adapters; the app logs `harness_rag_readiness ready=… reasons=…` at start and stays `not_ready` on any refusal. Indexed types: `txt`, `md`, `csv`, `json`, `html` (read directly, at most 1 MiB, larger is `index_source_too_large`) and `pdf` (native text layer), `docx`, `xlsx`, `pptx` through the same sandboxed verifier and readers as /read. Document text over 1 MiB is indexed in part, not refused: a PDF is cut at a page, an Office file after the last whole sheet or slide that fits with the next one (or a single oversized DOCX or worksheet) cut at a line; the app logs `harness_index_text_cut suffix=…` and the journal row and `POST /index` reply carry `text_truncated: true`, so text past the cut is not found by `/kb`. A file with no extractable text is `index_source_empty`. A PDF/Office extraction that is not in the 16-file text cache is meant to take the process-wide extraction slot shared with /read uploads, without waiting, so that while the slot is held `POST /index` answers `index_busy` (429) and a search hit that needs extraction answers `retrieval_busy` (429, `/kb` shows it as `kb_busy`); retry after the other extraction ends. | `--features` checks only the value form (`feature_flag_invalid key=…` for anything but `1`, `0` or empty). *App:* `ASSISTANT_INGESTION_CONFIG_FILE` (required; same private file as above; its `owner_id` must match the provisioning record and its `api_key` is the Qdrant key; there is no Vault fallback, so without it the app stays `not_ready` with `ingestion_config_missing` and never reads a Vault token or the Vault bootstrap file; `ASSISTANT_RAG_VAULT_SECRET_PATH` was removed with that fallback (2026-12-17) and is ignored: if it is still set while the file is missing, the app logs `harness_rag_removed_setting_ignored name=ASSISTANT_RAG_VAULT_SECRET_PATH use=ASSISTANT_INGESTION_CONFIG_FILE` (the value is never logged), so delete the line and set the file instead; `--features` checks this file only while `ASSISTANT_INGESTION_ENABLED=1`, otherwise the refusal shows only in `/status` `rag.reasons` and the startup log); the provisioning record `<AEVRA_STATE_DIR>/<stack dir>/harness/index/rag_namespace.json` written by `uv run --no-sync python scripts/provision_harness_rag.py --state-dir <that harness dir> --ingestion-config <file> --apply` (dry run without `--apply`; it creates or verifies the owner-tagged collection, never deletes, and never replaces a record bound to another owner). **`namespace_record_stale`** means the approved selection changed its collection or model fingerprint after the record was written (for example after the E5 rollback `configs/embedding-e5-rollback.json` or a new approved selection); recover with the same command plus `--rebind-stale` (`… --apply --rebind-stale`; a dry run with `--rebind-stale` shows `replace_stale_namespace_record` first). Stop the app first (`stacks/bin/aevra-stack down core`, in an authorized window), because the app reads the record and the index journal only at start and rewrites the journal while it runs. It replaces only a well-formed record of the same owner, keeps the old collection and its points in Qdrant, and marks every row of that owner in `<that harness dir>/index/journal.json` that was `active`, `queued` or `indexing` as `stale` (the report gives the count as `journal_rows_rebound`; a malformed, symlinked or oversized journal refuses the whole rebind with `index_journal_invalid`, `index_journal_too_large` or `index_journal_unavailable` before anything changes). After the app starts again, `GET /index/status` counts those files under `stale` (and `GET /index/status/<file id>` reports `state: stale`), and `POST /index` with each file id embeds it into the new collection; until then `/kb` finds nothing in them. Each journal row also records its collection and model fingerprint, so a row written under another binding is reported `stale` and embedded again even if the journal was not marked; a legacy row written before rows recorded their binding is reported `stale` (`stale_reason: binding_unverified`) until `POST /index` for that file records the binding, which reuses its points without a new embedding when its generation still matches; a refusal prints `{"refused": "namespace_record_stale", "recovery": "--apply --rebind-stale"}`; the approved selection and its approval record; Qwen weights under `models/embedding/qwen3-embedding-0.6b-bf16-cpu/` at the approved sizes; Qdrant on `127.0.0.1:6333`; MemAvailable of at least 8.5 GiB per encode. `ASSISTANT_HARNESS_*` keys are locked, so the namespace comes only from the record; `ASSISTANT_RAG_OWNER_ID` is an optional pin that must match it. Refusal reasons: `namespace_record_missing`, `namespace_record_invalid`, `namespace_record_stale`, `namespace_owner_mismatch`, `owner_missing_or_invalid`, `ingestion_config_missing`, `ingestion_config_invalid`, `qwen_model_approval_invalid`, `qwen_selection_invalid`, `qwen_selection_not_approved`, `qwen_artifacts_missing`, `state_dir_missing`, `artifact_store_missing`, `rag_configuration_unavailable` | set `0` or remove the line; points and the record stay |
| `ASSISTANT_IMAGE_GENERATION_ENABLED=1` | local text-to-image (ADR-204, ADR-226): the explicit chat tool `/image <mô tả>`, and plain requests when `ASSISTANT_AGENT_IMAGE_TOOL=1`, store one PNG of at most 1024×1024 as a new artifact, and `POST /generations` with `kind=image` runs as a job; both wait for the CORE admission, so no chat answer runs during an image. The model is the one `ASSISTANT_IMAGE_MODEL` names (next row). With FLUX.2 [klein] 4B a job starts only with 5 120 MiB free on the GPU and MemAvailable of 7 936 MiB (`image_vram_insufficient`, `image_memory_insufficient` below that), beside CORE, and its worker is killed after 147 s; there is no CPU fallback. One whole job is bounded by 930 s, and the `/image` chat tool by 960 s. Each job is one `uv run --offline --frozen --script` process group with a minimal offline environment. The app logs `image_generation_readiness ready=… reason=…` at start | `--features` checks only the value form (`feature_flag_invalid key=…` for anything but `1`, `0` or empty). *App:* what the next row lists, plus `uv` on the app's `PATH` and the worker's uv environment already in `~/.cache/uv` (the worker never downloads). Refusal reasons are in `/status` `image_capability.reason` | set `0` or remove the line and restart the stack; artifacts already made stay |
| `ASSISTANT_MODEL_STORE=<absolute path>` | a second place for large weights, laid out like `models/` (`image/flux2-klein-4b`, `video/<name>`, `music/<name>`), for example on an NVMe drive (ADR-226 §16). The image, video and music backends look there first and then under `models/`, before every job, checking the same pinned manifest both times, so an unmounted drive or a changed file falls back to the local copy without a restart. The app logs `image_weights_found source=store` or `source=local`. Chat, embedding, voice and the safety filters never use it | `--features` refuses a relative path or one with `..` (`feature_flag_invalid key=ASSISTANT_MODEL_STORE`); a missing directory is not refused. Keep the copy under `models/`: without it, images and songs stop when the drive is away | remove the line and restart the stack |
| `ASSISTANT_IMAGE_MODEL=flux2-klein-4b\|flux3-klein` | which local image model serves `/image` and image jobs (ADR-226, amends ADR-204). Unset or empty means `flux2-klein-4b`. `sd15` was retired on 2026-12-26 (ADR-226 §15) and is refused; its snapshot must stay, because its safety checker filters every output. `flux2-klein-4b` runs FLUX.2 [klein] 4B (Apache-2.0, pinned revision `e7b7dc27f91deacad38e78976d1f2b499d76a294`) through `scripts/image_generation_worker_flux.py` in its own locked, offline uv environment; every output is post-filtered by two pinned filters, both fail-closed and both required: the SD 1.5 safety checker and BFL's FLUX.2 reference NSFW classifier (`Falconsai/nsfw_image_detection`, refused above 0.85, `configs/image-filter-falconsai-nsfw.json`); the description goes to the model as written (no English rewrite); the device modes (`cuda-offload`, `cuda-sequential`, no CPU fallback), their VRAM and RAM floors, sizes and worker bounds come from `configs/image-envelope-flux2-klein-4b.json`, which ships `unmeasured`, so until the MODEL-EVAL-IMG-001 run fills it `/status` reports `image_envelope_unmeasured`. A mode marked `exclusive` (CORE must leave the GPU) is refused with `image_exclusive_required` until an exclusive GPU broker exists; nothing here pauses CORE. `flux3-klein` runs FLUX 3 Image Klein (FLUX Kommunity License, accepted by the owner; pinned revision `3b767ff9b5261d71645e2ec49d87d298d955238d`, fp8r transformer, Qwen3-VL-4B text encoder, no prompt upsampler model: CORE upsamples) through `scripts/image_generation_worker_flux3.py` with the same two filters; 16 steps, devices `cuda`, `cuda-encoder-cpu` and `cuda-blocks`; its AI label follows `ASSISTANT_MEDIA_AI_LABEL` like every output (off by default, owner decision O5); its envelope `configs/image-envelope-flux3-klein.json` lets it draw beside CORE up to 1024 px (`cuda-blocks`, ADR-226 §17) but not edit there: with `flux3-klein` picture edits are refused with `image_exclusive_required`. Owner decision 2026-12-27: FLUX.2 stays the default and FLUX 3 stays off until it is wanted | `--features` checks only the value (`feature_flag_invalid key=ASSISTANT_IMAGE_MODEL` for anything but `sd15`, `flux2-klein-4b`, `flux3-klein` or empty). *App:* `ASSISTANT_IMAGE_GENERATION_ENABLED=1`; for FLUX.2 the snapshot under `models/image/flux2-klein-4b/` matching `configs/image-model-flux2-klein-4b.json` (for FLUX 3 `models/image/flux3-image-klein-fp8r/` matching `configs/image-model-flux3-klein.json`) (exact sizes; SHA-256 of every file but the `.safetensors`), the SD 1.5 snapshot (its safety checker), the reference classifier under `models/image/falconsai-nsfw-image-detection/` matching its manifest, a measured envelope, the worker, its lock and its uv environment. Other reasons: `image_model_invalid`, `image_envelope_invalid`, `image_safety_weights_missing` | set `ASSISTANT_IMAGE_GENERATION_ENABLED=0` and restart the stack to turn images off; there is no smaller model to fall back to. To remove FLUX entirely also delete `models/image/flux2-klein-4b/`, `models/image/falconsai-nsfw-image-detection/` and the `image-generation-worker-flux-*` uv environment (FLUX 3: `models/image/flux3-image-klein-fp8r/` and `image-generation-worker-flux3-*`) |
| `ASSISTANT_AGENT_LOOP=off\|propose\|auto` | the O2 agent loop (ADR-203) for plain chat turns: `off` (default) answers in one model call, `propose` shows each tool call the model picks but runs none (every step ends `rejected` with `approval_required`), `auto` runs read tools itself (web search, web fetch, time, calc, file and knowledge reads, memory) within its step and time bounds | **checked always** (preflight with or without `--features`, and again right before the app starts): any value other than `off`, `propose` or `auto`, including `0`, `1`, an empty value or a trailing comment, is refused with `agent_loop_flag_invalid`, because the app stops at start on it | set `off` or remove the line and restart the stack; **never `0`** |
| `ASSISTANT_WEB_FETCH_ENABLED=0` | default on (unset means `1`): the explicit `/fetch` tool and the agent's `web.fetch` open public web pages through the host's SSRF policy. `0` turns both off and the UI says "Máy chủ đã tắt /fetch (ASSISTANT_WEB_FETCH_ENABLED=0)" | `--features` refuses any value other than `0` or `1` (`feature_flag_invalid key=…`); the app would read it as off with only a log warning | remove the line (back to on) |
| `ASSISTANT_KEEP_UPLOADS=0` | default on (unset means `1`): uploaded PDF, Office, Markdown, CSV, text and image files are kept in the owner's files store, so `/read` and `/docx` can open them in later turns. `0` keeps only the extracted text of the turn; nothing is written to the files store | `--features` refuses any value other than `0` or `1` (`feature_flag_invalid key=…`); the app would read it as off with only a log warning | remove the line (back to on); files already kept stay until the owner deletes them |
| `ASSISTANT_API_DOCS=1` | read-only Swagger UI for the app's own API at `http://127.0.0.1:7090/docs`, built from the same schema as `/openapi.json`, which the app serves with or without this key. The schema is embedded in the page, and the page runs in a CSP sandbox: an opaque origin with no network access (`connect-src 'none'`), so its script cannot send the Aevra session cookie or call the API. That is why the request buttons (*Try it out*) are off: call the API with `curl` and a bearer token instead. Swagger UI 5.17.14 is loaded from `cdn.jsdelivr.net`, so the page stays blank without internet; `/openapi.json` works offline. Off by default: unset, empty or `0` leaves `/docs` to the UI asset route, which answers `verified_ui_assets_required` | *App:* any value other than `1`, `0` or empty stops the app at start, so every preflight refuses it (`api_docs_flag_invalid key=ASSISTANT_API_DOCS`), and it is checked again right before the app starts | set `0` or remove the line |
| `ASSISTANT_TAILNET_ACCESS=1` with `ASSISTANT_PUBLIC_ORIGINS=https://<machine>.<tailnet>.ts.net:7443` and `ASSISTANT_TAILNET_LOGINS=<login>` | the web UI for the owner's other devices through `tailscale serve --bg --https=7443 http://127.0.0.1:7090` (tailnet only, never Funnel; ADR-220; 443 on the tailnet address belongs to Forgejo). The origin names the serve port unless it is 443. A request that names a non-loopback Host or carries a proxy or `Tailscale-*` header is admitted only from the local proxy (loopback peer), for an allowlisted Host, with the `X-Forwarded-*` values `tailscale serve` sets for a tailnet peer over https and an allowlisted `Tailscale-User-Login`; it reaches only the product shell, `/pair/`, the `/ui/*` session routes and the cookie-session harness API, never `/docs`, `/openapi.json`, bearer routes, voice or `/stack/switch`. The session cookie is `Secure` there. Up to 4 origins and 8 logins, comma-separated, lowercase. Off by default: unset, empty or `0` keeps the loopback-only boundary unchanged | checked always: `tailnet_access_flag_invalid`, and with the flag on `tailnet_origins_invalid` or `tailnet_logins_invalid` (each names the key only); the app stops at start on the same values. *Host:* run `tailscale serve` only after an `up` with the flag on (ADR-220 section 7) | set `0` or remove the line, restart the stack, and `tailscale serve --https=7443 off` |
| `ASSISTANT_API_KEYS=1` with `ASSISTANT_API_KEYS_FILE=<absolute path, 0600>` | outside apps call an allowlisted part of the harness API (chat, stream, cancel, runs, approvals, memory, instructions, attachments, files, artifacts) with an `aevra-` key, as `Authorization: Bearer` or `X-API-Key`; each key is its own principal, so it sees only its own data and never the owner's MCP, workspace, RAG or Google. Keys are made with `aevra keys create --name <app>` (printed once, stored as a digest), listed, rotated and revoked with `aevra keys list|rotate|revoke`; a change applies on the next request. Requests with `Origin` or `Cookie`, paths off the allowlist, and keys over their rate or concurrency are refused (ADR-229, guide `docs/AEVRA_API_KEYS_GUIDE.md`). Off by default: requests without a key are unchanged | checked always: `api_keys_flag_invalid`, and with the flag on `api_keys_file_missing`, `api_keys_file_relative`, `api_keys_file_permissions` (must be mode 0600) or `api_keys_file_invalid` (each names the key only); the app stops at start on the same values | set `0` or remove the lines and restart the stack; one key: `aevra keys revoke <id>` |
| `ASSISTANT_API_KEYS_DOCS=1` (with `ASSISTANT_API_KEYS=1`) | a proxied `GET /docs` or `GET /openapi.json` (a tunnel or tailnet request) gets a Swagger page or schema of the key endpoints only, with `X-API-Key` as its security scheme; no key is needed to read it, and nothing else opens. The page has Try it out (Swagger files pinned by SRI), so keys also accept a browser `Origin` equal to `https://<forwarded Host>` without the Aevra session cookie (appendix 4). Loopback `/docs` (`ASSISTANT_API_DOCS`) is unchanged (ADR-229 appendix 3) | checked always: `api_keys_docs_flag_invalid` (not `1`, `0` or empty); the app stops at start on the same value | set `0` or remove the line and restart the stack |
| `ASSISTANT_AGENT_CREATE_TOOLS=1` | lets the O2 agent loop (ADR-203 §13, only with `ASSISTANT_AGENT_LOOP=auto`) call `doc.create_docx`, `sheet.create_xlsx`, `file.create_md` and `file.create_csv` from a plain chat turn, each storing one new artifact; they are appended after the measured eight-tool read catalog, a failed creation step is never retried, and the model may create a file right after a completed read step. A plain `/chat` O2 turn is then bounded by 300 s plus the longest enabled creation bound (240 s) plus 15 s and ends with `agent_timeout` when that expires. Default off: the explicit `/docx`, `/xlsx`, `/md`, `/csv` commands work without it | `--features` checks only the value form (`feature_flag_invalid key=…` for anything but `1`, `0` or empty). *App:* `ASSISTANT_AGENT_LOOP=auto`; each tool is offered only while its explicit command reports ready in `/status` `chat_tools.tools` (artifact store, CORE planner, creation sandbox) | set `0` or remove the line and restart the stack; artifacts already made stay |
| `ASSISTANT_AGENT_IMAGE_TOOL=1` | additionally offers `image.generate` to the O2 agent loop; the outer bound then uses the `/image` tool bound (960 s), so a plain `/chat` O2 turn is bounded by 300 + 960 + 15 = 1 275 s | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* `ASSISTANT_AGENT_CREATE_TOOLS=1` (without it this flag does nothing) and a ready image backend (`ASSISTANT_IMAGE_GENERATION_ENABLED=1`, `/status` `image_capability.enabled`) | set `0` or remove the line and restart the stack |
| `ASSISTANT_IMAGE_EDIT=1` (with `ASSISTANT_IMAGE_EDIT_PEOPLE=consent\|off`), `ASSISTANT_VIDEO_GENERATION_ENABLED=1`, `ASSISTANT_SPEECH_SYNTHESIS_ENABLED=1` | media generation v2 job kinds (ADR-227 WP10): `POST /generations` with `kind` `image_edit`, `video` or `speech` (`lipsync` was dropped, ADR-227 §16). Inputs are owner artifact or kept-upload ids (`inputs: [{artifact_id, role}]`) that the app resolves and checks, never paths. Video sizes are multiples of 32 within 1280×720 (presets 832×480, 480×832, 1280×704), 1–8 s, 1–24 fps; one video or lip sync job is bounded by 2 400 s. Video and lip sync results (MP4, ≤ 48 MiB) and speech (WAV, ≤ 16 MiB) are kept in the owner's artifact store as `video-…mp4`, `lipsync-…mp4`, `giong-…wav`. Sandboxed FFmpeg muxing works under `ASSISTANT_MEDIA_JOB_DIR` (default `~/.cache/aevra/media-jobs`, never `/tmp`) and refuses below 42 GiB free | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* `image_edit` (ADR-227 §9.2.1) is wired only to a FLUX backend (`ASSISTANT_IMAGE_MODEL=flux2-klein-4b`, up to 4 references, or `flux3-klein`, up to 10; never SD 1.5) and admitted only with `ASSISTANT_MEDIA_SAFETY=1`: `inputs` are 1–10 `reference` images plus at most one trailing `mask` PNG of the output size (host-composited; `edit_mask_invalid`, `edit_reference_limit`), `consent=true` is required, every reference passes the input safety screen and the result is labelled only as `ASSISTANT_MEDIA_AI_LABEL` says (off by default, O5; edits are no longer always labelled); `/status` then reports an `image_edit` block and the web UI shows "Sửa ảnh" on image artifacts and on kept PNG, JPEG or WEBP attachments; the edited picture is added under the answer. References are downscaled on the host to at most a 1 MP token canvas (1024×1024 after rounding to 16 px) before the worker sees them, and an edit runs only in an `exclusive` envelope mode (an ADR-228 grant) unless a `shared` mode carries a measured `edit_max_references`. `ASSISTANT_IMAGE_EDIT_PEOPLE=consent` (default) lets a consented edit change the person in the attached photo; `off` refuses any person who could be real, private people included: CORE vision reviews the reference pictures before generation (`media_input_refused`, or `media_review_unavailable` when CORE cannot answer) and the output with the same strict rubric, and L0 drops the consent allowance; `speech` (WP16) and `lipsync` (WP17) have their own rows below. `video` (ADR-227 WP15) is wired only when every pinned Wan2.2-I2V-A14B file of `configs/video-model-wan22-i2v-a14b.json` (base under `models/video/` or `models/candidates/video/`, GGUF experts, lightx2v LoRAs; sizes and small-file SHA-256 checked per job, `scripts/video_model_verify.py` hashes all), `scripts/video_generation_worker.py.lock`, uv, `/usr/bin/bwrap`, `ffmpeg` and `ffprobe` are present; otherwise the log line `video_generation_readiness ready=False reason=…` names what is missing; jobs are then admitted only with `ASSISTANT_MEDIA_SAFETY=1` and its L0 screen (else `generation_capability_unavailable`); an image-to-video job (`inputs: [{artifact_id, role: "first_frame"}]`) needs `consent=true` (`media_consent_required`). Measured envelope only: 832×480 or 480×832, 16 fps, ≤ 5 s (81 frames) a shot; a silent clip of 6–30 s without an own picture is 2–6 shots (ADR-227 §17.1). Every clip runs as an exclusive GPU job (ADR-227 §17): the kind is admitted only with `ASSISTANT_GPU_EXCLUSIVE_JOBS=1` as well, the app draws and screens the first frame while CORE is up, shows an approval card (13 minutes at most for one shot, 28 for six), and the host broker runs the worker while CORE is paused; install it with section 8.4. After the pause the worker needs ≥ 14 336 MiB free VRAM (`video_exclusive_required`) and ≥ 20 GiB MemAvailable (`video_memory_insufficient`). `/status` then carries a `video` block whose `reason` names what is missing; text-to-video also needs an image backend able to draw the 832×512 first frame (FLUX, not SD 1.5: `video_first_frame_failed`) | set `0` or remove the line and restart the stack; kept MP4/WAV artifacts stay |
| `ASSISTANT_DIALOGUE_VIDEO_ENABLED=1` | spoken clips (ADR-235): `POST /generations` with `kind=dialogue`, a description and a size. CORE writes a script (at most 6 people and 12 lines) or keeps the `Name: words` lines of the request word for word; the voice lane's reading model reads each person with a preset voice of their own in a short sandbox (no network, no GPU); FLUX.2 draws one picture of everyone and edits it into one close picture per person; every picture passes the L1 filters. Then the script is shown, the owner approves one GPU card (kind `video`), Wan films all shots in one CORE pause, and FFmpeg joins picture, sound and burned subtitles into `hoi-thoai-…mp4`, at most 75 s. Mouths move but do not follow the words unless `ASSISTANT_TALKING_FILM_ENABLED=1` films the clip. The approved time is 420 s plus 1.6 s per frame, at most 2 340 s | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* the video kind ready, `ASSISTANT_IMAGE_EDIT=1` with FLUX.2, and the voice lane of the core stack; otherwise `/status` `video.dialogue.reason` names the missing part. *Host:* `max_seconds` of the `video` worker in `~/.config/aevra/gpu-workers.json` must be `2700`, or a longer clip is stopped after the time written there | set `0` and restart the stack |
| `ASSISTANT_EXPRESSIVE_VOICES_ENABLED=1` | voices with feeling in spoken clips (ADR-244): CORE writes how each line is said, the voice lane's reader reads it as before, then VoxCPM2 (audio.cpp, CPU only, no network) says it again in the same synthetic preset voice, about 9 s per line, before the approval card while chat keeps running. A line that comes out too long or too short keeps the plain reading; anything missing or failing keeps it for the whole clip (`expressive_voices_skipped reason=…`, `expressive_voices_failed code=…`). No recording of a real person can reach it | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* `ASSISTANT_DIALOGUE_VIDEO_ENABLED=1`; the GGUF pinned by `configs/voice-model-voxcpm2.json` in `voice/` of `ASSISTANT_MODEL_STORE` or `models/`; `scripts/build_audio_cpp.sh --model-set voxcpm2` (build in `~/.cache/aevra/audio-cpp-voice/<commit>/`); ≥ 8 GiB MemAvailable | set `0` or remove the line and restart the stack |
| `ASSISTANT_TALKING_FILM_ENABLED=1` | mouths that follow the voices in spoken clips (ADR-245): LongCat-Video-Avatar 1.6 films them at 25 fps in the place of Wan2.2, behind the same approval card and in the same CORE pause. `scripts/video_job_run.py` checks the request again and becomes `scripts/talk_video_worker.py` in a bubblewrap sandbox (no network, no home directory, `MemoryMax` from the config) that starts the pinned ComfyUI, a separate GPL-3.0 program. Each shot hears its own part of the voices, a shot without a speaker hears silence. The approved time is 420 s plus 1.7 s per frame. A talk longer than 48 s is filmed by Wan2.2 instead, and the card says that its mouths will not match. Silent clips stay with Wan2.2 | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* `ASSISTANT_DIALOGUE_VIDEO_ENABLED=1` and everything it needs; the weights pinned by `configs/video-model-longcat-avatar-1.6.json` in `video/longcat-avatar-1.6/` of `ASSISTANT_MODEL_STORE` or `models/`; ComfyUI in `~/.cache/aevra/comfyui/<commit>/` (`git archive <commit>`; every Python file is part of one pinned digest); `uv sync --locked --script scripts/talk_video_worker.py` in the folder the app starts from; `/usr/bin/bwrap`, `systemd-run`. The log line `talking_film_readiness ready=… reason=…` names what is missing, and Wan2.2 then films as before. The broker's `video` worker needs `"max_seconds": 2700` | set `0` or remove the line and restart the stack |
| `ASSISTANT_VIDEO_MODEL=wan22-i2v-a14b` | picks the pinned video model config (`configs/video-model-<id>.json`); empty or unset is the default `wan22-i2v-a14b`, the only one today | `--features` refuses any other value (`feature_flag_invalid key=ASSISTANT_VIDEO_MODEL`); the app would report `video_model_unknown` | remove the line |
| `ASSISTANT_SPEECH_SYNTHESIS_ENABLED=1` | ADR-227 WP16: `POST /generations` with `kind=speech` and `speech_text` (≤ 1 200 characters) reads the text with the voice lane's VieNeu-TTS v3 Turbo preset voice Trúc Ly on CPU (the same sandboxed reader, `IPCWorker` role `turbo`, the same pinned manifest the voice lane already holds; never a cloned voice) and keeps one 48 kHz mono 16-bit WAV of at most 30 s as `giong-…wav`. The text is split into at most 12 pieces of ≤ 4 sentences and ≤ 160 characters, each read under the voice lane's reading policy, and joined with 0.25 s of silence; the job is bounded by 300 s and its reader by 20 s per piece. The reader's scratch directory is a private `speech-…` directory under `ASSISTANT_MEDIA_JOB_DIR` that is always removed; the log line `speech_synthesis_finished code=… pieces=… ms=…` carries no text | `--features` checks only the value form. *App:* the voice lane composed (`ASSISTANT_VOICE_ENABLED`, its manifest verified at start), else `speech_synthesis_readiness ready=False reason=speech_voice_unavailable`; `ASSISTANT_MEDIA_SAFETY=1` so the words pass the L0 screen first (else `generation_capability_unavailable`); ≥ 14 GiB MemAvailable (`speech_memory_insufficient`); refused as `speech_busy` while a voice group is resident or a voice call runs. Codes: `speech_unavailable`, `speech_busy`, `speech_request_invalid`, `speech_text_unsupported`, `speech_text_too_long`, `speech_too_long`, `speech_memory_insufficient`, `speech_workdir_unavailable`, `speech_worker_failed`, `speech_timeout`, `speech_output_invalid` | set `0` or remove the line and restart the stack; kept WAV artifacts stay |
| `ASSISTANT_MUSIC_GENERATION_ENABLED=1` | songs with ACE Music V1 Flash (ADR-234): the chat command `/music <mô tả>`, and plain sentences when `ASSISTANT_AGENT_CREATE_TOOLS=1`. CORE writes the title, the English style and the lyrics in one call; the audio.cpp CLI then runs once in bubblewrap (no network, cleared environment, read-only build and GGUF, NVIDIA device nodes only) beside CORE under the short GPU lease images use, and a second sandbox without a GPU makes the 192 kbit/s MP3, kept as `nhac-…mp3`. The WAV and the private `music-…` directory under `ASSISTANT_MEDIA_JOB_DIR` are always removed; cancel and timeout retire the sandbox before the GPU is handed back. A song is 15 to 300 s and may end earlier than asked; a silent end is cut. The model run is bounded by 300 s and one whole job by 370 s. The same backend makes the background music of a clip (ADR-235 §3.1): `POST /generations` with `music` (the wished kind, or empty), before the approval card; `/status` `video.music` is present while the backend is ready, a request without it gets `clip_music_unavailable`, and a clip whose music fails goes on with `music: failed` on its row (`clip_music_failed code=…`). While it runs, images and voice cannot take the GPU; a resident voice group makes it answer `music_busy`. Log lines carry codes, sizes and seconds only, but the style and lyrics are arguments of the sandboxed process, so local users of the host can see them in the process list while it runs | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* the GGUF pinned by `configs/music-model-ace-music-v1-flash.json` in `music/`, `candidates/music/` or `candidates/tts/` of `ASSISTANT_MODEL_STORE`, then of `models/` (size checked per job); the build of `scripts/build_audio_cpp.sh --model-set ace_music` in `~/.cache/aevra/audio-cpp-music/<commit>/` (SHA-256 checked per job); `/usr/bin/bwrap`, `ffmpeg`, `prlimit`. The log line `music_generation_readiness ready=… reason=…` names what is missing: `music_disabled`, `music_config_invalid`, `music_weights_missing`, `music_runtime_missing`, `music_mux_unavailable`. A job needs ≥ 4 608 MiB free VRAM, ≥ 8 192 MiB MemAvailable (`music_vram_insufficient`, `music_memory_insufficient`; taken from the 2026-12-25 trial, not yet a registered measurement) and 42 GiB free disk (`music_disk_insufficient`) | set `0` or remove the line and restart the stack; kept MP3 artifacts stay |
| `ASSISTANT_SOUND_EFFECTS_ENABLED=1` | sounds of a clip, timed to its picture by HunyuanVideo-Foley (ADR-241); a clip of 6 s or more that shows only a place, nature or the weather gets one unbroken take made from words alone, and so does a spoken clip: `POST /generations` with `kind=video` or `kind=dialogue` and `effects` (the wished sounds, or empty: CORE chooses from the scene). CORE names the sounds before the approval card. The sounds are made after the film, beside the reloaded CORE, in one sandboxed run (`scripts/foley_worker.py`) under the short GPU lease of images, while it holds the CORE slot (chats, pictures and the next clip wait): about 70 s for 5 s of film, 90 s for 30 s, 110 s for the longest clip of 75 s; a busy GPU is waited for up to 45 s. The web form ticks "Có tiếng động" by default. `/status` `video.effects` is present while the backend is ready, a request without it gets `clip_effects_unavailable` (503), and a clip whose sounds fail is kept without them, with `effects: failed` on its row (`clip_effects_failed code=…`). The licence does not cover the European Union, the United Kingdom and South Korea: do not enable it there | `--features` checks only the value form (`feature_flag_invalid key=…`). *App:* the files pinned by `configs/sound-model-hunyuanvideo-foley-xxl.json` in `audio/` of `ASSISTANT_MODEL_STORE`, then of `models/` (size checked per job); the pinned commit of the program in `~/.cache/aevra/hunyuan-foley/<commit>/` (SHA-256 checked per job; `git archive <commit> hunyuanvideo_foley configs LICENSE NOTICE`); the environment made by `uv sync --locked --script scripts/foley_worker.py`, run in the folder the app starts from (uv names an environment after the path of its script, so one made in another checkout does not count); `/usr/bin/bwrap`, `prlimit`, `ffmpeg`. The log line `sound_effects_readiness ready=… reason=…` names what is missing (`effects_weights_missing`, `effects_code_missing`, `effects_environment_missing`, `effects_sandbox_missing`). A job needs ≥ 2.9 GiB free VRAM and ≥ 12 GiB MemAvailable | set `0` or remove the line and restart the stack |
| `ASSISTANT_LIPSYNC_ENABLED`, `ASSISTANT_LIPSYNC_MODEL` | **Dropped on 2026-12-26 (ADR-227 §16): the app no longer builds this backend and the preflight refuses `1` and `latentsync-1.6`. The rest of this row is history.** ADR-227 WP17: `POST /generations` with `kind=lipsync`, `consent=true`, one `face` input (MP4 video: *dub* mode; PNG/JPEG/WEBP picture: *talk* mode, which first asks the video backend for a 3 s 16 fps Wan2.2 I2V clip of the person talking) and either one `audio` WAV input or `speech_text` (read by the WP16 speech backend). The voice (0.5–30 s) is normalized to 48 kHz mono, the face to a silent 25 fps reference within 1280×720 trimmed to the voice; audio.cpp repeats a shorter reference forward and backward (ping-pong) up to the voice length. LatentSync 1.6 (`configs/lipsync-model-latentsync-1.6.json`: GGUF `latentsync-1.6-q8_0-f16.gguf` under `models/lipsync/` or `models/candidates/lipsync/latentsync-1.6-gguf/`, size checked per job; `scripts/lipsync_model_verify.py` hashes it and the build) runs in the audio.cpp CLI built by `scripts/build_audio_cpp.sh` at commit `cc4fc23255d8` into `~/.cache/aevra/audio-cpp/<commit>/` (every file of `bin/` SHA-256 checked against `BUILD.json` per job). Each job runs the CLI once in bubblewrap (no network, cleared environment, read-only `/usr`, build, GGUF and inputs, writable `/out` only, NVIDIA device nodes and a read-only `/sys` only, prlimit CPU/file-size/core; build flags, receipt and GPU-free checks: ADR-227 §9.4a, `scripts/lipsync_model_verify.py --cli`) under a private `lipsync-…` directory of `ASSISTANT_MEDIA_JOB_DIR` that is always removed; cancel and timeout retire the sandbox PID namespace before the GPU is handed back. Frames are trimmed to the voice, labelled "AI" (only with `ASSISTANT_MEDIA_AI_LABEL=visible`) and muxed with the voice into `lipsync-…mp4`, then reviewed like video. Empty `ASSISTANT_LIPSYNC_MODEL` picks `latentsync-1.6`, the only id | `--features` checks only the value forms (`ASSISTANT_LIPSYNC_MODEL`: `latentsync-1.6` or empty). *App:* `ASSISTANT_MEDIA_SAFETY=1` (else `generation_capability_unavailable`); the build, the GGUF, `/usr/bin/bwrap`, `ffmpeg`, `ffprobe`, `/usr/bin/prlimit`; readiness reasons `lipsync_disabled`, `lipsync_model_unknown`, `lipsync_config_invalid`, `lipsync_weights_missing`, `lipsync_runtime_missing`, `lipsync_mux_unavailable` in the log line `lipsync_readiness`. A job needs ≥ 10 240 MiB free VRAM and ≥ 12 GiB MemAvailable (envelope not yet measured on this host), so it answers `lipsync_exclusive_required` while CORE is resident (until the ADR-228 window); talk mode also needs the video backend. Upload limitation: kept uploads are only pdf, docx, xlsx, pptx, csv, md, txt, png, jpg, jpeg and webp (`apps/harness/attachments.py` `KEPT_SUFFIXES`), so an uploaded MP4 face video or WAV voice is not kept and answers `generation_input_missing` (404); dub mode works only on MP4s Aevra generated (`video-…mp4`, `lipsync-…mp4`) and the voice is `speech_text` or a generated `giong-…wav`. Uploading MP4/WAV (after the sandboxed `face`/`to_wav` normalization) is a separate future work package. The bundled InsightFace face detector weights are non-commercial: private local use only | set `0` or remove the line and restart the stack; kept MP4 artifacts stay. To remove it entirely also delete `~/.cache/aevra/audio-cpp/` |
| `ASSISTANT_MEDIA_PROMPT_TRANSLATE=always` (or `backend`), `ASSISTANT_MEDIA_PROMPT_UPSAMPLER=1` | ADR-227 WP5: before any media job (and `/image`) one CORE call (60 s, under the admission the turn or job already holds, so always before any GPU pause) returns the English prompt and the L0 safety verdict (`refuse`, `category`) together. Text the owner put in double quotes is kept verbatim (SD 1.5 folds diacritics) and restored by the host if the model dropped it. A refusal fails with `media_prompt_refused` (422) and nothing runs; timeout, gateway error or a malformed answer is `media_prompt_failed` (503). `backend` gives a backend with `prompt_language="any"` the owner's own words (A/B arm only; the screen still decides). The upsampler switch writes FLUX text-to-image prompts with BFL's rules (`system_prompts.json`, SHA-256 pinned). Audit lines `media_prompt_translated` carry counts and codes only. Default off until MODEL-EVAL measurement | `--features` checks only the value form (`off`, `always`, `backend` or empty; `0`, `1` or empty for the upsampler). *App:* CORE planner (`/status` `chat_tools`) | remove the line (or `off`) and restart the stack; `/image` returns to the SD 1.5 rewrite; with `ASSISTANT_MEDIA_SAFETY=1` generation jobs keep the screen-only L0 call |
| `ASSISTANT_MEDIA_SAFETY=1`, `ASSISTANT_MEDIA_CORE_REVIEW_IMAGE=1` | ADR-227 WP12 safety substitute: the SD 1.5 safety checker and the Falconsai NSFW ViT (BFL reference, > 0.85 refuses) run in an isolated CPU uv worker (`scripts/media_safety_worker.py`, 4 threads, no GPU, ≥ 4 GiB MemAvailable, 240 s) on every image and on 8 sampled frames of every MP4; any flag, missing verdict or crash refuses (`media_safety_refused` 422 / `media_safety_unavailable` 503). Edits, video and lip sync then go to CORE vision with a contact sheet; only the exact answer SAFE keeps the output (`media_review_refused` / `media_review_unavailable`). Inputs of edits, lip sync and image-to-video are screened first (`media_input_refused`), and all three need `consent=true` (`media_consent_required`): image-to-video (a `first_frame` input) animates an attached picture that may show a real person, so it carries the consent card too (text-to-video refuses `consent`); for video a `real_person` L0 verdict and the L2 public-figure check still refuse with consent. The L0 prompt screen is mandatory: with this switch on and `ASSISTANT_MEDIA_PROMPT_TRANSLATE` off (its default), every generation job still gets one screen-only CORE call (target `check`, verdict only; the prompt reaches the backend unchanged; `speech_text` is screened too; `/image` keeps its legacy path), and `image_edit`, `video`, `lipsync` and `speech` are never admitted without the L0 screen (also when CORE has no structured call: log `media_prompt_screen_unavailable`). The prepare step (consent, two CORE screens of 60 s, the L1 input screen of 40 s sampling + 240 s worker) is bounded by 420 s (`generation_prepare_timeout`). Review frames and lip-sync voice sources are staged under `ASSISTANT_MEDIA_JOB_DIR`, never in `/tmp`. The AI label is its own row (`ASSISTANT_MEDIA_AI_LABEL`, off by default). `image_edit`, `video`, `lipsync` and `speech` are never admitted without this switch (or with it on but no L0 screen) | `--features` checks only the value form. *App:* `models/image/stable-diffusion-v1-5` checker files (`configs/image-model-selected.json`) and the Falconsai copy (`configs/image-filter-falconsai-nsfw.json`, under `models/image/` or `models/candidates/image/`), uv and the worker lock | set `0` or remove the line and restart the stack; v2 kinds then answer `generation_capability_unavailable` |
| `ASSISTANT_MEDIA_AI_LABEL=off\|metadata\|visible` | ADR-227 §7, owner decision O5 (2026-12-18): the AI label of generated and edited images, video, lip sync and speech. `off` (default; unset or empty is off too): nothing is painted or written and backends need not report `ai_label`. `metadata`: no visible mark; after the safety pass the host writes the IPTC Digital Source Type (`http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia`, or `compositeWithTrainedAlgorithmicMedia` by operation: an `image_edit`, and a lip-sync dub whose `face` input is an MP4. The rule looks at the operation and the container, not at whether the source is real: uploads keep no MP4, so today a dub input is always an Aevra-generated clip, while talk mode on an uploaded real photo goes through image-to-video and is `trainedAlgorithmicMedia`, like I2V) as XMP into PNG (`iTXt` `XML:com.adobe.xmp`), JPEG (APP1) and WebP (`XMP ` chunk), and into MP4/WAV by a stream copy in the FFmpeg sandbox (MP4: `comment`, `description` and the `mdta` key `Iptc4xmpExt:DigitalSourceType`; WAV: one RIFF INFO `ICMT` sentence with the URI; ffmpeg writes no XMP into MP4 or WAV). Every value is fixed host text; the host reads it back and a failed write or read-back refuses the output (`media_label_write_failed`, 503). `visible`: the painted "AI" box as before (video and lip-sync backends paint raw frames, report `ai_label: true`, else `media_label_missing`) plus the same metadata. The MP4/WAV write keeps the 40 GiB disk floor of `/` plus 256 MiB (not the 2 GiB frame margin of the mux); at start, with the mode not `off`, the app logs `media_label_readiness mode=… containers=…` (see the log table) and still starts. Turn it on when sharing outputs where the law requires disclosure: the FLUX licence §2.e(ii) leaves disclosure to applicable law; the terms of Wan2.2, LatentSync and VieNeu were not reviewed for disclosure duties. Other services often strip metadata on re-encode; C2PA is not written. The consent card is independent of this setting | **checked always**: any other value (`0`, `1`, `on`, a trailing comment) stops the app at start (`media_ai_label_flag_invalid key=ASSISTANT_MEDIA_AI_LABEL`), and so does `metadata` or `visible` without `ASSISTANT_MEDIA_SAFETY=1` (`media_ai_label_requires_safety`), because the label is written by the safety review. Both are also checked right before the app starts | set `off` or remove the line and restart the stack; files already kept keep their label |
| `ASSISTANT_SKILLS_CLAUDE_DIR=1` | adds `~/.claude/skills` (standard `<name>/SKILL.md` and `synced/<bundle>/<name>/SKILL.md`) to the SKILL.md skill library as the read-only, third-party `claude` scope (ADR-210 §5.2); a name the owner's own `~/.config/aevra/skills` already uses stays the owner's. No model request changes by itself: the skills only show in Skills, `GET /skills` and the slash menu. Off by default (owner choice, ADR-210 §19 question 2) | **checked always**, like `ASSISTANT_API_DOCS`: any value other than `1`, `0` or empty stops the app at start, so every preflight refuses it (`skills_claude_dir_flag_invalid key=ASSISTANT_SKILLS_CLAUDE_DIR`). *App:* files owned by you, not world-writable, group-writable only for your private group | set `0` or remove the line and restart the stack |
| `ASSISTANT_SKILL_CATALOG=1` | with at least one visible skill, every O2 decision step carries the skill name/description catalog (≤ 2400 B) and `skill.load` (ADR-210 R7). Explicit `/<name>` selection works without it. Recommend on only after TPE-2 gate 13.4.2 | checked always (`skill_catalog_flag_invalid key=ASSISTANT_SKILL_CATALOG`). *App:* `ASSISTANT_AGENT_LOOP=auto` | set `0` or remove the line and restart the stack |
| `ASSISTANT_AGENT_TRANSFORM_TOOLS=1` | offers `file.convert` and `doc.edit_docx` to the O2 loop on a turn with a kept source file and a convert/edit request; both write a new file and keep the original (ADR-210 R10). Recommend on only after gate 13.4.1 | checked always (`transform_tools_flag_invalid key=ASSISTANT_AGENT_TRANSFORM_TOOLS`). *App:* `ASSISTANT_AGENT_LOOP=auto`; `/convert` and `/edit-docx` ready in `/status` `chat_tools.tools` | set `0` or remove the line and restart the stack; files already made stay |
| `ASSISTANT_AGENT_ROUTER=1` | one local CORE router request before step 0 of each O2 turn that may add one capability group the regex heuristics missed, never remove one (ADR-210 R11, R12, R14); about 0.3-1 s per turn. Recommend on only after gates 13.4.3-13.4.5 | checked always (`agent_router_flag_invalid key=ASSISTANT_AGENT_ROUTER`). *App:* `ASSISTANT_AGENT_LOOP=auto` | set `0` or remove the line and restart the stack |
| `ASSISTANT_DECISION_LAYER=1` | the local decision layer (ADR-211, P5.1): CPU e5-small kNN over `configs/decision/exemplars.json` picks the step-0 capability group and withholds creation tools when the user edits, overwrites or converts an attached file; with `ASSISTANT_AGENT_ROUTER=1` the CORE router runs only on uncertain turns. About 0.5 GiB more app RAM; loads in the background and fails open to the regex path. Recommend on only after ADR-211 gates 13.4.3-13.4.5, 13.4.7, 13.4.8 | checked always (`decision_layer_flag_invalid key=ASSISTANT_DECISION_LAYER`). *App:* `ASSISTANT_AGENT_LOOP=auto`; `/status` `decision_layer.state` is `ready` | set `0` or remove the line and restart the stack; nothing is stored |
| `ASSISTANT_AGENT_FILE_CODE=1` | ADR-222: on every agent turn whose conversation holds the user's docx/pptx/xlsx/csv/tsv/json/md/txt/pdf files (this turn's attachments and `conversation_file_ids` of earlier turns, owner-checked, at most 8), `code.run` is offered with the files mounted read-only under their names in its working directory; an edited copy saved under a new name becomes a new verified artifact and the upload is never changed. `/edit`, `/edit-docx`, `/edit-xlsx` and `/edit-pptx` then run this same flow. Off until the registered measurement (ADR-222 §8) passes | checked always (`agent_file_code_flag_invalid key=ASSISTANT_AGENT_FILE_CODE`). *App:* `ASSISTANT_CODE_RUN=1` with a ready runner, `ASSISTANT_AGENT_LOOP=auto` | set `0` or remove the line and restart the stack; files already made stay |
| `ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1` | the Google connector (ADR-213 §16, P8 8.3b): the Kết nối panel's "Kết nối Google" button, the OAuth callback `/api/v1/harness/connectors/google/callback`, status and disconnect; the refresh token is stored in Vault (`secret/aevra/connector/google/<owner>`) through the least-privilege AppRole, never on disk. No chat tool uses it yet (8.4). Off by default; off, nothing reads the files below or talks to Vault or Google, and every `/api/v1/harness/connectors/*` path answers 404 `connector_not_enabled` | **checked always**: only `0`, `1` or unset, anything else (empty included) stops the app at start (`connector_google_flag_invalid key=ASSISTANT_CONNECTOR_GOOGLE_ENABLED`). When `1`, every preflight also checks `ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE` (the "web" OAuth client JSON: absolute, regular, not a symlink, one hard link, yours, mode exactly 0600, at most 8 KiB, pinned Google `auth_uri`/`token_uri`), `ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE` (`{role_id, secret_id}`, same file rules, at most 2 KiB), `ASSISTANT_CONNECTOR_VAULT_ADDR` (optional, `https://host[:port]`, default `https://127.0.0.1:8200`) and `ASSISTANT_CONNECTOR_VAULT_CA_FILE` (optional absolute path, default `../infras/vault-server/tls/ca.crt` beside the checkout). *App:* a refused file keeps the app up, logs `product_connector_disabled code=…` and the connector routes answer 503 `connector_disabled`; setup steps in `docs/ops/vault/README.md` | set `0` or remove the line and restart the stack; disconnect first in the panel to revoke the grant at Google and delete the Vault record |
| `ASSISTANT_CONNECTOR_ACTIONS_ENABLED=1` | approval cards of the Google create tools (ADR-213 §18, P8 8.5): with the Google connector on, the chat also offers creating a Google Doc/Sheet/Slides, a Gmail draft (never sent) or a Calendar event; every such call stops the turn on a card in the chat (host-rendered preview, warning after an outside read) and runs once only after the owner presses "Duyệt" (`POST /api/v1/harness/connectors/actions/{id}/approve`, UI session + CSRF). Pending cards live 15 minutes in process memory. Without the Google connector it has no effect; off, the catalog is unchanged and the decision paths answer 404 `connector_actions_not_enabled` | **checked always**: only `0`, `1` or unset, anything else stops the app at start (`connector_actions_flag_invalid key=ASSISTANT_CONNECTOR_ACTIONS_ENABLED`) | set `0` or remove the line and restart the stack; pending cards are dropped |
| `ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED=1` | the X tools of the Google connector (ADR-213 §19): send an existing Gmail draft, send a new plain-text Gmail message (at most 10 recipients), delete a Calendar event (guests not notified), move a Drive file to the trash (never a permanent delete). Needs `ASSISTANT_CONNECTOR_ACTIONS_ENABLED=1` (and the Google connector); each call still stops on its own card in the chat with a red "Không hoàn tác được" / "Chuyển vào thùng rác" warning and runs once only after "Duyệt", after a fresh read confirms the target did not change (`connector_action_stale` otherwise). The same actions flag alone offers the W tools (append/replace text in a Doc, overwrite a Sheets range, append a slide, change an event) with a diff card | **checked always**: only `0`, `1` or unset, anything else stops the app at start (`connector_destructive_flag_invalid key=ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED`) | set `0` or remove the line and restart the stack; pending cards are dropped |
| `ASSISTANT_MEMORY_ENABLED=1` | database long-term memory API; `/status` `memory` becomes `not_wired` (QĐ-17 plans a `memory.md` file instead) | `DATABASE_URL`; Alembic revision exactly `0006`; runtime role may UPDATE only `memories.text` and `memory_consents.revoked_at`, and may not TRUNCATE `memories` | set `0`; stored memories stay |
| `ASSISTANT_WORKSPACE_ENABLED=1` | read-only workspace catalogue | `ASSISTANT_WORKSPACE_CONFIG_FILE`. *App:* every workspace root opens and no ancestor of the file is a symlink | set `0` (first turn off every workspace feature below) |
| `ASSISTANT_PLANNING_ENABLED=1` | bounded owner/workspace plan lifecycle (`POST /plans`, `/plans/{id}/status`, `/pause`, `/resume`); read steps run `workspace.discover/inventory/read/search/symbols` against the configured root; write steps need an exact owner approval (`POST /plans/approvals`, then `/approvals/{id}/decision`) | `ASSISTANT_WORKSPACE_ENABLED=1`, valid `ASSISTANT_WORKSPACE_CONFIG_FILE`, `ASSISTANT_APPROVAL_ENABLED=1` for write steps, and the stack-managed harness state directory. *Guard:* refuses `harness_state_permissions` (harness dir not 0700 or not yours; checked on every preflight, see section 5) and `plan_state_permissions` (`harness/plans` or `plans/signing.key` not private: fix with `chmod 0700 …/harness`, `chmod go-rwx …/harness/plans`, `chmod 0600 …/plans/signing.key`). *App:* stays `planning_disabled` unless this flag is exactly `1`; `/status` `planning.reason` names any other refusal | set `0` or remove the line; signed checkpoints stay |
| `ASSISTANT_WORKSPACE_CONFIG_FILE` | workspace list | absolute path to a regular file (not a symlink) owned by you, mode exactly 0600, one hard link, 1 to 32 768 bytes. Write it with `uv run --no-sync python scripts/aevra_workspace_config.py --owner-id <principal id> --root <absolute dir> --label "<name>" --output <file>` (atomic, 0600, validated by the real loader; one trailing `/` from tab-completion is dropped, while `..`, `.` and `//` are refused with `root_not_normalized`; `--replace` keeps the existing `workspace_id` and refuses to drop other entries) | remove with the workspace flag |
| `ASSISTANT_WORKSPACE_EXPLAIN_ENABLED=1`, `ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED=1` | source explanations and diagnoses | `ASSISTANT_WORKSPACE_ENABLED=1`. Core profile only: the unrestricted app leaves them off and the guard logs `aevra_stack_feature_inactive … reason=profile_not_supported` without refusing, so one `common.env` serves both stacks | set `0` |
| `ASSISTANT_APPROVAL_ENABLED=1` | in-memory approval requests | `ASSISTANT_WORKSPACE_ENABLED=1` | set `0` |
| `ASSISTANT_PATCH_ENABLED`, `ASSISTANT_CHECKPOINT_ENABLED` (+ `ASSISTANT_CHECKPOINT_ROOT`), `ASSISTANT_CHECKS_ENABLED` (+ the six `ASSISTANT_CHECKS_*` paths and hashes), `ASSISTANT_CODING_WORKFLOW_ENABLED`, `ASSISTANT_CODING_WORKFLOW_CONTROLS_ENABLED` | write capabilities | **keep off** until the web UI has an approval flow (plan QW6). `--features` refuses each with `feature_needs_ui_approval` | set `0` |
| `ASSISTANT_GROUNDED_EXTRACT_ENABLED` | none: only the separate `apps.api.grounded_extract` entry point reads it, not the stack app | none | remove the line |
| `ASSISTANT_GPU_EXCLUSIVE_JOBS=1` | ADR-228 (draft, INFRA-2/3): the app reads the guard's CORE pause record `$XDG_RUNTIME_DIR/aevra-gpu-state.json` and, while it exists, chat, streams, OCR vision, `/compact`, generation jobs and voice Prepare answer **503 `core_paused`** with `Retry-After` at once instead of queueing behind a stopped llama; background memory and index work yields. The in-app exclusive lease kind exists only with this flag. `llama-pause` (section 8.2) refuses unless this key is exactly `1` in `common.env` **and** in the running app's environment. With the flag on the app also offers exclusive GPU jobs (section 8.3): each one needs the owner's approval card and runs through the host broker units, which must be installed separately; off by default | `--features` checks only the value (`1`, `0` or empty, else `feature_flag_invalid`) | set `0` or remove the line and restart the stack; run `llama-resume <stack>` first if a pause record exists |

**Alembic.** The guard and the app never migrate. The guard only reads `assistant.alembic_version` and the grants, read-only, as the app's runtime role. Upgrades follow the reviewed process of ADR-021 (render the SQL offline, review, apply with the migration credential from Vault), in a separate authorized window.

**Enable web search (QW6), run by the owner:**
1. Check SearXNG: `curl -fsS http://127.0.0.1:8889/healthz`. If it is down, start it from `infras/searxng-server` as its README says.
2. Add the line `ASSISTANT_WEB_SEARCH_ENABLED=1` to `<AEVRA_SECRETS_DIR>/common.env` and keep the file at mode 0600.
3. `stacks/bin/aevra-stack preflight core --features`. While the stack runs, this also lists the running stack's own refusals (`stack_already_running`, `port_busy`, `app_unit_present`, often `vram_insufficient`); only the codes of section 5.1 matter here, and there should be none.
4. `stacks/bin/aevra-stack down core`, then `stacks/bin/aevra-stack up core --features`.
5. In the web UI, Hooks / Plugins, "Dịch vụ cho chat": on the core stack web search shows "bật, chat dùng được" (`/status` `web_search.reason` = `explicit_tool`). Chat answers now change: `/search` and the O2 agent's `web.search` use the service. On the unrestricted stack it shows "dịch vụ đang chạy · chat chưa được nối tới", because that profile has no tool rights.

**Roll back any feature:** remove its line (or set `0`) in `common.env`, then `down` and `up` as above. Turn off dependants first (grounded, then retrieval, then ingestion, then files). The guard never deletes data: files, Qdrant points, memories and the schema revision stay as they are.

## 3. Images (S8, operator)

The guard never pulls or builds; compose runs with `pull_policy: never`.

**`local-assistant/llama-cuda:5c8854fd8`.** Required. It is already present. Its build file is `docker/llama.Dockerfile`, at the same commit as the native runtime.

**`local-assistant/aevra-stack:local`.** **Optional, not used by the stacks.** It is only needed for a container app, and a container app cannot sandbox on this host (see the top of this runbook). The build file `docker/aevra-stack.Dockerfile` and the audit `scripts/audit_stack_image.sh` stay in the repository for a host without these restrictions; the guard does not check for the image.

## 4. Validate without starting

```bash
stacks/bin/aevra-stack status              # read-only: containers, app units, ports, native CORE, VRAM, RAM
stacks/bin/aevra-stack config core         # docker compose config --quiet with the guard's values
stacks/bin/aevra-stack preflight core      # every start refusal, nothing changes
stacks/bin/aevra-stack preflight core --features   # plus the prerequisites of enabled features (section 2.1)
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
| `agent_loop_flag_invalid key=ASSISTANT_AGENT_LOOP` | `ASSISTANT_AGENT_LOOP` in `common.env` is not `off`, `propose` or `auto` (for example `0`, `1`, empty or with a trailing comment); the app would stop at start. Also checked again right before the app starts | write `off`, `propose` or `auto` alone on the line, or remove it (section 2.1) |
| `media_ai_label_flag_invalid key=ASSISTANT_MEDIA_AI_LABEL` | `ASSISTANT_MEDIA_AI_LABEL` is not `off`, `metadata`, `visible` or empty (for example the old `0`/`1`); the app would stop at start | write `off`, `metadata` or `visible`, or remove the line |
| `media_ai_label_requires_safety key=ASSISTANT_MEDIA_AI_LABEL` | `ASSISTANT_MEDIA_AI_LABEL` is `metadata` or `visible` while `ASSISTANT_MEDIA_SAFETY` is not `1`; the label is written by the safety review, so the app would stop at start | set `ASSISTANT_MEDIA_SAFETY=1` or the label back to `off` |
| `media_label_readiness mode=… containers=label_mux_unavailable\|label_disk_low\|label_probe_failed` | warning at start with `ASSISTANT_MEDIA_AI_LABEL` `metadata` or `visible`: `/usr/bin/bwrap`, `ffmpeg` or `ffprobe` is missing, or the media job directory (`ASSISTANT_MEDIA_JOB_DIR`) is below 40 GiB + 256 MiB free. Images are still labelled; every MP4 (video, lip sync) and WAV (speech) output would be made and then refused with `media_label_write_failed` (503). `containers=ready` is the normal info line | install the tools or free disk space, or set the label back to `off` |
| `api_docs_flag_invalid key=ASSISTANT_API_DOCS` | `ASSISTANT_API_DOCS` in `common.env` is not `1`, `0` or empty (for example `true` or a trailing comment); the app would stop at start. Also checked again right before the app starts | write `1`, `0`, or remove the line |
| `tailnet_access_flag_invalid key=ASSISTANT_TAILNET_ACCESS`, `tailnet_origins_invalid key=ASSISTANT_PUBLIC_ORIGINS`, `tailnet_logins_invalid key=ASSISTANT_TAILNET_LOGINS` | the ADR-220 flag is not `1`, `0` or empty, or it is `1` and the origin list is not 1 to 4 distinct `https://<machine>.<tailnet>.ts.net[:port]` values (port 1 to 65535, not 443, no leading zero), or the login list is not 1 to 8 distinct lowercase `name@domain` values; the app would stop at start | fix the value or set the flag to `0` (section 2.1) |
| `api_keys_flag_invalid key=ASSISTANT_API_KEYS`, `api_keys_file_missing\|relative\|permissions\|invalid key=ASSISTANT_API_KEYS_FILE` | the ADR-229 flag is not `1`, `0` or empty, or it is `1` and the key file is unset, relative, missing, not a private regular file of yours with mode exactly 0600, or not `{"version": 1, "keys": [...]}`; the app would stop at start | create the file with `aevra keys create`, fix its mode, or set the flag to `0` (section 2.1) |
| `api_keys_docs_flag_invalid key=ASSISTANT_API_KEYS_DOCS` | the ADR-229 appendix 3 flag is not `1`, `0` or empty; the app would stop at start | set it to `1` or `0` (section 2.1) |
| `connector_google_flag_invalid key=ASSISTANT_CONNECTOR_GOOGLE_ENABLED` | the value is not `0` or `1` (empty included); the app would stop at start. Also checked again right before the app starts | write `0` or `1`, or remove the line |
| `connector_actions_flag_invalid key=ASSISTANT_CONNECTOR_ACTIONS_ENABLED` | the value is not `0` or `1` (empty included); the app would stop at start | write `0` or `1`, or remove the line |
| `connector_destructive_flag_invalid key=ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED` | the value is not `0` or `1` (empty included); the app would stop at start | write `0` or `1`, or remove the line |
| `google_oauth_client_missing\|relative\|permissions\|invalid key=ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE`, `connector_approle_missing\|relative\|permissions\|invalid key=ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE` | with the Google connector on, the file is unset, relative, missing, a symlink, not yours, not mode 0600, has another hard link, is too large, or does not have the JSON the app accepts (a "web" client with the pinned Google endpoints, printable client id and secret of at most 512 characters, and at least one redirect URI on `/api/v1/harness/connectors/google/callback` over https or loopback http, without query or fragment); the app would leave the connector off (503) | fix the file (`chmod 0600`, `docs/ops/vault/README.md`) or set the flag to `0` |
| `connector_vault_addr_invalid`, `connector_vault_ca_relative`, `connector_vault_ca_missing` (`key=` the variable) | with the Google connector on, the Vault address is not `https://host[:port]`, or the CA file is relative or missing | fix the value or remove it to use the default |
| `harness_state_permissions` | `<AEVRA_STATE_DIR>/<stack>/harness` exists but is not a real directory of yours with mode exactly 0700 (for example restored with `cp -r` or created with `chmod 755`); the chat history store refuses it and the app would stop at start | `chmod 0700 <AEVRA_STATE_DIR>/<stack>/harness` |
| `context_size_mismatch app=… models=… profile=…` | the profile's `inference.context_size` in `configs/models.yaml` differs from the app's `CONTEXT_SIZE` (`models=invalid` when it is not an integer) | make both the same rung (section 15) |

### 5.1 Feature refusals (`--features` only)

They name the feature, never a value or a path. The database is reached only when a database feature is on, read-only, as the app's runtime role from `DATABASE_URL`; SearXNG and Qdrant are only probed by binding their loopback port, never contacted.

| Code | Meaning | Fix |
|---|---|---|
| `feature_flag_invalid feature=…` | the flag is set to something other than `1`, `0` or empty; the app would read it as off | write `1` or `0` |
| `skills_claude_dir_flag_invalid`, `skill_catalog_flag_invalid`, `transform_tools_flag_invalid`, `agent_router_flag_invalid` `key=…` | an ADR-210 switch has a value other than `1`, `0` or empty; the app would stop at start | write the plain value alone on the line |
| `feature_flag_invalid key=…` | an app-only switch (`ASSISTANT_IMAGE_GENERATION_ENABLED`, `ASSISTANT_AGENT_CREATE_TOOLS`, `ASSISTANT_AGENT_IMAGE_TOOL`, `ASSISTANT_RAG_DEPLOYMENT_ENABLED`, `ASSISTANT_RAG_HYBRID`, `ASSISTANT_GPU_EXCLUSIVE_JOBS`, `ASSISTANT_IMAGE_EDIT`, `ASSISTANT_VIDEO_GENERATION_ENABLED`, `ASSISTANT_LIPSYNC_ENABLED`, `ASSISTANT_SPEECH_SYNTHESIS_ENABLED`, `ASSISTANT_MUSIC_GENERATION_ENABLED`, `ASSISTANT_SOUND_EFFECTS_ENABLED`, `ASSISTANT_SEARCH_OPEN_SOURCES` (`1` also needs `ASSISTANT_WEB_SEARCH_ENABLED=1`), `ASSISTANT_EXPRESSIVE_VOICES_ENABLED`, `ASSISTANT_TALKING_FILM_ENABLED`, `ASSISTANT_MEDIA_PROMPT_UPSAMPLER`, `ASSISTANT_MEDIA_SAFETY`, `ASSISTANT_MEDIA_CORE_REVIEW_IMAGE`: `1`, `0` or empty; `ASSISTANT_MEDIA_PROMPT_TRANSLATE`: `off`, `always`, `backend` or empty; `ASSISTANT_VIDEO_MODEL`: `wan22-i2v-a14b` or empty; `ASSISTANT_LIPSYNC_MODEL`: `latentsync-1.6` or empty; `ASSISTANT_WEB_FETCH_ENABLED`, `ASSISTANT_KEEP_UPLOADS`: exactly `0` or `1`; `ASSISTANT_IMAGE_MODEL`: `sd15`, `flux2-klein-4b`, `flux3-klein` or empty; `ASSISTANT_IMAGE_EDIT_PEOPLE`: `consent`, `off` or empty) has another value, often a trailing comment; the app would read it as off | write the plain value alone on the line |
| `feature_requires feature=… requires=…` | a feature is on without the feature it needs; the app would stop at start | enable the required one or turn this one off |
| `feature_needs_ui_approval feature=…` | a write capability is on | set it to `0` |
| `feature_requires_database feature=…` | a database feature is on without `DATABASE_URL`; the app would start with it silently off | add `DATABASE_URL` or turn the feature off |
| `database_url_invalid` | `DATABASE_URL` does not start with `postgresql+psycopg://`; the app would stop at start | fix the value from Vault |
| `database_unreachable` | connection, authentication or the read-only query failed | check Postgres and the credential |
| `database_schema_incompatible feature=… revision=… accepted=…` | the Alembic revision is not one the feature accepts (`revision=unknown` when it is not a plain four-digit value) | migrate in an authorized window (section 2.1, Alembic) |
| `database_grants_unexpected feature=…` | the runtime role's grants differ from the reviewed ones (ingestion or memory) | restore the reviewed grants; never run the app as the migration role |
| `ingestion_config_missing`, `ingestion_config_relative`, `ingestion_config_permissions`, `ingestion_config_invalid` | `ASSISTANT_INGESTION_CONFIG_FILE` is unset or absent, relative, not an owner-only single-link regular file of 1 to 16 384 bytes, or not the expected JSON | section 2.1 |
| `workspace_config_missing`, `workspace_config_relative`, `workspace_config_permissions` | the same for `ASSISTANT_WORKSPACE_CONFIG_FILE` (mode exactly 0600, at most 32 768 bytes) | section 2.1 |
| `searxng_unavailable port=8889` | web search is on and nothing listens on 8889 | start SearXNG, or turn web search off |
| `qdrant_unavailable port=6333` | ingestion is on and nothing listens on 6333 | start Qdrant, or turn ingestion off |

On success the guard logs `aevra_stack_features stack=… enabled=web_search,…` (or `enabled=none`).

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
2. Creates `<AEVRA_STATE_DIR>/<stack>/{harness,voice,attachment-spool}` with mode 0700.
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
- `AEVRA_PROFILE=<stack>`, plus `AEVRA_ALLOW_TESTING_PROFILE=1` for a `status: testing` profile (unrestricted, D2);
- `AEVRA_MODEL_BASE_URL=http://127.0.0.1:8080`, the profile's own loopback URL. `AEVRA_CORE_BASE_URL` is never set;
- `ASSISTANT_HARNESS_ENABLED=1`, `ASSISTANT_HARNESS_STATE_DIR=<state>/<stack>/harness`, `ASSISTANT_AUTH_FILE=<AEVRA_PRINCIPALS_FILE>`, `ASSISTANT_WEB_AUTO_SESSION` (from `AEVRA_WEB_AUTO_SESSION`, default 1), `ASSISTANT_ATTACHMENTS_ENABLED=1`, `ASSISTANT_ATTACHMENTS_SPOOL_DIR=<state>/<stack>/attachment-spool` (on disk, so a 50 MiB upload never sits in the RAM-backed `TMPDIR`);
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

The unrestricted app gets `AEVRA_ALLOW_TESTING_PROFILE=1` (D2) and logs `deployment_profile_selected profile=unrestricted status=testing`. The UI shows "UNRESTRICTED · testing" with "không có quyền công cụ".

Chat history is per stack. A conversation from the other profile returns 409 `profile_not_active`. The desktop app and the CLI need no change when you switch: both talk to `127.0.0.1:7090`.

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

`llama-pause` and `llama-resume` stop and restart **only** the `aevra-llama` container, so one GPU job (video, lip sync, a 1024 px image) can use the whole card while the app unit keeps running and answers `core_paused`. Both run under the guard's flock and are refused unless `ASSISTANT_GPU_EXCLUSIVE_JOBS=1`. The GPU job broker (section 8.3) calls them for approved app jobs; by hand they are for recovery and measurement. **Both stop CORE: do not run them while another session measures, and never on the owner's host without an owner-scheduled window.**

```bash
stacks/bin/aevra-stack llama-pause core --job <job id> [--seconds 1..2700] [--measurement-token <token>]
stacks/bin/aevra-stack llama-resume core [--job <job id>] [--worker-pid <pid>] [--timeout 1..900]
```

`llama-pause <stack> --job <id>`:
1. Collects every refusal before changing anything (exit 3, all codes logged): `pause_job_invalid` (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`), `pause_seconds_invalid`, `exclusive_jobs_disabled` (not `1` in `common.env`), `app_flag_not_loaded` / `app_environment_unreadable` (the running unit's process was not started with the flag, so it would not fail fast; restart the stack), `core_already_paused`, `gpu_state_invalid`, `switch_in_progress` (an ADR-205 `processing.json`, or a `request.json` younger than 120 s), `core_not_running` (llama not `running`+`healthy`), `other_stack_present`, `app_unit_not_active`, `systemd_user_unavailable`, `app_gpu_resident` (the app unit's cgroup holds GPU memory: voice ASR resident or a short image lease), `foreign_gpu_over_budget`, `gpu_attribution_unavailable`, `gpu_probe_failed`, and the measurement-lock codes of section 8.1.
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

App side (flag on): `POST /api/v1/harness/gpu/jobs {job_kind, eta_seconds}` (host only, not over the tailnet; not for `video`, which starts only through `POST /generations`, section 8.4) opens an approval card; the web UI shows it in the GPU strip, and only after "Đồng ý" does the job queue (FIFO, 1 running and 3 waiting). While CORE is down the UI shows a banner with the expected return time and locks the composer and voice. `POST /stack/switch` answers `409 gpu_job_active` while a job is queued or running. Before it pauses chat, the app reads every stack's measurement lock (read-only, the #245 rules) and fails the job with `measurement_lock_held`, `measurement_lock_foreign`, `measurement_lock_invalid` or `measurement_lock_unverified` (no guard state root in `ASSISTANT_HARNESS_STATE_DIR`), so a registered run never sees `core_paused`. A job directory is deleted only after the host is done with it; one left by an app restart mid-job is swept by the next job while the host is idle. Codes the app adds: `gpu_broker_unavailable` (units not installed), `gpu_broker_not_running` (nobody took the request within 60 s; it is withdrawn), `gpu_broker_lost`, `gpu_broker_busy`, `gpu_job_admission_timeout` (a chat turn held CORE longer than 120 s), `gpu_job_timeout`, `approval_unavailable` (no workspace catalog).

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

4. Set the flags in `common.env`, keep `ASSISTANT_IMAGE_GENERATION_ENABLED=1` with a FLUX model for text-to-video, then restart the stack:

   ```bash
   # ASSISTANT_GPU_EXCLUSIVE_JOBS=1
   # ASSISTANT_VIDEO_GENERATION_ENABLED=1
   # ASSISTANT_MEDIA_SAFETY=1
   stacks/bin/aevra-stack preflight core --features
   stacks/bin/aevra-stack down core && stacks/bin/aevra-stack up core
   ```

   For spoken clips (ADR-235) also set `ASSISTANT_DIALOGUE_VIDEO_ENABLED=1` and `ASSISTANT_IMAGE_EDIT=1`, and write `"max_seconds": 2700` for the `video` worker in step 2. Silent clips of 6 to 30 seconds (ADR-227 §17.1) need no flag of their own: they are offered when `ASSISTANT_IMAGE_EDIT=1` works, `/status` then shows `video.long`, and the `video` worker needs `"max_seconds"` of at least 1500.

5. Open `/api/v1/harness/status` in the web session: `video.available` must be `true`. Otherwise `video.reason` names the missing part (`video_weights_missing`, `gpu_exclusive_disabled`, `media_safety_disabled`, `generation_capability_unavailable`, `approval_unavailable`, `gpu_broker_unavailable`, …). The worker list of step 2 is read only by the broker, so a mistake there shows as `config_invalid`, `job_kind_unavailable` or `worker_unavailable` after the approval, before CORE is touched.
6. Make one clip and watch the host side. RAM is the first thing to check: the worker needs 20 GiB MemAvailable once llama has stopped.

   ```bash
   journalctl --user -fu aevra-gpu.service
   systemctl --user list-timers 'aevra-gpu-deadman-*'   # empty after the job
   ```

The host starts `scripts/video_job_run.py`, which checks the request, the pinned files, VRAM and RAM again and then becomes `uv run scripts/video_generation_worker.py` in the same process group. The job directory holds `request.json` (with the prompt), `first_frame` (or `first_frame_00`, `first_frame_01`, … for a clip of several shots and, at the end, `sound.wav` and `lines.ass` for a spoken clip), `frames.rgb`, `receipt.jsonl` and `worker.log`; it is deleted when the job ends. If the app stops in the middle, the directory stays until the next job sweeps it.

Cancelling a clip withdraws its card or stops the worker, and answers only after CORE is back. If CORE does not come back (`core_resume_failed`), the clip is lost and section 8.3 applies.

Switch off: set `ASSISTANT_VIDEO_GENERATION_ENABLED=0` and restart the stack. Kept clips stay. To remove the host side too, remove the units (section 8.3) and `~/.config/aevra/gpu-workers.json`.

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
- To start without voice: `stacks/bin/aevra-stack up core --no-voice` (reason `operator_disabled`).
- The manifest is rewritten at every start. Any edit under the `apps/` or `src/` voice sources after the start makes Prepare fail with `voice_source_changed` until the next `down`/`up`. The app now runs straight from the checkout, so a `git checkout` or edit in `apps/` or `src/` while the stack runs has this effect too.
- `data/backups` is never written.
- The voice workers are children of the app, so NVML owned-PID accounting works without a shared PID namespace. The stack's llama-server in its container is recognised by its loopback 8080 listener and gets its own allowance (ADR-201 §2.6, review finding 1).

### 10.1 Quick Tunnel for outside apps (ADR-229 appendix 1)

The container `aevra-quick-tunnel` gives `aevra-` keys a public HTTPS address without a domain. It is not part of `aevra-stack`: `down`/`up` of the core stack leaves it running and keeps its address. Outside app authors read `docs/AEVRA_API_KEYS_REMOTE_GUIDE.md`; send them the current base URL and a key from `aevra keys create --name <app>`.

Start (needs `ASSISTANT_API_KEYS=1` and app `c7a8710` or later):

```bash
docker run -d --name aevra-quick-tunnel --restart unless-stopped --network host \
  --log-opt max-size=5m --log-opt max-file=2 \
  cloudflare/cloudflared:2026.11.0 tunnel --no-autoupdate --url http://127.0.0.1:7090
```

Current address (the base URL is this plus `/api/v1/harness`):

```bash
docker logs aevra-quick-tunnel 2>&1 | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1
```

The address changes whenever the container restarts: a host reboot, a Docker restart, `docker restart`, or a crash. Send the new one to the apps. The host's local resolver may cache NXDOMAIN for a new name, so check from the host through public DNS; `403` is the expected answer without a key:

```bash
H=<name>.trycloudflare.com; curl -s --resolve $H:443:$(dig +short $H @1.1.1.1 | head -1) -o /dev/null -w '%{http_code}\n' https://$H/
```

With `ASSISTANT_API_KEYS_DOCS=1`, `<address>/docs` shows the Swagger page of the key endpoints, with Try it out,, and `<address>/openapi.json` is the same schema for Postman or Insomnia.

Stop: `docker rm -f aevra-quick-tunnel`. Outside apps lose access at once; keys and their data stay. To cut off one app only, run `aevra keys revoke <id>`; the tunnel can keep running.

## 11. Rollback

**A feature:** section 2.1, "Roll back any feature".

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
- `features stack=… enabled=…` and `feature_inactive stack=… feature=… reason=profile_not_supported` (with `--features`)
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
- VRAM and RAM per stack, idle and with ASR loaded. The core stack is expected near 8.8 GiB for llama, with about 3 GiB free once ASR is resident.
- Dictation and read-aloud latency.
- B4 prefill and decode compared with native CORE.
- One scanned Vietnamese PDF.
- The unrestricted stack's VRAM.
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
