"""Strict phase-aware Mode A replay cursors for candidate audit execution.

This module defines only an untrusted continuation target. A cursor never
proves that a phase or prefix was previously verified. Callers must replay all
required predecessor phases and the current phase prefix at the exact pinned
snapshot before advancing.

Authenticated checkpoints and Mode B are deliberately out of scope.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any

from .audit_contract import (
    MAX_AUDIT_PAGE_SIZE,
    SUPPORTED_AUDIT_PHASES,
    AuditContractError,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
)
from .canonical import canonical_json_bytes


AUDIT_RESUME_CURSOR_FORMAT = "sfra.memory.audit-resume-cursor.v1"
AUDIT_RESUME_CURSOR_PREFIX = AUDIT_RESUME_CURSOR_FORMAT + ":"
AUDIT_RESUME_CURSOR_SCHEMA_VERSION = 1
AUDIT_RESUME_CURSOR_MODE = "replay"
MAX_AUDIT_RESUME_CURSOR_BYTES = 4_096
MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS = (
    len(AUDIT_RESUME_CURSOR_PREFIX)
    + 4 * ((MAX_AUDIT_RESUME_CURSOR_BYTES + 2) // 3)
)
_MAX_CURSOR_INTEGER = (1 << 63) - 1
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class AuditResumeCursorError(ValueError):
    """A phase-aware replay cursor is malformed or bound to another audit."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _snapshot_from_payload(value: Any) -> AuditSnapshot:
    if not isinstance(value, dict):
        raise AuditResumeCursorError("audit cursor snapshot must be an object")
    expected_fields = {
        "repository",
        "memory_commit_sha",
        "event_head_sha256",
        "event_root_sha256",
        "catalogue_descriptor_sha256",
        "catalogue_family_root_sha256",
        "facet_assignment_lineage_head_sha256",
        "facet_assignment_lineage_root_sha256",
    }
    if set(value) != expected_fields:
        raise AuditResumeCursorError(
            "audit cursor snapshot has unknown or missing fields"
        )
    try:
        return AuditSnapshot(**value)
    except (AuditContractError, TypeError) as exc:
        raise AuditResumeCursorError(
            f"audit cursor snapshot is invalid: {exc}"
        ) from None


