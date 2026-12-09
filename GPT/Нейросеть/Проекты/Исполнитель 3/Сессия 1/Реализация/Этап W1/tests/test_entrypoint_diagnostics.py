from __future__ import annotations

from sfra_web_adapter import entrypoint
from sfra_web_adapter.ephemeral_snapshot import EphemeralSnapshotError
from sfra_web_adapter.event import EventRejection
from sfra_web_adapter.github_api import GitHubAPIError


def test_safe_failure_code_uses_fixed_labels_for_known_exception_classes() -> None:
    assert entrypoint.safe_failure_code(EphemeralSnapshotError("private path")) == (
        "EPHEMERAL_SNAPSHOT_ERROR"
    )
    assert entrypoint.safe_failure_code(GitHubAPIError("private response body")) == (
        "GITHUB_API_ERROR"
    )
    assert entrypoint.safe_failure_code(EventRejection("private webhook details")) == (
        "EVENT_REJECTED"
    )
    assert entrypoint.safe_failure_code(ImportError("private dependency path")) == (
        "DEPENDENCY_IMPORT_ERROR"
    )


def test_safe_failure_code_does_not_return_unrecognized_exception_text() -> None:
    error = RuntimeError("token=secret-value; source excerpt must stay private")
    code = entrypoint.safe_failure_code(error)

    assert code == "UNEXPECTED_RUNTIME_ERROR"
    assert "secret-value" not in code
    assert "source excerpt" not in code


def test_main_prints_only_allowlisted_error_code_not_exception_message(
    monkeypatch, capsys
) -> None:
    secret_like_detail = "token=secret-value; note excerpt: private project details"

    def fail(_environ):
        raise EphemeralSnapshotError(secret_like_detail)

    monkeypatch.setattr(entrypoint, "run_enabled_worker", fail)

    assert entrypoint.main() == 1
    output = capsys.readouterr().out

    assert output.splitlines() == [
        "SFRA_W1_OUTCOME=FAILED",
        "SFRA_W1_ERROR_CODE=EPHEMERAL_SNAPSHOT_ERROR",
    ]
    assert secret_like_detail not in output
    assert "secret-value" not in output
    assert "private project details" not in output


def test_main_reports_worker_returned_failure_without_raw_exception_details(
    monkeypatch, capsys
) -> None:
    class Result:
        outcome = "FAILED"

    monkeypatch.setattr(entrypoint, "run_enabled_worker", lambda _environ: Result())

    assert entrypoint.main() == 1
    assert capsys.readouterr().out.splitlines() == [
        "SFRA_W1_OUTCOME=FAILED",
        "SFRA_W1_ERROR_CODE=WORKER_REPORTED_FAILURE",
    ]



def test_ephemeral_snapshot_stage_codes_are_fixed_and_allowlisted() -> None:
    stage_error = EphemeralSnapshotError(
        "private source path and content",
        diagnostic_code="EPHEMERAL_E1_INDEX_ERROR",
    )
    assert entrypoint.safe_failure_code(stage_error) == "EPHEMERAL_E1_INDEX_ERROR"

    invalid_code = EphemeralSnapshotError(
        "private source path and content",
        diagnostic_code="PRIVATE_PATH:/ГП/secret.md",
    )
    assert entrypoint.safe_failure_code(invalid_code) == "EPHEMERAL_SNAPSHOT_ERROR"
