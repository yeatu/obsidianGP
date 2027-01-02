from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from sfra_memory.catalogue_trust import CatalogueTrustError
import sfra_memory.catalogue_trust_audit as trust_audit
from sfra_memory import cli


_DIR_FD_EVIDENCE_WRITES_SUPPORTED = all(
    operation in getattr(os, "supports_dir_fd", set())
    for operation in (os.open, os.stat, os.mkdir, os.unlink, os.rmdir)
)


COMMIT_SHA = "a" * 40


def _evidence():
    current = b'{"format":"sfra.memory.catalogue.v2","schema_version":2}'
    report = b'{"completion_status":"complete"}'
    predicate = b'{"attestation_kind":"bootstrap","schema_version":1}'
    return SimpleNamespace(
        subject=SimpleNamespace(
            current_bytes=current,
            memory_commit_sha=COMMIT_SHA,
            catalogue_current_sha256="sha256:" + "1" * 64,
            subject_sha256="2" * 64,
            family_root_sha256={},
        ),
        audit_profile=SimpleNamespace(sha256="sha256:" + "3" * 64),
        audit_report_bytes=report,
        audit_report_sha256="sha256:" + "4" * 64,
        historical_index_audit_sha256="sha256:" + "5" * 64,
        predicate_bytes=predicate,
    )


