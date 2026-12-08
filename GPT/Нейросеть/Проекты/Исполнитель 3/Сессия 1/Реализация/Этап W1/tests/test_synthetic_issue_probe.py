from __future__ import annotations

import hashlib
import json

import pytest

from sfra_web_adapter.synthetic_issue_probe import (
    CONTENT_HEADER,
    PROBE_QUERY,
    PROBE_READ_NODE_ID,
    PROBE_READ_CONTENT_HASH,
    SOURCE_PATH,
    SOURCE_TEXT,
    SUMMARY_FIELDS,
    SUMMARY_HEADER,
    SUMMARY_SCHEMA,
    SyntheticProbeError,
    _render_summary,
    _validate_source_content_comment,
    _verified_source_content_comment,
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


def _read_body(payload: dict[str, object] | None = None) -> str:
    value = {
        "protocol_version": "sfra.issue.v1",
        "request_id": "22222222-2222-4222-8222-222222222222",
        "operation": "read_source",
        "payload": {
            "node_id": PROBE_READ_NODE_ID,
            "expected_hash": PROBE_READ_CONTENT_HASH,
            "scope": "node",
            "budget_tokens": 1200,
        },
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



def test_exact_synthetic_read_source_request_is_accepted_and_hash_is_bound():
    event, parsed = validate_probe_event(
        _event(_read_body()),
        event_name="issues",
        action="opened",
    )

    assert event.issue_number == 520
    assert parsed.operation == "read_source"
    assert dict(parsed.payload) == {
        "node_id": PROBE_READ_NODE_ID,
        "expected_hash": PROBE_READ_CONTENT_HASH,
        "scope": "node",
        "budget_tokens": 1200,
    }
    assert parsed.request_body_sha256 == "sha256:" + event.body_sha256


@pytest.mark.parametrize(
    "payload",
    [
        {"node_id": "node_wrong", "expected_hash": PROBE_READ_CONTENT_HASH, "scope": "node", "budget_tokens": 1200},
        {"node_id": PROBE_READ_NODE_ID, "expected_hash": "sha256:" + "0" * 64, "scope": "node", "budget_tokens": 1200},
        {"node_id": PROBE_READ_NODE_ID, "expected_hash": PROBE_READ_CONTENT_HASH, "scope": "document", "budget_tokens": 1200},
        {"node_id": PROBE_READ_NODE_ID, "expected_hash": PROBE_READ_CONTENT_HASH, "scope": "node", "budget_tokens": 1201},
        {"node_id": PROBE_READ_NODE_ID, "expected_hash": PROBE_READ_CONTENT_HASH, "scope": "node", "budget_tokens": 1200, "extra": True},
    ],
)
def test_non_allowlisted_read_source_payload_is_rejected_before_pipeline(payload):
    # V2.2 may reject malformed fields itself, while the probe allowlist rejects
    # otherwise valid but out-of-scope values. Both must fail before retrieval.
    with pytest.raises(SyntheticProbeError):
        validate_probe_event(
            _event(_read_body(payload)),
            event_name="issues",
            action="opened",
        )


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
        "operation": "search_vault",
        "read_source_node_id": None,
        "read_source_expected_hash": None,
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
        "content_projection_items": 1,
        "content_projection_bytes": len(SOURCE_TEXT.encode("utf-8")),
        "source_content_published": True,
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



def _content_comment(
    raw_text: str = SOURCE_TEXT,
    *,
    source_path: str = SOURCE_PATH,
    snapshot_id: str = "synthetic-snapshot-id",
    source_commit_sha: str = "c" * 40,
    author: dict[str, object] | None = None,
    operation: str = "search_vault",
    node_id: str = "synthetic-node-1",
    role: str = "included",
    line_start: int = 1,
    line_end: int | None = None,
) -> dict[str, object]:
    digest = "sha256:" + hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    item = {
        "node_id": node_id,
        "source_path": source_path,
        "heading_path": ["Dragon treaty"],
        "line_start": line_start,
        "line_end": line_end if line_end is not None else max(line_start, line_start + raw_text.count("\n")),
        "content_hash": digest,
        "document_hash": digest,
        "index_generation": 1,
        "role": role,
        "raw_text": raw_text,
    }
    business_status = "complete" if operation == "search_vault" else "ok"
    if operation == "search_vault":
        item["inclusion_reason"] = "retrieval_candidate"
        item["is_required_dependency"] = False
    projection = {
        "schema_version": "sfra.web.content-response.v1",
        "operation": operation,
        "snapshot_id": snapshot_id,
        "source_revision": {"kind": "git_commit", "commit_sha": source_commit_sha},
        "business_status": business_status,
        "content_status": "included",
        "counts": {
            "items": 1,
            "deferred": 0,
            "content_bytes": len(raw_text.encode("utf-8")),
        },
        "items": [item],
    }
    encoded = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fence = chr(96) * 3
    body = (
        "<!-- sfra-web-v1 issue=520 state=COMPLETED -->\n"
        "SFRA transport status v2\n\n"
        + fence + "json\n{\"transport_status\":\"COMPLETED\"}\n" + fence + "\n\n"
        + CONTENT_HEADER + "\n\n" + fence + "json\n" + encoded + "\n" + fence
    )
    return {
        "body": body,
        "user": author or {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
    }


def test_real_w1_content_projection_is_published_only_in_its_snapshot_bound_block():
    comment = _content_comment()
    result = _validate_source_content_comment(
        comment,
        expected_snapshot_id="synthetic-snapshot-id",
        expected_source_commit_sha="c" * 40,
    )
    assert result["items"] == 1
    assert result["content_bytes"] == len(SOURCE_TEXT.encode("utf-8"))
    assert result["target_present"] is True
    assert _verified_source_content_comment(
        [comment],
        expected_snapshot_id="synthetic-snapshot-id",
        expected_source_commit_sha="c" * 40,
    ) == result
    before_projection = comment["body"].split(CONTENT_HEADER, 1)[0]
    assert SOURCE_TEXT not in before_projection



def test_real_w1_read_source_projection_returns_exact_target_node_and_hash():
    comment = _content_comment(
        raw_text="The dragon treaty establishes an archive limit of twelve silver tokens per request.\n"
                 "The training exception allows fourteen tokens during exercise.\n",
        operation="read_source",
        node_id=PROBE_READ_NODE_ID,
        role="target",
        line_start=5,
        line_end=6,
    )
    result = _validate_source_content_comment(
        comment,
        expected_snapshot_id="synthetic-snapshot-id",
        expected_source_commit_sha="c" * 40,
        expected_operation="read_source",
        expected_node_id=PROBE_READ_NODE_ID,
        expected_content_hash=PROBE_READ_CONTENT_HASH,
    )
    assert result["operation"] == "read_source"
    assert result["items"] == 1
    assert result["content_bytes"] == 147
    assert result["node_ids"] == [PROBE_READ_NODE_ID]
    assert result["target_present"] is True
    assert _verified_source_content_comment(
        [comment],
        expected_snapshot_id="synthetic-snapshot-id",
        expected_source_commit_sha="c" * 40,
        expected_operation="read_source",
        expected_node_id=PROBE_READ_NODE_ID,
        expected_content_hash=PROBE_READ_CONTENT_HASH,
    ) == result


@pytest.mark.parametrize(
    "comment, node_id, expected_hash, code",
    [
        (_content_comment(
            raw_text="The dragon treaty establishes an archive limit of twelve silver tokens per request.\nThe training exception allows fourteen tokens during exercise.\n",
            operation="read_source", node_id="wrong-node", role="target", line_start=5, line_end=6,
        ), PROBE_READ_NODE_ID, PROBE_READ_CONTENT_HASH, "content_projection_read_target_mismatch"),
        (_content_comment(
            raw_text="The dragon treaty establishes an archive limit of twelve silver tokens per request.\nThe training exception allows fourteen tokens during exercise.\n",
            operation="read_source", node_id=PROBE_READ_NODE_ID, role="included", line_start=5, line_end=6,
        ), PROBE_READ_NODE_ID, PROBE_READ_CONTENT_HASH, "content_projection_item_provenance_invalid"),
    ],
)
def test_read_source_projection_requires_exact_target_identity_and_role(
    comment, node_id, expected_hash, code
):
    with pytest.raises(SyntheticProbeError, match=code):
        _validate_source_content_comment(
            comment,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
            expected_operation="read_source",
            expected_node_id=node_id,
            expected_content_hash=expected_hash,
        )



def test_read_source_projection_rejects_wrong_hash_and_line_span():
    raw = (
        "The dragon treaty establishes an archive limit of twelve silver tokens per request.\n"
        "The training exception allows fourteen tokens during exercise.\n"
    )
    wrong_hash = _content_comment(
        raw_text=raw + " altered\n",
        operation="read_source",
        node_id=PROBE_READ_NODE_ID,
        role="target",
        line_start=5,
        line_end=7,
    )
    with pytest.raises(SyntheticProbeError, match="content_projection_read_target_mismatch"):
        _validate_source_content_comment(
            wrong_hash,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
            expected_operation="read_source",
            expected_node_id=PROBE_READ_NODE_ID,
            expected_content_hash=PROBE_READ_CONTENT_HASH,
        )

    wrong_span = _content_comment(
        raw_text=raw,
        operation="read_source",
        node_id=PROBE_READ_NODE_ID,
        role="target",
        line_start=4,
        line_end=5,
    )
    with pytest.raises(SyntheticProbeError, match="content_projection_read_span_mismatch"):
        _validate_source_content_comment(
            wrong_span,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
            expected_operation="read_source",
            expected_node_id=PROBE_READ_NODE_ID,
            expected_content_hash=PROBE_READ_CONTENT_HASH,
        )


@pytest.mark.parametrize(
    "comment, snapshot_id, commit_sha, code",
    [
        (_content_comment(snapshot_id="wrong-snapshot"), "synthetic-snapshot-id", "c" * 40,
         "content_projection_snapshot_or_status_mismatch"),
        (_content_comment(source_commit_sha="d" * 40), "synthetic-snapshot-id", "c" * 40,
         "content_projection_snapshot_or_status_mismatch"),
        (_content_comment(source_path="../private.md"), "synthetic-snapshot-id", "c" * 40,
         "content_projection_item_provenance_invalid"),
        (_content_comment(author={"login": "attacker", "id": 1, "type": "User"}),
         "synthetic-snapshot-id", "c" * 40, "content_comment_bot_identity_mismatch"),
        (_content_comment(raw_text="x" * (24 * 1024 + 1)),
         "synthetic-snapshot-id", "c" * 40, "content_projection_item_exceeds_limit"),
    ],
)
def test_content_projection_rejects_snapshot_path_author_and_budget_mismatch(
    comment, snapshot_id, commit_sha, code
):
    with pytest.raises(SyntheticProbeError, match=code):
        _validate_source_content_comment(
            comment,
            expected_snapshot_id=snapshot_id,
            expected_source_commit_sha=commit_sha,
        )


def test_content_projection_rejects_tampered_source_hash_and_duplicate_node_ids():
    comment = _content_comment()
    marker = "\n\n" + CONTENT_HEADER + "\n\n" + chr(96) * 3 + "json\n"
    before, after = comment["body"].split(marker, 1)
    encoded, _ = after.split("\n" + chr(96) * 3, 1)
    projection = json.loads(encoded)
    projection["items"][0]["content_hash"] = "sha256:" + "0" * 64
    tampered = dict(comment, body=before + marker + json.dumps(projection) + "\n" + chr(96) * 3)
    with pytest.raises(SyntheticProbeError, match="content_projection_item_provenance_invalid"):
        _validate_source_content_comment(
            tampered,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
        )

    projection = json.loads(encoded)
    projection["items"].append(dict(projection["items"][0]))
    projection["counts"]["items"] = 2
    projection["counts"]["content_bytes"] *= 2
    duplicated = dict(comment, body=before + marker + json.dumps(projection) + "\n" + chr(96) * 3)
    with pytest.raises(SyntheticProbeError, match="content_projection_item_provenance_invalid"):
        _validate_source_content_comment(
            duplicated,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
        )


def test_content_projection_rejects_text_outside_the_bounded_block():
    comment = _content_comment()
    altered = dict(comment, body=comment["body"] + "\nextra unverified text")
    with pytest.raises(SyntheticProbeError, match="content_projection_trailing_text"):
        _validate_source_content_comment(
            altered,
            expected_snapshot_id="synthetic-snapshot-id",
            expected_source_commit_sha="c" * 40,
        )
