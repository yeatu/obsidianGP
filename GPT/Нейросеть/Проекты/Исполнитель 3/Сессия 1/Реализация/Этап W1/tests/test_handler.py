from __future__ import annotations

import hashlib
import pytest

from sfra_issue_core import TransportStatusV3
from sfra_web_adapter import handle_opened_event

BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
SNAPSHOT_ID = "sha256:" + "b" * 64

def payload(body='{"protocol_version":"sfra.issue.v1","request_id":"6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14","operation":"search_vault","payload":{"query":"synthetic"}}'):
    return {"repository": {"full_name": "yeatu/obsidianGP"},
            "sender": {"login": "yeatu"},
            "issue": {"number": 21, "title": "[SFRA] synthetic", "body": body,
                      "user": {"login": "yeatu"}}}

def test_handler_rejects_reserved_synthetic_probe_title_before_ledger_or_worker():
    from sfra_web_adapter.event import EventRejection

    event = payload()
    event["issue"]["title"] = "[SFRA] [SYNTHETIC-TEST] isolated probe"

    class NoLedgerAccess(Comments):
        def list_comments(self, issue_number):
            raise AssertionError("reserved synthetic issue must be rejected before ledger read")

        def create_comment(self, issue_number, body):
            raise AssertionError("reserved synthetic issue must be rejected before ledger write")

    comments, worker = NoLedgerAccess(), Worker()

    with pytest.raises(EventRejection, match="synthetic_issue_not_allowed"):
        handle_opened_event(
            event,
            event_name="issues",
            action="opened",
            comments=comments,
            worker=worker,
            snapshot=object(),
            worker_commit_sha="a" * 40,
        )

    assert comments.items == []
    assert worker.calls == 0


def test_synthetic_probe_handler_requires_explicit_synthetic_preparation():
    from sfra_web_adapter.event import EventRejection
    from sfra_web_adapter.handler import (
        prepare_opened_event,
        prepare_synthetic_probe_opened_event,
    )

    event = payload()
    event["issue"]["title"] = "[SFRA] [SYNTHETIC-TEST] isolated probe"
    comments, worker = Comments(), Worker()

    with pytest.raises(EventRejection, match="synthetic_issue_not_allowed"):
        prepare_opened_event(
            event,
            event_name="issues",
            action="opened",
            comments=comments,
        )
    assert comments.items == []

    prepared = prepare_synthetic_probe_opened_event(
        event,
        event_name="issues",
        action="opened",
        comments=comments,
    )
    assert prepared.synthetic_probe is True
    assert "state=STARTED" in comments.items[0]["body"]

    outcome = handle_opened_event(
        event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=object(),
        worker_commit_sha="a" * 40,
        prepared=prepared,
    )

    assert outcome == "COMPLETED"
    assert worker.calls == 1
    assert any("state=COMPLETED" in item["body"] for item in comments.items)


def test_issue_event_parser_rejects_hostile_string_subclasses_before_string_methods():
    from sfra_web_adapter.event import EventRejection, parse_opened_issue_event

    class HostileString(str):
        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined encode must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined equality must not run")

    def parse(event, **kwargs):
        return parse_opened_issue_event(
            event,
            event_name="issues",
            action="opened",
            **kwargs,
        )

    event = payload()
    event["issue"]["title"] = HostileString("[SFRA] hostile title")
    with pytest.raises(EventRejection, match="wrong_title_prefix"):
        parse(event)

    event = payload()
    event["issue"]["body"] = HostileString('{"protocol_version":"sfra.issue.v1"}')
    with pytest.raises(EventRejection, match="invalid_body_type"):
        parse(event)

    event = payload()
    event["repository"]["full_name"] = HostileString("yeatu/obsidianGP")
    with pytest.raises(EventRejection, match="wrong_repository"):
        parse(event)

    event = payload()
    event["issue"]["user"]["login"] = HostileString("yeatu")
    with pytest.raises(EventRejection, match="author_not_allowed"):
        parse(event)

    event = payload()
    event["sender"]["login"] = HostileString("yeatu")
    with pytest.raises(EventRejection, match="sender_not_allowed"):
        parse(event)

    with pytest.raises(EventRejection, match="invalid_policy"):
        parse(payload(), allowed_author=HostileString("yeatu"))
    with pytest.raises(EventRejection, match="invalid_policy"):
        parse(payload(), expected_repository=HostileString("yeatu/obsidianGP"))

    with pytest.raises(EventRejection, match="unsupported_event"):
        parse_opened_issue_event(
            payload(),
            event_name=HostileString("issues"),
            action="opened",
        )
    with pytest.raises(EventRejection, match="unsupported_event"):
        parse_opened_issue_event(
            payload(),
            event_name="issues",
            action=HostileString("opened"),
        )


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