@pytest.mark.skipif(
    not _DIR_FD_EVIDENCE_WRITES_SUPPORTED,
    reason="secure descriptor-relative evidence writes require POSIX dir_fd support",
)
def test_audit_catalogue_bootstrap_cli_writes_content_free_exact_commit_evidence(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "bootstrap-evidence"
    calls = {}

    class FakePort:
        def __init__(self, repository, token):
            calls["port"] = (repository, token)

    evidence = _evidence()

    def build(port, commit_sha, **kwargs):
        calls["build"] = (port, commit_sha, kwargs)
        return evidence

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        build,
    )

    assert cli.main([
        "audit-catalogue-bootstrap",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", COMMIT_SHA,
        "--evidence-dir", str(output_dir),
        "--max-event-api-gets", "3200",
        "--max-historical-api-gets", "800",
    ]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "VERIFIED"
    assert summary["repository"] == "yeatu/obsidianGP"
    assert summary["memory_commit_sha"] == COMMIT_SHA
    assert summary["signing_performed"] is False
    assert summary["files"] == [
        "audit-report.json",
        "current.json",
        "predicate.json",
    ]
    assert (output_dir / "current.json").read_bytes() == evidence.subject.current_bytes
    assert (output_dir / "audit-report.json").read_bytes() == evidence.audit_report_bytes
    assert (output_dir / "predicate.json").read_bytes() == evidence.predicate_bytes
    assert calls["port"] == ("yeatu/obsidianGP", "synthetic-read-token")
    assert calls["build"][0] is not None
    assert calls["build"][1] == COMMIT_SHA
    assert calls["build"][2] == {
        "repository": "yeatu/obsidianGP",
        "max_event_api_gets": 3200,
        "max_historical_api_gets": 800,
    }


def test_audit_catalogue_bootstrap_cli_rejects_existing_output_before_github_reads(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "already-exists"
    output_dir.mkdir()

    def unexpected(*_args, **_kwargs):
        raise AssertionError("an occupied evidence directory must fail before API reads")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        unexpected,
    )

    assert cli.main([
        "audit-catalogue-bootstrap",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", COMMIT_SHA,
        "--evidence-dir", str(output_dir),
    ]) == 1
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_CATALOGUE_BOOTSTRAP_AUDIT_FAILED"
    assert list(output_dir.iterdir()) == []


def test_audit_catalogue_bootstrap_cli_rejects_symlink_output_directory_before_api_reads(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    target = tmp_path / "target"
    target.mkdir()
    output_dir = tmp_path / "evidence-link"
    output_dir.symlink_to(target, target_is_directory=True)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("a symlink output must fail before API reads")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        unexpected,
    )

    assert cli.main([
        "audit-catalogue-bootstrap",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", COMMIT_SHA,
        "--evidence-dir", str(output_dir),
    ]) == 1
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_CATALOGUE_BOOTSTRAP_AUDIT_FAILED"
    assert list(target.iterdir()) == []


def _successor_evidence():
    parent_current = b'{"format":"sfra.memory.catalogue.v2","schema_version":2,"parent":true}'
    current = b'{"format":"sfra.memory.catalogue.v2","schema_version":2,"parent":false}'
    report = b'{"completion_status":"complete","child":true}'
    predicate = b'{"attestation_kind":"path_copy","schema_version":1}'
    return SimpleNamespace(
        parent_subject=SimpleNamespace(
            current_bytes=parent_current,
            memory_commit_sha="b" * 40,
            catalogue_current_sha256="sha256:" + "1" * 64,
            subject_sha256="1" * 64,
            family_root_sha256={},
        ),
        subject=SimpleNamespace(
            current_bytes=current,
            memory_commit_sha="c" * 40,
            catalogue_current_sha256="sha256:" + "2" * 64,
            subject_sha256="2" * 64,
            family_root_sha256={},
        ),
        family="knowledge_records",
        inserted_digest="sha256:" + "3" * 64,
        audit_profile=SimpleNamespace(sha256="sha256:" + "4" * 64),
        audit_report_bytes=report,
        audit_report_sha256="sha256:" + "5" * 64,
        predicate_bytes=predicate,
        parent_attestation_bundle_sha256="sha256:" + "6" * 64,
        bootstrap_attestation_bundle_sha256="sha256:" + "7" * 64,
        path_copy_proof_sha256="sha256:" + "8" * 64,
        event_ledger_transition_sha256="sha256:" + "9" * 64,
        proof_api_get_attempts=17,
        proof_tree_get_attempts=8,
    )

@pytest.mark.skipif(
    not _DIR_FD_EVIDENCE_WRITES_SUPPORTED,
    reason="secure descriptor-relative evidence writes require POSIX dir_fd support",
)
def test_audit_catalogue_bootstrap_cli_rejects_output_directory_swap_during_file_creation(
    tmp_path,
    monkeypatch,
    capsys,
):
    import os

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "bootstrap-evidence"
    moved_dir = tmp_path / "bootstrap-evidence-moved"
    target = tmp_path / "attacker-target"
    target.mkdir()

    class FakePort:
        def __init__(self, repository, token):
            pass

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        lambda *_args, **_kwargs: _evidence(),
    )

    supported_dir_fd = set(os.supports_dir_fd)
    original_open = os.open
    swapped = False

    def swap_output_after_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        descriptor = original_open(
            path,
            flags,
            mode,
            **({"dir_fd": dir_fd} if dir_fd is not None else {}),
        )
        if (
            not swapped
            and dir_fd is not None
            and os.fspath(path) == "current.json"
            and flags & os.O_CREAT
        ):
            # Swap the public directory after the helper has verified it but
            # immediately before its first descriptor-relative file creation.
            # The open must remain pinned to the original empty directory.
            os.rename(output_dir, moved_dir)
            os.symlink(target, output_dir, target_is_directory=True)
            swapped = True
        return descriptor

    monkeypatch.setattr(cli.os, "open", swap_output_after_open)
    monkeypatch.setattr(
        cli.os,
        "supports_dir_fd",
        supported_dir_fd | {swap_output_after_open},
    )

    assert cli.main([
        "audit-catalogue-bootstrap",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", COMMIT_SHA,
        "--evidence-dir", str(output_dir),
    ]) == 1

    assert swapped is True
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_CATALOGUE_BOOTSTRAP_AUDIT_FAILED"
    assert output_dir.is_symlink()
    assert list(target.iterdir()) == []
    assert moved_dir.is_dir()
    assert list(moved_dir.iterdir()) == []

    output_dir.unlink()
    moved_dir.rmdir()

