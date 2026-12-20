from __future__ import annotations

import json
from types import SimpleNamespace

from sfra_memory import cli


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
        "sfra_memory.catalogue_trust_audit.build_exact_catalogue_bootstrap_audit_evidence",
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
        "sfra_memory.catalogue_trust_audit.build_exact_catalogue_bootstrap_audit_evidence",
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
        "sfra_memory.catalogue_trust_audit.build_exact_catalogue_bootstrap_audit_evidence",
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
        "sfra_memory.catalogue_trust_audit.build_exact_catalogue_bootstrap_audit_evidence",
        lambda *_args, **_kwargs: _evidence(),
    )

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
        "sfra_memory.catalogue_trust_audit.build_exact_catalogue_successor_audit_evidence",
        lambda *_args, **_kwargs: evidence,
    )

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
