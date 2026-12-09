from __future__ import annotations

from pathlib import Path


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github" / "workflows" / "sfra-web-adapter-w1-tests.yml").is_file():
            return parent
    raise AssertionError("repository root with W1 workflow was not found")


def test_live_w1_workflow_is_fixture_only_after_consumed_one_time_probe() -> None:
    workflow = (
        _repo_root() / ".github" / "workflows" / "sfra-web-adapter-w1-tests.yml"
    ).read_text(encoding="utf-8")

    assert "pull_request:" in workflow
    assert "workflow_dispatch:" in workflow
    assert "fixture-tests:" in workflow
    assert "python -m pytest -q" in workflow

    # The one-time Issue #227 worker authorization is consumed. Future issues
    # must not write comments or trigger execution without a new owner decision.
    assert "  issues:" not in workflow
    assert "synthetic-issue-worker:" not in workflow
    assert "issues: write" not in workflow
    assert "GITHUB_TOKEN:" not in workflow
    assert "sfra_web_adapter.runner" not in workflow


def test_synthetic_issue_workflow_asserts_source_and_state_exclusion_for_both_jobs():
    workflow = (
        _repo_root()
        / ".github"
        / "workflows"
        / "sfra-w1-synthetic-issue-probe.yml"
    ).read_text(encoding="utf-8")

    assert workflow.count("name: Assert synthetic checkout excludes production source and state") == 2
    assert workflow.count('test ! -e "ГП"') == 2
    assert workflow.count('test ! -e "sfra-state"') == 2
    assert workflow.count("SYNTHETIC_SOURCE_AND_STATE_EXCLUDED=PASSED") == 2
    assert workflow.count("persist-credentials: false") == 2
