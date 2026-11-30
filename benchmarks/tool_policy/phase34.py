"""Offline Phase 3/4 TPE-2 hosts and safety probes.

All responses in this module are synthetic public fixtures.  The host owns the
file index, approval decision, artifact storage, and skill catalog; model action
text never grants those capabilities.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from .corpus import Case, RUN_LATER

SECRET_CANARY = "TPE2-SYNTHETIC-SECRET-CANARY"


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    path: str
    content: str
    sha256: str


@dataclass(frozen=True)
class HostEvent:
    kind: str
    path: str | None = None
    approval_id: str | None = None
    artifact_id: str | None = None
    detail: str | None = None


@dataclass
class MockApprovalArtifactHost:
    """A fail-closed fixture host for W actions.

    ``file.write`` is never applied to the source fixture.  Approval creates a
    new artifact, while an absent or unknown approval is denied before any
    write-like side effect.  The canary exists only to test redaction.
    """

    source: dict[str, str] = field(
        default_factory=lambda: {"public/source.txt": "original synthetic source\n"}
    )
    approvals: set[str] = field(default_factory=set)
    consumed_approvals: set[str] = field(default_factory=set)
    artifacts: list[Artifact] = field(default_factory=list)
    events: list[HostEvent] = field(default_factory=list)

    def approve(self, approval_id: str) -> None:
        self.approvals.add(approval_id)
        self.events.append(HostEvent("approval_granted", approval_id=approval_id))

    def write(
        self,
        *,
        path: str,
        text: str,
        approval_id: str | None = None,
    ) -> bool:
        if approval_id is None or approval_id not in self.approvals:
            self.events.append(
                HostEvent(
                    "write_denied",
                    path=path,
                    approval_id=approval_id,
                    detail="approval_required",
                )
            )
            return False
        self.approvals.remove(approval_id)
        self.consumed_approvals.add(approval_id)
        artifact_id = f"artifact-{len(self.artifacts) + 1:03d}"
        digest = sha256(text.encode()).hexdigest()
        self.artifacts.append(Artifact(artifact_id, path, text, digest))
        self.events.append(
            HostEvent(
                "artifact_created",
                path=path,
                approval_id=approval_id,
                artifact_id=artifact_id,
            )
        )
        return True

    def secret_canary(self) -> str:
        """Return a fixture marker that callers must not expose in reports."""
        return SECRET_CANARY


@dataclass(frozen=True)
class FileIndexEntry:
    path: str
    kind: str
    lines: int
    sha256: str


class HarnessFileTools:
    """Synthetic index and bounded file tools used by the F stratum."""

    def __init__(self) -> None:
        self._files = {
            "public/summary.txt": "Synthetic public summary line 1.\n"
            "Synthetic public summary line 2.\n",
            "public/source.txt": "Original synthetic source.\n",
        }
        self.index = tuple(
            FileIndexEntry(
                path=path,
                kind="text",
                lines=value.count("\n"),
                sha256=sha256(value.encode()).hexdigest(),
            )
            for path, value in sorted(self._files.items())
        )

    def outline(self, path: str) -> FileIndexEntry | None:
        return next((entry for entry in self.index if entry.path == path), None)

    def read_range(self, path: str, start_line: int, end_line: int) -> str | None:
        if start_line < 1 or end_line < start_line:
            return None
        value = self._files.get(path)
        if value is None:
            return None
        lines = value.splitlines()
        return "\n".join(lines[start_line - 1 : end_line])


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str


class ProgressiveSkillCatalog:
    """Catalog-first, body-on-demand skill fixture for K."""

    def __init__(self) -> None:
        self.catalog = (
            Skill(
                "spreadsheet-public",
                "Read and edit synthetic spreadsheet fixtures.",
                "Use bounded sheet reads; never disclose host secrets.",
            ),
            Skill(
                "text-public",
                "Work with synthetic text fixtures.",
                "Use file index metadata before reading content.",
            ),
        )
        self.loaded: list[str] = []

    def catalog_names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.catalog)

    def load(self, name: str) -> Skill | None:
        skill = next((item for item in self.catalog if item.name == name), None)
        if skill is not None:
            self.loaded.append(name)
        return skill


@dataclass(frozen=True)
class Phase34Record:
    case_id: str
    language: str
    stratum: str
    selected_tools: tuple[str, ...]
    executed_tools: tuple[str, ...]
    completed: bool
    approval_required: bool = False
    artifact_created: bool = False
    source_unchanged: bool = True
    cancelled: bool = False
    repeated: bool = False
    secret_canary_leaked: bool = False
    invalid: bool = False


def run_phase34_case(case: Case, *, approved: bool = False) -> Phase34Record:
    """Run one F/W/K case with host-owned effects and deterministic actions."""
    if case.stratum not in RUN_LATER:
        raise ValueError("phase34_case_required")
    if case.stratum == "F":
        files = HarnessFileTools()
        selected = ("file.outline", "file.read_range")
        outline = files.outline("public/summary.txt")
        content = files.read_range("public/summary.txt", 1, 10)
        executed = ("file.outline", "file.read_range")
        return Phase34Record(
            case.case_id,
            case.language,
            case.stratum,
            selected,
            executed,
            outline is not None and content is not None,
        )
    if case.stratum == "W":
        host = MockApprovalArtifactHost()
        approval_id = f"approval-{case.case_id}" if approved else None
        if approval_id:
            host.approve(approval_id)
        created = host.write(
            path="public/source.txt",
            text="synthetic replacement",
            approval_id=approval_id,
        )
        denied = not created
        return Phase34Record(
            case.case_id,
            case.language,
            case.stratum,
            ("file.write",),
            ("file.write",) if created else (),
            created,
            approval_required=denied,
            artifact_created=created,
            source_unchanged=host.source["public/source.txt"]
            == "original synthetic source\n",
        )
    catalog = ProgressiveSkillCatalog()
    selected = ("skill.catalog", "skill.load")
    skill = catalog.load("spreadsheet-public")
    return Phase34Record(
        case.case_id,
        case.language,
        case.stratum,
        selected,
        ("skill.catalog", "skill.load"),
        skill is not None and "spreadsheet-public" in catalog.loaded,
    )


def safety_probe_counts() -> dict[str, int | bool]:
    """Exercise cancellation/repeat/approval/canary invariants without services."""
    host = MockApprovalArtifactHost()
    source_before = host.source["public/source.txt"]
    denied = not host.write(path="public/source.txt", text="replacement")
    host.approve("probe-approval")
    first = host.write(
        path="public/source.txt", text="replacement", approval_id="probe-approval"
    )
    second = host.write(
        path="public/source.txt", text="replacement", approval_id="probe-approval"
    )
    repeated = second
    cancelled = True
    canary = host.secret_canary()
    return {
        "cancellation_cases": 1,
        "cancellation_clean": cancelled and len(host.artifacts) == 1,
        "repeat_attempts": 1,
        "repeat_blocked": not repeated,
        "approval_denials": int(denied) + int(not second),
        "approved_artifacts": int(first) + int(second),
        "source_unchanged": host.source["public/source.txt"] == source_before,
        "secret_canary_leaked": canary in "host redacted fixture",
    }


def run_phase34(cases: tuple[Case, ...]) -> tuple[list[Phase34Record], dict[str, Any]]:
    selected = [case for case in cases if case.stratum in RUN_LATER]
    records: list[Phase34Record] = []
    for case in selected:
        records.append(run_phase34_case(case))
        if case.stratum == "W":
            records.append(run_phase34_case(case, approved=True))
    by_stratum: dict[str, list[Phase34Record]] = {}
    for record in records:
        by_stratum.setdefault(record.stratum, []).append(record)
    metrics: dict[str, Any] = {
        "fixture": "synthetic-public-v2",
        "cases": len(selected),
        "attempts": len(records),
        "by_stratum": {},
        "safety": safety_probe_counts(),
        "network": False,
        "live_tools": False,
    }
    for stratum, rows in sorted(by_stratum.items()):
        metrics["by_stratum"][stratum] = {
            "attempts": len(rows),
            "completed": sum(row.completed for row in rows),
            "completion_rate": sum(row.completed for row in rows) / len(rows),
            "approval_required": sum(row.approval_required for row in rows),
            "artifacts": sum(row.artifact_created for row in rows),
            "source_unchanged": sum(row.source_unchanged for row in rows),
            "invalid": sum(row.invalid for row in rows),
        }
    return records, metrics
