import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from sfra_memory.audit_attestation import (
    AUDIT_ATTESTATION_PREDICATE_TYPE,
    AuditAttestationError,
    GhCliAuditAttestationVerifier,
)


REPOSITORY = "yeatu/obsidianGP"
SIGNER_WORKFLOW = (
    "yeatu/obsidianGP/.github/workflows/sfra-root-audit-reusable.yml"
)
SIGNER_DIGEST = "d" * 64
SUBJECT_BYTES = b'{"format":"sfra.memory.audit-subject.v1","schema_version":1}'
PREDICATE = {
    "format": "sfra.memory.audit-attestation-predicate.v1",
    "schema_version": 1,
    "auditor_protocol_version": "historical-index-audit.v1",
    "memory_commit_sha": "a" * 40,
    "catalogue_sha256": "sha256:" + "b" * 64,
    "catalogue_roots": {
        "computation_artifacts": "sha256:" + "c" * 64,
        "facet_assignments": "sha256:" + "e" * 64,
        "interaction_records": "sha256:" + "f" * 64,
        "knowledge_records": "sha256:" + "1" * 64,
    },
    "audit_profile_sha256": "sha256:" + "2" * 64,
    "audit_result_sha256": "sha256:" + "3" * 64,
}


def _verification_result(
    *,
    subject_sha256: str | None = None,
    predicate: dict | None = None,
    predicate_type: str = AUDIT_ATTESTATION_PREDICATE_TYPE,
    include_certificate: bool = True,
    timestamps: list | None = None,
) -> dict:
    signature = (
        {"certificate": {"SubjectAlternativeName": "synthetic signer identity"}}
        if include_certificate
        else {}
    )
    return {
        "signature": signature,
        "verifiedTimestamps": (
            [{"kind": "synthetic-transparency-log"}]
            if timestamps is None
            else timestamps
        ),
        "statement": {
            "subject": [{
                "name": "audit-subject.json",
                "digest": {
                    "sha256": subject_sha256
                    or hashlib.sha256(SUBJECT_BYTES).hexdigest()
                },
            }],
            "predicateType": predicate_type,
            "predicate": PREDICATE if predicate is None else predicate,
        },
    }


def _output(result: dict | None = None) -> str:
    return json.dumps([{
        "attestation": {"bundle": "synthetic-only"},
        "verificationResult": (
            _verification_result() if result is None else result
        ),
    }])


class _Runner:
    def __init__(
        self,
        *,
        returncode: int = 0,
        output: str | None = None,
    ) -> None:
        self.returncode = returncode
        self.output = _output() if output is None else output
        self.command: list[str] | None = None
        self.kwargs: dict | None = None
        self.subject_path: Path | None = None
        self.subject_bytes: bytes | None = None

    def __call__(self, command: list[str], **kwargs):
        self.command = command
        self.kwargs = kwargs
        self.subject_path = Path(command[3])
        self.subject_bytes = self.subject_path.read_bytes()
        return subprocess.CompletedProcess(
            command,
            self.returncode,
            stdout=self.output,
            stderr="synthetic verifier output",
        )


def _verifier(runner: _Runner) -> GhCliAuditAttestationVerifier:
    return GhCliAuditAttestationVerifier(
        repository=REPOSITORY,
        signer_workflow=SIGNER_WORKFLOW,
        signer_digest=SIGNER_DIGEST,
        runner=runner,
        timeout_seconds=37,
    )


def test_verified_attestation_pins_subject_predicate_and_signer_policy() -> None:
    runner = _Runner()
    verified = _verifier(runner).verify(
        SUBJECT_BYTES,
        expected_predicate=PREDICATE,
    )

    assert verified.subject_sha256 == hashlib.sha256(SUBJECT_BYTES).hexdigest()
    assert verified.predicate == PREDICATE
    assert verified.repository == REPOSITORY
    assert verified.signer_workflow == SIGNER_WORKFLOW
    assert verified.signer_digest == SIGNER_DIGEST
    assert verified.predicate_type == AUDIT_ATTESTATION_PREDICATE_TYPE
    assert verified.verification_count == 1

    assert runner.subject_bytes == SUBJECT_BYTES
    assert runner.subject_path is not None
    assert not runner.subject_path.exists()
    assert runner.command == [
        "gh",
        "attestation",
        "verify",
        runner.command[3],
        "--repo",
        REPOSITORY,
        "--signer-workflow",
        SIGNER_WORKFLOW,
        "--signer-digest",
        SIGNER_DIGEST,
        "--predicate-type",
        AUDIT_ATTESTATION_PREDICATE_TYPE,
        "--format",
        "json",
    ]
    assert runner.kwargs == {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": 37,
    }
    assert "shell" not in runner.kwargs


