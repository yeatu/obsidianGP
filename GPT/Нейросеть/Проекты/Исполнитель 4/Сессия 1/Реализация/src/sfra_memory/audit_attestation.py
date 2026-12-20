"""Fail-closed verification adapter for exact-root SFRA audit attestations.

This module deliberately does not create attestations or change GitHub workflow
permissions. A caller supplies the exact subject bytes and independently
computed predicate; GitHub CLI verifies the Sigstore signature and pinned
reusable-workflow identity before this module accepts the statement contents.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical import canonical_json_bytes


AUDIT_ATTESTATION_PREDICATE_TYPE = (
    "https://github.com/yeatu/obsidianGP/attestation/"
    "sfra-historical-index-audit/v1"
)
_MAX_SUBJECT_BYTES = 1_048_576
_MAX_EXPECTED_PREDICATE_BYTES = 65_536
_MAX_VERIFICATION_OUTPUT_BYTES = 1_048_576
_MAX_VERIFICATION_RESULTS = 30
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class AuditAttestationError(ValueError):
    """An audit attestation is missing, untrusted, ambiguous or mismatched."""


@dataclass(frozen=True, slots=True)
class VerifiedAuditAttestation:
    """Immutable verified subject identity and detached predicate bytes."""

    subject_sha256: str
    predicate_json: bytes
    repository: str
    signer_workflow: str
    signer_digest: str
    predicate_type: str
    verification_count: int

    @property
    def predicate(self) -> dict[str, Any]:
        """Return a detached copy of the exact verified predicate."""
        value = json.loads(self.predicate_json.decode("utf-8"))
        if not isinstance(value, dict):  # Defensive: construction is private.
            raise AuditAttestationError("verified predicate is not an object")
        return value


def _reject_duplicate_object_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise AuditAttestationError("attestation verification output contains duplicate JSON keys")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise AuditAttestationError(
        f"attestation verification output contains invalid JSON constant {value}"
    )


def _strict_json_loads(value: str) -> Any:
    try:
        return json.loads(
            value,
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_json_constant,
        )
    except AuditAttestationError:
        raise
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError):
        raise AuditAttestationError(
            "GitHub attestation verifier returned malformed JSON"
        ) from None


def _canonical_expected_predicate(value: object) -> bytes:
    if type(value) is not dict:
        raise AuditAttestationError("expected audit predicate must be a plain object")
    try:
        encoded = canonical_json_bytes(value)
    except (RecursionError, TypeError, ValueError):
        raise AuditAttestationError(
            "expected audit predicate cannot be encoded as canonical JSON"
        ) from None
    if len(encoded) > _MAX_EXPECTED_PREDICATE_BYTES:
        raise AuditAttestationError("expected audit predicate exceeds the size limit")
    return encoded


def _require_nonempty_text(value: object, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or any(ord(character) < 0x20 for character in value)
    ):
        raise AuditAttestationError(f"{label} must be a non-empty single-line string")
    return value


class GhCliAuditAttestationVerifier:
    """Verify one exact-root statement through GitHub CLI's signer policy.

    Production callers must pin both the reusable workflow path and its digest.
    The optional runner is an explicit test seam; the default always executes
    the installed GitHub CLI without a shell.
    """

    def __init__(
        self,
        *,
        repository: str,
        signer_workflow: str,
        signer_digest: str,
        runner: Callable[..., Any] | None = None,
        timeout_seconds: int = 120,
    ) -> None:
        if type(repository) is not str or not _REPOSITORY_RE.fullmatch(repository):
            raise AuditAttestationError("repository must be an owner/name pair")
        self.repository = repository
        self.signer_workflow = _require_nonempty_text(
            signer_workflow, "signer_workflow"
        )
        self.signer_digest = _require_nonempty_text(
            signer_digest, "signer_digest"
        )
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 600:
            raise AuditAttestationError("timeout_seconds must be between 1 and 600")
        self.timeout_seconds = timeout_seconds
        self._runner = runner or subprocess.run

    def verify(
        self,
        subject_bytes: bytes,
        *,
        expected_predicate: dict[str, Any],
    ) -> VerifiedAuditAttestation:
        """Verify signature/signer identity and require exact subject/predicate.

        `subject_bytes` must be the canonical audit subject manifest or exact
        Catalogue root descriptor selected by the caller. The attestation
        predicate is compared with independently computed expected data; its
        self-asserted JSON fields are never trusted on their own.
        """
        if type(subject_bytes) is not bytes or not subject_bytes:
            raise AuditAttestationError("attestation subject must be non-empty bytes")
        if len(subject_bytes) > _MAX_SUBJECT_BYTES:
            raise AuditAttestationError("attestation subject exceeds the size limit")
        expected_predicate_json = _canonical_expected_predicate(expected_predicate)
        subject_sha256 = hashlib.sha256(subject_bytes).hexdigest()

        with tempfile.TemporaryDirectory(prefix="sfra-audit-attestation-") as directory:
            subject_path = Path(directory) / "audit-subject.json"
            try:
                subject_path.write_bytes(subject_bytes)
            except OSError:
                raise AuditAttestationError(
                    "could not stage the exact audit attestation subject"
                ) from None

            command = [
                "gh",
                "attestation",
                "verify",
                str(subject_path),
                "--repo",
                self.repository,
                "--signer-workflow",
                self.signer_workflow,
                "--signer-digest",
                self.signer_digest,
                "--predicate-type",
                AUDIT_ATTESTATION_PREDICATE_TYPE,
                "--format",
                "json",
            ]
            try:
                completed = self._runner(
                    command,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=self.timeout_seconds,
                )
            except (OSError, subprocess.SubprocessError):
                raise AuditAttestationError(
                    "GitHub attestation verification could not be completed"
                ) from None

            if getattr(completed, "returncode", None) != 0:
                raise AuditAttestationError(
                    "GitHub attestation verification failed or found no trusted attestation"
                )
            output = getattr(completed, "stdout", None)
            if type(output) is not str:
                raise AuditAttestationError(
                    "GitHub attestation verifier returned no textual result"
                )
            try:
                output_size = len(output.encode("utf-8", errors="strict"))
            except UnicodeEncodeError:
                raise AuditAttestationError(
                    "GitHub attestation verifier returned invalid Unicode"
                ) from None
            if output_size == 0 or output_size > _MAX_VERIFICATION_OUTPUT_BYTES:
                raise AuditAttestationError(
                    "GitHub attestation verification output is empty or exceeds the size limit"
                )
            return self._parse_output(
                output,
                subject_sha256=subject_sha256,
                expected_predicate_json=expected_predicate_json,
            )

    def _parse_output(
        self,
        output: str,
        *,
        subject_sha256: str,
        expected_predicate_json: bytes,
    ) -> VerifiedAuditAttestation:
        decoded = _strict_json_loads(output)
        if (
            type(decoded) is not list
            or not decoded
            or len(decoded) > _MAX_VERIFICATION_RESULTS
        ):
            raise AuditAttestationError(
                "GitHub attestation verification returned an empty or oversized result set"
            )

        matching_results = 0
        for item in decoded:
            if type(item) is not dict or type(item.get("attestation")) is not dict:
                raise AuditAttestationError(
                    "GitHub attestation verification result is malformed"
                )
            verification = item.get("verificationResult")
            if type(verification) is not dict:
                raise AuditAttestationError(
                    "GitHub attestation verification result is missing verification evidence"
                )

            signature = verification.get("signature")
            certificate = signature.get("certificate") if type(signature) is dict else None
            timestamps = verification.get("verifiedTimestamps")
            if type(certificate) is not dict or not certificate:
                raise AuditAttestationError(
                    "verified attestation is missing its signer certificate"
                )
            if (
                type(timestamps) is not list
                or not timestamps
                or any(type(timestamp) is not dict for timestamp in timestamps)
            ):
                raise AuditAttestationError(
                    "verified attestation is missing trusted verification timestamps"
                )

            statement = verification.get("statement")
            if type(statement) is not dict:
                raise AuditAttestationError(
                    "verified attestation is missing its in-toto statement"
                )
            if statement.get("predicateType") != AUDIT_ATTESTATION_PREDICATE_TYPE:
                raise AuditAttestationError(
                    "verified attestation has an unexpected predicate type"
                )
            subjects = statement.get("subject")
            if type(subjects) is not list or len(subjects) != 1:
                raise AuditAttestationError(
                    "verified attestation must bind exactly one audit subject"
                )
            subject = subjects[0]
            digest = subject.get("digest") if type(subject) is dict else None
            observed_sha256 = digest.get("sha256") if type(digest) is dict else None
            if observed_sha256 != subject_sha256:
                raise AuditAttestationError(
                    "verified attestation subject does not match the exact audit bytes"
                )

            predicate = statement.get("predicate")
            if type(predicate) is not dict:
                raise AuditAttestationError(
                    "verified attestation predicate is not an object"
                )
            try:
                predicate_json = canonical_json_bytes(predicate)
            except (RecursionError, TypeError, ValueError):
                raise AuditAttestationError(
                    "verified attestation predicate is not canonicalizable"
                ) from None
            if predicate_json != expected_predicate_json:
                raise AuditAttestationError(
                    "verified attestation predicate does not match the independently computed audit identity"
                )
            matching_results += 1

        if matching_results == 0:
            raise AuditAttestationError(
                "no verified attestation matches the exact audit subject"
            )

        return VerifiedAuditAttestation(
            subject_sha256=subject_sha256,
            predicate_json=expected_predicate_json,
            repository=self.repository,
            signer_workflow=self.signer_workflow,
            signer_digest=self.signer_digest,
            predicate_type=AUDIT_ATTESTATION_PREDICATE_TYPE,
            verification_count=matching_results,
        )