@pytest.mark.skipif(
    not _DIR_FD_EVIDENCE_WRITES_SUPPORTED,
    reason="secure descriptor-relative evidence writes require POSIX dir_fd support",
)
def test_audit_catalogue_successor_cli_rejects_output_directory_swap_during_file_creation(
    tmp_path,
    monkeypatch,
    capsys,
):
    import os

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "successor-evidence"
    moved_dir = tmp_path / "successor-evidence-moved"
    target = tmp_path / "attacker-target"
    target.mkdir()
    evidence = _successor_evidence()
    policy = SimpleNamespace(repository="yeatu/obsidianGP")

    class FakePort:
        def __init__(self, repository, token):
            pass

    class FakeVerifier:
        def __init__(self, *, token):
            pass

    monkeypatch.setattr(
        cli,
        "_catalogue_trust_policy_from_environment",
        lambda _repo: policy,
    )
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "GhAttestationVerifier", FakeVerifier)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_successor_audit_evidence",
        lambda *_args, **_kwargs: evidence,
    )

    supported_dir_fd = set(os.supports_dir_fd)
    original_open = os.open
    swapped = False

    def swap_output_after_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        descriptor = original_open(
            path,
            flags,
            mode,
            **({"dir_fd": dir_fd} if dir_fd is not None else {}),
        )
        if (
            not swapped
            and dir_fd is not None
            and os.fspath(path) == "parent-current.json"
            and flags & os.O_CREAT
        ):
            os.rename(output_dir, moved_dir)
            os.symlink(target, output_dir, target_is_directory=True)
            swapped = True
        return descriptor

    monkeypatch.setattr(cli.os, "open", swap_output_after_open)
    monkeypatch.setattr(
        cli.os,
        "supports_dir_fd",
        supported_dir_fd | {swap_output_after_open},
    )

    assert cli.main([
        "audit-catalogue-successor",
        "--repository", "yeatu/obsidianGP",
        "--parent-commit-sha", "b" * 40,
        "--commit-sha", "c" * 40,
        "--family", "knowledge_records",
        "--inserted-digest", "sha256:" + "3" * 64,
        "--evidence-dir", str(output_dir),
    ]) == 1

    assert swapped is True
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_CATALOGUE_SUCCESSOR_AUDIT_FAILED"
    assert output_dir.is_symlink()
    assert list(target.iterdir()) == []
    assert moved_dir.is_dir()
    assert list(moved_dir.iterdir()) == []

    output_dir.unlink()
    moved_dir.rmdir()

