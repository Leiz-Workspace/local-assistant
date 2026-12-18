# ADR-205: aevra-shell launcher and stack switching from the web UI, app and CLI

**Date:** 2026-12-07

**Status:** Accepted by the owner's explicit request on 2026-12-07. It supersedes one rule of ADR-201 D5 and `docs/AEVRA_STACKS_RUNBOOK.md` section 7: "Switching stacks is always a manual `aevra-stack down`/`up` and is never triggered from the UI". It also replaces the brand image of ADR-188 (section 5). No model, VRAM budget, preflight check or tool authority changes.

**Scope:**
- `scripts/aevra_stack.py`: the `switch` command and `status --json`.
- `apps/harness/stack_switch.py`, `apps/harness/routes.py`: the switch request route.
- `apps/harness/static/aevra/`: the switch control in the profile panel.
- `apps/cli/main.py`: `aevra stack`.
- `apps/branding/`: the brand image.
- The separate repository `Leiz-Workspace/aevra-shell`: launcher, systemd user units, desktop entry and icons.

**Relates to:** ADR-188 (brand and desktop), ADR-198 (container and desktop), ADR-201 (stacks, guard, preflight).

---

## 1. Context

Aevra is not always running. The owner often needs the GPU for other work, so the stack is started on demand.

Until now, starting the stack meant typing guard commands. Switching between CORE and UNRESTRICTED meant two manual commands, and ADR-201 forbade triggering that from the UI.

The owner asked for:
1. one entry in GNOME Show Apps that starts the whole system and leaves no launcher process, with CORE as a default that can be changed;
2. switching between CORE and UNRESTRICTED from the web UI, the desktop app or the CLI, carried out by a host script that stops one stack and starts the other;
3. new nose-mask dragon icons: the colour image for Aevra and the monochrome image for aevra-shell.

## 2. Decision

### 2.1 Guard: `aevra-stack switch <core|unrestricted> [--no-voice] [--features]`

The whole switch runs under one stack lock:
- The target is healthy only when its app unit is `active`, its `aevra-llama` runs with health `healthy` (or `none`) and `/healthz` answers. If it is healthy and nothing of the other stack is present, the switch exits 0 with `state=already_active`.
- Before anything stops, the target's preflight runs. Only what the downs free is ignored: the other stack, the target's own leftovers, and while a stack is alive its RAM. `port_busy` is ignored only for a port an alive Aevra component holds (7090: an app unit or a legacy app container; 8080: an Aevra llama container), so a foreign holder of 7090 refuses before anything stops. The GPU checks count the memory of Aevra's own GPU processes (attributed by cgroup) as free; when nothing can be attributed, the guard logs `aevra_stack_gpu_attribution_unavailable` and leaves the VRAM and foreign GPU checks to the up. Any other refusal exits 3 and nothing is stopped.
- Every other stack that has any container or app unit is downed. A target that is present but not healthy (a failed unit, an exited or unhealthy llama, a unit that does not answer) is a leftover under the lock: it is downed too and started again.
- If the target was healthy and only leftovers of the other stack were in the way, the switch ends with `done` and nothing is restarted.
- Then the target is brought up with the same preflight as `up`: VRAM, RAM, foreign GPU use, features and voice.
- If the up is refused or fails, the stack that ran before is started once more with the same flags. The switch then exits 4, also for a refusal, because something was already stopped; exit 3 means nothing was stopped. A failed down exits 4 with `code=stack_stop_failed restored=no`.
- An interrupt (Ctrl-C, SIGTERM, SIGHUP; exit 130) rolls back only the target. The previous stack is not started again, so it may not be running afterwards.
- The switch writes one log line: `aevra_stack_switch from=… to=… state=done|already_active|failed code=… restored=yes|no|n/a`. `restored=n/a` means nothing of the previous stack was stopped or the stack before was the target itself. `restored=no` means the previous stack was stopped and not started again: a down failed, the restore failed, or an interrupt came after the downs began.

`aevra-stack status --json` prints one JSON object for programs, also without docker: then `"docker": "unavailable"` and `containers: null` per stack, which callers must read as unknown, never as none. The plain `status` output is unchanged; without docker it exits 4.

### 2.2 The app only records a request; it never stops or starts a stack

The app runs inside `aevra-app-<stack>.service`, so stopping its own stack would kill the request handler. For this reason the app never calls the guard. Instead:

