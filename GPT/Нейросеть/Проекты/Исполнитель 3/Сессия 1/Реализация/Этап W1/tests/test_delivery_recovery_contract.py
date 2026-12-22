from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Barrier, Lock
from types import SimpleNamespace
from sfra_context_builder.models import SnapshotRef
from sfra_issue_core import InMemoryTransportStatusStore, IssueWorkerCore

from sfra_web_adapter.github_worker import handle_github_issue_opened_event
from sfra_web_adapter.ledger import MarkerLedger, authenticated_markers
import sfra_web_adapter.github_worker as github_worker


BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
WORKER_SHA = "a" * 40
SOURCE_SHA = "b" * 40
REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
BODY = json.dumps(
    {
        "protocol_version": "sfra.issue.v1",
        "request_id": REQUEST_ID,
        "operation": "search_vault",
        "payload": {"query": "synthetic delivery recovery"},
    },
    ensure_ascii=False,
    separators=(",", ":"),
)


def _payload(issue_number: int) -> dict[str, object]:
    return {
        "repository": {"full_name": "yeatu/obsidianGP"},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": issue_number,
            "title": "[SFRA] synthetic delivery recovery",
            "body": BODY,
            "user": {"login": "yeatu"},
        },
    }


def _marker(issue_number: int, digest: str, state: str) -> dict[str, object]:
    return {
        "body": MarkerLedger._marker(issue_number, digest, state),
        "user": dict(BOT),
    }


class _Client:
    def __init__(self, issue_number: int):
        self.issue_number = issue_number
        self.comments: list[dict[str, object]] = []
        self.issue_reads = 0
        self.comment_writes = 0
        self.current_title = "[SFRA] synthetic delivery recovery"
        self.current_issue_number = issue_number
        self.number_sequence: list[int] = []
        self.title_sequence: list[str] = []
        self.body_sequence: list[str] = []

    def get_issue(self, issue_number: int) -> dict[str, object]:
        assert issue_number == self.issue_number
        self.issue_reads += 1
        title = (
            self.title_sequence.pop(0)
            if self.title_sequence
            else self.current_title
        )
        current_number = (
            self.number_sequence.pop(0)
            if self.number_sequence
            else self.current_issue_number
        )
        body = self.body_sequence.pop(0) if self.body_sequence else BODY
        return {
            "number": current_number,
            "title": title,
            "user": {"login": "yeatu"},
            "body": body,
        }

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        assert issue_number == self.issue_number
        return list(self.comments)

    def create_comment(self, issue_number: int, body: str) -> None:
        assert issue_number == self.issue_number
        self.comment_writes += 1
        self.comments.append({"body": body, "user": dict(BOT)})


class _Status:
    def __init__(self, issue_number: int, body: str, worker_commit_sha: str):
        self.issue_number = issue_number
        self.body = body
        self.worker_commit_sha = worker_commit_sha

    def to_mapping(self) -> dict[str, object]:
        return {
            "status_schema_version": 2,
            "issue_number": self.issue_number,
            "request_id": REQUEST_ID,
            "operation": "search_vault",
            "transport_status": "COMPLETED",
            "request_body_sha256": "sha256:" + hashlib.sha256(
                self.body.encode("utf-8")
            ).hexdigest(),
            "worker_commit_sha": self.worker_commit_sha,
            "error_code": None,
            "result": {
                "operation": "search_vault",
                "business_status": "complete",
                "scope": None,
                "counts": {"candidates": 1},
                "diagnostic_codes": [],
            },
        }


class _Worker:
    def __init__(self, body: str):
        self.body = body
        self.calls = 0

    def run(self, issue_number: int, *, snapshot: object, worker_commit_sha: str):
        self.calls += 1
        return _Status(issue_number, self.body, worker_commit_sha)


class _Snapshot:
    def __init__(self):
        self.ref = SimpleNamespace(
            snapshot_id="sha256:" + "c" * 64,
            vault_commit_sha=SOURCE_SHA,
        )

    def verify_current(self) -> None:
        return None


