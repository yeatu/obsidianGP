import json

from sfra_memory import cli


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