def cloud_body(*, snapshot_id="sha256:" + "b" * 64, request_id="6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14", operation="search_vault"):
    import json

    return json.dumps({
        "protocol_version": "sfra.issue.v2",
        "snapshot_schema_version": 2,
        "snapshot_id": snapshot_id,
        "request_id": request_id,
        "operation": operation,
        "payload": {"query": "synthetic cloud query"},
    }, separators=(",", ":"))


class CloudStatus:
    def __init__(
        self,
        body: str,
        *,
        state: str = "COMPLETED",
        snapshot_id: str = "sha256:" + "b" * 64,
        issue_number: int = 21,
        request_id: str = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14",
        operation: str = "search_vault",
    ):
        self.body = body
        self.state = state
        self.snapshot_id = snapshot_id
        self.issue_number = issue_number
        self.request_id = request_id
        self.operation = operation

    def to_mapping(self):
        import hashlib
        from sfra_issue_core import TransportStatusV3

        completed = self.state == "COMPLETED"
        status = TransportStatusV3(
            status_schema_version=3,
            issue_number=self.issue_number,
            request_id=self.request_id,
            operation=self.operation,
            transport_status=self.state,
            request_body_sha256="sha256:" + hashlib.sha256(self.body.encode("utf-8")).hexdigest(),
            worker_commit_sha="a" * 40,
            snapshot_schema_version=2,
            snapshot_id=self.snapshot_id,
            error_code=None if completed else (
                "snapshot_mismatch" if self.state == "FAILED" else "invalid_payload"
            ),
            result={
                "operation": self.operation,
                "business_status": "complete",
                "scope": None,
                "counts": {"candidates": 2},
                "diagnostic_codes": [],
            } if completed else None,
        )
        return status.to_mapping()


class CloudWorker:
    def __init__(self, body: str, status: CloudStatus):
        self.body = body
        self.status = status
        self.calls = 0

    def run(self, issue_number, *, snapshot, worker_commit_sha):
        self.calls += 1
        return self.status


def test_handler_accepts_and_renders_exact_cloud_v3_status():
    body = cloud_body()
    event = payload(body)
    comments = Comments()
    status = CloudStatus(body)
    worker = CloudWorker(body, status)

    outcome = handle_opened_event(
        event, event_name="issues", action="opened", comments=comments,
        worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
    )

    assert outcome == "COMPLETED"
    rendered = comments.items[-1]["body"]
    assert "SFRA transport status v3" in rendered
    assert '"status_schema_version":3' in rendered
    assert '"snapshot_schema_version":2' in rendered
    assert '"snapshot_id":"sha256:' + "b" * 64 + '"' in rendered
    assert worker.calls == 1


def test_handler_accepts_v3_failed_status_without_result():
    body = cloud_body()
    event = payload(body)
    comments = Comments()
    worker = CloudWorker(body, CloudStatus(body, state="FAILED"))

    outcome = handle_opened_event(
        event, event_name="issues", action="opened", comments=comments,
        worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
    )

    assert outcome == "FAILED"
    rendered = comments.items[-1]["body"]
    assert "SFRA transport status v3" in rendered
    assert '"error_code":"snapshot_mismatch"' in rendered
    assert '"result":null' in rendered


def test_handler_rejects_v3_snapshot_id_mismatch_before_terminal_comment():
    import pytest

    body = cloud_body()
    event = payload(body)
    comments = Comments()
    worker = CloudWorker(
        body,
        CloudStatus(body, snapshot_id="sha256:" + "c" * 64),
    )

    with pytest.raises(ValueError, match="V3 status identity"):
        handle_opened_event(
            event, event_name="issues", action="opened", comments=comments,
            worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
        )

    assert worker.calls == 1
    assert "state=STARTED" in comments.items[0]["body"]
    assert len(comments.items) == 1