def _composition(body: str) -> SimpleNamespace:
    return SimpleNamespace(
        snapshot=_Snapshot(),
        worker=_Worker(body),
        project_response=lambda operation: None,
    )


def _run(client: _Client, issue_number: int, *, workspace: str):
    return handle_github_issue_opened_event(
        client=client,
        payload=_payload(issue_number),
        event_name="issues",
        action="opened",
        vault_git_root="/synthetic/checkout",
        vault_root="/synthetic/checkout/ГП",
        workspace_root=workspace,
        source_commit_sha=SOURCE_SHA,
        workflow_run_id=f"{issue_number}.1",
        worker_commit_sha=WORKER_SHA,
    )


def test_completed_duplicate_skips_issue_reread_and_snapshot_rebuild(monkeypatch):
    builds = 0

    def build(**kwargs):
        nonlocal builds
        builds += 1
        return _composition(BODY)

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)
    client = _Client(31)

    first = _run(client, 31, workspace="/synthetic/runner-temp/31-first")
    assert first.outcome == "COMPLETED"
    assert builds == 1
    assert client.issue_reads == 2

    duplicate = _run(client, 31, workspace="/synthetic/runner-temp/31-duplicate")

    assert duplicate.outcome == "already_completed"
    assert duplicate.snapshot_id is None
    assert builds == 1
    assert client.issue_reads == 2
    markers = authenticated_markers(31, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "COMPLETED"]


def test_interrupted_started_delivery_retries_without_rebinding_first_digest(monkeypatch):
    digest = hashlib.sha256(BODY.encode("utf-8")).hexdigest()
    client = _Client(32)
    client.comments.append(_marker(32, digest, "STARTED"))
    observed_during_build: list[tuple[str, ...]] = []
    builds = 0

    def build(**kwargs):
        nonlocal builds
        builds += 1
        states = tuple(
            marker.state for marker in authenticated_markers(32, client.comments)
        )
        observed_during_build.append(states)
        assert states == ("STARTED",)
        return _composition(BODY)

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(client, 32, workspace="/synthetic/runner-temp/32-retry")

    assert result.outcome == "COMPLETED"
    assert builds == 1
    assert client.issue_reads == 2
    assert observed_during_build == [("STARTED",)]
    markers = authenticated_markers(32, client.comments)
    assert [(marker.body_sha256, marker.state) for marker in markers] == [
        (digest, "STARTED"),
        (digest, "COMPLETED"),
    ]
    assert client.comment_writes == 1  # only the terminal response; STARTED is reused


def test_conflicting_authenticated_marker_history_never_reaches_issue_read_or_build(monkeypatch):
    client = _Client(33)
    client.comments.extend(
        [
            _marker(33, "a" * 64, "STARTED"),
            _marker(33, "b" * 64, "STARTED"),
        ]
    )

    def forbidden_build(**kwargs):
        raise AssertionError("conflicting marker history must not construct E1/E3")

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", forbidden_build
    )

    result = _run(client, 33, workspace="/synthetic/runner-temp/33-conflict")

    assert result.outcome == "ledger_conflict"
    assert result.snapshot_id is None
    assert client.issue_reads == 0
    assert client.comment_writes == 0


def test_different_issue_deliveries_can_build_independent_compositions_concurrently(
    monkeypatch,
):
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    builds: list[str] = []

    def build(**kwargs):
        with lock:
            builds.append(kwargs["workspace_root"])
        # Both synthetic invocations must be able to enter their own build at
        # the same time; there is deliberately no shared composition object.
        barrier.wait()
        return _composition(BODY)

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)
    clients = {41: _Client(41), 42: _Client(42)}

    def invoke(issue_number: int):
        return _run(
            clients[issue_number],
            issue_number,
            workspace=f"/synthetic/runner-temp/{issue_number}",
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(invoke, (41, 42)))

    assert first.outcome == second.outcome == "COMPLETED"
    assert len(builds) == 2
    assert len(set(builds)) == 2  # each Issue gets its own runner workspace
    for issue_number, client in clients.items():
        assert client.issue_reads == 2
        markers = authenticated_markers(issue_number, client.comments)
        assert [(item.issue_number, item.state) for item in markers] == [
            (issue_number, "STARTED"),
            (issue_number, "COMPLETED"),
        ]


