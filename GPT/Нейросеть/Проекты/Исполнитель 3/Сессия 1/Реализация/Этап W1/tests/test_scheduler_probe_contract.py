from pathlib import Path


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github").is_dir():
            return parent
    raise AssertionError("repository root with .github directory was not found")


def test_hosted_scheduler_probe_is_synthetic_and_tests_two_slot_admission():
    path = _repo_root() / ".github" / "workflows" / "sfra-w1-scheduler-probe.yml"
    text = path.read_text(encoding="utf-8")

    assert "workflow_dispatch:" in text
    assert "branches: [main]" in text
    assert ".github/workflows/sfra-w1-scheduler-probe.yml" in text
    assert "permissions: {}" in text
    assert "max-parallel: 5" in text
    assert "group: sfra-w1-scheduler-slot-${{ matrix.slot }}" in text
    assert "cancel-in-progress: false" in text
    assert "queue: max" in text

    assert text.count('issue_number: "990002"') == 3
    assert text.count('issue_number: "990001"') == 1
    assert text.count('issue_number: "990004"') == 1
    assert text.count('slot: "0"') == 4
    assert text.count('slot: "1"') == 1
    assert "sleep 40" in text
    assert "SFRA_W1_SCHEDULER_PROBE|START|" in text
    assert "SFRA_W1_SCHEDULER_PROBE|END|" in text
    assert "RUN_ID: ${{ github.run_id }}" in text
    assert "RUN_ATTEMPT: ${{ github.run_attempt }}" in text
    assert "expected_slot=$((ISSUE_NUMBER % 2))" in text
    assert '${RUN_ID}|${RUN_ATTEMPT}|' in text

    # The workflow must remain a local timing probe, not a hidden worker.
    assert "issues:" not in text
    assert "GITHUB_TOKEN" not in text
    assert "github.token" not in text
    assert "actions/checkout" not in text
    assert "ГП/" not in text
    assert "github-script" not in text
    assert "actions/upload-artifact" not in text
    assert "actions/cache" not in text


def test_effective_w1_gate_and_retention_readback_is_narrow_and_read_only():
    path = _repo_root() / ".github" / "workflows" / "sfra-w1-scheduler-probe.yml"
    text = path.read_text(encoding="utf-8")

    assert "configuration-readback:" in text
    assert "permissions: {}" in text
    assert "vars.SFRA_W1_PRODUCTION_ENABLED" in text
    assert "GITHUB_RETENTION_DAYS" in text
    assert "SFRA_W1_PRODUCTION_ENABLED_VALUE" in text
    assert 'enabled not in {"0", "1"}' in text
    assert "SFRA_W1_PRODUCTION_ENABLED_MISSING_OR_INVALID" in text

    # Only the single non-secret gate and effective runner retention are observed.
    assert text.count("vars.") == 1
    assert "toJSON(vars)" not in text
    assert "secrets." not in text
    assert "github.token" not in text
    assert "GITHUB_TOKEN" not in text
    assert "actions/checkout" not in text
    assert "actions/upload-artifact" not in text
    assert "actions/cache" not in text
    assert "ГП/" not in text