def test_handler_rejects_v3_issue_number_or_body_digest_mismatch():
    import pytest

    body = cloud_body()
    event = payload(body)
    for status in (
        CloudStatus(body, issue_number=22),
        CloudStatus(body + " ", issue_number=21),
    ):
        comments = Comments()
        worker = CloudWorker(body, status)
        with pytest.raises(ValueError, match="Issue number|body digest"):
            handle_opened_event(
                event, event_name="issues", action="opened", comments=comments,
                worker=worker, snapshot=object(), worker_commit_sha="a" * 40,
            )


def test_handler_rejects_v2_event_downgraded_to_legacy_v2_status():
    import pytest

    body = cloud_body()
    event = payload(body)
    comments = Comments()

    class BoundLegacyWorker:
        def run(self, issue_number, *, snapshot, worker_commit_sha):
            import hashlib
            return Status(hashlib.sha256(body.encode("utf-8")).hexdigest())

    with pytest.raises(ValueError, match="cannot be published with a V2 status"):
        handle_opened_event(
            event, event_name="issues", action="opened", comments=comments,
            worker=BoundLegacyWorker(), snapshot=object(), worker_commit_sha="a" * 40,
        )


def test_handler_preserves_legacy_v2_status_heading_for_v1_requests():
    comments, worker = Comments(), Worker()
    outcome = handle_opened_event(
        payload(), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(),
        worker_commit_sha="a" * 40,
    )

    assert outcome == "COMPLETED"
    assert "SFRA transport status v2" in comments.items[-1]["body"]
    assert "SFRA transport status v3" not in comments.items[-1]["body"]


def test_v3_rejects_extra_fields_and_wrong_snapshot_schema():
    import pytest
    from sfra_web_adapter.handler import _safe_status_mapping

    body = cloud_body()
    mapping = CloudStatus(body).to_mapping()
    extra = dict(mapping)
    extra["debug"] = "must not pass"
    with pytest.raises(ValueError, match="exactly"):
        _safe_status_mapping(type("StatusObject", (), {"to_mapping": lambda self: extra})())

    wrong_schema = dict(mapping)
    wrong_schema["snapshot_schema_version"] = 1
    with pytest.raises(ValueError, match="snapshot_schema_version"):
        _safe_status_mapping(type("StatusObject", (), {"to_mapping": lambda self: wrong_schema})())


def test_v3_status_worker_commit_must_match_running_actions_sha():
    import pytest

    body = cloud_body()
    event = payload(body)
    comments = Comments()
    worker = CloudWorker(body, CloudStatus(body))

    with pytest.raises(ValueError, match="executing GitHub Actions commit"):
        handle_opened_event(
            event, event_name="issues", action="opened", comments=comments,
            worker=worker, snapshot=object(), worker_commit_sha="b" * 40,
        )


def test_handler_accepts_v3_rejected_status_without_result():
    body = cloud_body()
    comments = Comments()
    worker = CloudWorker(body, CloudStatus(body, state="REJECTED"))
    outcome = handle_opened_event(
        payload(body), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=object(),
        worker_commit_sha="a" * 40,
    )
    assert outcome == "REJECTED"
    rendered = comments.items[-1]["body"]
    assert "SFRA transport status v3" in rendered
    assert '"error_code":"invalid_payload"' in rendered
    assert '"result":null' in rendered


def test_handler_rejects_v3_request_id_or_operation_mismatch():
    import pytest

    body = cloud_body()
    event = payload(body)
    cases = (
        CloudStatus(body, request_id="a12f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"),
        CloudStatus(body, operation="read_source"),
    )
    for status in cases:
        with pytest.raises(ValueError, match="V3 status identity"):
            handle_opened_event(
                event, event_name="issues", action="opened",
                comments=Comments(), worker=CloudWorker(body, status),
                snapshot=object(), worker_commit_sha="a" * 40,
            )


def test_github_comment_status_store_keeps_typed_transport_status_v3():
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


def test_github_comment_status_store_still_rejects_untyped_status_objects():
    from sfra_web_adapter.ports import GitHubCommentStatusStore

    store = GitHubCommentStatusStore(Comments())
    with pytest.raises(TypeError, match="TransportStatusV2 or TransportStatusV3"):
        store.put_status(object())