def test_live_issue_number_mismatch_is_rejected_before_snapshot_build(monkeypatch):
    client = _Client(39)
    client.current_issue_number = 40

    def forbidden_build(**kwargs):
        raise AssertionError("mismatched live Issue identity must not build E1/E3")

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", forbidden_build
    )

    result = _run(client, 39, workspace="/synthetic/runner-temp/39-wrong-number")

    assert result.outcome == "REJECTED"
    assert result.snapshot_id is None
    assert client.issue_reads == 1
    markers = authenticated_markers(39, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"invalid_issue_record"' in client.comments[-1]["body"]


def test_live_issue_renamed_to_reserved_synthetic_title_is_rejected_before_snapshot_build(monkeypatch):
    client = _Client(37)
    client.current_title = "[SFRA] [SYNTHETIC-TEST] retitled after opened webhook"

    def forbidden_build(**kwargs):
        raise AssertionError("reserved live Issue title must not build E1/E3")

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", forbidden_build
    )

    result = _run(client, 37, workspace="/synthetic/runner-temp/37-retitled")

    assert result.outcome == "REJECTED"
    assert result.snapshot_id is None
    assert client.issue_reads == 1
    markers = authenticated_markers(37, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"invalid_issue_record"' in client.comments[-1]["body"]


def test_live_issue_renamed_after_preflight_is_rejected_at_worker_entry(monkeypatch):
    client = _Client(38)
    client.title_sequence = [
        "[SFRA] synthetic delivery recovery",
        "[SFRA] [SYNTHETIC-TEST] retitled during composition build",
    ]
    builds = 0
    composition = _composition(BODY)

    def build(**kwargs):
        nonlocal builds
        builds += 1
        return composition

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(client, 38, workspace="/synthetic/runner-temp/38-retitled")

    assert result.outcome == "REJECTED"
    assert result.snapshot_id == composition.snapshot.ref.snapshot_id
    assert builds == 1
    assert client.issue_reads == 2
    assert composition.worker.calls == 0
    markers = authenticated_markers(38, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"invalid_issue_record"' in client.comments[-1]["body"]


def test_live_issue_identity_changes_after_preflight_are_rejected_at_worker_entry(monkeypatch):
    client = _Client(40)
    client.number_sequence = [40, 41]
    builds = 0
    composition = _composition(BODY)

    def build(**kwargs):
        nonlocal builds
        builds += 1
        return composition

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(client, 40, workspace="/synthetic/runner-temp/40-identity-race")

    assert result.outcome == "REJECTED"
    assert result.snapshot_id == composition.snapshot.ref.snapshot_id
    assert builds == 1
    assert client.issue_reads == 2
    assert composition.worker.calls == 0
    markers = authenticated_markers(40, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"invalid_issue_record"' in client.comments[-1]["body"]


def test_reserved_synthetic_retitle_at_core_issue_read_is_rejected(monkeypatch):
    client = _Client(43)
    client.title_sequence = [
        "[SFRA] synthetic delivery recovery",
        "[SFRA] synthetic delivery recovery",
        "[SFRA] [SYNTHETIC-TEST] retitled after the worker guard",
    ]
    snapshot_ref = SnapshotRef(
        vault_commit_sha=SOURCE_SHA,
        sidecar_commit_sha="c" * 40,
        manifest_sha256="sha256:" + "d" * 64,
    )
    snapshot = SimpleNamespace(ref=snapshot_ref, verify_current=lambda: None)

    class ForbiddenApplication:
        def search(self, request):
            raise AssertionError("reserved synthetic Issue must not reach SearchVault")

        def read(self, request):
            raise AssertionError("reserved synthetic Issue must not reach ReadSource")

    status_store = InMemoryTransportStatusStore()
    core_workers = []

    def build(**kwargs):
        worker = IssueWorkerCore(
            issue_reader=kwargs["issue_reader"],
            status_store=status_store,
            search_application=ForbiddenApplication(),
            read_source_application=ForbiddenApplication(),
        )
        core_workers.append(worker)
        return SimpleNamespace(
            snapshot=snapshot,
            worker=worker,
            project_response=lambda operation: None,
        )

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(
        client,
        43,
        workspace="/synthetic/runner-temp/43-core-reader-retitle",
    )

    assert result.outcome == "REJECTED"
    assert result.snapshot_id == snapshot_ref.snapshot_id
    assert len(core_workers) == 1
    # Reads: early preflight, outer execution-edge guard, then the actual
    # IssueReader call made by IssueWorkerCore. The third read sees the retitle.
    assert client.issue_reads == 3
    status = status_store.get_status(43)
    assert status is not None
    assert status.transport_status == "REJECTED"
    assert status.error_code == "wrong_title_prefix"
    markers = authenticated_markers(43, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"wrong_title_prefix"' in client.comments[-1]["body"]


def test_body_changed_at_core_issue_read_is_rejected_before_application_call(monkeypatch):
    client = _Client(44)
    tampered_body = BODY.replace(
        "synthetic delivery recovery",
        "tampered after the final preflight",
    )
    assert tampered_body != BODY
    # The first GET is the early preflight, the second is the execution-edge
    # worker guard, and only the third is consumed by IssueWorkerCore itself.
    client.body_sequence = [BODY, BODY, tampered_body]
    snapshot_ref = SnapshotRef(
        vault_commit_sha=SOURCE_SHA,
        sidecar_commit_sha="c" * 40,
        manifest_sha256="sha256:" + "d" * 64,
    )
    snapshot = SimpleNamespace(ref=snapshot_ref, verify_current=lambda: None)

    class ForbiddenApplication:
        calls = 0

        def search(self, request):
            self.calls += 1
            raise AssertionError("changed live body must not reach SearchVault")

        def read(self, request):
            self.calls += 1
            raise AssertionError("changed live body must not reach ReadSource")

    application = ForbiddenApplication()
    status_store = None

    def build(**kwargs):
        nonlocal status_store
        from sfra_web_adapter.ports import GitHubCommentStatusStore

        status_store = GitHubCommentStatusStore(client)
        worker = IssueWorkerCore(
            issue_reader=kwargs["issue_reader"],
            status_store=status_store,
            search_application=application,
            read_source_application=application,
        )
        return SimpleNamespace(
            snapshot=snapshot,
            worker=worker,
            project_response=lambda operation: None,
        )

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(
        client,
        44,
        workspace="/synthetic/runner-temp/44-core-reader-body-change",
    )

    assert result.outcome == "REJECTED"
    assert result.snapshot_id == snapshot_ref.snapshot_id
    assert client.issue_reads == 3
    assert status_store is not None
    status = status_store.get_status(44)
    assert status is not None
    assert status.transport_status == "REJECTED"
    assert status.error_code == "request_body_changed"
    assert application.calls == 0
    markers = authenticated_markers(44, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert markers[0].body_sha256 == markers[1].body_sha256
    assert client.comment_writes == 2
    assert '"error_code":"request_body_changed"' in client.comments[-1]["body"]


def test_failed_terminal_marker_is_not_retried_or_rebuilt(monkeypatch):
    digest = hashlib.sha256(BODY.encode("utf-8")).hexdigest()
    client = _Client(34)
    client.comments.append(_marker(34, digest, "FAILED"))

    def forbidden_build(**kwargs):
        raise AssertionError("a terminal FAILED marker must not rebuild E1/E3")

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", forbidden_build
    )

    result = _run(client, 34, workspace="/synthetic/runner-temp/34-failed")

    assert result.outcome == "terminal_state"
    assert result.snapshot_id is None
    assert client.issue_reads == 0
    assert client.comment_writes == 0
    assert [marker.state for marker in authenticated_markers(34, client.comments)] == [
        "FAILED"
    ]


def test_rejected_terminal_marker_is_not_retried_or_rebuilt(monkeypatch):
    digest = hashlib.sha256(BODY.encode("utf-8")).hexdigest()
    client = _Client(35)
    client.comments.append(_marker(35, digest, "REJECTED"))

    def forbidden_build(**kwargs):
        raise AssertionError("a terminal REJECTED marker must not rebuild E1/E3")

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", forbidden_build
    )

    result = _run(client, 35, workspace="/synthetic/runner-temp/35-rejected")

    assert result.outcome == "terminal_state"
    assert result.snapshot_id is None
    assert client.issue_reads == 0
    assert client.comment_writes == 0
    assert [marker.state for marker in authenticated_markers(35, client.comments)] == [
        "REJECTED"
    ]


def test_linked_new_issue_has_an_independent_ledger_for_manual_recovery():
    original_body = BODY.encode("utf-8")
    original_digest = hashlib.sha256(original_body).hexdigest()
    new_body = BODY.replace(
        REQUEST_ID, "a25c4e9c-5c64-4a73-ae54-e989a477e9e1"
    ).encode("utf-8")
    prior_issue_history = [_marker(36, original_digest, "FAILED")]

    decision = MarkerLedger().inspect(
        issue_number=37,
        body=new_body,
        comments=prior_issue_history,
    )

    assert decision.action == "START"
    assert decision.reason == "first_observation"
    assert decision.marker is not None
    assert "issue=37" in decision.marker
    assert decision.body_sha256 == hashlib.sha256(new_body).hexdigest()


def test_issue_number_changed_at_core_issue_read_is_rejected(monkeypatch):
    client = _Client(45)
    # Early preflight and outer execution-edge guard see the correct Issue.
    # The third GET is performed by IssueWorkerCore's own IssueReaderPort.
    client.number_sequence = [45, 45, 46]
    snapshot_ref = SnapshotRef(
        vault_commit_sha=SOURCE_SHA,
        sidecar_commit_sha="c" * 40,
        manifest_sha256="sha256:" + "d" * 64,
    )
    snapshot = SimpleNamespace(ref=snapshot_ref, verify_current=lambda: None)

    class ForbiddenApplication:
        calls = 0

        def search(self, request):
            self.calls += 1
            raise AssertionError("mismatched core Issue identity must not reach SearchVault")

        def read(self, request):
            self.calls += 1
            raise AssertionError("mismatched core Issue identity must not reach ReadSource")

    application = ForbiddenApplication()
    status_store = None

    def build(**kwargs):
        nonlocal status_store
        status_store = InMemoryTransportStatusStore()
        worker = IssueWorkerCore(
            issue_reader=kwargs["issue_reader"],
            status_store=status_store,
            search_application=application,
            read_source_application=application,
        )
        return SimpleNamespace(
            snapshot=snapshot,
            worker=worker,
            project_response=lambda operation: None,
        )

    monkeypatch.setattr(github_worker, "build_ephemeral_w1_composition", build)

    result = _run(
        client,
        45,
        workspace="/synthetic/runner-temp/45-core-reader-number-change",
    )

    assert result.outcome == "REJECTED"
    assert result.snapshot_id == snapshot_ref.snapshot_id
    assert client.issue_reads == 3
    assert status_store is not None
    status = status_store.get_status(45)
    assert status is not None
    assert status.transport_status == "REJECTED"
    assert status.error_code == "wrong_title_prefix"
    assert application.calls == 0
    markers = authenticated_markers(45, client.comments)
    assert [marker.state for marker in markers] == ["STARTED", "REJECTED"]
    assert client.comment_writes == 2
    assert '"error_code":"wrong_title_prefix"' in client.comments[-1]["body"]
