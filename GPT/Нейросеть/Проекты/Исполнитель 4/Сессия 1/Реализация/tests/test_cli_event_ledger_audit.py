from __future__ import annotations

from dataclasses import dataclass
import json

import pytest

from sfra_memory import cli
from sfra_memory.audit_contract import MAX_AUDIT_ITEMS_PER_INVOCATION
from sfra_memory.event_ledger import (
    DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    EventLedgerStreamAuditError,
)


PINNED_SHA = "a" * 40


@dataclass(frozen=True)
class FakeAuditResult:
    commit_sha: str
    root_sha256: str
    event_count: int
    page_count: int
    last_event_sha256: str | None
    complete: bool = True
    verified_event_count: int | None = None
    next_cursor: str | None = None
    replayed_page_count: int = 0
    event_record_file_count: int | None = None
    orphan_event_record_count: int | None = None
    catalogue_object_files_verified: int | None = None
    catalogue_object_bytes_verified: int | None = None
    catalogue_object_family_counts: tuple[tuple[str, int], ...] | None = None


class FakePort:
    def __init__(self, repository: str, token: str) -> None:
        assert repository == "yeatu/obsidianGP"
        assert token == "test-read-token"


def install(monkeypatch) -> list[dict]:
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    calls: list[dict] = []

    def run(port, commit_sha, **kwargs):
        calls.append({"port": port, "commit_sha": commit_sha, **kwargs})
        if (
            kwargs.get("resume_cursor") is not None
            and kwargs.get("phase_resume_cursor") is not None
        ):
            raise EventLedgerStreamAuditError(
                "event-page and phase-aware audit cursors cannot be used together"
            )
        scan_catalogue_objects = kwargs.get("scan_catalogue_objects", False)
        return FakeAuditResult(
            commit_sha=commit_sha,
            root_sha256="b" * 64,
            event_count=3,
            page_count=2,
            last_event_sha256="c" * 64,
            catalogue_object_files_verified=2 if scan_catalogue_objects else None,
            catalogue_object_bytes_verified=123 if scan_catalogue_objects else None,
            catalogue_object_family_counts=(
                ("knowledge_records", 1),
                ("interaction_records", 0),
                ("facet_assignments", 0),
                ("computation_artifacts", 1),
            ) if scan_catalogue_objects else None,
        )

    monkeypatch.setattr(cli, "audit_event_ledger_stream", run)
    return calls


def test_candidate_event_audit_cli_uses_exact_commit_and_forwards_scan_flags(monkeypatch, capsys):
    calls = install(monkeypatch)

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--page-size", "32",
        "--max-api-gets", "73",
        "--scan-orphan-event-records",
        "--scan-orphan-payload-chunks",
        "--scan-orphan-taxonomy-snapshots",
        "--scan-orphan-facet-assignment-references",
        "--scan-catalogue-objects",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert output.err == ""
    assert report["commit_sha"] == PINNED_SHA
    assert report["event_count"] == 3
    assert calls[0]["commit_sha"] == PINNED_SHA
    assert calls[0]["page_size"] == 32
    assert calls[0]["max_api_gets"] == 73
    assert calls[0]["scan_orphan_event_records"] is True
    assert calls[0]["scan_orphan_payload_chunks"] is True
    assert calls[0]["scan_orphan_taxonomy_snapshots"] is True
    assert calls[0]["scan_orphan_facet_assignment_references"] is True
    assert calls[0]["scan_catalogue_objects"] is True
    assert report["catalogue_object_files_verified"] == 2
    assert report["catalogue_object_bytes_verified"] == 123
    assert report["catalogue_object_family_counts"] == [
        ["knowledge_records", 1],
        ["interaction_records", 0],
        ["facet_assignments", 0],
        ["computation_artifacts", 1],
    ]


def test_candidate_event_audit_cli_defaults_to_no_optional_tree_scans(monkeypatch, capsys):
    calls = install(monkeypatch)

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert output.err == ""
    assert calls[0]["commit_sha"] == PINNED_SHA
    assert calls[0]["page_size"] == 256
    assert calls[0]["scan_orphan_event_records"] is False
    assert calls[0]["scan_orphan_payload_chunks"] is False
    assert calls[0]["scan_orphan_taxonomy_snapshots"] is False
    assert calls[0]["scan_orphan_facet_assignment_references"] is False
    assert calls[0]["scan_catalogue_objects"] is False
    assert report["catalogue_object_files_verified"] is None
    assert report["catalogue_object_bytes_verified"] is None
    assert report["catalogue_object_family_counts"] is None