def test_github_worker_skips_terminal_ledger_before_building_snapshot(monkeypatch):
    import hashlib
    from sfra_web_adapter.ledger import MarkerLedger
    from sfra_web_adapter.github_worker import handle_github_issue_opened_event
    import sfra_web_adapter.github_worker as github_worker

    body = payload()["issue"]["body"]
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    marker = MarkerLedger._marker(21, digest, "COMPLETED")

    class Client:
        def __init__(self):
            self.items = [{
                "body": marker,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            }]
        def get_issue(self, issue_number):
            raise AssertionError("terminal ledger must skip before issue read or indexing")
        def list_comments(self, issue_number):
            return list(self.items)
        def create_comment(self, issue_number, comment):
            self.items.append({
                "body": comment,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            })

    def forbidden_build(**kwargs):
        raise AssertionError("terminal ledger must skip before E1/E3 composition")

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", forbidden_build)
    result = handle_github_issue_opened_event(
        client=Client(),
        payload=payload(),
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root="/synthetic/runner-temp/run-1",
        source_commit_sha="b" * 40,
        workflow_run_id="100.1",
        worker_commit_sha="a" * 40,
    )

    assert result.outcome == "already_completed"
    assert result.snapshot_id is None
    assert result.source_commit_sha == "b" * 40


def test_github_worker_persists_started_marker_before_snapshot_build(monkeypatch):
    import hashlib
    from types import SimpleNamespace
    from sfra_web_adapter.github_worker import handle_github_issue_opened_event
    from sfra_web_adapter.ledger import authenticated_markers
    import sfra_web_adapter.github_worker as github_worker

    event = payload()
    body = event["issue"]["body"]

    class Client:
        def __init__(self):
            self.items = []
        def get_issue(self, issue_number):
            return {
                "number": issue_number,
                "title": event["issue"]["title"],
                "user": {"login": "yeatu"},
                "body": body,
            }
        def list_comments(self, issue_number):
            return list(self.items)
        def create_comment(self, issue_number, comment):
            self.items.append({
                "body": comment,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            })

    class Snapshot:
        ref = SimpleNamespace(
            snapshot_id="sha256:" + "b" * 64,
            vault_commit_sha="b" * 40,
        )
        def verify_current(self):
            return None

    client = Client()
    worker = Worker()
    snapshot = Snapshot()
    observed = []

    def fake_build(**kwargs):
        markers = authenticated_markers(21, client.items)
        observed.append(tuple(marker.state for marker in markers))
        assert observed[-1] == ("STARTED",)
        return SimpleNamespace(
            snapshot=snapshot,
            worker=worker,
            project_response=lambda operation: None,
        )

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", fake_build)
    result = handle_github_issue_opened_event(
        client=client,
        payload=event,
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root="/synthetic/runner-temp/run-2",
        source_commit_sha="b" * 40,
        workflow_run_id="101.1",
        worker_commit_sha="a" * 40,
    )

    assert observed == [("STARTED",)]
    assert result.outcome == "COMPLETED"
    assert result.snapshot_id == "sha256:" + "b" * 64
    assert result.source_commit_sha == "b" * 40
    final_markers = authenticated_markers(21, client.items)
    assert {marker.state for marker in final_markers} == {"STARTED", "COMPLETED"}


def test_github_worker_rejects_changed_webhook_body_before_snapshot_build(monkeypatch):
    import hashlib
    from sfra_web_adapter.github_worker import handle_github_issue_opened_event
    from sfra_web_adapter.ledger import MarkerLedger
    import sfra_web_adapter.github_worker as github_worker

    body = payload()["issue"]["body"]
    existing = MarkerLedger._marker(21, "f" * 64, "STARTED")

    class Client:
        def __init__(self):
            self.items = [{
                "body": existing,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            }]
        def get_issue(self, issue_number):
            raise AssertionError("body conflict must be rejected before issue read or indexing")
        def list_comments(self, issue_number):
            return list(self.items)
        def create_comment(self, issue_number, comment):
            self.items.append({
                "body": comment,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            })

    def forbidden_build(**kwargs):
        raise AssertionError("body conflict must skip E1/E3 composition")

    client = Client()
    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", forbidden_build)
    result = handle_github_issue_opened_event(
        client=client,
        payload=payload(),
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root="/synthetic/runner-temp/run-3",
        source_commit_sha="b" * 40,
        workflow_run_id="102.1",
        worker_commit_sha="a" * 40,
    )

    assert result.outcome == "request_body_changed"
    assert result.snapshot_id is None
    assert "request_body_changed" in client.items[-1]["body"]


