from __future__ import annotations

import hashlib
import json
import pytest

from sfra_issue_core import TransportStatusV3
from sfra_web_adapter import handle_opened_event

BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}

REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
SNAPSHOT_ID = "sha256:" + "b" * 64


def payload(body=None):
    if body is None:
        body = json.dumps({
            "protocol_version": "sfra.issue.v1",
            "request_id": REQUEST_ID,
            "operation": "search_vault",
            "payload": {"query": "fixture"},
        }, separators=(",", ":"))
    return {"repository": {"full_name": "yeatu/obsidianGP"},
            "sender": {"login": "yeatu"},
            "issue": {"number": 21, "title": "[SFRA] synthetic", "body": body,
                      "user": {"login": "yeatu"}}}


def v2_payload():
    body = json.dumps({
        "protocol_version": "sfra.issue.v2",
        "snapshot_schema_version": 2,
        "snapshot_id": SNAPSHOT_ID,
        "request_id": REQUEST_ID,
        "operation": "search_vault",
        "payload": {"query": "fixture"},
    }, separators=(",", ":"))
    return payload(body)


def v3_status(
    body,
    *,
    state="COMPLETED",
    issue_number=21,
    request_id=REQUEST_ID,
    operation="search_vault",
    snapshot_id=SNAPSHOT_ID,
    snapshot_schema_version=2,
    status_schema_version=3,
    extra_fields=None,
):
    result = {
        "operation": operation,
        "business_status": "complete",
        "scope": None,
        "counts": {"candidates": 1},
        "diagnostic_codes": [],
    } if state == "COMPLETED" else None
    mapping = {
        "status_schema_version": status_schema_version,
        "issue_number": issue_number,
        "request_id": request_id,
        "operation": operation,
        "transport_status": state,
        "request_body_sha256": "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "worker_commit_sha": "a" * 40,
        "snapshot_schema_version": snapshot_schema_version,
        "snapshot_id": snapshot_id,
        "error_code": None if state == "COMPLETED" else (
            "snapshot_mismatch" if state == "REJECTED" else "application_service_failed"
        ),
        "result": result,
    }
    if extra_fields:
        mapping.update(extra_fields)
    return MappingStatus(mapping)


class MappingStatus:
    def __init__(self, mapping):
        self.mapping = mapping

    def to_mapping(self):
        return dict(self.mapping)


class FixedWorker:
    def __init__(self, status):
        self.status = status
        self.calls = 0

    def run(self, issue_number, *, snapshot, worker_commit_sha):
        self.calls += 1
        return self.status

class Comments:
    def __init__(self):
        self.items = []
    def list_comments(self, issue_number):
        return list(self.items)
    def create_comment(self, issue_number, body):
        self.items.append({"body": body, "user": BOT})

class Status:
    def __init__(self, digest, state="COMPLETED"):
        self.digest = digest
        self.state = state
    def to_mapping(self):
        return {
            "status_schema_version": 2, "issue_number": 21,
            "request_id": "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14",
            "operation": "search_vault", "transport_status": self.state,
            "request_body_sha256": "sha256:" + self.digest, "worker_commit_sha": "a" * 40,
            "error_code": None if self.state == "COMPLETED" else "application_service_failed",
            "result": {"operation": "search_vault", "business_status": "complete",
                       "scope": None, "counts": {"candidates": 1}, "diagnostic_codes": []}
                     if self.state == "COMPLETED" else None,
        }

class Worker:
    def __init__(self):
        self.calls = 0
    def run(self, issue_number, *, snapshot, worker_commit_sha):
        self.calls += 1
        import hashlib
        digest = hashlib.sha256(payload()["issue"]["body"].encode()).hexdigest()
        return Status(digest)