- `POST /api/v1/harness/stack/switch {"profile": "core"|"unrestricted"}` writes `$XDG_RUNTIME_DIR/aevra-switch/request.json`:
  - the body is `{id, profile, requested_at}`, mode 0600, at most a few hundred bytes;
  - the file is written to a private temporary file and published with a hard link, so a waiting request is never replaced;
  - a `request.json` older than 120 s (by lstat mtime; a regular file of this user) is stale: its handler is not running, so the POST removes it first;
  - the route answers 202 with the request id.
- The route refuses with:
  - 409 `switch_unavailable` when the directory is missing or not private;
  - 409 `profile_already_active`;
  - 409 `stack_busy` while the harness admission lock is held (a turn or job is running);
  - 409 `switch_pending` while a young `request.json`, `processing.json` or a running `state.json` exists (a running state older than 30 minutes with nothing pending is a leftover);
  - 422 `invalid_switch_request`;
  - 503 `switch_request_failed`.
- `GET` on the same route returns `{available, pending, queued, stale, stale_request, state, …}`. `state` is the validated `state.json` written by the host handler. `queued` means a young `request.json` waits; a stale one is reported as `stale_request: true` and is neither pending nor queued, so the UI offers the switch again.
- The web UI and the desktop app (the same pages) show the control in the profile panel. After a request the UI waits for the app to come back on the new profile and shows `state.json` failures in Vietnamese. It stops waiting with `not_picked_up` when the request is still queued after 60 s (the request then expires on its own), with `unreachable` when neither `/healthz` nor the GET answers for 15 minutes (a typical switch takes one to two minutes; the guard's limits allow a slow good switch about 14 minutes, plus up to 15 more for the voice manifest), and with `timeout` after 25 minutes. The host switcher may still be switching or restoring after either; the UI says so and points to the desktop notification for the final result. The UI never says an interrupted switch (130 or `interrupted`) was undone: it says the new stack was cleaned up and the previous one may not be running, and points to `aevra-shell status` / `aevra stack status`. While a request waits for the handler (queued, or pending before `state.json` says `running`), the profile panel does not name a target, because `state.json` may still describe an earlier switch.
- The CLI offers `aevra stack status [--json] | switch <profile> | stop`. It calls the guard directly on the host. `switch` always passes `--features`, the same as the stack started from the launcher. Plain `status` prints the guard's JSON report in Vietnamese; without docker it shows the containers as unknown and exits 4. `stop` then still runs `down` for both stacks and returns the first failing code. After a `switch` that exits 130 the CLI says the new stack was cleaned up and the previous one may not be running.

### 2.3 Host handler: systemd user units from aevra-shell

- `aevra-switch-dir.service` creates the private request directory at login. `MakeDirectory=` is ignored for `PathExists=`, so a separate unit is needed.
- `aevra-switch.path` watches for `request.json` with `PathExists=` and starts `aevra-switch.service`.
- `aevra-switch.service` is a oneshot with `TimeoutStartSec=3600` (a failed switch plus the restore can exceed 25 minutes in the worst case) and `TimeoutStopSec=300`. Its main command is `aevra-shell handle-request`:
  1. It renames `request.json` to `processing.json` first, so the path unit does not trigger again.
  2. It validates the request with a strict parser: no links, exact keys, a UUID4 id, a known profile and a UTC time. A malformed request is recorded as `failed` with code `request_invalid`.
  3. A valid request whose `requested_at` is more than 120 s in the past or the future is recorded as `failed` with code `request_expired` without calling the guard, so a request left behind by a handler that was not running never switches later.
  4. An invalid aevra-shell configuration or guard path is recorded as `failed` with code `config_invalid`.
  5. It writes `state.json` as `running` and reads `aevra-stack status --json`. Docker not answering is recorded as `failed` with code `docker_unavailable`; port 7090 held while no Aevra app unit runs (for example aevra-desktop running its own backend) as `port_7090_busy`. Both exit 3 without calling the guard, so nothing changes. A status that cannot be read is left to the guard's own checks.
  6. It runs `aevra-stack switch <profile> --features` with a minimal environment.
  7. It records `done` or `failed` with the guard's exit code, then removes `processing.json`. When its TERM/INT/HUP trap fired (a stop of the service or the `TimeoutStartSec` expiry), it records `interrupted` whatever the guard returned.
- `ExecStopPost=aevra-shell finish-request` runs after every end of the service. If the handler was killed (SIGKILL after `TimeoutStopSec`, or the OOM killer), `processing.json` is still there. It then records `failed` with code `interrupted` and removes the file, so the UI does not stay in `switch_pending`.
- `interrupted` (and the guard's 130) means: the new stack was cleaned up if the guard got that far, and the previous stack was not started again and may not be running.
- aevra-shell sends the desktop notification for every outcome (done or failed with its code), so a result is shown even when no page is open.
- The service runs outside the app's cgroup, so stopping the old stack does not kill the switch.

### 2.4 aevra-shell launcher

`aevra-shell` lives in its own repository, `Leiz-Workspace/aevra-shell`, with the branches `production`, `staging` and `develop`. It is one bash script with an embedded Python helper. It runs, prints, and exits.

Commands:
- `start [core|unrestricted] [--no-open] [--no-voice]` (the default command):
  1. refuse when port 7090 is held by a process that is not a guard-run app, such as a desktop app that runs its own backend;
  2. `docker start` for the shared services, never a stop or restart;
  3. `aevra-stack switch <profile> --features`, which waits for llama and the app to become healthy;
  4. open the desktop app or the browser in a detached process.
- `stop`
- `switch`
- `status`
- `default [profile]`: shows or sets the default profile.
- `install [--symlink]` / `uninstall`: install writes a manifest; uninstall removes exactly the paths in that manifest.
- `handle-request` and `finish-request`: internal, used by the units.

The default profile is `DEFAULT_PROFILE=core` in `~/.config/aevra-shell/config`.

The desktop entry `aevra-shell.desktop` opens a terminal window with `--pause-on-error`. It also has Desktop Actions for Stop, Switch to Core and Switch to Unrestricted.

No launcher process stays resident. The remaining processes belong to the llama container, the app unit and the UI the user opened.

## 3. Why not the alternatives

- **The app calls the guard itself:** this would kill its own handler halfway through, and the app would need rights to stop containers. Rejected.
- **A resident daemon for the launcher:** this goes against the owner's goal of leaving as much RAM as possible for Aevra. The systemd path unit costs no process while idle.
- **A sudo or polkit helper:** not needed. Everything runs as the owner's user (rootless Docker, systemd user units).

## 4. Security notes

- Only the owner's user can write the request directory (0700). The handler rejects links, wrong owners, oversized files, duplicate keys, extra keys and invalid values.
- The request carries a profile name only. The handler never takes a command, path, flag or environment variable from it.
- The route uses the existing harness auth and the same-origin browser boundary.
- Log lines carry ids, profiles, states and codes. They contain no secrets, prompts or file contents.

## 5. Brand change (replaces the ADR-188 image)

The brand source is `aevra-logo-assets/aevra-dragon-nose-mask-red-black-1024.png`, the owner's colour nose-mask dragon. `apps/branding/build.py` builds from it:
- `logo.png`, `icon.png`, `icon-180.png`, `icon-192.png`, `favicon.ico` and the webmanifest.

The old `logo.svg`, `icon.svg` and the light-theme invert rule are removed.

aevra-shell uses the monochrome nose-mask image, with hicolor sizes from 16 to 512 px.

## 6. Rollback

- Run `aevra-shell uninstall`. It removes the units, the desktop entry, the icons and the binary. The stacks keep working through `stacks/bin/aevra-stack`.
- Reverting the Aevra commits removes the switch route, the UI control and `aevra stack`. Without the units, the route already answers `switch_unavailable`.

## 7. Amendment (ADR-228, draft): a second request directory

ADR-228 §5 adds `$XDG_RUNTIME_DIR/aevra-gpu` for exclusive GPU jobs, with the same rules as `aevra-switch`: a 0700 directory of the user, `request.json` published by a non-replacing hard link, a 120 s expiry, a rename to `processing.json` before any change, and an `ExecStopPost` cleanup after a killed handler. The request carries a job id, an allowlisted job kind and the approved `eta_seconds` (the worker's wall-time bound), never a command. Its units (`aevra-gpu-dir.service`, `aevra-gpu.path`, `aevra-gpu.service`) live in this repo under `stacks/systemd/` and are installed with `stacks/bin/aevra-gpu-broker install-units`, because the handler must run the guard of the same checkout. They may later move into `aevra-shell handle-request gpu` without changing the file contract. While a GPU job is queued or running, or the guard's pause record exists, the switch route answers `gpu_job_active` or `core_paused`, and the guard refuses `switch` with `core_paused`; while the broker's handler runs a job it also refuses `up`, `down` and `switch` with `gpu_job_active`.