@dataclass(frozen=True, slots=True)
class AuditReplayStep:
    """One deterministic replay instruction.

    A null stop_after_items means replay the entire required phase. A numeric
    value means replay exactly that many leading items from the phase root.
    It is a target only; it never authorizes skipping work.
    """

    phase: str
    stop_after_items: int | None

    def __post_init__(self) -> None:
        if self.phase not in SUPPORTED_AUDIT_PHASES:
            raise AuditResumeCursorError("replay step phase is unsupported")
        if self.stop_after_items is not None and (
            type(self.stop_after_items) is not int
            or not 0 <= self.stop_after_items <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("replay step position is outside the bounded range")


@dataclass(frozen=True, slots=True)
class AuditResumeCursor:
    """Untrusted phase-local replay position pinned to one audit profile/snapshot."""

    snapshot: AuditSnapshot
    event_count: int
    audit_profile_sha256: str
    auditor_contract: str
    page_size: int
    phase: str
    phase_position: int
    checkpoint_mode: str = AUDIT_RESUME_CURSOR_MODE

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot, AuditSnapshot):
            raise AuditResumeCursorError("snapshot must be an AuditSnapshot")
        if (
            type(self.event_count) is not int
            or not 0 <= self.event_count <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("event_count is outside the bounded integer range")
        if (
            not isinstance(self.audit_profile_sha256, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.audit_profile_sha256)
        ):
            raise AuditResumeCursorError("audit_profile_sha256 is invalid")
        if (
            not isinstance(self.auditor_contract, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", self.auditor_contract)
        ):
            raise AuditResumeCursorError("auditor_contract is invalid")
        if type(self.page_size) is not int or not 1 <= self.page_size <= MAX_AUDIT_PAGE_SIZE:
            raise AuditResumeCursorError("page_size is outside the supported range")
        if (
            not isinstance(self.phase, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.phase)
        ):
            raise AuditResumeCursorError("phase is invalid")
        if self.phase not in SUPPORTED_AUDIT_PHASES:
            raise AuditResumeCursorError("phase is not supported by this audit contract")
        if (
            type(self.phase_position) is not int
            or not 0 <= self.phase_position <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("phase_position is outside the bounded integer range")
        if (
            not isinstance(self.checkpoint_mode, str)
            or self.checkpoint_mode != AUDIT_RESUME_CURSOR_MODE
        ):
            raise AuditResumeCursorError("only replay-mode checkpoints are supported")
        if self.phase == "complete":
            raise AuditResumeCursorError("complete is a terminal state, not a resumable phase")
        if self.phase == "events":
            if self.phase_position > self.event_count:
                raise AuditResumeCursorError(
                    "event phase_position exceeds the pinned event_count"
                )
            if (
                self.phase_position not in (0, self.event_count)
                and self.phase_position % self.page_size != 0
            ):
                raise AuditResumeCursorError(
                    "event replay cursor position must be on a page boundary or at the event count"
                )

        # Reuse the canonical profile/snapshot contract for root-dependent
        # phases. An empty completed prefix performs only binding preflight.
        # It cannot claim completion or turn a partial report into an attestation.

    @classmethod
    def create(
        cls,
        profile: AuditProfile,
        snapshot: AuditSnapshot,
        *,
        event_count: int,
        phase: str,
        phase_position: int,
    ) -> "AuditResumeCursor":
        """Create a replay target from the exact profile and snapshot objects."""
        if not isinstance(profile, AuditProfile):
            raise AuditResumeCursorError("profile must be an AuditProfile")
        if not isinstance(snapshot, AuditSnapshot):
            raise AuditResumeCursorError("snapshot must be an AuditSnapshot")
        if phase not in profile.required_phases:
            raise AuditResumeCursorError(
                "cursor phase was not requested by the audit profile"
            )
        try:
            build_audit_report(profile, snapshot, completed_phases=())
        except AuditContractError as exc:
            raise AuditResumeCursorError(
                f"audit profile/snapshot binding is invalid: {exc}"
            ) from None
        cursor = cls(
            snapshot=snapshot,
            event_count=event_count,
            audit_profile_sha256=profile.sha256,
            auditor_contract=profile.auditor_contract,
            page_size=profile.page_size,
            phase=phase,
            phase_position=phase_position,
        )
        cursor.validate_against(profile, snapshot, event_count=event_count)
        return cursor

    def validate_against(
        self,
        profile: AuditProfile,
        snapshot: AuditSnapshot,
        *,
        event_count: int,
    ) -> None:
        """Require exact profile, snapshot and ledger-count identity."""
        if not isinstance(profile, AuditProfile):
            raise AuditResumeCursorError("expected profile must be an AuditProfile")
        if not isinstance(snapshot, AuditSnapshot):
            raise AuditResumeCursorError("expected snapshot must be an AuditSnapshot")
        try:
            build_audit_report(profile, snapshot, completed_phases=())
        except AuditContractError as exc:
            raise AuditResumeCursorError(
                f"expected audit profile/snapshot binding is invalid: {exc}"
            ) from None

        if self.snapshot != snapshot:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different exact snapshot"
            )
        if type(event_count) is not int or event_count != self.event_count:
            raise AuditResumeCursorError(
                "audit cursor event_count differs from the pinned EventLedger HEAD"
            )
        if self.audit_profile_sha256 != profile.sha256:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different audit profile"
            )
        if self.auditor_contract != profile.auditor_contract:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different auditor contract"
            )
        if self.page_size != profile.page_size:
            raise AuditResumeCursorError(
                "audit cursor page_size differs from the audit profile"
            )
        if self.phase not in profile.required_phases:
            raise AuditResumeCursorError(
                "audit cursor phase is not requested by the audit profile"
            )
        phase_limit = (
            self.event_count
            if self.phase == "events"
            else profile.max_items_per_invocation
        )
        if self.phase_position > phase_limit:
            raise AuditResumeCursorError(
                "audit cursor phase_position exceeds the configured phase bound"
            )
        if (
            self.phase == "events"
            and self.phase_position not in (0, self.event_count)
            and self.phase_position % self.page_size != 0
        ):
            raise AuditResumeCursorError(
                "event replay cursor position must be on a page boundary or at the event count"
            )

        # Every replay plan starts from the pinned snapshot, not from cached
        # semantic progress. A later-phase cursor therefore needs the complete
        # event prefix; an events-phase cursor needs its requested prefix only.
        # Reject a profile/cursor pair whose deterministic replay cannot fit
        # the profile's per-invocation work cap.
        replay_event_items = (
            self.phase_position if self.phase == "events" else self.event_count
        )
        required_replay_pages = (
            replay_event_items + self.page_size - 1
        ) // self.page_size
        # A later-phase cursor cannot be reached until the entire event
        # prerequisite has been replayed in this invocation, so its full page
        # count must fit the forward-page cap. For an events-phase cursor,
        # phase_position is cumulative across invocations; max_pages limits
        # only the new pages advanced by the current call, not that cumulative
        # replay prefix. The prefix is bounded separately by the work-page cap.
        forward_page_cap = profile.max_event_pages_per_invocation
        if (
            self.phase != "events"
            and forward_page_cap is not None
            and required_replay_pages > forward_page_cap
        ):
            raise AuditResumeCursorError(
                "later-phase audit cursor requires "
                f"{required_replay_pages} prerequisite event page(s), exceeding "
                "max_event_pages_per_invocation"
            )

        # An events-phase cursor before the end of the ledger must leave
        # room for at least one new page after replaying its saved prefix.
        # Later-phase cursors replay the complete event prerequisite and then
        # move to a non-event phase, so they need no additional event page.
        required_work_pages = required_replay_pages
        if self.phase == "events" and self.phase_position < self.event_count:
            required_work_pages += 1
        work_page_cap = profile.max_event_work_pages_per_invocation
        total_event_pages = (
            self.event_count + self.page_size - 1
        ) // self.page_size
        if work_page_cap is not None and total_event_pages > work_page_cap:
            raise AuditResumeCursorError(
                "audit cursor profile cannot complete the pinned EventLedger: "
                f"{total_event_pages} total event page(s), exceeding "
                "max_event_work_pages_per_invocation"
            )
        if work_page_cap is not None and required_work_pages > work_page_cap:
            raise AuditResumeCursorError(
                "audit cursor replay/progress requires "
                f"{required_work_pages} event work page(s), exceeding "
                "max_event_work_pages_per_invocation"
            )

    def to_payload(self) -> dict[str, Any]:
        """Return the strict canonical payload; no paths or semantic state are stored."""
        return {
            "audit_profile_sha256": self.audit_profile_sha256,
            "auditor_contract": self.auditor_contract,
            "checkpoint_mode": self.checkpoint_mode,
            "event_count": self.event_count,
            "format": AUDIT_RESUME_CURSOR_FORMAT,
            "page_size": self.page_size,
            "phase": self.phase,
            "phase_position": self.phase_position,
            "schema_version": AUDIT_RESUME_CURSOR_SCHEMA_VERSION,
            "snapshot": self.snapshot.to_payload(),
        }

    def encode(self) -> str:
        """Encode one canonical unpadded base64url replay cursor."""
        raw = canonical_json_bytes(self.to_payload())
        if len(raw) > MAX_AUDIT_RESUME_CURSOR_BYTES:
            raise AuditResumeCursorError("audit resume cursor exceeds its bounded size")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return AUDIT_RESUME_CURSOR_PREFIX + encoded

    @classmethod
    def decode(
        cls,
        token: str,
        *,
        expected_profile: AuditProfile,
        expected_snapshot: AuditSnapshot,
        expected_event_count: int,
    ) -> "AuditResumeCursor":
        """Decode a cursor and verify every exact profile/snapshot binding."""
        if (
            not isinstance(token, str)
            or not token.startswith(AUDIT_RESUME_CURSOR_PREFIX)
            or len(token) > MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS
        ):
            raise AuditResumeCursorError("audit resume cursor is malformed or oversized")
        encoded = token[len(AUDIT_RESUME_CURSOR_PREFIX):]
        if not encoded or not _TOKEN_RE.fullmatch(encoded):
            raise AuditResumeCursorError("audit resume cursor encoding is malformed")
        try:
            raw = base64.b64decode(
                encoded + ("=" * ((4 - len(encoded) % 4) % 4)),
                altchars=b"-_",
                validate=True,
            )
            if (
                len(raw) > MAX_AUDIT_RESUME_CURSOR_BYTES
                or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded
            ):
                raise ValueError("non-canonical cursor encoding")
            payload = json.loads(
                raw.decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, binascii.Error, RecursionError):
            raise AuditResumeCursorError(
                "audit resume cursor is malformed or non-canonical"
            ) from None

        if not isinstance(payload, dict):
            raise AuditResumeCursorError("audit resume cursor must contain a JSON object")
        expected_fields = {
            "audit_profile_sha256",
            "auditor_contract",
            "checkpoint_mode",
            "event_count",
            "format",
            "page_size",
            "phase",
            "phase_position",
            "schema_version",
            "snapshot",
        }
        if set(payload) != expected_fields:
            raise AuditResumeCursorError(
                "audit resume cursor has unknown or missing fields"
            )
        try:
            canonical_payload = canonical_json_bytes(payload)
        except (TypeError, ValueError, RecursionError):
            raise AuditResumeCursorError("audit resume cursor JSON is not canonical") from None
        if canonical_payload != raw:
            raise AuditResumeCursorError("audit resume cursor JSON is not canonical")
        if (
            payload.get("format") != AUDIT_RESUME_CURSOR_FORMAT
            or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != AUDIT_RESUME_CURSOR_SCHEMA_VERSION
            or payload.get("checkpoint_mode") != AUDIT_RESUME_CURSOR_MODE
        ):
            raise AuditResumeCursorError(
                "audit resume cursor format, version or checkpoint mode is unsupported"
            )

        snapshot = _snapshot_from_payload(payload["snapshot"])
        try:
            cursor = cls(
                snapshot=snapshot,
                event_count=payload["event_count"],
                audit_profile_sha256=payload["audit_profile_sha256"],
                auditor_contract=payload["auditor_contract"],
                page_size=payload["page_size"],
                phase=payload["phase"],
                phase_position=payload["phase_position"],
                checkpoint_mode=payload["checkpoint_mode"],
            )
        except (AuditResumeCursorError, TypeError) as exc:
            raise AuditResumeCursorError(f"audit resume cursor fields are invalid: {exc}") from None

        cursor.validate_against(
            expected_profile,
            expected_snapshot,
            event_count=expected_event_count,
        )
        return cursor