def test_handler_runs_once_persists_allowlisted_result_and_skips_duplicate():
    comments, worker = Comments(), Worker()
    result = handle_opened_event(payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40)
    assert result == "COMPLETED"
    assert worker.calls == 1
    rendered = comments.items[-1]["body"]
    assert "SFRA transport status v2" in rendered
    assert '"candidates":1' in rendered
    legacy_status = Status(hashlib.sha256(payload()["issue"]["body"].encode()).hexdigest()).to_mapping()
    expected = "\\n".join([
        rendered.split("\\n", 1)[0],
        "SFRA transport status v2",
        "",
        chr(96) * 3 + "json",
        json.dumps(legacy_status, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        chr(96) * 3,
    ])
    assert rendered == expected
    assert handle_opened_event(payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40) == "already_completed"
    assert worker.calls == 1

def test_handler_rejects_changed_body_before_worker():
    comments, worker = Comments(), Worker()
    handle_opened_event(payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40)
    changed = payload('{"protocol_version":"sfra.issue.v1","changed":true}')
    assert handle_opened_event(changed, event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40) == "request_body_changed"
    assert worker.calls == 1

def test_handler_ignores_human_forged_completed_marker():
    comments, worker = Comments(), Worker()
    import hashlib
    body = payload()["issue"]["body"].encode()
    digest = hashlib.sha256(body).hexdigest()
    forged = f"<!-- sfra-web-v1 issue=21 body_sha256={digest} state=COMPLETED -->"
    comments.items.append({"body": forged, "user": {"login": "attacker"}})
    assert handle_opened_event(payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40) == "COMPLETED"
    assert worker.calls == 1

def test_status_store_ignores_human_forged_first_seen_marker():
    from sfra_web_adapter.ports import GitHubCommentStatusStore
    class Client:
        def __init__(self):
            self.comments = [{"body": "<!-- sfra-web-v1 issue=21 body_sha256=" + "a" * 64 + " state=COMPLETED -->",
                              "user": {"login": "attacker"}}]
            self.created = []
        def list_comments(self, issue_number):
            return self.comments
        def create_comment(self, issue_number, body):
            self.created.append(body)
    client = Client()
    store = GitHubCommentStatusStore(client)
    digest = "sha256:" + "b" * 64
    assert store.bind_request_body_sha256(21, digest) == digest
    assert len(client.created) == 1
    assert "state=STARTED" in client.created[0]

def test_github_status_store_accepts_typed_v3_status_without_downgrade():
    from sfra_web_adapter.ports import GitHubCommentStatusStore

    body = payload()["issue"]["body"]
    status = TransportStatusV3(
        status_schema_version=3,
        issue_number=21,
        request_id=REQUEST_ID,
        operation="search_vault",
        transport_status="FAILED",
        request_body_sha256="sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest(),
        worker_commit_sha="a" * 40,
        snapshot_schema_version=2,
        snapshot_id=SNAPSHOT_ID,
        error_code="application_service_failed",
        result=None,
    )
    store = GitHubCommentStatusStore(Comments())

    store.put_status(status)

    assert store.get_status(21) is status


def test_handler_renders_only_allowlisted_canonical_gold_evidence_in_issue_comment():
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    comments, worker = Comments(), Worker()
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    assert case is not None
    projection = corpus.evidence(case)
    assert projection["case_id"] == "gq-004-exception-pair"
    handle_opened_event(payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
        response_projection=lambda operation: projection)
    rendered = comments.items[-1]["body"]
    assert "SFRA synthetic evidence v1" in rendered
    assert "Обычный предел составляет 12 контейнеров" in rendered
    assert "Исключение для учений разрешает 14 контейнеров" in rendered
    assert "synthetic/policies/limits.md" in rendered
    assert "gq-004-exception-pair" in rendered
    assert "915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068" in rendered

def test_handler_rejects_non_synthetic_projection_provenance():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    bad = corpus.evidence(case)
    bad["evidence"][0]["source_path"] = "/private/vault.md"
    with pytest.raises(ValueError, match="provenance is not synthetic"):
        _safe_synthetic_projection(bad, "search_vault")


def test_handler_rejects_projection_with_unapproved_corpus_digest():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    bad = corpus.evidence(case)
    bad["corpus_sha256"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="corpus identity mismatch"):
        _safe_synthetic_projection(bad, "search_vault")

def test_handler_rejects_evidence_bound_to_a_different_operation():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    projection = corpus.evidence(case, operation="search_vault")
    with pytest.raises(ValueError, match="corpus identity mismatch"):
        _safe_synthetic_projection(projection, "read_source")


def test_handler_rejects_unapproved_projection_fields():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    projection = corpus.evidence(case)
    projection["raw_request"] = "must never be rendered"
    with pytest.raises(ValueError, match="invalid envelope"):
        _safe_synthetic_projection(projection, "search_vault")

def test_status_store_ignores_markers_with_missing_or_wrong_bot_id():
    from sfra_web_adapter.ports import GitHubCommentStatusStore
    import pytest

    class Client:
        def __init__(self, user):
            self.comments = [{
                "body": "<!-- sfra-web-v1 issue=21 body_sha256=" + "a" * 64 + " state=COMPLETED -->",
                "user": user,
            }]
            self.created = []
        def list_comments(self, issue_number):
            return self.comments
        def create_comment(self, issue_number, body):
            self.created.append(body)

    identities = [
        {"login": "github-actions[bot]", "type": "Bot"},
        {"login": "github-actions[bot]", "id": 1, "type": "Bot"},
        {"login": "github-actions[bot]", "id": "41898282", "type": "Bot"},
        {"login": "github-actions[bot]", "id": 41898282, "type": "User"},
    ]
    for identity in identities:
        client = Client(identity)
        store = GitHubCommentStatusStore(client)
        digest = "sha256:" + "b" * 64

        assert store.bind_request_body_sha256(21, digest) == digest
        assert len(client.created) == 1
        assert "state=STARTED" in client.created[0]


def test_handler_rejects_noncanonical_gold_case_projection():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("режимы установки Факел и ограничение переключения")
    assert case is not None and case.case_id == "gq-001-large-heading-scope"
    projection = corpus.evidence(case)
    with pytest.raises(ValueError, match="case is not approved"):
        _safe_synthetic_projection(projection, "search_vault")


def test_handler_rejects_noncanonical_node_even_with_valid_corpus_hash_and_path():
    from sfra_web_adapter.handler import _safe_synthetic_projection, CANONICAL_CASE_ID
    from sfra_web_adapter.corpus import SyntheticGoldCorpus, CORPUS_ID, CORPUS_SHA256, CORPUS_VERSION
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    node = corpus.node("torch_modes")
    assert node is not None
    forged = {
        "schema_version": "sfra.web.synthetic-evidence.v1",
        "corpus_id": CORPUS_ID,
        "corpus_version": CORPUS_VERSION,
        "corpus_sha256": CORPUS_SHA256,
        "case_id": CANONICAL_CASE_ID,
        "operation": "read_source",
        "evidence": [{
            "node_id": node.node_id,
            "source_path": node.source_path,
            "content_hash": node.content_hash,
            "line_start": node.line_start,
            "line_end": node.line_end,
            "excerpt": node.raw_text,
        }],
    }
    with pytest.raises(ValueError, match="node is not approved"):
        _safe_synthetic_projection(forged, "read_source")


def test_handler_rejects_canonical_node_with_tampered_excerpt_even_when_hash_field_is_pinned():
    from sfra_web_adapter.handler import _safe_synthetic_projection
    from sfra_web_adapter.corpus import SyntheticGoldCorpus
    import pytest
    corpus = SyntheticGoldCorpus.load_default()
    case = corpus.case_for_query("обычный лимит шлюза и исключение для учений")
    projection = corpus.evidence(case)
    projection["evidence"][0]["excerpt"] += "forged"
    with pytest.raises(ValueError, match="excerpt does not match"):
        _safe_synthetic_projection(projection, "search_vault")


def test_v3_completed_status_preserves_snapshot_identity_and_explicit_version_section():
    opened = v2_payload()
    body = opened["issue"]["body"]
    worker = FixedWorker(v3_status(body))

    outcome = handle_opened_event(
        opened, event_name="issues", action="opened", comments=Comments(),
        worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
    )

    comments = Comments()
    handle_opened_event(
        opened, event_name="issues", action="opened", comments=comments,
        worker=FixedWorker(v3_status(body)), snapshot=object(), worker_commit_sha="a" * 40,
    )
    rendered = comments.items[-1]["body"]
    assert outcome == "COMPLETED"
    assert "SFRA transport status v3" in rendered
    assert '"status_schema_version":3' in rendered
    assert '"snapshot_schema_version":2' in rendered
    assert f'"snapshot_id":"{SNAPSHOT_ID}"' in rendered


@pytest.mark.parametrize("state", ["FAILED", "REJECTED"])
def test_v3_terminal_failure_states_keep_v3_schema_and_snapshot_binding(state):
    opened = v2_payload()
    body = opened["issue"]["body"]
    comments = Comments()

    outcome = handle_opened_event(
        opened, event_name="issues", action="opened", comments=comments,
        worker=FixedWorker(v3_status(body, state=state)),
        snapshot=object(), worker_commit_sha="a" * 40,
    )

    rendered = comments.items[-1]["body"]
    assert outcome == state
    assert "SFRA transport status v3" in rendered
    assert '"status_schema_version":3' in rendered
    assert f'"snapshot_id":"{SNAPSHOT_ID}"' in rendered
    assert '"result":null' in rendered


@pytest.mark.parametrize(
    "overrides",
    [
        {"issue_number": 22},
        {"snapshot_id": "sha256:" + "c" * 64},
        {"request_id": "0e62f8a2-70c2-4f89-a47f-72d3f2bb2c11"},
        {"operation": "read_source"},
    ],
)
def test_v3_status_rejects_mismatched_issue_request_or_snapshot_binding(overrides):
    opened = v2_payload()
    body = opened["issue"]["body"]
    comments = Comments()
    status = v3_status(body, **overrides)

    with pytest.raises(ValueError, match="does not match"):
        handle_opened_event(
            opened, event_name="issues", action="opened", comments=comments,
            worker=FixedWorker(status), snapshot=object(), worker_commit_sha="a" * 40,
        )

    # Only STARTED exists; no terminal marker/status comment was published.
    assert len(comments.items) == 1
    assert "state=STARTED" in comments.items[0]["body"]


def test_v3_status_rejects_body_digest_mismatch_before_terminal_comment():
    opened = v2_payload()
    body = opened["issue"]["body"]
    comments = Comments()
    status = v3_status(body)
    status.mapping["request_body_sha256"] = "sha256:" + "d" * 64

    with pytest.raises(ValueError, match="body digest"):
        handle_opened_event(
            opened, event_name="issues", action="opened", comments=comments,
            worker=FixedWorker(status), snapshot=object(), worker_commit_sha="a" * 40,
        )
    assert len(comments.items) == 1


def test_v3_status_rejects_unexpected_fields_and_unsupported_versions():
    opened = v2_payload()
    body = opened["issue"]["body"]

    for mapping in (
        v3_status(body, extra_fields={"unapproved": "must not be rendered"}).mapping,
        v3_status(body, status_schema_version=4).mapping,
    ):
        comments = Comments()
        with pytest.raises(ValueError):
            handle_opened_event(
                opened, event_name="issues", action="opened", comments=comments,
                worker=FixedWorker(MappingStatus(mapping)),
                snapshot=object(), worker_commit_sha="a" * 40,
            )
        assert len(comments.items) == 1


def test_v2_request_cannot_be_silently_downgraded_and_v1_cannot_be_upgraded():
    cloud_request = v2_payload()
    cloud_body_digest = hashlib.sha256(cloud_request["issue"]["body"].encode()).hexdigest()
    with pytest.raises(ValueError, match="V2 request snapshot identity"):
        handle_opened_event(
            cloud_request, event_name="issues", action="opened", comments=Comments(),
            worker=FixedWorker(Status(cloud_body_digest)), snapshot=object(),
            worker_commit_sha="a" * 40,
        )

    legacy_request = payload()
    with pytest.raises(ValueError, match="legacy V1 requests"):
        handle_opened_event(
            legacy_request, event_name="issues", action="opened", comments=Comments(),
            worker=FixedWorker(v3_status(legacy_request["issue"]["body"])),
            snapshot=object(), worker_commit_sha="a" * 40,
        )
