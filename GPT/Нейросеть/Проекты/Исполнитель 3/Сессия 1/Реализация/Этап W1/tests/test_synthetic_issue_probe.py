from __future__ import annotations

import json

import pytest

from sfra_web_adapter.synthetic_issue_probe import (
    PROBE_QUERY,
    SUMMARY_FIELDS,
    SUMMARY_HEADER,
    SUMMARY_SCHEMA,
    SyntheticProbeError,
    _render_summary,
    _verified_summary_comment,
    validate_probe_event,
)


def _event(body: str, *, title: str = "[SFRA] [SYNTHETIC-TEST] round-trip", action: str = "opened"):
    return {
        "action": action,
        "repository": {"full_name": "yeatu/obsidianGP"},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": 520,
            "title": title,
            "body": body,
            "user": {"login": "yeatu"},
        },
    }


def _body(payload: dict[str, object] | None = None) -> str:
    value = {
        "protocol_version": "sfra.issue.v1",
        "request_id": "11111111-1111-4111-8111-111111111111",
        "operation": "search_vault",
        "payload": {"query": PROBE_QUERY, "budget_tokens": 1200},
    }
    if payload is not None:
        value["payload"] = payload
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def test_exact_synthetic_issue_request_is_accepted_and_body_hash_is_bound():
    event, parsed = validate_probe_event(
        _event(_body()),
        event_name="issues",
        action="opened",
    )

    assert event.issue_number == 520
    assert event.body_sha256
    assert parsed.request_id == "11111111-1111-4111-8111-111111111111"
    assert parsed.operation == "search_vault"
    assert dict(parsed.payload) == {"query": PROBE_QUERY, "budget_tokens": 1200}
    assert parsed.request_body_sha256 == "sha256:" + event.body_sha256


@pytest.mark.parametrize(
    "body",
    [
        _body({"query": "another query", "budget_tokens": 1200}),
        _body({"query": PROBE_QUERY, "budget_tokens": 1201}),
        _body({"query": PROBE_QUERY, "budget_tokens": 1200, "zones": ["private"]}),
        '{"protocol_version":"sfra.issue.v2","request_id":"11111111-1111-4111-8111-111111111111","operation":"search_vault","payload":{"query":"dragon treaty","budget_tokens":1200}}',
        '{"protocol_version":"sfra.issue.v1","request_id":"11111111-1111-4111-8111-111111111111","operation":"search_vault","payload":{"query":"dragon treaty","budget_tokens":1200},"extra":true}',
    ],
)
def test_non_allowlisted_payload_is_rejected_before_pipeline(body: str):
    with pytest.raises(SyntheticProbeError):
        validate_probe_event(
            _event(body),
            event_name="issues",
            action="opened",
        )


def test_wrong_event_action_or_title_is_rejected():
    with pytest.raises(Exception):
        validate_probe_event(
            _event(_body(), action="edited"),
            event_name="issues",
            action="edited",
        )
    with pytest.raises(SyntheticProbeError, match="invalid_probe_title"):
        validate_probe_event(
            _event(_body(), title="[SFRA] ordinary request"),
            event_name="issues",
            action="opened",
        )


def _report() -> dict[str, object]:
    return {
        "schema_version": SUMMARY_SCHEMA,
        "status": "SUCCESS",
        "issue_number": 520,
        "request_id": "11111111-1111-4111-8111-111111111111",
        "request_body_sha256": "sha256:" + "a" * 64,
        "worker_commit_sha": "b" * 40,
        "workflow_run_id": "123456",
        "synthetic_source_commit_sha": "c" * 40,
        "synthetic_snapshot_id": "sha256:" + "d" * 64,
        "synthetic_fixture_sha256": "sha256:" + "e" * 64,
        "e2_candidate_count": 1,
        "b1_included_count": 1,
        "target_included": True,
        "e1_provenance_verified": True,
        "production_data_accessed": False,
    }


def test_success_comment_contains_only_allowlisted_aggregate_metadata():
    report = _report()
    assert set(report) == SUMMARY_FIELDS
    comment = _render_summary(report)

    assert comment.startswith(SUMMARY_HEADER)
    assert "dragon treaty" not in comment
    assert "The dragon treaty establishes" not in comment
    assert "synthetic/dragon-treaty.md" not in comment
    assert len(comment.encode("utf-8")) <= 8 * 1024


def test_summary_readback_requires_exact_github_actions_bot_identity():
    report = _report()
    comment = _render_summary(report)

    assert _verified_summary_comment(
        [{"body": comment, "user": {
            "login": "github-actions[bot]", "id": 41898282, "type": "Bot"
        }}],
        comment,
    )
    assert not _verified_summary_comment(
        [{"body": comment, "user": {
            "login": "github-actions[bot]", "id": 41898282, "type": "User"
        }}],
        comment,
    )
    assert not _verified_summary_comment(
        [{"body": comment, "user": {
            "login": "attacker", "id": 1, "type": "User"
        }}],
        comment,
    )