def build_audit_replay_plan(
    profile: AuditProfile,
    cursor: AuditResumeCursor,
    *,
    snapshot: AuditSnapshot,
    event_count: int,
) -> tuple[AuditReplayStep, ...]:
    """Build a replay-only plan for all prerequisites and the current phase.

    Every required predecessor phase is replayed from its deterministic root.
    The current phase is also replayed from its root up to phase_position.
    Nothing in the cursor is accepted as proof that prior work was completed.
    """
    if not isinstance(profile, AuditProfile):
        raise AuditResumeCursorError("profile must be an AuditProfile")
    if not isinstance(cursor, AuditResumeCursor):
        raise AuditResumeCursorError("cursor must be an AuditResumeCursor")
    cursor.validate_against(profile, snapshot, event_count=event_count)
    phase_index = profile.required_phases.index(cursor.phase)
    steps = [
        AuditReplayStep(phase=phase, stop_after_items=None)
        for phase in profile.required_phases[:phase_index]
    ]
    steps.append(
        AuditReplayStep(
            phase=cursor.phase,
            stop_after_items=cursor.phase_position,
        )
    )
    return tuple(steps)
"""Strict phase-aware Mode A replay cursors for candidate audit execution.

This module defines only an untrusted continuation target. A cursor never
proves that a phase or prefix was previously verified. Callers must replay all
required predecessor phases and the current phase prefix at the exact pinned
snapshot before advancing.

Authenticated checkpoints and Mode B are deliberately out of scope.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any

from .audit_contract import (
    MAX_AUDIT_PAGE_SIZE,
    SUPPORTED_AUDIT_PHASES,
    AuditContractError,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
)
from .canonical import canonical_json_bytes


AUDIT_RESUME_CURSOR_FORMAT = "sfra.memory.audit-resume-cursor.v1"
AUDIT_RESUME_CURSOR_PREFIX = AUDIT_RESUME_CURSOR_FORMAT + ":"
AUDIT_RESUME_CURSOR_SCHEMA_VERSION = 1
AUDIT_RESUME_CURSOR_MODE = "replay"
MAX_AUDIT_RESUME_CURSOR_BYTES = 4_096
MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS = (
    len(AUDIT_RESUME_CURSOR_PREFIX)
    + 4 * ((MAX_AUDIT_RESUME_CURSOR_BYTES + 2) // 3)
)
_MAX_CURSOR_INTEGER = (1 << 63) - 1
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class AuditResumeCursorError(ValueError):
    """A phase-aware replay cursor is malformed or bound to another audit."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _snapshot_from_payload(value: Any) -> AuditSnapshot:
    if not isinstance(value, dict):
        raise AuditResumeCursorError("audit cursor snapshot must be an object")
    expected_fields = {
        "repository",
        "memory_commit_sha",
        "event_head_sha256",
        "event_root_sha256",
        "catalogue_descriptor_sha256",
        "catalogue_family_root_sha256",
        "facet_assignment_lineage_head_sha256",
        "facet_assignment_lineage_root_sha256",
    }
    if set(value) != expected_fields:
        raise AuditResumeCursorError(
            "audit cursor snapshot has unknown or missing fields"
        )
    try:
        return AuditSnapshot(**value)
    except (AuditContractError, TypeError) as exc:
        raise AuditResumeCursorError(
            f"audit cursor snapshot is invalid: {exc}"
        ) from None


