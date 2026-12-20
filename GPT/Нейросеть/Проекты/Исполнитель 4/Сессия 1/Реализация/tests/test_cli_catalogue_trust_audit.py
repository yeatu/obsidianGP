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