def test_github_worker_rejects_current_issue_body_change_before_snapshot_build(monkeypatch):
    import hashlib
    from sfra_web_adapter.github_worker import handle_github_issue_opened_event
    from sfra_web_adapter.ledger import authenticated_markers
    import sfra_web_adapter.github_worker as github_worker

    event = payload()
    changed_body = '{"protocol_version":"sfra.issue.v1","edited":true}'

    class Client:
        def __init__(self):
            self.items = []
            self.issue_reads = 0
        def get_issue(self, issue_number):
            self.issue_reads += 1
            return {
                "number": issue_number,
                "title": "[SFRA] synthetic",
                "user": {"login": "yeatu"},
                "body": changed_body,
            }
        def list_comments(self, issue_number):
            return list(self.items)
        def create_comment(self, issue_number, comment):
            self.items.append({
                "body": comment,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            })

    def forbidden_build(**kwargs):
        raise AssertionError("changed current Issue body must skip E1/E3 composition")

    client = Client()
    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", forbidden_build)

    result = handle_github_issue_opened_event(
        client=client,
        payload=event,
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root="/synthetic/runner-temp/run-4",
        source_commit_sha="b" * 40,
        workflow_run_id="103.1",
        worker_commit_sha="a" * 40,
    )

    assert result.outcome == "REJECTED"
    assert result.snapshot_id is None
    assert client.issue_reads == 1
    assert len(client.items) == 2
    assert "request_body_changed" in client.items[-1]["body"]
    assert hashlib.sha256(changed_body.encode("utf-8")).hexdigest() in client.items[-1]["body"]
    markers = authenticated_markers(21, client.items)
    assert {marker.state for marker in markers} == {"STARTED", "REJECTED"}
    assert {marker.body_sha256 for marker in markers} == {
        hashlib.sha256(event["issue"]["body"].encode("utf-8")).hexdigest()
    }

def test_github_worker_rejects_current_issue_title_change_before_snapshot_build(monkeypatch):
    import hashlib
    from sfra_web_adapter.github_worker import handle_github_issue_opened_event
    from sfra_web_adapter.ledger import authenticated_markers
    import sfra_web_adapter.github_worker as github_worker

    event = payload()
    changed_title = "[SFRA] renamed request"

    class Client:
        def __init__(self):
            self.items = []
            self.issue_reads = 0

        def get_issue(self, issue_number):
            self.issue_reads += 1
            return {
                "number": issue_number,
                "title": changed_title,
                "user": {"login": "yeatu"},
                "body": event["issue"]["body"],
            }

        def list_comments(self, issue_number):
            return list(self.items)

        def create_comment(self, issue_number, comment):
            self.items.append({
                "body": comment,
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
            })

    def forbidden_build(**kwargs):
        raise AssertionError("changed current Issue title must skip E1/E3 composition")

    client = Client()
    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", forbidden_build)

    result = handle_github_issue_opened_event(
        client=client,
        payload=event,
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root="/synthetic/runner-temp/title-change",
        source_commit_sha="b" * 40,
        workflow_run_id="104.1",
        worker_commit_sha="a" * 40,
    )

    assert result.outcome == "REJECTED"
    assert result.snapshot_id is None
    assert client.issue_reads == 1
    assert len(client.items) == 2
    assert "invalid_issue_record" in client.items[-1]["body"]
    markers = authenticated_markers(21, client.items)
    assert {marker.state for marker in markers} == {"STARTED", "REJECTED"}
    assert {marker.body_sha256 for marker in markers} == {
        hashlib.sha256(event["issue"]["body"].encode("utf-8")).hexdigest()
    }