@dataclass(frozen=True, slots=True)
class AuditReplayStep:
    """One deterministic replay instruction.

    A null stop_after_items means replay the entire required phase. A numeric
    value means replay exactly that many leading items from the phase root.
    It is a target only; it never authorizes skipping work.
    """

    phase: str
    stop_after_items: int | None

    def __post_init__(self) -> None:
        if self.phase not in SUPPORTED_AUDIT_PHASES:
            raise AuditResumeCursorError("replay step phase is unsupported")
        if self.stop_after_items is not None and (
            type(self.stop_after_items) is not int
            or not 0 <= self.stop_after_items <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("replay step position is outside the bounded range")


@dataclass(frozen=True, slots=True)
class AuditResumeCursor:
    """Untrusted phase-local replay position pinned to one audit profile/snapshot."""

    snapshot: AuditSnapshot
    event_count: int
    audit_profile_sha256: str
    auditor_contract: str
    page_size: int
    phase: str
    phase_position: int
    checkpoint_mode: str = AUDIT_RESUME_CURSOR_MODE

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot, AuditSnapshot):
            raise AuditResumeCursorError("snapshot must be an AuditSnapshot")
        if (
            type(self.event_count) is not int
            or not 0 <= self.event_count <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("event_count is outside the bounded integer range")
        if (
            not isinstance(self.audit_profile_sha256, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.audit_profile_sha256)
        ):
            raise AuditResumeCursorError("audit_profile_sha256 is invalid")
        if (
            not isinstance(self.auditor_contract, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", self.auditor_contract)
        ):
            raise AuditResumeCursorError("auditor_contract is invalid")
        if type(self.page_size) is not int or not 1 <= self.page_size <= MAX_AUDIT_PAGE_SIZE:
            raise AuditResumeCursorError("page_size is outside the supported range")
        if (
            not isinstance(self.phase, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.phase)
        ):
            raise AuditResumeCursorError("phase is invalid")
        if self.phase not in SUPPORTED_AUDIT_PHASES:
            raise AuditResumeCursorError("phase is not supported by this audit contract")
        if (
            type(self.phase_position) is not int
            or not 0 <= self.phase_position <= _MAX_CURSOR_INTEGER
        ):
            raise AuditResumeCursorError("phase_position is outside the bounded integer range")
        if (
            not isinstance(self.checkpoint_mode, str)
            or self.checkpoint_mode != AUDIT_RESUME_CURSOR_MODE
        ):
            raise AuditResumeCursorError("only replay-mode checkpoints are supported")
        if self.phase == "complete":
            raise AuditResumeCursorError("complete is a terminal state, not a resumable phase")
        if self.phase == "events":
            if self.phase_position > self.event_count:
                raise AuditResumeCursorError(
                    "event phase_position exceeds the pinned event_count"
                )
            if (
                self.phase_position not in (0, self.event_count)
                and self.phase_position % self.page_size != 0
            ):
                raise AuditResumeCursorError(
                    "event replay cursor position must be on a page boundary or at the event count"
                )

        # Reuse the canonical profile/snapshot contract for root-dependent
        # phases. An empty completed prefix performs only binding preflight.
        # It cannot claim completion or turn a partial report into an attestation.

    @classmethod
    def create(
        cls,
        profile: AuditProfile,
        snapshot: AuditSnapshot,
        *,
        event_count: int,
        phase: str,
        phase_position: int,
    ) -> "AuditResumeCursor":
        """Create a replay target from the exact profile and snapshot objects."""
        if not isinstance(profile, AuditProfile):
            raise AuditResumeCursorError("profile must be an AuditProfile")
        if not isinstance(snapshot, AuditSnapshot):
            raise AuditResumeCursorError("snapshot must be an AuditSnapshot")
        if phase not in profile.required_phases:
            raise AuditResumeCursorError(
                "cursor phase was not requested by the audit profile"
            )
        try:
            build_audit_report(profile, snapshot, completed_phases=())
        except AuditContractError as exc:
            raise AuditResumeCursorError(
                f"audit profile/snapshot binding is invalid: {exc}"
            ) from None
        cursor = cls(
            snapshot=snapshot,
            event_count=event_count,
            audit_profile_sha256=profile.sha256,
            auditor_contract=profile.auditor_contract,
            page_size=profile.page_size,
            phase=phase,
            phase_position=phase_position,
        )
        cursor.validate_against(profile, snapshot, event_count=event_count)
        return cursor

    def validate_against(
        self,
        profile: AuditProfile,
        snapshot: AuditSnapshot,
        *,
        event_count: int,
    ) -> None:
        """Require exact profile, snapshot and ledger-count identity."""
        if not isinstance(profile, AuditProfile):
            raise AuditResumeCursorError("expected profile must be an AuditProfile")
        if not isinstance(snapshot, AuditSnapshot):
            raise AuditResumeCursorError("expected snapshot must be an AuditSnapshot")
        try:
            build_audit_report(profile, snapshot, completed_phases=())
        except AuditContractError as exc:
            raise AuditResumeCursorError(
                f"expected audit profile/snapshot binding is invalid: {exc}"
            ) from None

        if self.snapshot != snapshot:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different exact snapshot"
            )
        if type(event_count) is not int or event_count != self.event_count:
            raise AuditResumeCursorError(
                "audit cursor event_count differs from the pinned EventLedger HEAD"
            )
        if self.audit_profile_sha256 != profile.sha256:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different audit profile"
            )
        if self.auditor_contract != profile.auditor_contract:
            raise AuditResumeCursorError(
                "audit cursor belongs to a different auditor contract"
            )
        if self.page_size != profile.page_size:
            raise AuditResumeCursorError(
                "audit cursor page_size differs from the audit profile"
            )
        if self.phase not in profile.required_phases:
            raise AuditResumeCursorError(
                "audit cursor phase is not requested by the audit profile"
            )
        phase_limit = (
            self.event_count
            if self.phase == "events"
            else profile.max_items_per_invocation
        )
        if self.phase_position > phase_limit:
            raise AuditResumeCursorError(
                "audit cursor phase_position exceeds the configured phase bound"
            )
        if (
            self.phase == "events"
            and self.phase_position not in (0, self.event_count)
            and self.phase_position % self.page_size != 0
        ):
            raise AuditResumeCursorError(
                "event replay cursor position must be on a page boundary or at the event count"
            )

        # Every replay plan starts from the pinned snapshot, not from cached
        # semantic progress. A later-phase cursor therefore needs the complete
        # event prefix; an events-phase cursor needs its requested prefix only.
        # Both public forward-page and total-work caps must admit that replay:
        # the former limits event pages advanced in this invocation, while the
        # latter also accounts for pages replayed from sequence zero.
        replay_event_items = (
            self.phase_position if self.phase == "events" else self.event_count
        )
        required_replay_pages = (
            replay_event_items + self.page_size - 1
        ) // self.page_size
        # A later-phase cursor cannot be reached until the entire event
        # prerequisite has been replayed in this invocation, so its full page
        # count must fit the forward-page cap. For an events-phase cursor,
        # phase_position is cumulative across invocations; max_pages limits
        # only the new pages advanced by the current call, not that cumulative
        # replay prefix. The prefix is bounded separately by the work-page cap.
        forward_page_cap = profile.max_event_pages_per_invocation
        if (
            self.phase != "events"
            and forward_page_cap is not None
            and required_replay_pages > forward_page_cap
        ):
            raise AuditResumeCursorError(
                "later-phase audit cursor requires "
                f"{required_replay_pages} prerequisite event page(s), exceeding "
                "max_event_pages_per_invocation"
            )

        # An events-phase cursor before the end of the ledger must leave
        # room for at least one new page after replaying its saved prefix.
        # Later-phase cursors replay the complete event prerequisite and then
        # move to a non-event phase, so they need no additional event page.
        required_work_pages = required_replay_pages
        if self.phase == "events" and self.phase_position < self.event_count:
            required_work_pages += 1
        work_page_cap = profile.max_event_work_pages_per_invocation
        total_event_pages = (
            self.event_count + self.page_size - 1
        ) // self.page_size
        if work_page_cap is not None and total_event_pages > work_page_cap:
            raise AuditResumeCursorError(
                "audit cursor profile cannot complete the pinned EventLedger: "
                f"{total_event_pages} total event page(s), exceeding "
                "max_event_work_pages_per_invocation"
            )
        if work_page_cap is not None and required_work_pages > work_page_cap:
            raise AuditResumeCursorError(
                "audit cursor replay/progress requires "
                f"{required_work_pages} event work page(s), exceeding "
                "max_event_work_pages_per_invocation"
            )

    def to_payload(self) -> dict[str, Any]:
        """Return the strict canonical payload; no paths or semantic state are stored."""
        return {
            "audit_profile_sha256": self.audit_profile_sha256,
            "auditor_contract": self.auditor_contract,
            "checkpoint_mode": self.checkpoint_mode,
            "event_count": self.event_count,
            "format": AUDIT_RESUME_CURSOR_FORMAT,
            "page_size": self.page_size,
            "phase": self.phase,
            "phase_position": self.phase_position,
            "schema_version": AUDIT_RESUME_CURSOR_SCHEMA_VERSION,
            "snapshot": self.snapshot.to_payload(),
        }

    def encode(self) -> str:
        """Encode one canonical unpadded base64url replay cursor."""
        raw = canonical_json_bytes(self.to_payload())
        if len(raw) > MAX_AUDIT_RESUME_CURSOR_BYTES:
            raise AuditResumeCursorError("audit resume cursor exceeds its bounded size")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return AUDIT_RESUME_CURSOR_PREFIX + encoded

    @classmethod
    def decode(
        cls,
        token: str,
        *,
        expected_profile: AuditProfile,
        expected_snapshot: AuditSnapshot,
        expected_event_count: int,
    ) -> "AuditResumeCursor":
        """Decode a cursor and verify every exact profile/snapshot binding."""
        if (
            not isinstance(token, str)
            or not token.startswith(AUDIT_RESUME_CURSOR_PREFIX)
            or len(token) > MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS
        ):
            raise AuditResumeCursorError("audit resume cursor is malformed or oversized")
        encoded = token[len(AUDIT_RESUME_CURSOR_PREFIX):]
        if not encoded or not _TOKEN_RE.fullmatch(encoded):
            raise AuditResumeCursorError("audit resume cursor encoding is malformed")
        try:
            raw = base64.b64decode(
                encoded + ("=" * ((4 - len(encoded) % 4) % 4)),
                altchars=b"-_",
                validate=True,
            )
            if (
                len(raw) > MAX_AUDIT_RESUME_CURSOR_BYTES
                or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded
            ):
                raise ValueError("non-canonical cursor encoding")
            payload = json.loads(
                raw.decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, binascii.Error, RecursionError):
            raise AuditResumeCursorError(
                "audit resume cursor is malformed or non-canonical"
            ) from None

        if not isinstance(payload, dict):
            raise AuditResumeCursorError("audit resume cursor must contain a JSON object")
        expected_fields = {
            "audit_profile_sha256",
            "auditor_contract",
            "checkpoint_mode",
            "event_count",
            "format",
            "page_size",
            "phase",
            "phase_position",
            "schema_version",
            "snapshot",
        }
        if set(payload) != expected_fields:
            raise AuditResumeCursorError(
                "audit resume cursor has unknown or missing fields"
            )
        try:
            canonical_payload = canonical_json_bytes(payload)
        except (TypeError, ValueError, RecursionError):
            raise AuditResumeCursorError("audit resume cursor JSON is not canonical") from None
        if canonical_payload != raw:
            raise AuditResumeCursorError("audit resume cursor JSON is not canonical")
        if (
            payload.get("format") != AUDIT_RESUME_CURSOR_FORMAT
            or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != AUDIT_RESUME_CURSOR_SCHEMA_VERSION
            or payload.get("checkpoint_mode") != AUDIT_RESUME_CURSOR_MODE
        ):
            raise AuditResumeCursorError(
                "audit resume cursor format, version or checkpoint mode is unsupported"
            )

        snapshot = _snapshot_from_payload(payload["snapshot"])
        try:
            cursor = cls(
                snapshot=snapshot,
                event_count=payload["event_count"],
                audit_profile_sha256=payload["audit_profile_sha256"],
                auditor_contract=payload["auditor_contract"],
                page_size=payload["page_size"],
                phase=payload["phase"],
                phase_position=payload["phase_position"],
                checkpoint_mode=payload["checkpoint_mode"],
            )
        except (AuditResumeCursorError, TypeError) as exc:
            raise AuditResumeCursorError(f"audit resume cursor fields are invalid: {exc}") from None

        cursor.validate_against(
            expected_profile,
            expected_snapshot,
            event_count=expected_event_count,
        )
        return cursor


def build_audit_replay_plan(
    profile: AuditProfile,
    cursor: AuditResumeCursor,
    *,
    snapshot: AuditSnapshot,
    event_count: int,
) -> tuple[AuditReplayStep, ...]:
    """Build a replay-only plan for all prerequisites and the current phase.

    Every required predecessor phase is replayed from its deterministic root.
    The current phase is also replayed from its root up to phase_position.
    Nothing in the cursor is accepted as proof that prior work was completed.
    """
    if not isinstance(profile, AuditProfile):
        raise AuditResumeCursorError("profile must be an AuditProfile")
    if not isinstance(cursor, AuditResumeCursor):
        raise AuditResumeCursorError("cursor must be an AuditResumeCursor")
    cursor.validate_against(profile, snapshot, event_count=event_count)
    phase_index = profile.required_phases.index(cursor.phase)
    steps = [
        AuditReplayStep(phase=phase, stop_after_items=None)
        for phase in profile.required_phases[:phase_index]
    ]
    steps.append(
        AuditReplayStep(
            phase=cursor.phase,
            stop_after_items=cursor.phase_position,
        )
    )
    return tuple(steps)
