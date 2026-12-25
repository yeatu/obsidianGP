from pathlib import Path


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github").is_dir():
            return parent
    raise AssertionError("repository root with .github directory was not found")





def _w1_adapter_source_root():
    return (
        _repo_root()
        / "GPT"
        / "Нейросеть"
        / "Проекты"
        / "Исполнитель 3"
        / "Сессия 1"
        / "Реализация"
        / "Этап W1"
        / "src"
        / "sfra_web_adapter"
    )




def test_w1_production_and_pilot_actions_are_pinned_to_verified_commits():
    worker = (
        _repo_root() / ".github" / "workflows" / "sfra-w1-issue-worker.yml"
    ).read_text(encoding="utf-8")
    pilot = (
        _repo_root() / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")

    verified_actions = {
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        "actions/github-script@ed597411d8f924073f98dfc5c65a23a2325f34cd",
    }
    worker_uses = {
        line.strip().removeprefix("uses: ").split(" #", 1)[0]
        for line in worker.splitlines()
        if line.strip().startswith("uses:")
    }
    pilot_uses = {
        line.strip().removeprefix("uses: ").split(" #", 1)[0]
        for line in pilot.splitlines()
        if line.strip().startswith("uses:")
    }

    assert worker_uses == {
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
    }
    assert pilot_uses == verified_actions
    assert all(len(value.rsplit("@", 1)[1]) == 40 for value in worker_uses | pilot_uses)


def test_production_worker_workflow_is_dedicated_and_default_off():
    workflow_path = _repo_root() / ".github" / "workflows" / "sfra-w1-issue-worker.yml"
    text = workflow_path.read_text(encoding="utf-8")
    header, jobs = text.split("\njobs:\n", maxsplit=1)

    assert "on:\n  issues:\n    types: [opened]\n" in header
    assert "permissions: {}" in header
    assert "workflow_dispatch:" not in header
    assert "pull_request:" not in header
    assert "issue_comment:" not in header
    assert "edited" not in header

    assert "group: sfra-w1-issue-${{ github.event.issue.number }}" in header
    assert "cancel-in-progress: false" in header
    assert "queue: max" in header

    admission_job = jobs.split("  admission:", maxsplit=1)[1].split("  w1-worker:", maxsplit=1)[0]
    assert "permissions: {}" in admission_job
    assert "timeout-minutes: 2" in admission_job
    assert "slot: ${{ steps.select-slot.outputs.slot }}" in admission_job
    assert "slot = int(issue_number_text) % 2" in admission_job
    assert "GITHUB_TOKEN" not in admission_job
    assert "actions/checkout" not in admission_job

    assert "vars.SFRA_W1_PRODUCTION_ENABLED == '1'" in jobs
    assert "github.repository == 'yeatu/obsidianGP'" in jobs
    assert "github.ref == 'refs/heads/main'" in jobs
    assert "github.event.issue.user.login == 'yeatu'" in jobs
    assert "startsWith(github.event.issue.title, '[SFRA]')" in jobs
    assert "timeout-minutes: 20" in jobs

    worker_job = jobs.split("  w1-worker:", maxsplit=1)[1]
    assert "needs: admission" in worker_job
    assert "needs.admission.result == 'success'" in worker_job
    assert "group: sfra-w1-worker-slot-${{ needs.admission.outputs.slot }}" in worker_job
    assert "queue: max" in worker_job
    permissions_block = worker_job.split("    steps:", maxsplit=1)[0]
    assert "    permissions:\n      contents: read\n      issues: write\n" in permissions_block
    assert "contents: write" not in permissions_block
    assert "actions: write" not in permissions_block

    assert "ref: ${{ github.sha }}" in worker_job
    assert "persist-credentials: false" in worker_job
    assert "sparse-checkout: |" in worker_job
    assert "            ГП/" in worker_job
    assert "Этап W1/" in worker_job
    assert 'SFRA_GITHUB_WORKER_ENABLED: "1"' in worker_job
    assert "GITHUB_TOKEN: ${{ github.token }}" in worker_job
    assert "actions/upload-artifact" not in worker_job
    assert "actions/cache" not in worker_job


def test_only_the_dedicated_worker_workflow_invokes_the_production_entrypoint():
    workflow_dir = _repo_root() / ".github" / "workflows"
    callers = sorted(
        path.name
        for path in workflow_dir.glob("*.yml")
        if "python -m sfra_web_adapter.entrypoint" in path.read_text(encoding="utf-8")
    )

    # The production entrypoint must never be reachable from a fixture,
    # pull-request, or manually dispatched test workflow.
    assert callers == ["sfra-w1-issue-worker.yml"]



def test_worker_checkout_pins_event_sha_and_excludes_persisted_state():
    workflow = (
        _repo_root()
        / ".github"
        / "workflows"
        / "sfra-w1-issue-worker.yml"
    ).read_text(encoding="utf-8")
    worker_job = workflow.split("  w1-worker:", maxsplit=1)[1]

    assert "name: Assert exact event checkout and production-state exclusion" in worker_job
    assert 'EXPECTED_SHA: ${{ github.sha }}' in worker_job
    assert 'test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"' in worker_job
    assert 'test -d "ГП"' in worker_job
    assert 'test ! -e "sfra-state"' in worker_job
    assert "git -c core.quotePath=false sparse-checkout list" in worker_job
    assert 'grep -Fxq "ГП"' in worker_job
    assert "W1_SOURCE_SHA_AND_STATE_GUARDS=PASSED" in worker_job


def test_manual_source_pilot_checkout_is_anchored_to_exact_vault_scope():
    workflow = (
        _repo_root() / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")
    source_checkout = workflow.index(
        "- name: Check out canonical source at the exact source SHA"
    )
    verify_checkout = workflow.index(
        "- name: Verify pinned code and source checkouts",
        source_checkout,
    )
    source_step = workflow[source_checkout:verify_checkout]
    verify_step = workflow[verify_checkout:workflow.index(
        "- name: Run real-materials pilot", verify_checkout
    )]

    assert "sparse-checkout: |\n            /ГП/" in source_step
    assert "sparse-checkout-cone-mode: false" in source_step
    assert 'source_sparse_paths="$(git -C source-checkout sparse-checkout list)"' in verify_step
    assert 'test "$source_sparse_paths" = "/ГП/"' in verify_step
    assert (
        "find source-checkout -mindepth 1 -maxdepth 1 ! -name .git ! -name ГП -print -quit"
        in verify_step
    )
    assert 'test -z "$unexpected_source_entries"' in verify_step
    assert 'test ! -e "source-checkout/sfra-state"' in verify_step

def test_synthetic_issue_probe_title_is_excluded_from_production_worker():
    workflow = (
        _repo_root() / ".github" / "workflows" / "sfra-w1-issue-worker.yml"
    ).read_text(encoding="utf-8")
    header, jobs = workflow.split("\njobs:\n", maxsplit=1)
    admission_job = jobs.split("  admission:", maxsplit=1)[1].split(
        "  w1-worker:", maxsplit=1
    )[0]
    worker_job = jobs.split("  w1-worker:", maxsplit=1)[1]

    synthetic_workflow = (
        _repo_root()
        / ".github"
        / "workflows"
        / "sfra-w1-synthetic-issue-probe.yml"
    ).read_text(encoding="utf-8")
    synthetic_job = synthetic_workflow.split(
        "  synthetic-issue:", maxsplit=1
    )[1]
    synthetic_prefix = (
        "startsWith(github.event.issue.title, '[SFRA] [SYNTHETIC-TEST]')"
    )
    exclusion = "!" + synthetic_prefix
    synthetic_title_prefix = synthetic_prefix.split("'", maxsplit=2)[1]
    adapter_root = _w1_adapter_source_root()
    event_parser = (adapter_root / "event.py").read_text(encoding="utf-8")
    synthetic_probe = (adapter_root / "synthetic_issue_probe.py").read_text(encoding="utf-8")
    assert synthetic_prefix in synthetic_job
    assert (
        f'SYNTHETIC_TEST_TITLE_PREFIX = "{synthetic_title_prefix}"'
        in event_parser
    )
    assert f'PROBE_TITLE_PREFIX = "{synthetic_title_prefix}"' in synthetic_probe
    assert header.count("  issues:\n    types: [opened]") == 1
    assert exclusion in admission_job
    assert exclusion in worker_job
    assert admission_job.index(exclusion) < admission_job.index(
        "startsWith(github.event.issue.title, '[SFRA]')"
    )
    assert worker_job.index(exclusion) < worker_job.index(
        "startsWith(github.event.issue.title, '[SFRA]')"
    )
    assert "vars.SFRA_W1_PRODUCTION_ENABLED == '1'" in admission_job
    assert "vars.SFRA_W1_PRODUCTION_ENABLED == '1'" in worker_job

def test_synthetic_probe_parser_is_confined_to_explicit_probe_handler_path():
    root = _w1_adapter_source_root()
    production_worker = (root / "github_worker.py").read_text(encoding="utf-8")
    handler = (root / "handler.py").read_text(encoding="utf-8")
    synthetic_probe = (root / "synthetic_issue_probe.py").read_text(encoding="utf-8")

    assert "parse_synthetic_probe_issue_event" not in production_worker
    assert "prepare_synthetic_probe_opened_event" not in production_worker
    assert "prepare_opened_event(" in production_worker
    assert "prepare_synthetic_probe_opened_event" in handler
    assert "synthetic_probe=False" in handler
    assert "synthetic_probe=True" in handler
    assert "prepare_synthetic_probe_opened_event(" in synthetic_probe
    assert "prepared=prepared" in synthetic_probe