def test_guarded_production_issue_reader_rejects_title_change_at_core_read():
    import sfra_web_adapter.github_worker as github_worker

    event = payload()
    changed_title = "[SFRA] renamed after snapshot build"

    class Client:
        def get_issue(self, issue_number):
            return {
                "number": issue_number,
                "title": changed_title,
                "user": {"login": "yeatu"},
                "body": event["issue"]["body"],
            }

    reader = github_worker._GuardedProductionIssueReader(
        Client(),
        event["issue"]["title"],
    )
    issue = reader.read_issue(event["issue"]["number"])

    # The core receives an inadmissible IssueRecord and therefore emits its
    # normal terminal rejection without invoking SearchVault or ReadSource.
    assert issue.number == event["issue"]["number"]
    assert issue.title == ""
    assert issue.body == event["issue"]["body"]


def test_handler_accepts_only_digest_bound_live_title_rejection_from_core():
    from sfra_web_adapter.handler import _bind_status_to_event, prepare_opened_event

    event = payload()
    comments = Comments()
    prepared = prepare_opened_event(
        event,
        event_name="issues",
        action="opened",
        comments=comments,
    )
    request = prepared.request
    worker_sha = "a" * 40
    digest = "sha256:" + request.body_sha256
    rejected = {
        "status_schema_version": 2,
        "issue_number": request.issue_number,
        "request_id": None,
        "operation": None,
        "transport_status": "REJECTED",
        "request_body_sha256": digest,
        "worker_commit_sha": worker_sha,
        "error_code": "wrong_title_prefix",
        "result": None,
    }

    _bind_status_to_event(rejected, request, worker_sha)

    changed_body = dict(rejected, request_body_sha256="sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="body digest differs"):
        _bind_status_to_event(changed_body, request, worker_sha)

    result_bearing = dict(
        rejected,
        result={"operation": "search_vault"},
    )
    with pytest.raises(ValueError):
        _bind_status_to_event(result_bearing, request, worker_sha)

    # Every adapter/core preflight rejection is terminal and carries no
    # request projection. Only request_body_changed may bind a different digest.
    invalid_issue = dict(rejected, error_code="invalid_issue_record")
    _bind_status_to_event(invalid_issue, request, worker_sha)

    changed_invalid_issue = dict(
        invalid_issue,
        request_body_sha256="sha256:" + "0" * 64,
    )
    with pytest.raises(ValueError, match="body digest differs"):
        _bind_status_to_event(changed_invalid_issue, request, worker_sha)

    for field, value in (
        ("request_id", "forged-request"),
        ("operation", "search_vault"),
        ("result", {"operation": "search_vault"}),
    ):
        nonterminal_invalid_issue = dict(invalid_issue, **{field: value})
        with pytest.raises(ValueError, match="preflight rejection"):
            _bind_status_to_event(nonterminal_invalid_issue, request, worker_sha)

    body_changed = dict(
        invalid_issue,
        error_code="request_body_changed",
        request_body_sha256="sha256:" + "0" * 64,
    )
    _bind_status_to_event(body_changed, request, worker_sha)

    result_bearing_body_change = dict(
        body_changed,
        result={"operation": "search_vault"},
    )
    with pytest.raises(ValueError, match="preflight rejection"):
        _bind_status_to_event(result_bearing_body_change, request, worker_sha)

def test_render_status_escapes_backticks_in_untrusted_source_content():
    import json
    import re

    from sfra_web_adapter.content_response import SCHEMA_VERSION
    from sfra_web_adapter.handler import _render_status

    source_text = "before ```json @everyone ``` after"
    status = {
        "status_schema_version": 2,
        "transport_status": "COMPLETED",
    }
    projection = {
        "schema_version": SCHEMA_VERSION,
        "operation": "search_vault",
        "items": [{"raw_text": source_text}],
    }

    rendered = _render_status(
        status,
        "<!-- sfra-web-v1 issue=21 body_sha256=" + "a" * 64 + " state=COMPLETED -->",
        projection,
    )

    # Only the two intended JSON fences remain; embedded source fences are
    # serialized as JSON escapes and round-trip to their original content.
    assert rendered.count("```") == 4
    blocks = re.findall(r"```json\n(.*?)\n```", rendered, flags=re.DOTALL)
    assert len(blocks) == 2
    assert "```" not in blocks[1]
    decoded = json.loads(blocks[1])
    assert decoded["items"][0]["raw_text"] == source_text