def test_candidate_event_audit_cli_rejects_unapproved_repository_before_api(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("GitHub API must not be called for another repository")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    assert cli.main([
        "audit-event-ledger",
        "--repository", "someone/else",
        "--commit-sha", PINNED_SHA,
    ]) == 2
    assert "SFRA_MEMORY_REPOSITORY_REJECTED" in capsys.readouterr().err


def test_candidate_event_audit_cli_requires_an_exact_commit_sha():
    with pytest.raises(SystemExit):
        cli.main([
            "audit-event-ledger",
            "--repository", "yeatu/obsidianGP",
        ])


def test_candidate_event_audit_cli_forwards_resume_cursor_and_work_budgets(monkeypatch, capsys):
    calls = install(monkeypatch)
    cursor = "sfra.memory.audit-cursor.v1:synthetic"

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--resume-cursor", cursor,
        "--max-pages", "3",
        "--max-work-pages", "5",
        "--max-items-per-invocation", "123",
        "--scan-catalogue-objects",
    ]) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert calls[0]["resume_cursor"] == cursor
    assert calls[0]["max_pages"] == 3
    assert calls[0]["max_work_pages"] == 5
    assert calls[0]["max_items_per_invocation"] == 123
    assert calls[0]["scan_catalogue_objects"] is True


def test_candidate_event_audit_cli_uses_default_api_get_ceiling(monkeypatch, capsys):
    calls = install(monkeypatch)
    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 0
    assert calls[0]["max_api_gets"] == DEFAULT_EVENT_LEDGER_AUDIT_API_GETS
    assert capsys.readouterr().err == ""


def test_candidate_event_audit_cli_reports_integrity_failures_without_traceback(
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)

    def fail_closed(*_args, **_kwargs):
        raise EventLedgerStreamAuditError("synthetic integrity failure")

    monkeypatch.setattr(cli, "audit_event_ledger_stream", fail_closed)
    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "SFRA_MEMORY_EVENT_LEDGER_AUDIT_FAILED" in output.err
    assert "synthetic integrity failure" in output.err
    assert "Traceback" not in output.err


def test_candidate_event_audit_cli_forwards_phase_resume_cursor_and_batch_budget(monkeypatch, capsys):
    calls = install(monkeypatch)
    phase_cursor = "sfra.memory.audit-resume-cursor.v1:synthetic"

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--scan-orphan-facet-assignment-references",
        "--phase-resume-cursor", phase_cursor,
        "--max-pages", "4",
        "--max-work-pages", "4",
        "--max-items-per-invocation", "10",
        "--max-phase-items-per-invocation", "1",
    ]) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert calls[0]["phase_resume_cursor"] == phase_cursor
    assert calls[0]["resume_cursor"] is None
    assert calls[0]["max_pages"] == 4
    assert calls[0]["max_work_pages"] == 4
    assert calls[0]["max_items_per_invocation"] == 10
    assert calls[0]["max_phase_items_per_invocation"] == 1
    assert calls[0]["scan_orphan_facet_assignment_references"] is True


def test_candidate_event_audit_cli_keeps_event_and_phase_cursors_mutually_exclusive(
    monkeypatch,
    capsys,
):
    install(monkeypatch)
    event_cursor = "sfra.memory.audit-cursor.v1:legacy"
    phase_cursor = "sfra.memory.audit-resume-cursor.v1:synthetic"

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--resume-cursor", event_cursor,
        "--phase-resume-cursor", phase_cursor,
    ]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "event-page and phase-aware audit cursors cannot be used together" in output.err
    assert "Traceback" not in output.err


def test_candidate_event_audit_cli_forwards_catalogue_object_phase_cursor(monkeypatch, capsys):
    calls = install(monkeypatch)
    phase_cursor = "sfra.memory.audit-resume-cursor.v1:catalogue-object-synthetic"

    assert cli.main([
        "audit-event-ledger",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--scan-catalogue-objects",
        "--phase-resume-cursor", phase_cursor,
        "--max-pages", "1",
        "--max-work-pages", "1",
        "--max-items-per-invocation", "20",
        "--max-phase-items-per-invocation", "1",
    ]) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert calls[0]["scan_catalogue_objects"] is True
    assert calls[0]["phase_resume_cursor"] == phase_cursor
    assert calls[0]["resume_cursor"] is None
    assert calls[0]["max_work_pages"] == 1
    assert calls[0]["max_items_per_invocation"] == 20
    assert calls[0]["max_phase_items_per_invocation"] == 1


def test_candidate_event_audit_cli_help_reports_configured_inventory_default(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["audit-event-ledger", "--help"])

    assert exit_info.value.code == 0
    output = capsys.readouterr()
    assert f"default: {MAX_AUDIT_ITEMS_PER_INVOCATION}" in output.out
    assert f"default: {DEFAULT_EVENT_LEDGER_AUDIT_API_GETS}" in output.out
    assert "maximum: 4096" in output.out
    assert "default: 100000" not in output.out
