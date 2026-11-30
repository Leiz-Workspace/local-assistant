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
- decides voice from free VRAM;
- starts the app unit with a clean environment and waits for `/healthz`;
- stops the app before llama.

## 1. Files

| File | In git | Purpose |
|---|---|---|
| `stacks/base/compose.base.yaml` | yes | shared `llama` service template (hardening, healthcheck) |
| `stacks/aevra-core-stack/compose.yaml`, `stacks/aevra-unrestricted-stack/compose.yaml` | yes | one project each: model, projector, alias |
| `stacks/stack.env.example` | yes | template for the guard's non-secret values |
| `stacks/common.env.example` | yes | template for optional app secrets and feature flags |
| `stacks/bin/aevra-stack`, `scripts/aevra_stack.py` | yes | the guard |
| `~/.config/aevra/stacks/stack.env` | **no** | owner paths, uid and gid (non-secret), mode 0600 |
| `<AEVRA_SECRETS_DIR>/common.env` | **no** | app secrets and flags, mode 0600, outside the repo |
| `<AEVRA_STATE_DIR>/<stack>/harness/` | **no** | per-stack chat history (`ASSISTANT_HARNESS_STATE_DIR`) |
| `<AEVRA_STATE_DIR>/<stack>/voice/manifest.json` | **no** | written by the guard at each start |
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

**`common.env`** may stay empty: chat, document input and voice need no secret. Add only what you need:
- `ASSISTANT_WEB_SEARCH_ENABLED=1` for search snippets through SearXNG on 8889.
- Database URLs, read from Vault and never pasted into a tracked file.

systemd, not compose, now delivers these values, so they are **literal**: one `KEY=VALUE` per line, no quotes and no `${VAR}` expansion. The guard refuses:
- keys the stack sets itself: `AEVRA_*`, `ASSISTANT_VOICE_*`, `ASSISTANT_HARNESS_*`, `ASSISTANT_AUTH_FILE`, `ASSISTANT_ATTACHMENTS_ENABLED`, `WEB_CONCURRENCY`, `PATH`, `HOME`, `TMPDIR`, and the `LD_`, `PYTHON`, `NVIDIA_`, `CUDA_` and `UV_` prefixes (`common_env_locked_key`);
- a key without `=` or a value with control bytes (`common_env_invalid_value`);
- a value that starts with a quote (`common_env_quoted_value`).

It names the key, never the value. The guard reads `common.env` again right before it starts the app, so an edit during the llama wait is checked too.

**Principals.** The app reads `AEVRA_PRINCIPALS_FILE` directly as `ASSISTANT_AUTH_FILE`; the file must be mode 0600. Create it with `uv run --no-sync python -m apps.cli.main init` if it does not exist.

**Host tools.** The app uses the host's `/usr/bin/bwrap`, `pdftoppm`, `tesseract`, `ffmpeg` and `/usr/bin/python3.12`, and `uv` on the `PATH` the guard runs with (the preflight refuses with `uv_missing` otherwise). The user's systemd manager must be running (`systemctl --user is-system-running`).

The stack never runs Alembic.

## 3. Images (S8, operator)

The guard never pulls or builds; compose runs with `pull_policy: never`.

**`local-assistant/llama-cuda:5c8854fd8`.** Required. It is already present. Its build file is `docker/llama.Dockerfile`, at the same commit as the native runtime.

**`local-assistant/aevra-stack:local`.** **Optional, not used by the stacks.** It is only needed for a container app, and a container app cannot sandbox on this host (see the top of this runbook). The build file `docker/aevra-stack.Dockerfile` and the audit `scripts/audit_stack_image.sh` stay in the repository for a host without these restrictions; the guard does not check for the image.

## 4. Validate without starting

