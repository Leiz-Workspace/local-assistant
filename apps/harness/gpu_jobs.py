"""Run exclusive GPU jobs through the owner's approval card and the host broker (ADR-228 §5).

A job that pauses CORE (chat and voice) never starts on its own: ``propose`` creates an approval
request (src/application/services/approvals.py, kind ``gpu_exclusive``) whose text names the job
kind and the expected CORE downtime, and only ``decide`` with the owner's exact review digest and
nonce queues it. The queue is FIFO with one job running and at most three waiting. The owner may
approve a job for a quiet time instead (ADR-257): it joins the queue once CORE has been left alone
for fifteen minutes, and gives up after twelve hours. Until then it takes no place of the queue from
other people. A queued job:

1. waits (bounded) for every place of the harness in CORE, so no chat turn is cut in half;
2. fails with the guard's code, before chat is touched, while any stack's measurement lock
   (benchmarks/measurement_lock.py, #245) is live, foreign or unreadable, or cannot be checked;
3. takes the exclusive GPU lease, which refuses while voice is resident, inference runs or an
   image lease is out, and from then on fails chat fast with core_paused;
4. writes request.json (with the approved eta_seconds, which the host enforces as the worker's
   wall time) for the host broker and follows its state.json: pausing, running (lease mode
   paused), resuming, then done, failed or cancelled;
5. calls the caller's ``collect`` once CORE is back; the job reads as succeeded only after it;
6. returns the lease and the slot on every exit. A cancel or an app shutdown writes cancel.json;
   the host handler then stops the worker and still resumes CORE, and until it has, the guard's
   pause record keeps chat failing fast. The job directory is deleted only once the host is done
   with it; otherwise the next job sweeps it when the host is idle.

Only labels, counts and codes are logged; job inputs never pass through this module.
"""

import asyncio
import contextlib
import itertools
import logging
import math
import time
from datetime import datetime, timezone
from uuid import uuid4

from apps.harness import gpu_broker
from apps.harness.core_pool import PLACES
from apps.harness.service import CorePausedError, HarnessError
from src.application.services.approvals import ApprovalError, ApprovalStore
from src.application.services.gpu_admission import (
    MAX_EXCLUSIVE_SECONDS,
    AdmissionBusy,
)

LOGGER = logging.getLogger(__name__)
APPROVAL_KIND = "gpu_exclusive"
LABELS = {
    "image": "tạo ảnh",
    "image_edit": "sửa ảnh",
    "video": "tạo video",
}
STATES = (
    "awaiting_approval",
    "queued",
    "pausing",
    "running",
    "resuming",
    "succeeded",
    "failed",
    "cancelled",
    "rejected",
    "expired",
)
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "rejected", "expired"})
# The states in which the job holds (or is about to hold) the GPU and the CORE slot.
ACTIVE = frozenset({"queued", "pausing", "running", "resuming"})
# One running plus three waiting (INFRA-4 plan); cards awaiting approval count as waiting.
MAX_OPEN = 4
MAX_ROWS = 16
LISTED = 8
# A queued job waits at most this long until every place of CORE is empty: four turns take longer
# to end than one. Nobody who comes later passes it, so it gives up before a chat that stands
# behind it does (routes.ADMISSION_SECONDS).
ADMISSION_SECONDS = 120 if PLACES == 1 else 240
# The host handler takes request.json within seconds; still queued after this, it is not running.
PICKUP_SECONDS = 60
# Upper bounds of the host's own steps: llama-pause (stop 30 s, release check 60 s, refusals)
# and llama-resume (gates 180 s, compose up --wait 600 s), each with margin.
PAUSE_SECONDS = 300
RESUME_SECONDS = 900
# After a cancel (or the app's own deadline) the host has this long to report a final state.
CANCEL_GRACE_SECONDS = 120
# Shown to the owner as CORE's restart time until ADR-228 §8 measures it on the real host.
RESUME_ESTIMATE_SECONDS = 180
POLL_SECONDS = 1.0
# A job for a quiet time: so long nobody may have used CORE, so often that is looked at, and so
# long the job waits for it.
QUIET_SECONDS, QUIET_LOOK_SECONDS, QUIET_LIMIT_SECONDS = 900, 5.0, 43200


