import json

import pytest

from sfra_memory import cli
from sfra_memory.catalogue_trust import CatalogueTrustError


def test_audit_cli_checks_repository_and_prints_json_report(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    observed = {}

    class FakePort:
        def __init__(self, repository, token):
            observed["repository"] = repository
            observed["token"] = token

    class FakeAuditor:
        def __init__(self, port):
            observed["port"] = port

        def audit(self, commit_sha=None):
            observed["commit_sha"] = commit_sha
            return {
                "format": "sfra.memory.audit-report.v1",
                "commit_sha": commit_sha or "1" * 40,
                "generation": 0,
                "events_verified": 0,
            }

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryAuditor", FakeAuditor)
    assert cli.main([
        "audit",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", "2" * 40,
    ]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["commit_sha"] == "2" * 40
    assert observed["repository"] == "yeatu/obsidianGP"
    assert observed["token"] == "test-read-token"
    assert observed["commit_sha"] == "2" * 40
    assert captured.err == ""


def test_audit_cli_rejects_any_other_repository_before_opening_api(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    def unexpected(*_args, **_kwargs):
        raise AssertionError("GitHub API must not be called for another repository")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    assert cli.main(["audit", "--repository", "someone/else"]) == 2
    assert "SFRA_MEMORY_REPOSITORY_REJECTED" in capsys.readouterr().err


def test_audit_cli_reports_read_or_integrity_failures_separately(monkeypatch, capsys):
    from sfra_memory.auditor import MemoryAuditError

    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")

    class FakePort:
        def __init__(self, *_args):
            pass

    class BrokenAuditor:
        def __init__(self, _port):
            pass

        def audit(self, _commit_sha=None):
            raise MemoryAuditError("safe generic test failure")

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryAuditor", BrokenAuditor)
    assert cli.main(["audit", "--repository", "yeatu/obsidianGP"]) == 1
    assert "SFRA_MEMORY_AUDIT_FAILED" in capsys.readouterr().err

def test_catalogue_trust_environment_is_disabled_when_no_fields_are_set(monkeypatch):
    for variable in cli._CATALOGUE_TRUST_ENV_FIELDS.values():
        monkeypatch.delenv(variable, raising=False)

    assert cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP") is None



def test_catalogue_trust_environment_requires_all_pinned_fields(monkeypatch):
    monkeypatch.setenv(
        "SFRA_CATALOGUE_TRUST_REPOSITORY_ID",
        "1366399016",
    )

    with pytest.raises(ValueError, match="every pinned signer field"):
        cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")



def test_catalogue_trust_environment_builds_exact_repository_policy(monkeypatch):
    expected = {
        "SFRA_CATALOGUE_TRUST_REPOSITORY_ID": "1366399016",
        "SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID": "80479754",
        "SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW": (
            "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml"
        ),
        "SFRA_CATALOGUE_TRUST_SIGNER_DIGEST": "a" * 40,
        "SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256": "sha256:" + "b" * 64,
    }
    for variable, value in expected.items():
        monkeypatch.setenv(variable, value)

    policy = cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")

    assert policy.repository == "yeatu/obsidianGP"
    assert policy.repository_id == expected["SFRA_CATALOGUE_TRUST_REPOSITORY_ID"]
    assert policy.repository_owner_id == expected["SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID"]
    assert policy.signer_workflow == expected["SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW"]
    assert policy.signer_digest == expected["SFRA_CATALOGUE_TRUST_SIGNER_DIGEST"]
    assert policy.audit_profile_sha256 == expected["SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256"]



def test_catalogue_trust_environment_rejects_an_invalid_signer_pin(monkeypatch):
    expected = {
        "SFRA_CATALOGUE_TRUST_REPOSITORY_ID": "1366399016",
        "SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID": "80479754",
        "SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW": (
            "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml"
        ),
        "SFRA_CATALOGUE_TRUST_SIGNER_DIGEST": "not-a-full-commit",
        "SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256": "sha256:" + "b" * 64,
    }
    for variable, value in expected.items():
        monkeypatch.setenv(variable, value)

    with pytest.raises(CatalogueTrustError, match="workflow digest"):
        cli._catalogue_trust_policy_from_environment("yeatu/obsidianGP")



def test_consume_passes_pinned_catalogue_policy_to_store_before_write(
    monkeypatch,
    capsys,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setenv("GITHUB_TOKEN", "test-write-token")
    expected = {
        "SFRA_CATALOGUE_TRUST_REPOSITORY_ID": "1366399016",
        "SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID": "80479754",
        "SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW": (
            "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml"
        ),
        "SFRA_CATALOGUE_TRUST_SIGNER_DIGEST": "a" * 40,
        "SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256": "sha256:" + "b" * 64,
    }
    for variable, value in expected.items():
        monkeypatch.setenv(variable, value)

    observed = {}

    class FakePort:
        def __init__(self, repository, token, **kwargs):
            observed["port"] = (repository, token, kwargs)

    class FakeStore:
        def __init__(self, port):
            observed["store_port"] = port

    def fake_process(*args, **kwargs):
        observed["write"] = (args, kwargs)
        return SimpleNamespace(
            branch="sfra-memory",
            commit_sha="c" * 40,
            logical_id="synthetic-record",
            object_sha256="sha256:" + "d" * 64,
            event_id="synthetic-event",
            sequence=1,
            idempotent_replay=False,
        )

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryStore", FakeStore)
    monkeypatch.setattr(cli, "process_write_request", fake_process)

    assert cli.main([
        "consume",
        "--request-file", "request.json",
        "--inbox-root", "/tmp/sfra-inbox",
        "--repository", "yeatu/obsidianGP",
        "--authenticated-actor", "synthetic-actor",
    ]) == 0

    repository, token, kwargs = observed["port"]
    assert (repository, token) == ("yeatu/obsidianGP", "test-write-token")
    policy = kwargs["catalogue_trust_policy"]
    assert policy.repository_id == expected["SFRA_CATALOGUE_TRUST_REPOSITORY_ID"]
    assert policy.repository_owner_id == expected["SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID"]
    assert policy.signer_workflow == expected["SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW"]
    assert policy.signer_digest == expected["SFRA_CATALOGUE_TRUST_SIGNER_DIGEST"]
    assert policy.audit_profile_sha256 == expected["SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256"]
    assert observed["store_port"] is not None
    assert observed["write"][1]["store"] is observed["store_port"]
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "STORED"
    assert result["commit_sha"] == "c" * 40


def test_consume_rejects_partial_catalogue_trust_policy_before_port_creation(
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-write-token")
    monkeypatch.setenv("SFRA_CATALOGUE_TRUST_REPOSITORY_ID", "1366399016")
    for variable in cli._CATALOGUE_TRUST_ENV_FIELDS.values():
        if variable != "SFRA_CATALOGUE_TRUST_REPOSITORY_ID":
            monkeypatch.delenv(variable, raising=False)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("partial signer policy must fail before creating GitData")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    assert cli.main([
        "consume",
        "--request-file", "request.json",
        "--inbox-root", "/tmp/sfra-inbox",
        "--repository", "yeatu/obsidianGP",
        "--authenticated-actor", "synthetic-actor",
    ]) == 1
    assert capsys.readouterr().err.strip() == "SFRA_MEMORY_WRITE_FAILED"
