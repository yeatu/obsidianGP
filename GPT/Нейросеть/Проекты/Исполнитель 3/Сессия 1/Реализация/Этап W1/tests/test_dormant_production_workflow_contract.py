from pathlib import Path
import re


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github").is_dir():
            return parent
    raise AssertionError("repository root with .github directory was not found")


def test_production_worker_workflow_is_dedicated_and_default_off():
    workflow_path = _repo_root() / ".github" / "workflows" / "sfra-w1-issue-worker.yml"
    text = workflow_path.read_text(encoding="utf-8")
    header, jobs = text.split("jobs:", maxsplit=1)

    assert re.search(r"(?m)^on:\\s*\\n  issues:\\s*\\n    types: \\[opened\\]$", header)
    assert "permissions: {}" in header
    assert "types: [opened]" in header
    assert "workflow_dispatch:" not in header
    assert "pull_request:" not in header
    assert "issue_comment:" not in header
    assert "edited" not in header

    assert "group: sfra-w1-issue-${{ github.event.issue.number }}" in header
    assert "cancel-in-progress: false" in header
    assert "vars.SFRA_W1_PRODUCTION_ENABLED == '1'" in jobs
    assert "github.event.issue.user.login == 'yeatu'" in jobs
    assert "startsWith(github.event.issue.title, '[SFRA]')" in jobs

    worker_job = jobs.split("  w1-worker:", maxsplit=1)[1]
    permissions_block = worker_job.split("    steps:", maxsplit=1)[0]
    assert re.search(
        r"(?m)^    permissions:\\s*\\n      contents: read\\s*\\n      issues: write\\s*$",
        permissions_block,
    )
    assert "ref: ${{ github.sha }}" in worker_job
    assert "persist-credentials: false" in worker_job
    assert "SFRA_GITHUB_WORKER_ENABLED: \"1\"" in worker_job
    assert "GITHUB_TOKEN: ${{ github.token }}" in worker_job
    assert "actions/upload-artifact" not in worker_job
    assert "actions/cache" not in worker_job