def utc_text(seconds):
    """An epoch time as an ISO 8601 UTC string with a Z suffix."""
    return (
        datetime.fromtimestamp(seconds, timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def downtime_minutes(eta_seconds):
    """Whole minutes CORE is expected to be away: the job's bound plus CORE's restart."""
    return max(1, math.ceil((eta_seconds + RESUME_ESTIMATE_SECONDS) / 60))


def approval_text(job_kind, eta_seconds, job_id, note=""):
    """The exact Vietnamese text of the approval card; its bytes bind the owner's decision.

    ``note`` is one or more lines the host wrote itself, never the owner's words.
    """
    return (
        f"Tác vụ GPU độc quyền: {LABELS[job_kind]}.\n"
        f"Mã tác vụ: {job_id}.\n"
        f"Trong lúc chạy, model (chat và giọng nói) tạm dừng khoảng "
        f"{downtime_minutes(eta_seconds)} phút: tối đa {eta_seconds} giây cho tác vụ (quá hạn "
        "này máy chủ dừng tác vụ) cộng thời gian khởi động lại model.\n"
        "Aevra không trả lời chat trong thời gian đó. Model tự chạy lại khi tác vụ xong, "
        "lỗi hoặc bị hủy." + (f"\n{note}" if note else "")
    )


def error_code(error):
    """The finite code of an AdmissionBusy, defaulting to gpu_busy."""
    code = error.args[0] if error.args else None
    return code if isinstance(code, str) and code else "gpu_busy"


class ExclusiveGpuJobs:
    """Owner-approved, FIFO exclusive GPU jobs handed to the host broker one at a time."""

    def __init__(
        self,
        admission,
        gpu,
        *,
        stack,
        catalog,
        directory,
        root,
        measurement_root=None,
        clock=time.monotonic,
        wall=time.time,
        sleep=asyncio.sleep,
        poll_seconds=POLL_SECONDS,
        give_way=contextlib.nullcontext,
    ):
        """Bind the CORE slot, the GPU admission and the broker paths; nothing is started here.

        ``catalog`` is the workspace catalog the approval store checks owners against; None
        leaves every proposal refused with approval_unavailable. ``measurement_root`` is the
        guard's state root (gpu_broker.measurement_root); None fails every approved job with
        measurement_lock_unverified before chat is paused. ``give_way()``
        (RecordingJobs.give_way) keeps the speech model off the GPU while a job has it.
        """
        if stack not in gpu_broker.STACKS:
            raise ValueError("stack")
        self.admission, self.gpu, self.stack = admission, gpu, stack
        self.catalog = catalog
        self.approvals = ApprovalStore(catalog) if catalog is not None else None
        self.directory, self.root = directory, root
        self.measurement_root = measurement_root
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self.poll_seconds, self.give_way = poll_seconds, give_way
        self.rows, self.tasks = {}, {}
        self.counter = itertools.count()
        self.queue = asyncio.Lock()
        self.closed = False
        # Prompts and frames of a job that ended while the app was down; nothing while the host works.
        if directory is not None:
            gpu_broker.remove_finished_job_dirs(root, directory)
        LOGGER.info(
            "gpu_jobs_initialized stack=%s approvals=%s broker=%s",
            stack,
            "on" if self.approvals is not None else "off",
            "on" if gpu_broker.ready(directory) else "off",
        )

    # -- public rows --------------------------------------------------------------------------

    def public(self, row):
        """The UI's view of one job: labels, times and codes only."""
        view = dict(
            id=row["id"],
            job_kind=row["job_kind"],
            state=row["state"],
            code=row.get("code"),
            eta_seconds=row["eta_seconds"],
            downtime_minutes=downtime_minutes(row["eta_seconds"]),
            created_at=row["created_at"],
            expected_end=row.get("expected_end"),
            finished_at=row.get("finished_at"),
            cancel_requested=row.get("cancel", False),
        )
        if row["state"] == "awaiting_approval":
            view["approval_id"] = row["approval_id"]
        if row["quiet"]:
            view["quiet"] = True
        return view

    def row(self, owner, job_id):
        """The owner's job row; another owner's or an unknown id reads as not found."""
        row = self.rows.get(job_id) if isinstance(job_id, str) else None
        if row is None or row["owner"] != owner:
            raise HarnessError("gpu_job_not_found", 404)
        self.expire(row)
        return row

    def get(self, owner, job_id):
        return self.public(self.row(owner, job_id))

    def list(self, owner):
        """The owner's newest jobs first, at most LISTED."""
        rows = [row for row in self.rows.values() if row["owner"] == owner]
        for row in rows:
            self.expire(row)
        rows.sort(key=lambda row: row["order"], reverse=True)
        return [self.public(row) for row in rows[:LISTED]]

    def running(self):
        """The job that holds or is about to hold the GPU, or None; one waiting for quiet is none."""
        for row in self.rows.values():
            if row["state"] in ACTIVE and not row["quiet"]:
                return row
        return None

    def busy(self):
        """Whether any job is queued or running (the stack switch refuses meanwhile)."""
        return self.running() is not None

    # -- state for the banner -----------------------------------------------------------------

    def status(self, owner):
        """The banner state: the GPU mode, when CORE is expected back and the owner's jobs."""
        snapshot = self.gpu.snapshot()
        host = self.gpu.host_paused()
        if self.gpu.exclusive is not None:
            mode = self.gpu.mode
        elif host is not None:
            mode = "failed" if host.state == "failed" else "paused"
        else:
            mode = "shared"
        retry = snapshot.get("retry_after")
        active = self.running()
        return dict(
            enabled=True,
            mode=mode,
            source=snapshot.get("source"),
            retry_after=retry,
            expected_end=utc_text(self.wall() + retry) if type(retry) is int else None,
            job_kind=None if active is None else active["job_kind"],
            job_state=None if active is None else active["state"],
            broker=gpu_broker.ready(self.directory),
            approvals=self.approvals is not None,
            jobs=self.list(owner),
        )

    # -- approval -----------------------------------------------------------------------------

    def workspace_for(self, owner):
        """The owner's first configured workspace, which the approval request is bound to."""
        for spec in getattr(self.catalog, "specifications", ()):
            if spec.owner_id == owner:
                return spec.workspace_id
        raise HarnessError("approval_workspace_not_found", 404)

    def prune(self):
        """Forget the oldest finished rows beyond MAX_ROWS."""
        finished = sorted(
            (row for row in self.rows.values() if row["state"] in TERMINAL),
            key=lambda row: row["order"],
        )
        while len(self.rows) >= MAX_ROWS and finished:
            row = finished.pop(0)
            task = self.tasks.get(row["id"])
            if task is not None and not task.done():
                continue
            self.rows.pop(row["id"], None)
            self.tasks.pop(row["id"], None)

    def admit(self, owner):
        """Return the workspace a new card binds to, or raise why no card can be made now."""
        if self.closed:
            raise HarnessError("gpu_jobs_unavailable", 503)
        if self.approvals is None:
            raise HarnessError("approval_unavailable", 503)
        workspace = self.workspace_for(owner)
        for row in self.rows.values():
            self.expire(row)
        waiting = [row for row in self.rows.values() if row["state"] not in TERMINAL]
        # A job that waits for a quiet time holds up only its owner.
        if MAX_OPEN <= max(
            sum(not row["quiet"] for row in waiting),
            sum(row["owner"] == owner for row in waiting),
        ):
            raise HarnessError("gpu_job_capacity", 429)
        return workspace

    def check(self, owner):
        """Raise what would refuse a job proposed now, so a caller asks before costly work.

        It also names the refusals the job would only meet after the owner's approval: no host
        broker, a measurement lock, or voice holding the GPU.
        """
        self.admit(owner)
        if not gpu_broker.ready(self.directory):
            raise HarnessError("gpu_broker_unavailable", 503)
        if self.root is None:
            raise HarnessError("gpu_job_dir_failed", 503)
        refusal = gpu_broker.measurement_refusal(self.measurement_root)
        if refusal is None and self.gpu.poisoned:
            refusal = "gpu_admission_quarantined"
        if refusal is None and self.gpu.residency is not None:
            refusal = "gpu_exclusive_voice_resident"
        if refusal is not None:
            raise HarnessError(refusal, 409)

    def propose(
        self,
        owner,
        job_kind,
        eta_seconds,
        *,
        prepare=None,
        collect=None,
        failed=None,
        note="",
    ):
        """Create one job awaiting the owner's approval card; nothing pauses before the decision.

        ``prepare(job_dir)``, ``collect(job_dir)`` and ``failed(job_dir)`` are optional coroutines
        a caller in this process (GenerationJobs) passes to write the worker's inputs before the
        request, to read its outputs once CORE is back, and to look at what a failed worker left;
        the HTTP route never sets them.
        ``note`` is one or more lines of the host the card ends with, never the owner's words.
        """
        if job_kind not in gpu_broker.JOB_KINDS:
            raise HarnessError("gpu_job_kind_invalid", 422)
        if (
            type(eta_seconds) is not int
            or not 1 <= eta_seconds <= MAX_EXCLUSIVE_SECONDS
        ):
            raise HarnessError("gpu_job_eta_invalid", 422)
        workspace = self.admit(owner)
        self.prune()
        if len(self.rows) >= MAX_ROWS:
            raise HarnessError("gpu_job_capacity", 429)
        job_id = str(uuid4())
        artifact = approval_text(job_kind, eta_seconds, job_id, note).encode("utf-8")
        try:
            approval = self.approvals.create(owner, workspace, APPROVAL_KIND, artifact)
        except ApprovalError as error:
            raise HarnessError(error.code, error.status_code) from None
        self.rows[job_id] = dict(
            id=job_id,
            owner=owner,
            workspace=workspace,
            job_kind=job_kind,
            eta_seconds=eta_seconds,
            artifact=artifact,
            approval_id=approval,
            state="awaiting_approval",
            code=None,
            created_at=utc_text(self.wall()),
            order=next(self.counter),
            prepare=prepare,
            collect=collect,
            failed=failed,
            cancel=False,
            # Whether it waits for a quiet time now, and since when, for a job approved like that.
            quiet=False,
            quiet_since=None,
        )
        LOGGER.info(
            "gpu_job_proposed job_id=%s kind=%s eta_s=%d", job_id, job_kind, eta_seconds
        )
        return self.public(self.rows[job_id])

    def expire(self, row):
        """Mark a card whose approval request has expired; the job can then never start."""
        if row["state"] != "awaiting_approval" or self.approvals is None:
            return
        try:
            state = self.approvals.expire(row["owner"], row["approval_id"])["state"]
        except ApprovalError:
            state = "expired"
        if state in {"expired", "invalidated"}:
            self.finish(row, "expired", "approval_expired")

    def review(self, owner, job_id):
        """The exact card the owner decides on: text, digest, one-shot nonce and expiry."""
        row = self.row(owner, job_id)
        if row["state"] != "awaiting_approval":
            raise HarnessError("gpu_job_state_conflict", 409)
        try:
            review = self.approvals.review(owner, row["approval_id"])
        except ApprovalError as error:
            raise HarnessError(error.code, error.status_code) from None
        return dict(
            job=self.public(row),
            approval_id=review["request_id"],
            artifact=review["artifact"],
            scope_digest=review["scope_digest"],
            review_nonce=review["review_nonce"],
            expires_at=review["expires_at"],
            remaining_seconds=review["remaining_seconds"],
        )

    def decide(self, owner, job_id, decision, scope_digest, review_nonce, when="now"):
        """Apply the owner's decision; an approval is consumed at once and queues the job.

        ``when`` "quiet" lets the approved job wait until nobody has used CORE for a while.
        """
        row = self.row(owner, job_id)
        if row["state"] != "awaiting_approval":
            raise HarnessError("gpu_job_state_conflict", 409)
        if self.closed:
            raise HarnessError("gpu_jobs_unavailable", 503)
        try:
            event = self.approvals.decide(
                owner, row["approval_id"], decision, scope_digest, review_nonce
            )
            if event["state"] == "rejected":
                self.finish(row, "rejected", "approval_rejected")
                return self.public(row)
            self.approvals.consume(
                owner,
                row["approval_id"],
                row["workspace"],
                APPROVAL_KIND,
                row["artifact"],
            )
        except ApprovalError as error:
            self.expire(row)
            raise HarnessError(error.code, error.status_code) from None
        row["state"] = "queued"
        if when == "quiet":
            row.update(quiet=True, quiet_since=self.clock())
        LOGGER.info(
            "gpu_job_approved job_id=%s kind=%s when=%s",
            row["id"],
            row["job_kind"],
            when,
        )
        self.tasks[row["id"]] = asyncio.create_task(self.run(row))
        return self.public(row)

    def start_now(self, owner, job_id):
        """Put a job that waits for a quiet time into the queue at once."""
        row = self.row(owner, job_id)
        if row["state"] != "queued" or not row["quiet"]:
            raise HarnessError("gpu_job_state_conflict", 409)
        row.update(quiet=False, quiet_since=None)
        LOGGER.info("gpu_job_started_now job_id=%s", row["id"])
        return self.public(row)

    # -- cancel -------------------------------------------------------------------------------

    async def cancel(self, owner, job_id):
        """Withdraw a card, drop a queued job, or ask the host to stop a running worker."""
        row = self.row(owner, job_id)
        state = row["state"]
        if state in TERMINAL:
            return self.public(row)
        if state == "awaiting_approval":
            self.finish(row, "cancelled", None)
            return self.public(row)
        row["cancel"] = True
        if state == "queued":
            task = self.tasks.get(row["id"])
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if row["state"] not in TERMINAL:
                self.finish(row, "cancelled", None)
            return self.public(row)
        # pausing, running or resuming: the follow loop sends cancel.json and waits for the
        # host's final state, because CORE resumes only after the worker has stopped.
        LOGGER.info("gpu_job_cancel_requested job_id=%s state=%s", row["id"], state)
        return self.public(row)

    async def wait(self, owner, job_id, changed=None):
        """Return the job once it is final and has given back its lease, slot and directory.

        The state alone is not enough: it is final before the task has released the GPU.
        ``changed(state)`` is called with the state at least every poll. Cancelling the wait
        leaves the job as it is.
        """
        row = self.row(owner, job_id)
        while True:
            self.expire(row)
            if changed is not None:
                changed(row["state"])
            task = self.tasks.get(job_id)
            if task is not None and not task.done():
                await asyncio.wait({task}, timeout=self.poll_seconds)
            elif row["state"] in TERMINAL:
                return self.public(row)
            else:
                await self.sleep(self.poll_seconds)

    # -- running ------------------------------------------------------------------------------

    def finish(self, row, state, code):
        """Record one final state exactly once."""
        if row["state"] in TERMINAL:
            return
        row.update(state=state, code=code, finished_at=utc_text(self.wall()))
        row["prepare"] = row["collect"] = row["failed"] = None
        LOGGER.info(
            "gpu_job_finished job_id=%s kind=%s state=%s code=%s",
            row["id"],
            row["job_kind"],
            state,
            code,
        )

    async def run(self, row):
        """One job's whole life after approval: FIFO turn, CORE slot, lease, broker."""
        try:
            while row["state"] not in TERMINAL:
                await self.quiet_time(row)
                if row["state"] in TERMINAL:
                    return
                async with self.queue:
                    if self.closed:
                        self.finish(row, "cancelled", "gpu_jobs_closed")
                        return
                    await self.execute(row)
        except asyncio.CancelledError:
            self.finish(row, "cancelled", None if row["cancel"] else "gpu_jobs_closed")
            raise
        except Exception:
            LOGGER.exception("gpu_job_error job_id=%s", row["id"])
            self.finish(row, "failed", "gpu_job_failed")

    async def quiet_time(self, row):
        """Return once a job for a quiet time may begin; it fails when there is none for hours."""
        while row["quiet"]:
            now = self.clock()
            if now - row["quiet_since"] >= QUIET_LIMIT_SECONDS:
                self.finish(row, "failed", "gpu_job_never_quiet")
                return
            used = max(self.admission.last_foreground, row["quiet_since"])
            if (
                now - used >= QUIET_SECONDS
                and not self.admission.in_use()
                and self.admission.paused() is None
                and self.running() is None
                and not self.gpu.poisoned
                and self.gpu.residency is None
                and gpu_broker.measurement_refusal(self.measurement_root) is None
            ):
                row["quiet"] = False
                LOGGER.info("gpu_job_quiet_time job_id=%s", row["id"])
                return
            await self.sleep(QUIET_LOOK_SECONDS)

    def refuse(self, row, code):
        """End a job that cannot begin now; one for a quiet time waits for the next instead."""
        if row["quiet_since"] is None:
            self.finish(row, "failed", code)
            return
        LOGGER.info("gpu_job_quiet_again job_id=%s code=%s", row["id"], code)
        row["quiet"] = True

    async def execute(self, row):
        """Hold every place of CORE and the exclusive lease around the broker exchange."""
        try:
            async with asyncio.timeout(ADMISSION_SECONDS):
                await self.admission.acquire(whole=True)
        except TimeoutError:
            self.refuse(row, "gpu_job_admission_timeout")
            return
        except CorePausedError:
            # Another pause (an operator's, or a record left by a failed resume) is in place.
            self.refuse(row, "core_paused")
            return
        try:
            async with self.give_way():
                await self.alone(row)
        finally:
            self.admission.release(whole=True)

    async def alone(self, row):
        """Take the exclusive lease and run the job; the caller holds the CORE slot."""
        # The lease below fails chat fast at once, long before the host's llama-pause checks
        # the measurement lock; a registered run must not lose a single case to that window.
        refusal = gpu_broker.measurement_refusal(self.measurement_root)
        if refusal is not None:
            LOGGER.warning("gpu_job_refused job_id=%s code=%s", row["id"], refusal)
            self.refuse(row, refusal)
            return
        try:
            lease = self.gpu.acquire_exclusive(
                row["id"], eta_seconds=row["eta_seconds"]
            )
        except AdmissionBusy as error:
            self.refuse(row, error_code(error))
            return
        try:
            await self.broker(row, lease)
        finally:
            self.gpu.release_lease(lease)

    async def broker(self, row, lease):
        """Create the job directory, publish the request and follow the host to a final state."""
        directory, root = self.directory, self.root
        if not gpu_broker.ready(directory):
            self.finish(row, "failed", "gpu_broker_unavailable")
            return
        if root is None:
            self.finish(row, "failed", "gpu_job_dir_failed")
            return
        # Directories an earlier job left while its worker might still run; the host is idle now.
        gpu_broker.remove_finished_job_dirs(root, directory, keep={row["id"]})
        try:
            job_dir = gpu_broker.create_job_dir(root, row["id"])
        except OSError:
            LOGGER.warning("gpu_job_dir_failed job_id=%s", row["id"])
            self.finish(row, "failed", "gpu_job_dir_failed")
            return
        # finish() drops the callbacks with the row's other inputs, so keep them here.
        prepare, collect, failed = row["prepare"], row["collect"], row["failed"]
        # Whether nothing on the host can still use job_dir: true until the request is out.
        released = True
        try:
            if prepare is not None:
                await prepare(job_dir)
            if row["cancel"]:
                self.finish(row, "cancelled", None)
                return
            try:
                gpu_broker.write_request(
                    directory,
                    row["id"],
                    row["job_kind"],
                    self.stack,
                    row["eta_seconds"],
                )
            except FileExistsError:
                self.finish(row, "failed", "gpu_broker_busy")
                return
            except OSError:
                LOGGER.warning("gpu_request_failed job_id=%s", row["id"])
                self.finish(row, "failed", "gpu_request_failed")
                return
            row["state"] = "pausing"
            released = False
            LOGGER.info(
                "gpu_job_requested job_id=%s kind=%s", row["id"], row["job_kind"]
            )
            try:
                released = await self.follow(row, lease)
            finally:
                if row["state"] not in TERMINAL and not released:
                    # Cancelled (shutdown or a dropped task): the host must still stop the
                    # worker and resume CORE on its own.
                    released = self.abandon(row)
            if row["state"] not in TERMINAL:
                # The host is done and CORE is back; the job succeeds only with its output read.
                if row["cancel"]:
                    self.finish(row, "cancelled", None)
                elif await self.read_output(row, collect, job_dir):
                    # The owner may have cancelled while the output was being read.
                    self.finish(
                        row, "cancelled" if row["cancel"] else "succeeded", None
                    )
                else:
                    self.finish(row, "failed", "gpu_job_failed")
            elif row["state"] == "failed" and released:
                await self.read_output(row, failed, job_dir)
        finally:
            if released:
                try:
                    gpu_broker.remove_job_dir(root, row["id"])
                except OSError:
                    LOGGER.warning("gpu_job_dir_cleanup_failed job_id=%s", row["id"])
            else:
                # The worker may still run there (its TERM grace, or a host that never
                # reported back); the next job's sweep removes it once the host is idle.
                LOGGER.info("gpu_job_dir_kept job_id=%s", row["id"])

    async def read_output(self, row, reader, job_dir):
        """Run one reader over the finished job directory; return whether it raised nothing."""
        if reader is None:
            return True
        try:
            await reader(job_dir)
        except Exception as error:
            LOGGER.warning(
                "gpu_job_output_failed job_id=%s error=%s",
                row["id"],
                type(error).__name__,
            )
            return False
        return True

    def abandon(self, row):
        """Withdraw a request the host has not taken, else ask it to cancel; never raises.

        True when the request was withdrawn, so no worker was ever started for this job.
        """
        try:
            if gpu_broker.withdraw_request(self.directory, row["id"]):
                return True
            gpu_broker.write_cancel(self.directory, row["id"])
        except (OSError, ValueError):
            LOGGER.warning("gpu_job_abandon_failed job_id=%s", row["id"])
        return False

    def advance(self, lease, mode):
        """Move the lease's mode forward when the host has; never raises for a stale step."""
        try:
            self.gpu.set_mode(lease, mode)
        except AdmissionBusy:
            pass

    async def follow(self, row, lease):
        """Poll state.json until the host reports this job final, cancelling when asked or late.

        Returns True when the host is done with the job (final state, request withdrawn before
        the handler took it, or a handler that ended without one), False when it never reported.
        """
        directory, job_id = self.directory, row["id"]
        started = self.clock()
        pickup = started + PICKUP_SECONDS
        deadline = started + PAUSE_SECONDS + row["eta_seconds"] + RESUME_SECONDS
        cancel_sent = timed_out = warned = False
        while True:
            if (row["cancel"] or timed_out) and not cancel_sent:
                if gpu_broker.withdraw_request(directory, job_id):
                    self.finish(
                        row,
                        "failed" if timed_out else "cancelled",
                        "gpu_job_timeout" if timed_out else None,
                    )
                    return True
                try:
                    gpu_broker.write_cancel(directory, job_id)
                except OSError:
                    LOGGER.warning("gpu_job_cancel_write_failed job_id=%s", job_id)
                cancel_sent = True
            try:
                state = gpu_broker.read_state(directory)
            except (ValueError, RecursionError):
                if not warned:
                    LOGGER.warning("gpu_broker_state_invalid job_id=%s", job_id)
                    warned = True
                state = None
            if state is not None and state["id"] == job_id:
                host = state["state"]
                if state["expected_end"]:
                    row["expected_end"] = state["expected_end"]
                if host == "running":
                    if self.gpu.mode == "pausing":
                        self.advance(lease, "paused")
                    row["state"] = "running"
                elif host == "resuming":
                    if self.gpu.mode in {"pausing", "paused"}:
                        self.advance(lease, "resuming")
                    row["state"] = "resuming"
                elif host in gpu_broker.FINAL:
                    self.settle(row, state, timed_out)
                    return True
            elif self.clock() >= pickup and not gpu_broker.processing(directory):
                # Not taken within a minute: the handler is not running. Taken but no state of
                # ours and no processing.json: the handler ended without writing one.
                if gpu_broker.withdraw_request(directory, job_id):
                    self.finish(row, "failed", "gpu_broker_not_running")
                    return True
                if gpu_broker.request_status(directory) == "absent":
                    self.finish(row, "failed", "gpu_broker_lost")
                    return True
            now = self.clock()
            if now >= deadline:
                if timed_out:
                    # The host never reported back: its pause record (if any) keeps chat
                    # failing fast and its dead-man timer resumes CORE.
                    self.finish(row, "failed", "gpu_job_timeout")
                    return False
                timed_out = True
                deadline = now + CANCEL_GRACE_SECONDS
                LOGGER.warning("gpu_job_deadline_passed job_id=%s", job_id)
                continue
            await self.sleep(self.poll_seconds)

    def settle(self, row, state, timed_out):
        """Turn the host's final state into the job's; broker() finishes a done job itself."""
        host, code = state["state"], state["code"]
        if host == "done":
            row["state"] = "resuming"
        elif host == "cancelled":
            if timed_out:
                self.finish(row, "failed", "gpu_job_timeout")
            else:
                self.finish(row, "cancelled", None)
        else:
            self.finish(row, "failed", code or "gpu_job_failed")

    async def close(self):
        """Cancel every queued or running job; the host still resumes CORE for a running one."""
        self.closed = True
        tasks = [task for task in self.tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for row in self.rows.values():
            if row["state"] == "awaiting_approval":
                self.finish(row, "cancelled", "gpu_jobs_closed")
        if self.approvals is not None:
            self.approvals.close()
        LOGGER.info("gpu_jobs_closed")