@pytest.mark.skipif(
    not _DIR_FD_EVIDENCE_WRITES_SUPPORTED,
    reason="secure descriptor-relative evidence writes require POSIX dir_fd support",
)
def test_audit_catalogue_successor_cli_writes_read_only_exact_child_evidence(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "successor-evidence"
    calls = {}
    evidence = _successor_evidence()
    policy = SimpleNamespace(repository="yeatu/obsidianGP")

    class FakePort:
        def __init__(self, repository, token):
            calls["port"] = (repository, token)

    class FakeVerifier:
        def __init__(self, *, token):
            calls["verifier_token"] = token
            calls["verifier"] = self

    def build(port, parent_commit_sha, child_commit_sha, **kwargs):
        calls["build"] = (port, parent_commit_sha, child_commit_sha, kwargs)
        return evidence

    monkeypatch.setattr(cli, "_catalogue_trust_policy_from_environment", lambda _repo: policy)
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "GhAttestationVerifier", FakeVerifier)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_successor_audit_evidence",
        build,
    )

    assert cli.main([
        "audit-catalogue-successor",
        "--repository", "yeatu/obsidianGP",
        "--parent-commit-sha", "b" * 40,
        "--commit-sha", "c" * 40,
        "--family", "knowledge_records",
        "--inserted-digest", "sha256:" + "3" * 64,
        "--evidence-dir", str(output_dir),
        "--max-event-api-gets", "3200",
        "--max-historical-api-gets", "800",
        "--max-proof-api-gets", "600",
        "--max-proof-tree-gets", "240",
        "--max-path-node-reads", "256",
    ]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "VERIFIED"
    assert summary["parent_memory_commit_sha"] == "b" * 40
    assert summary["memory_commit_sha"] == "c" * 40
    assert summary["family"] == "knowledge_records"
    assert summary["inserted_digest"] == "sha256:" + "3" * 64
    assert summary["signing_performed"] is False
    assert summary["proof_api_get_attempts"] == 17
    assert summary["proof_tree_get_attempts"] == 8
    assert summary["files"] == [
        "audit-report.json",
        "current.json",
        "parent-current.json",
        "predicate.json",
    ]
    assert (output_dir / "parent-current.json").read_bytes() == evidence.parent_subject.current_bytes
    assert (output_dir / "current.json").read_bytes() == evidence.subject.current_bytes
    assert (output_dir / "audit-report.json").read_bytes() == evidence.audit_report_bytes
    assert (output_dir / "predicate.json").read_bytes() == evidence.predicate_bytes
    assert calls["port"] == ("yeatu/obsidianGP", "synthetic-read-token")
    assert calls["verifier_token"] == "synthetic-read-token"
    assert calls["build"][1:3] == ("b" * 40, "c" * 40)
    assert calls["build"][3] == {
        "family": "knowledge_records",
        "inserted_digest": "sha256:" + "3" * 64,
        "policy": policy,
        "verifier": calls["verifier"],
        "parent_bundle": None,
        "repository": "yeatu/obsidianGP",
        "max_event_api_gets": 3200,
        "max_historical_api_gets": 800,
        "max_proof_api_gets": 600,
        "max_proof_tree_gets": 240,
        "max_path_node_reads": 256,
    }

def test_audit_catalogue_successor_cli_requires_pinned_policy_before_github_reads(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-read-token")
    output_dir = tmp_path / "should-not-exist"
    calls = []

    def unexpected(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("an unconfigured signer policy must fail before GitHub access")

    monkeypatch.setattr(cli, "_catalogue_trust_policy_from_environment", lambda _repo: None)
    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    monkeypatch.setattr(cli, "GhAttestationVerifier", unexpected)
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_successor_audit_evidence",
        unexpected,
    )

    assert cli.main([
        "audit-catalogue-successor",
        "--repository", "yeatu/obsidianGP",
        "--parent-commit-sha", "b" * 40,
        "--commit-sha", "c" * 40,
        "--family", "knowledge_records",
        "--inserted-digest", "sha256:" + "3" * 64,
        "--evidence-dir", str(output_dir),
    ]) == 1
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_CATALOGUE_SUCCESSOR_AUDIT_FAILED"
    assert calls == []
    assert not output_dir.exists()


def test_catalogue_trust_policy_from_environment_is_fail_closed_when_unconfigured(
    monkeypatch,
):
    for variable in cli._CATALOGUE_TRUST_ENV_FIELDS.values():
        monkeypatch.delenv(variable, raising=False)

    assert cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP") is None


def test_catalogue_trust_policy_from_environment_requires_every_pinned_field(
    monkeypatch,
):
    variables = cli._CATALOGUE_TRUST_ENV_FIELDS
    monkeypatch.setenv(variables["repository_id"], "1366399016")

    with pytest.raises(ValueError, match="every pinned signer field"):
        cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")


def test_catalogue_trust_policy_from_environment_builds_exact_repository_policy(
    monkeypatch,
):
    variables = cli._CATALOGUE_TRUST_ENV_FIELDS
    values = {
        "repository_id": "1366399016",
        "repository_owner_id": "80479754",
        "signer_workflow": "yeatu/obsidianGP/.github/workflows/catalogue-trust.yml@refs/heads/main",
        "signer_digest": "a" * 40,
        "audit_profile_sha256": "sha256:" + "b" * 64,
    }
    for field, value in values.items():
        monkeypatch.setenv(variables[field], value)

    policy = cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")

    assert policy.repository == "yeatu/obsidianGP"
    assert policy.repository_id == values["repository_id"]
    assert policy.repository_owner_id == values["repository_owner_id"]
    assert policy.signer_workflow == values["signer_workflow"]
    assert policy.signer_digest == values["signer_digest"]
    assert policy.audit_profile_sha256 == values["audit_profile_sha256"]

def test_catalogue_trust_policy_from_environment_rejects_invalid_signer_pin(
    monkeypatch,
):
    variables = cli._CATALOGUE_TRUST_ENV_FIELDS
    values = {
        "repository_id": "1366399016",
        "repository_owner_id": "80479754",
        "signer_workflow": (
            "yeatu/obsidianGP/.github/workflows/catalogue-trust.yml@refs/heads/main"
        ),
        "signer_digest": "not-a-full-commit",
        "audit_profile_sha256": "sha256:" + "b" * 64,
    }
    for field, value in values.items():
        monkeypatch.setenv(variables[field], value)

    with pytest.raises(CatalogueTrustError, match="workflow digest must be a full Git SHA"):
        cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")