def test_verified_predicate_is_returned_as_a_detached_copy() -> None:
    verified = _verifier(_Runner()).verify(
        SUBJECT_BYTES,
        expected_predicate=PREDICATE,
    )

    detached = verified.predicate
    detached["memory_commit_sha"] = "0" * 40
    assert verified.predicate == PREDICATE


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (
            _verification_result(subject_sha256="0" * 64),
            "subject does not match",
        ),
        (
            _verification_result(predicate={"memory_commit_sha": "0" * 40}),
            "predicate does not match",
        ),
        (
            _verification_result(predicate_type="https://example.invalid/other"),
            "unexpected predicate type",
        ),
        (
            _verification_result(include_certificate=False),
            "missing its signer certificate",
        ),
        (
            _verification_result(timestamps=[]),
            "missing trusted verification timestamps",
        ),
    ],
)
def test_mismatched_or_incomplete_verified_results_fail_closed(
    result: dict,
    message: str,
) -> None:
    with pytest.raises(AuditAttestationError, match=message):
        _verifier(_Runner(output=_output(result))).verify(
            SUBJECT_BYTES,
            expected_predicate=PREDICATE,
        )


def test_nonzero_github_cli_result_never_yields_a_trust_anchor() -> None:
    runner = _Runner(returncode=1)

    with pytest.raises(AuditAttestationError, match="verification failed"):
        _verifier(runner).verify(
            SUBJECT_BYTES,
            expected_predicate=PREDICATE,
        )


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{not-json",
        '[{"duplicate":1,"duplicate":2}]',
        " " * (1_048_577),
        "[]",
    ],
)
def test_empty_malformed_oversized_or_duplicate_key_output_fails_closed(
    output: str,
) -> None:
    with pytest.raises(AuditAttestationError):
        _verifier(_Runner(output=output)).verify(
            SUBJECT_BYTES,
            expected_predicate=PREDICATE,
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"repository": "not-a-repository"}, "owner/name"),
        ({"signer_workflow": " "}, "signer_workflow"),
        ({"signer_digest": ""}, "signer_digest"),
        ({"timeout_seconds": 0}, "timeout_seconds"),
    ],
)
def test_verifier_rejects_invalid_signer_configuration(kwargs: dict, message: str) -> None:
    config = {
        "repository": REPOSITORY,
        "signer_workflow": SIGNER_WORKFLOW,
        "signer_digest": SIGNER_DIGEST,
        "timeout_seconds": 37,
    }
    config.update(kwargs)

    with pytest.raises(AuditAttestationError, match=message):
        GhCliAuditAttestationVerifier(**config)


def test_invalid_or_oversized_subject_fails_before_invoking_cli() -> None:
    runner = _Runner()
    verifier = _verifier(runner)

    with pytest.raises(AuditAttestationError, match="non-empty bytes"):
        verifier.verify(b"", expected_predicate=PREDICATE)
    with pytest.raises(AuditAttestationError, match="size limit"):
        verifier.verify(
            b"x" * (1_048_577),
            expected_predicate=PREDICATE,
        )

    assert runner.command is None


def test_non_object_or_oversized_expected_predicate_fails_before_invoking_cli() -> None:
    runner = _Runner()
    verifier = _verifier(runner)

    with pytest.raises(AuditAttestationError, match="plain object"):
        verifier.verify(SUBJECT_BYTES, expected_predicate=[])  # type: ignore[arg-type]
    with pytest.raises(AuditAttestationError, match="size limit"):
        verifier.verify(
            SUBJECT_BYTES,
            expected_predicate={"payload": "x" * 70_000},
        )

    assert runner.command is None