```bash
stacks/bin/aevra-stack status              # read-only: containers, app units, ports, native CORE, VRAM, RAM
stacks/bin/aevra-stack config core         # docker compose config --quiet with the guard's values
stacks/bin/aevra-stack preflight core      # every start refusal, nothing changes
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
| `voice_manifest_failed reason=voice_*` | the writer refused (drifted artifact or source, protected or shared output directory) | fix the cause, or start with `--no-voice` |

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
2. Creates `<AEVRA_STATE_DIR>/<stack>/{harness,voice}` with mode 0700.
3. Runs `scripts/voice_manifest.py --purpose product` on the host (D4: full hash now, stat signatures per Prepare).
4. Runs `docker compose up --detach --wait --remove-orphans aevra-llama`, which waits for `/health` = 200 (start period 300 s, timeout 600 s).
5. Reads free VRAM. At 6144 MiB or more, voice is on. Below that, the app starts with `ASSISTANT_VOICE_ENABLED=0` and `ASSISTANT_VOICE_OFF_REASON=vram_low`, the log shows `aevra_stack_voice_disabled reason=vram_low free_mib=…`, and the UI explains it next to the microphone.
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
- `ASSISTANT_HARNESS_ENABLED=1`, `ASSISTANT_HARNESS_STATE_DIR=<state>/<stack>/harness`, `ASSISTANT_AUTH_FILE=<AEVRA_PRINCIPALS_FILE>`, `ASSISTANT_WEB_AUTO_SESSION` (from `AEVRA_WEB_AUTO_SESSION`, default 1), `ASSISTANT_ATTACHMENTS_ENABLED=1`;
- `ASSISTANT_VOICE_ENABLED`, `ASSISTANT_VOICE_OFF_REASON`, `ASSISTANT_VOICE_PURPOSE=personal_local_product`, `ASSISTANT_VOICE_MANIFEST=<state>/<stack>/voice/manifest.json`;
- `WEB_CONCURRENCY=1`, `TMPDIR=/dev/shm` (the voice runtime requires it) and `PYTHONDONTWRITEBYTECODE=1`.

systemd itself adds its usual per-unit variables (`INVOCATION_ID`, `SYSTEMD_EXEC_PID`, `MANAGERPID` and similar). They carry no secrets.

## 7. Switching stacks

Switching is always manual and never triggered from the UI.

```bash
stacks/bin/aevra-stack down core
stacks/bin/aevra-stack up unrestricted
```

The unrestricted app gets `AEVRA_ALLOW_TESTING_PROFILE=1` (D2) and logs `deployment_profile_selected profile=unrestricted status=testing`. The UI shows "UNRESTRICTED · testing" with "không có quyền công cụ".

Chat history is per stack. A conversation from the other profile returns 409 `profile_not_active`. The desktop app and the CLI need no change when you switch: both talk to `127.0.0.1:7090`.

## 8. Stopping

`stacks/bin/aevra-stack down <stack>` does the following:
1. Stops the app unit with `systemctl --user stop aevra-app-<stack>.service` and then runs `reset-failed`. SIGTERM goes to uv, which forwards it to the app; voice joins its workers before chat closes. Whatever is still in the unit's cgroup after 60 s gets SIGKILL, so no voice or bwrap worker survives.
2. Reads the latest invocation's journal for the voice lifecycle events. It reports only the result, never the log text: `voice=clean`, `quarantined`, `not_started` or `unknown`. `quarantined` or `unknown` (also when the journal cannot be read) is logged as a warning.
3. If a legacy `aevra-app` container exists (a stack started before option A), stops it with `docker stop --time 60` and reads its container log the same way.
4. Stops `aevra-llama` (30 s), then runs `docker compose down --remove-orphans`.

Stopping a stack that is not running is a no-op. If `systemctl --user` cannot answer, `down` still stops llama and exits 4 with `aevra_stack_app_unit_unknown`.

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

## 11. Rollback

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
| 0 | done |
| 2 | usage error |
| 3 | refused before any change (preflight, settings, lock, manifest) |
| 4 | failed after the stack started changing (rolled back where possible), docker or systemd unavailable, or a command timeout |
| 130 | interrupted (rolled back) |

All guard lines start with `aevra_stack_`:
- `refused code=…`
- `up stack=… profile=… voice=on|off reason=… app_unit=… port=7090`
- `voice_disabled`
- `rollback` and `rollback_failed`
- `app_unit_unknown`
- `down … voice=…`
- `status … app_unit=…:<state> app_port=7090`
- `host active=… native_core=… port_8080=… port_7090=… gpu_free_mib=… mem_available_mib=…`

They carry codes, counts, ports, unit names, key names and voice-root names only. They never contain values, paths from `common.env` or log text.

## 14. Not yet measured (S8)

None of the following has been measured with the native app yet:
- VRAM and RAM per stack, idle and with ASR loaded. The core stack is expected near 8.8 GiB for llama, with about 3 GiB free once ASR is resident.
- Dictation and read-aloud latency.
- B4 prefill and decode compared with native CORE.
- One scanned Vietnamese PDF.
- The unrestricted stack's VRAM.
- That uv forwards SIGTERM so the app's voice shutdown is clean. The first `down` after the cut-over reports `voice=` from the journal.
