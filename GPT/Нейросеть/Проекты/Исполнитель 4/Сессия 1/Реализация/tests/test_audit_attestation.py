import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from sfra_memory.audit_attestation import (
    AUDIT_ATTESTATION_PREDICATE_TYPE,
    AuditAttestationError,
    GhCliAuditAttestationVerifier,
    build_exact_root_attestation_material,
)
from sfra_memory.audit_contract import (
    AuditProfile,
    AuditSnapshot,
    SUPPORTED_AUDIT_PHASES,
    build_audit_report,
)
from sfra_memory.canonical import canonical_json_bytes, content_digest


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
                "name": "catalogue-current.json",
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
        "--deny-self-hosted-runners",
        "--limit",
        "30",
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
            "no verified attestation matches",
        ),
        (
            {
                **_verification_result(),
                "statement": {
                    **_verification_result()["statement"],
                    "subject": [{
                        "name": "unrelated.json",
                        "digest": {
                            "sha256": hashlib.sha256(SUBJECT_BYTES).hexdigest()
                        },
                    }],
                },
            },
            "no verified attestation matches",
        ),
        (
            _verification_result(predicate={"memory_commit_sha": "0" * 40}),
            "predicate does not match",
        ),
        (
            _verification_result(predicate_type="https://example.invalid/other"),
            "no verified attestation matches",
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


def test_verifier_rejects_predicate_bound_to_another_repository_before_cli() -> None:
    runner = _Runner()
    verifier = _verifier(runner)
    expected = {**PREDICATE, "repository": "other/repository"}

    with pytest.raises(AuditAttestationError, match="repository does not match"):
        verifier.verify(SUBJECT_BYTES, expected_predicate=expected)

    assert runner.command is None


def test_stale_attestations_for_identical_catalogue_bytes_do_not_mask_exact_commit() -> None:
    stale_predicate = {**PREDICATE, "memory_commit_sha": "0" * 40}
    output = json.dumps([
        {
            "attestation": {"bundle": "older-synthetic-run"},
            "verificationResult": _verification_result(predicate=stale_predicate),
        },
        {
            "attestation": {"bundle": "exact-synthetic-run"},
            "verificationResult": _verification_result(),
        },
    ])
    verified = _verifier(_Runner(output=output)).verify(
        SUBJECT_BYTES,
        expected_predicate=PREDICATE,
    )
    assert verified.verification_count == 1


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


def _exact_root_fixture():
    family_roots = {
        family: f"sha256:{index:064x}"
        for index, family in enumerate(
            (
                "knowledge_records",
                "interaction_records",
                "facet_assignments",
                "computation_artifacts",
            ),
            start=1,
        )
    }
    descriptor = {
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 7,
        "branch": "sfra-memory",
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": {
            family: {
                "path": (
                    f"memory/v1/catalogue/index-roots/{family}/sha256/"
                    f"{digest.split(':', 1)[1]}.json"
                ),
                "sha256": digest,
                "count": index,
            }
            for index, (family, digest) in enumerate(
                family_roots.items(),
                start=1,
            )
        },
        "event_head": {
            "sequence": 7,
            "event_id": "audit-event-7",
            "event_sha256": "sha256:" + "a" * 64,
        },
        "updated_at": "2026-12-20T00:00:00Z",
    }
    subject = canonical_json_bytes(descriptor)
    lineage_roots = {
        root: f"sha256:{index + 10:064x}"
        for index, root in enumerate(
            (
                "assignment_event_sequence",
                "assignment_id",
                "reviewed_successor",
                "cardinality_group",
            ),
            start=1,
        )
    }
    snapshot = AuditSnapshot(
        repository=REPOSITORY,
        memory_commit_sha="a" * 40,
        event_head_sha256="sha256:" + "b" * 64,
        event_root_sha256="sha256:" + "c" * 64,
        catalogue_descriptor_sha256=content_digest(subject),
        catalogue_family_root_sha256=family_roots,
        facet_assignment_lineage_head_sha256="sha256:" + "d" * 64,
        facet_assignment_lineage_root_sha256=lineage_roots,
    )
    profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=SUPPORTED_AUDIT_PHASES,
        phase_counts={
            phase: {"items": index}
            for index, phase in enumerate(SUPPORTED_AUDIT_PHASES, start=1)
        },
    )
    return subject, report


def test_exact_root_material_binds_descriptor_snapshot_and_complete_audit() -> None:
    subject, report = _exact_root_fixture()
    material = build_exact_root_attestation_material(
        subject,
        audit_report=report,
        expected_repository=REPOSITORY,
        expected_memory_commit_sha="a" * 40,
    )

    assert material.subject_bytes == subject
    assert material.subject_sha256 == hashlib.sha256(subject).hexdigest()
    predicate = material.predicate
    assert predicate["format"] == "sfra.memory.audit-attestation-predicate.v1"
    assert predicate["repository"] == REPOSITORY
    assert predicate["memory_commit_sha"] == "a" * 40
    assert predicate["catalogue_descriptor_sha256"] == content_digest(subject)
    assert predicate["audit_profile_sha256"] == report["audit_profile_sha256"]
    assert predicate["audit_report_sha256"] == content_digest(
        __import__("sfra_memory.audit_contract", fromlist=["serialize_audit_report"])
        .serialize_audit_report(report)
    )
    assert predicate["phase_coverage"]["completed"] == list(SUPPORTED_AUDIT_PHASES)
    assert predicate["phase_counters"] == report["phase_counters"]
    assert predicate["catalogue_family_root_sha256"] == (
        report["snapshot"]["catalogue_family_root_sha256"]
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("partial", "every supported audit phase"),
        ("commit", "expected repository and exact memory commit"),
        ("descriptor_digest", "descriptor digest"),
        ("family_root", "family root"),
    ],
)
def test_exact_root_material_rejects_partial_or_mismatched_evidence(
    change: str,
    message: str,
) -> None:
    subject, report = _exact_root_fixture()
    expected_commit = "a" * 40
    if change == "partial":
        incomplete = tuple(SUPPORTED_AUDIT_PHASES[:-1])
        profile = AuditProfile(required_phases=incomplete)
        snapshot = AuditSnapshot(**report["snapshot"])
        report = build_audit_report(
            profile,
            snapshot,
            completed_phases=incomplete,
            phase_counts={phase: {"items": 1} for phase in incomplete},
        )
    elif change == "commit":
        expected_commit = "0" * 40
    elif change == "descriptor_digest":
        report["snapshot"]["catalogue_descriptor_sha256"] = "sha256:" + "0" * 64
    elif change == "family_root":
        report["snapshot"]["catalogue_family_root_sha256"]["knowledge_records"] = (
            "sha256:" + "0" * 64
        )

    with pytest.raises(AuditAttestationError, match=message):
        build_exact_root_attestation_material(
            subject,
            audit_report=report,
            expected_repository=REPOSITORY,
            expected_memory_commit_sha=expected_commit,
        )


def test_exact_root_material_rejects_noncanonical_descriptor_bytes() -> None:
    subject, report = _exact_root_fixture()
    with pytest.raises(AuditAttestationError, match="strict canonical UTF-8 JSON"):
        build_exact_root_attestation_material(
            subject + b" ",
            audit_report=report,
            expected_repository=REPOSITORY,
            expected_memory_commit_sha="a" * 40,
        )
