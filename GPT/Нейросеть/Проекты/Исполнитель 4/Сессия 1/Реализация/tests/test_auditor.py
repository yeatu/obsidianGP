import hashlib
import json
import sys

import pytest

from sfra_memory.auditor import MemoryAuditError, MemoryAuditor
from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.github_gitdata import GitBlobEntry
from sfra_memory.store import MemoryStore


BRANCH = "sfra-memory"
INITIAL_HEAD = "0" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
LEDGER_PATH = "memory/v1/ledger/HEAD.json"
TAXONOMY_PATH = "memory/v1/taxonomy/core-v1.json"
EVENT_SCHEMA_PATH = "memory/v1/schemas/event.schema.json"
CATALOGUE_SCHEMA_PATH = "memory/v1/schemas/catalogue.schema.json"
TAXONOMY_SCHEMA_PATH = "memory/v1/schemas/facet-taxonomy.schema.json"
INTERACTION_SCHEMA_PATH = "memory/v1/schemas/interaction-record.schema.json"
KNOWLEDGE_SCHEMA_PATH = "memory/v1/schemas/knowledge-record.schema.json"
ARTIFACT_SCHEMA_PATH = "memory/v1/schemas/computation-artifact.schema.json"


def _schema_bundle():
    return {
        CATALOGUE_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "generation", "branch", "root", "taxonomy",
                "source_snapshots", "computation_artifacts", "knowledge_records",
                "interaction_records", "facet_assignments", "event_head", "updated_at",
            ],
            "properties": {
                "format": {"const": "sfra.memory.catalogue.v1"},
                "schema_version": {"const": 1},
                "generation": {"type": "integer", "minimum": 0},
                "branch": {"const": BRANCH},
                "root": {"const": "memory/v1"},
                "taxonomy": {"type": "object"},
                "source_snapshots": {"type": "array"},
                "computation_artifacts": {"type": "array"},
                "knowledge_records": {"type": "array"},
                "interaction_records": {"type": "array"},
                "facet_assignments": {"type": "array"},
                "event_head": {"type": ["object", "null"]},
                "updated_at": {"type": ["string", "null"]},
            },
        },
        EVENT_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "event_id", "sequence", "event_type",
                "created_at", "actor", "target", "payload_sha256", "previous_event_sha256",
            ],
            "properties": {
                "format": {"const": "sfra.memory.event.v1"},
                "schema_version": {"const": 1},
                "event_id": {"type": "string", "minLength": 1},
                "sequence": {"type": "integer", "minimum": 1},
                "event_type": {
                    "enum": [
                        "knowledge_record_added", "interaction_record_added",
                        "computation_artifact_added", "facet_taxonomy_proposed",
                        "facet_taxonomy_activated", "facet_assignment_proposed",
                        "facet_assignment_reviewed", "decision_recorded",
                        "question_opened", "question_resolved", "object_superseded",
                        "catalogue_updated",
                    ]
                },
                "created_at": {"type": "string", "format": "date-time"},
                "actor": {"type": "object"},
                "target": {"type": "object"},
                "payload_sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "previous_event_sha256": {
                    "type": ["string", "null"],
                    "pattern": "^sha256:[0-9a-f]{64}$",
                },
                "metadata": {"type": "object"},
            },
        },
        TAXONOMY_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["format", "schema_version", "taxonomy_id", "version", "status", "facets"],
            "properties": {
                "format": {"const": "sfra.facet-taxonomy.v1"},
                "schema_version": {"const": 1},
                "taxonomy_id": {"type": "string"},
                "version": {"type": "integer", "minimum": 1},
                "status": {"enum": ["draft", "review", "active", "retired"]},
                "created_at": {"type": "string", "format": "date-time"},
                "parent_taxonomy": {"type": ["object", "null"]},
                "description": {"type": "string"},
                "review": {"type": "object"},
                "facets": {"type": "array"},
            },
        },
        KNOWLEDGE_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "record_id", "record_kind", "created_at",
                "source", "body", "facet_assignments",
            ],
            "properties": {
                "format": {"const": "sfra.knowledge-record.v1"},
                "schema_version": {"const": 1},
                "record_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "record_kind": {"type": "string"},
                "created_at": {"type": "string", "format": "date-time"},
                "source": {"type": ["object", "null"]},
                "body": {"type": "object"},
                "facet_assignments": {"type": "array"},
            },
        },
        INTERACTION_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "interaction_id", "session_id", "sequence",
                "capture_mode", "created_at", "participants", "entries", "state",
            ],
            "properties": {
                "format": {"const": "sfra.interaction-record.v1"},
                "schema_version": {"const": 1},
                "interaction_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "session_id": {"type": "string"},
                "sequence": {"type": "integer", "minimum": 1},
                "capture_mode": {"enum": ["full_transcript", "structured", "summary", "decision_log", "mixed"]},
                "created_at": {"type": "string", "format": "date-time"},
                "participants": {"type": "array", "minItems": 1},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "entry_id",
                            "entry_type",
                            "created_at",
                            "content",
                        ],
                        "properties": {
                            "entry_id": {"type": "string"},
                            "entry_type": {
                                "enum": [
                                    "message",
                                    "summary",
                                    "decision",
                                    "open_question",
                                    "intent",
                                    "constraint",
                                    "correction",
                                    "tool_event",
                                    "attachment_ref",
                                ]
                            },
                            "created_at": {"type": "string", "format": "date-time"},
                            "speaker_id": {"type": ["string", "null"]},
                            "content": {"type": "string"},
                            "content_format": {
                                "enum": ["plain_text", "markdown", "json", "reference"]
                            },
                            "reply_to": {"type": ["string", "null"]},
                            "attachments": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["media_type", "reference"],
                                    "properties": {
                                        "media_type": {"type": "string"},
                                        "reference": {"type": "string"},
                                        "sha256": {
                                            "type": ["string", "null"],
                                            "pattern": "^sha256:[0-9a-f]{64}$",
                                        },
                                        "byte_size": {
                                            "type": ["integer", "null"],
                                            "minimum": 0,
                                        },
                                    },
                                },
                            },
                            "tags": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "state": {"enum": ["open", "closed", "superseded", "archived"]},
                "transcript_payload": {"type": "object"},
            },
        },
        "memory/v1/schemas/facet-assignment.schema.json": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "assignment_id", "target", "taxonomy",
                "facet_id", "value", "state", "origin", "created_at", "evidence",
            ],
            "properties": {
                "format": {"const": "sfra.facet-assignment.v1"},
                "schema_version": {"const": 1},
                "assignment_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "target": {"type": "object"},
                "taxonomy": {"type": "object"},
                "facet_id": {"type": "string"},
                "value": {},
                "state": {"enum": ["proposed", "confirmed", "rejected", "disputed", "superseded"]},
                "origin": {"enum": ["user", "model", "rule", "importer", "reviewer"]},
                "created_at": {"type": "string", "format": "date-time"},
                "evidence": {"type": "array"},
                "review": {"type": ["object", "null"]},
                "supersedes": {"type": ["string", "null"]},
            },
        },
        ARTIFACT_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "artifact_id", "artifact_kind", "created_at",
                "source_binding", "producer", "payload",
            ],
            "properties": {
                "format": {"const": "sfra.computation-artifact.v1"},
                "schema_version": {"const": 1},
                "artifact_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "artifact_kind": {"type": "string"},
                "created_at": {"type": "string", "format": "date-time"},
                "source_binding": {"type": "object"},
                "producer": {"type": "object"},
                "payload": {"type": "object"},
            },
        },
    }


def _core_taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-09T00:00:00Z",
        "parent_taxonomy": None,
        "description": "Domain-neutral draft taxonomy.",
        "facets": [
            {
                "facet_id": "subject",
                "parent_id": None,
                "label": "Subject",
                "definition": "The subject of a record.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "subject.person", "label": "Person"}],
                "applies_to": ["interaction"],
                "cardinality": "many",
            }
        ],
    }


class AuditPort:
    def __init__(self):
        taxonomy = _core_taxonomy()
        taxonomy_raw = canonical_json_bytes(taxonomy)
        self.head = INITIAL_HEAD
        files = {
            path: canonical_json_bytes(schema)
            for path, schema in _schema_bundle().items()
        }
        files[TAXONOMY_PATH] = taxonomy_raw
        files[CATALOGUE_PATH] = canonical_json_bytes({
            "format": "sfra.memory.catalogue.v1",
            "schema_version": 1,
            "generation": 0,
            "branch": BRANCH,
            "root": "memory/v1",
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 1,
                "path": TAXONOMY_PATH,
                "sha256": None,
                "status": "draft",
            },
            "source_snapshots": [],
            "computation_artifacts": [],
            "knowledge_records": [],
            "interaction_records": [],
            "facet_assignments": [],
            "event_head": None,
            "updated_at": None,
        })
        files[LEDGER_PATH] = canonical_json_bytes({
            "format": "sfra.memory.event-head.v1",
            "schema_version": 1,
            "sequence": 0,
            "event_id": None,
            "event_sha256": None,
            "previous_event_sha256": None,
        })
        self.snapshots = {self.head: files}
        self.commit_count = 0

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def list_paths(self, commit_sha, prefix="memory/v1/"):
        assert commit_sha in self.snapshots
        assert prefix == "memory/v1/"
        return tuple(sorted(path for path in self.snapshots[commit_sha] if path.startswith(prefix)))

    def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
        assert branch == BRANCH
        if expected_head != self.head:
            from sfra_memory.github_gitdata import BranchConflict
            raise BranchConflict("stale audit test writer")
        self.commit_count += 1
        next_head = f"{self.commit_count:040x}"
        files = dict(self.snapshots[self.head])
        files.update(updates)
        self.snapshots[next_head] = files
        self.head = next_head
        return next_head


def _sample_interaction(content, *, sequence=1):
    return {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "audit-session",
        "sequence": sequence,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-09T12:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [{
            "entry_id": f"turn-{sequence}",
            "entry_type": "message",
            "created_at": "2026-12-09T12:00:00Z",
            "speaker_id": "owner",
            "content": content,
            "content_format": "plain_text",
        }],
        "state": "open",
    }


@pytest.mark.parametrize(
    "invalid_commit_sha",
    ["", False, 0, [], {}, "not-a-git-sha"],
    ids=["empty-string", "false", "zero", "empty-list", "empty-mapping", "malformed-string"],
)
def test_explicit_invalid_commit_sha_is_rejected_before_branch_or_snapshot_lookup(
    invalid_commit_sha: object,
    monkeypatch: pytest.MonkeyPatch,
):
    port = AuditPort()

    def unexpected_lookup(*_args, **_kwargs):
        raise AssertionError("invalid explicit commit must not trigger a fallback lookup")

    monkeypatch.setattr(port, "branch_head", unexpected_lookup)
    monkeypatch.setattr(port, "list_paths", unexpected_lookup)

    with pytest.raises(MemoryAuditError, match="commit SHA is invalid"):
        MemoryAuditor(port).audit(commit_sha=invalid_commit_sha)  # type: ignore[arg-type]


def test_auditor_accepts_exact_empty_bootstrap_snapshot():
    port = AuditPort()
    report = MemoryAuditor(port).audit()
    assert report["empty_bootstrap"] is True
    assert report["generation"] == 0
    assert report["events_verified"] == 0
    assert report["objects_verified"] == 0
    assert report["current_taxonomy"]["status"] == "draft"


class BudgetedNetworkAuditPort:
    network_backed = True

    def __init__(self, local_port):
        self.local_port = local_port
        self.api_budgets = []
        self.tree_budgets = []
        self.blob_reads = 0
        self.legacy_reads = 0

    def branch_head_with_budget(self, branch, *, request_budget):
        assert branch == BRANCH
        self.api_budgets.append(request_budget)
        request_budget.consume()
        return self.local_port.branch_head(branch)

    def iter_file_entries(
        self,
        commit_sha,
        prefix,
        *,
        tree_get_budget,
        request_budget,
    ):
        assert prefix == "memory/v1/"
        self.tree_budgets.append((tree_get_budget, request_budget))
        tree_get_budget.consume()
        for path, raw in sorted(self.local_port.snapshots[commit_sha].items()):
            header = f"blob {len(raw)}\x00".encode("ascii")
            blob_sha = hashlib.sha1(header + raw).hexdigest()
            yield GitBlobEntry(
                commit_sha=commit_sha,
                path=path,
                blob_sha=blob_sha,
                size=len(raw),
                _signature="synthetic-entry",
            )

    def read_blob_entry(self, entry, *, request_budget):
        self.api_budgets.append(request_budget)
        request_budget.consume()
        self.blob_reads += 1
        raw = self.local_port.snapshots[entry.commit_sha].get(entry.path)
        assert raw is not None
        return raw

    def list_paths(self, *_args, **_kwargs):
        self.legacy_reads += 1
        raise AssertionError("network-backed audit must not use legacy list_paths")

    def read_file(self, *_args, **_kwargs):
        self.legacy_reads += 1
        raise AssertionError("network-backed audit must not use unbudgeted read_file")


def test_local_memory_audit_uses_one_snapshot_for_branch_inventory_and_file_readers() -> None:
    delegate = AuditPort()

    class OneShotLocalAuditPort:
        network_backed = False
        is_network_backed = False

        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}
            self.read_calls = 0

        def _capture(self, name: str, reader):
            count = self.lookups.get(name, 0) + 1
            self.lookups[name] = count
            if count > 1:
                raise RuntimeError(f"local {name} descriptor was resolved twice")
            return reader

        @property
        def branch_head(self):
            return self._capture("branch_head", delegate.branch_head)

        @property
        def list_paths(self):
            return self._capture("list_paths", delegate.list_paths)

        @property
        def read_file(self):
            def tracked_read(commit_sha: str, exact_path: str):
                self.read_calls += 1
                return delegate.read_file(commit_sha, exact_path)
            return self._capture("read_file", tracked_read)

        @property
        def branch_head_with_budget(self):
            raise AssertionError("explicit local audit must skip budgeted branch reader")

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("explicit local audit must skip budgeted exact reader")

        @property
        def iter_file_entries(self):
            raise AssertionError("explicit local audit must skip blob-entry iterator")

        @property
        def read_blob_entry(self):
            raise AssertionError("explicit local audit must skip blob-entry reader")

    port = OneShotLocalAuditPort()
    report = MemoryAuditor(port).audit()

    assert report["empty_bootstrap"] is True
    assert port.lookups == {
        "branch_head": 1,
        "list_paths": 1,
        "read_file": 1,
    }
    assert port.read_calls > 0
    assert delegate.head == INITIAL_HEAD


def test_network_memory_audit_snapshots_budgeted_read_capabilities_once() -> None:
    delegate = BudgetedNetworkAuditPort(AuditPort())

    class OneShotNetworkAuditPort:
        network_backed = True

        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}

        def __getattr__(self, name: str):
            if name in {
                "branch_head_with_budget",
                "read_file_streaming_with_budget",
                "iter_file_entries",
                "read_blob_entry",
            }:
                count = self.lookups.get(name, 0) + 1
                self.lookups[name] = count
                if count > 1:
                    raise RuntimeError(f"network {name} descriptor was resolved twice")
                return getattr(delegate, name, None)
            return getattr(delegate, name)

    port = OneShotNetworkAuditPort()
    report = MemoryAuditor(port).audit()

    assert report["empty_bootstrap"] is True
    assert report["api_gets_used"] == 2 + delegate.blob_reads
    assert port.lookups == {
        "branch_head_with_budget": 1,
        "read_file_streaming_with_budget": 1,
        "iter_file_entries": 1,
        "read_blob_entry": 1,
    }
    assert delegate.blob_reads > 0
    assert delegate.api_budgets
    assert len({id(budget) for budget in delegate.api_budgets}) == 1
    assert len(delegate.tree_budgets) == 1
    tree_budget, api_budget = delegate.tree_budgets[0]
    assert tree_budget.parent is api_budget
    assert delegate.api_budgets[0] is api_budget


def test_auditor_uses_one_shared_api_budget_for_network_inventory_and_blobs():
    network_port = BudgetedNetworkAuditPort(AuditPort())

    report = MemoryAuditor(network_port).audit()

    assert report["empty_bootstrap"] is True
    assert report["api_gets_limit"] == 800
    assert report["api_gets_used"] == 2 + network_port.blob_reads
    assert network_port.blob_reads > 0
    assert network_port.legacy_reads == 0
    assert network_port.api_budgets
    assert len({id(budget) for budget in network_port.api_budgets}) == 1
    assert len(network_port.tree_budgets) == 1
    tree_budget, api_budget = network_port.tree_budgets[0]
    assert tree_budget.parent is api_budget
    assert network_port.api_budgets[0] is api_budget


def test_auditor_rejects_network_snapshot_when_shared_api_budget_is_exhausted():
    network_port = BudgetedNetworkAuditPort(AuditPort())

    with pytest.raises(MemoryAuditError, match="bounded memory audit inventory"):
        MemoryAuditor(network_port, max_api_gets=1).audit()

    assert network_port.blob_reads == 0
    assert network_port.legacy_reads == 0
    assert network_port.api_budgets
    assert len({id(budget) for budget in network_port.api_budgets}) == 1


def test_auditor_rejects_invalid_memory_audit_api_budget():
    for value in (True, 0, -1, 4_097, "800"):
        with pytest.raises(ValueError, match="max_api_gets"):
            MemoryAuditor(AuditPort(), max_api_gets=value)


def test_auditor_verifies_event_chain_and_catalogue_after_multiple_writes():
    port = AuditPort()
    store = MemoryStore(port)
    store.append_record(
        _sample_interaction("first saved message"),
        record_kind="interaction_record",
        event_id="audit-turn-1",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record(
        _sample_interaction("second saved message", sequence=2),
        record_kind="interaction_record",
        event_id="audit-turn-2",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    report = MemoryAuditor(port).audit()
    assert report["generation"] == 2
    assert report["events_verified"] == 2
    assert report["objects_verified"] == 2
    assert report["empty_bootstrap"] is False


def test_auditor_detects_a_broken_previous_event_hash():
    port = AuditPort()
    store = MemoryStore(port)
    store.append_record(
        _sample_interaction("first saved message"),
        record_kind="interaction_record",
        event_id="audit-turn-1",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record(
        _sample_interaction("second saved message", sequence=2),
        record_kind="interaction_record",
        event_id="audit-turn-2",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    files = port.snapshots[port.head]
    event_path = "memory/v1/events/audit-turn-2.json"
    event = json.loads(files[event_path])
    event["previous_event_sha256"] = "sha256:" + "f" * 64
    files[event_path] = canonical_json_bytes(event)
    with pytest.raises(MemoryAuditError, match="hash chain"):
        MemoryAuditor(port).audit()


def test_auditor_detects_an_object_digest_mismatch():
    port = AuditPort()
    store = MemoryStore(port)
    result = store.append_record(
        _sample_interaction("saved message"),
        record_kind="interaction_record",
        event_id="audit-tampered-object",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    files = port.snapshots[port.head]
    files[result.object_path] = canonical_json_bytes({"tampered": True})
    with pytest.raises(MemoryAuditError, match="digest verification"):
        MemoryAuditor(port).audit()


def test_auditor_verifies_large_interaction_payload_chunks():
    port = AuditPort()
    store = MemoryStore(port)
    record = _sample_interaction("large transcript content")
    record["entries"] = [
        {
            "entry_id": "turn-large",
            "entry_type": "message",
            "created_at": "2026-12-09T12:00:00Z",
            "speaker_id": "owner",
            "content": "x" * 260_000,
            "content_format": "plain_text",
        }
    ]
    store.append_interaction_record(
        record,
        event_id="audit-large-transcript",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
    )
    report = MemoryAuditor(port).audit()
    assert report["events_verified"] == 1
    assert report["payload_chunks_verified"] == 1



def test_auditor_taxonomy_path_rejects_overlong_input_before_splitting():
    import tracemalloc

    from sfra_memory.github_gitdata import MAX_MEMORY_PATH_LENGTH

    path = "memory/v1/taxonomy/" + ("xy/" * 300_000) + "xy"
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        assert not MemoryAuditor._taxonomy_path_is_safe(path)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()
    assert len(path) > MAX_MEMORY_PATH_LENGTH


def test_auditor_checks_taxonomy_proposal_activation_and_assignment_lineage():
    port = AuditPort()
    store = MemoryStore(port)
    initial_raw = port.read_file(port.head, TAXONOMY_PATH)
    initial_digest = content_digest(initial_raw)
    created_at = "2026-12-09T14:00:00Z"
    proposed = _core_taxonomy()
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "description": "Review taxonomy v2.",
    })
    proposal_result = store.propose_taxonomy(
        proposed,
        event_id="audit-taxonomy-proposal",
        actor_type="user",
        actor_id="yeatu",
        created_at=created_at,
    )
    activation_time = "2026-12-09T14:15:00Z"
    activation_result = store.activate_taxonomy(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="yeatu",
        reviewed_at=activation_time,
        event_id="audit-taxonomy-activation",
        actor_type="user",
        actor_id="yeatu",
        created_at=activation_time,
    )
    active_catalogue = json.loads(port.read_file(port.head, CATALOGUE_PATH))
    active_digest = active_catalogue["taxonomy"]["sha256"]
    proposed_assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "interaction",
            "target_id": "audit-session",
            "content_hash": None,
            "source_commit_sha": None,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "taxonomy_sha256": active_digest,
        },
        "facet_id": "subject",
        "value": "subject.person",
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.9,
        "created_at": activation_time,
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "auditor-e2e"}],
        "review": None,
    }
    facet_proposal = store.append_record(
        proposed_assignment,
        record_kind="facet_assignment",
        event_id="audit-facet-proposed",
        actor_type="system",
        actor_id="sfra-tool",
        created_at=activation_time,
        target_type="interaction",
    )
    assignment = {
        **proposed_assignment,
        "state": "confirmed",
        "origin": "reviewer",
        "confidence": 1.0,
        "supersedes": facet_proposal.logical_id,
        "evidence": [{"evidence_type": "human_review", "reference": "auditor-e2e"}],
        "review": {
            "reviewer": "yeatu",
            "reviewed_at": activation_time,
            "outcome": "confirmed",
        },
    }
    store.append_record(
        assignment,
        record_kind="facet_assignment",
        event_id="audit-facet-confirmed",
        actor_type="user",
        actor_id="yeatu",
        created_at=activation_time,
        target_type="interaction",
    )

    report = MemoryAuditor(port).audit()
    assert proposal_result.sequence == 1
    assert activation_result.sequence == 2
    assert facet_proposal.sequence == 3
    assert report["events_verified"] == 4
    assert report["taxonomy_snapshots_verified"] == 3
    assert report["generation"] == 4
    assert report["current_taxonomy"]["status"] == "active"


def test_auditor_rejects_assignment_to_a_future_taxonomy_version():
    port = AuditPort()
    created_at = "2026-12-09T12:00:00Z"
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "interaction",
            "target_id": "future-taxonomy-record",
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
        },
        "facet_id": "subject",
        "value": "subject.person",
        "state": "proposed",
        "origin": "model",
        "created_at": created_at,
        "evidence": [],
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    object_bytes = canonical_json_bytes(assignment)
    object_digest = content_digest(object_bytes)
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": "future-taxonomy-assignment",
        "sequence": 1,
        "event_type": "facet_assignment_proposed",
        "created_at": created_at,
        "actor": {"actor_type": "system", "actor_id": "auditor-fixture"},
        "target": {
            "target_type": "interaction",
            "target_id": assignment["assignment_id"],
        },
        "payload_sha256": object_digest,
        "previous_event_sha256": None,
        "metadata": {"record_kind": "facet_assignment"},
    }
    event_bytes = canonical_json_bytes(event)
    event_digest = content_digest(event_bytes)
    files = port.snapshots[port.head]
    files[
        f"memory/v1/objects/sha256/{object_digest.split(':', 1)[1]}.json"
    ] = object_bytes
    files["memory/v1/events/future-taxonomy-assignment.json"] = event_bytes
    catalogue = json.loads(files[CATALOGUE_PATH])
    catalogue["generation"] = 1
    catalogue["facet_assignments"] = [object_digest]
    catalogue["event_head"] = {
        "sequence": 1,
        "event_id": "future-taxonomy-assignment",
        "event_sha256": event_digest,
    }
    catalogue["updated_at"] = created_at
    files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    files[LEDGER_PATH] = canonical_json_bytes({
        "format": "sfra.memory.event-head.v1",
        "schema_version": 1,
        "sequence": 1,
        "event_id": "future-taxonomy-assignment",
        "event_sha256": event_digest,
        "previous_event_sha256": None,
    })

    with pytest.raises(MemoryAuditError, match="current at its event sequence"):
        MemoryAuditor(port).audit()



def test_auditor_verifies_chunked_computation_artifact_payload():
    port = AuditPort()
    store = MemoryStore(port)
    payload = b"artifact-payload-" * 16_000
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0"},
        "payload": {"media_type": "application/vnd.sfra.context-pack+json"},
    }
    store.append_artifact_payload(
        record,
        payload,
        event_id="audit-context-pack",
        actor_type="assistant",
        actor_id="assistant",
        created_at="2026-12-09T12:00:00Z",
    )
    report = MemoryAuditor(port).audit()
    assert report["events_verified"] == 1
    assert report["objects_verified"] == 1
    assert report["payload_chunks_verified"] == 1



def test_auditor_streams_only_bounded_entity_registry_metadata(monkeypatch):
    import gc
    import weakref

    import sfra_memory.auditor as auditor_module
    from sfra_memory.entity_registry import entity_id_for, relation_id_for
    from sfra_memory.entity_registry_stream import EntityRegistryStreamAudit

    observed_audits = []
    record_refs = []

    class TrackedRecord(dict):
        __slots__ = ("__weakref__",)

    original_read_object = auditor_module.MemoryAuditor._read_object

    def tracked_read_object(self, head, digest):
        record, raw = original_read_object(self, head, digest)
        tracked = TrackedRecord(record)
        record_refs.append(weakref.ref(tracked))
        return tracked, raw

    monkeypatch.setattr(
        auditor_module.MemoryAuditor,
        "_read_object",
        tracked_read_object,
    )

    class ObservedEntityRegistryAudit:
        def __init__(self):
            self.delegate = EntityRegistryStreamAudit()
            self.input_summary = []
            self.summary = None
            observed_audits.append(self)

        def add_knowledge_record(self, record):
            self.input_summary.append((
                record.get("record_kind"),
                len(record.get("body", {}).get("content", "")),
            ))
            self.delegate.add_knowledge_record(record)

        def validate(self):
            # All event payloads must have been released before the bounded
            # registry metadata is finalized, including the final loop item.
            gc.collect()
            assert len(record_refs) == 4
            assert all(reference() is None for reference in record_refs)
            self.summary = self.delegate.validate()
            return self.summary

    monkeypatch.setattr(
        auditor_module,
        "EntityRegistryStreamAudit",
        ObservedEntityRegistryAudit,
    )

    port = AuditPort()
    store = MemoryStore(port)

    def append_knowledge(record, event_id, target_type=None):
        if target_type is None:
            record_kind = record.get("record_kind")
            target_type = (
                record_kind
                if record_kind in {"entity", "relation"}
                else "knowledge_record"
            )
        store.append_record(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="user",
            actor_id="yeatu",
            created_at=record["created_at"],
            target_type=target_type,
        )

    def entity_record(identity_key, label):
        identity = {
            "namespace": "sfra",
            "entity_type": "person",
            "identity_key": identity_key,
        }
        descriptor = {
            "entity_id": entity_id_for(**identity),
            **identity,
            "preferred_label": label,
            "aliases": [],
        }
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_kind": "entity",
            "created_at": "2026-12-09T12:00:00Z",
            "source": None,
            "body": {
                "label": label,
                "content": "synthetic entity description",
                "entity": descriptor,
            },
            "facet_assignments": [],
        }
        record["record_id"] = logical_record_id(record, "record_id")
        return record

    first = entity_record("fixture/person/one", "Person One")
    second = entity_record("fixture/person/two", "Person Two")
    append_knowledge(first, "auditor-entity-one")
    append_knowledge(second, "auditor-entity-two")

    relation_type = "part_of"
    relation_descriptor = {
        "relation_id": relation_id_for(
            relation_type,
            first["body"]["entity"]["entity_id"],
            second["body"]["entity"]["entity_id"],
            {},
        ),
        "relation_type": relation_type,
        "source_entity_id": first["body"]["entity"]["entity_id"],
        "target_entity_id": second["body"]["entity"]["entity_id"],
        "qualifiers": {},
    }
    relation = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": "2026-12-09T12:01:00Z",
        "source": None,
        "body": {
            "label": "Person One is part of Person Two",
            "content": "synthetic relation description",
            "relation": relation_descriptor,
        },
        "facet_assignments": [],
    }
    relation["record_id"] = logical_record_id(relation, "record_id")
    append_knowledge(relation, "auditor-relation-one")

    # Ordinary Knowledge payloads may be much larger than the identity
    # descriptors needed for Entity Registry validation. They must not be
    # retained by the registry accumulator after the per-record audit.
    note = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "note",
        "created_at": "2026-12-09T12:02:00Z",
        "source": None,
        "body": {
            "label": "Large ordinary knowledge note",
            "content": "synthetic-note-content-" * 12_000,
        },
        "facet_assignments": [],
    }
    note["record_id"] = logical_record_id(note, "record_id")
    append_knowledge(note, "auditor-large-knowledge-note")

    report = MemoryAuditor(port).audit()

    assert report["events_verified"] == 4
    assert report["objects_verified"] == 4
    assert len(observed_audits) == 1
    observed = observed_audits[0]
    assert [kind for kind, _size in observed.input_summary] == [
        "entity",
        "entity",
        "relation",
    ]
    assert observed.summary == {
        "entity_revision_count": 2,
        "entity_count": 2,
        "relation_revision_count": 1,
        "relation_count": 1,
    }
    assert len(observed.delegate._entities) == 2
    assert len(observed.delegate._relations) == 1
    assert not hasattr(observed.delegate._entities[0], "body")
    assert not hasattr(observed.delegate._relations[0], "body")


def test_auditor_rejects_relation_event_before_entity_endpoints() -> None:
    from sfra_memory.entity_registry import entity_id_for, relation_id_for

    port = AuditPort()
    store = MemoryStore(port)

    def entity_record(identity_key: str, label: str) -> dict:
        identity = {
            "namespace": "sfra",
            "entity_type": "person",
            "identity_key": identity_key,
        }
        descriptor = {
            "entity_id": entity_id_for(**identity),
            **identity,
            "preferred_label": label,
            "aliases": [],
        }
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_kind": "entity",
            "created_at": "2026-12-09T12:00:00Z",
            "source": None,
            "body": {
                "label": label,
                "content": "synthetic entity description",
                "entity": descriptor,
            },
            "facet_assignments": [],
        }
        record["record_id"] = logical_record_id(record, "record_id")
        return record

    first = entity_record("event-order/person/one", "Person One")
    second = entity_record("event-order/person/two", "Person Two")
    relation_type = "part_of"
    relation_descriptor = {
        "relation_id": relation_id_for(
            relation_type,
            first["body"]["entity"]["entity_id"],
            second["body"]["entity"]["entity_id"],
            {},
        ),
        "relation_type": relation_type,
        "source_entity_id": first["body"]["entity"]["entity_id"],
        "target_entity_id": second["body"]["entity"]["entity_id"],
        "qualifiers": {},
    }
    relation = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": "2026-12-09T12:01:00Z",
        "source": None,
        "body": {
            "label": "Person One is part of Person Two",
            "content": "synthetic relation description",
            "relation": relation_descriptor,
        },
        "facet_assignments": [],
    }
    relation["record_id"] = logical_record_id(relation, "record_id")

    for record, event_id in (
        (first, "event-order-entity-one"),
        (second, "event-order-entity-two"),
        (relation, "event-order-relation"),
    ):
        store.append_record(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="user",
            actor_id="yeatu",
            created_at=record["created_at"],
            target_type=record["record_kind"],
        )

    # The normal writer only admits a relation after both endpoint entities.
    # Reorder the immutable event files to model a corrupted/imported history,
    # then recompute every event hash and both committed heads so the Auditor
    # reaches Entity Registry chronology validation rather than failing earlier
    # on an unrelated EventLedger hash-chain check.
    files = port.snapshots[port.head]
    event_ids = (
        "event-order-relation",
        "event-order-entity-one",
        "event-order-entity-two",
    )
    ordered_events = [
        json.loads(files[f"memory/v1/events/{event_id}.json"])
        for event_id in event_ids
    ]
    previous_digest = None
    final_digest = None
    for sequence, event in enumerate(ordered_events, start=1):
        event["sequence"] = sequence
        event["previous_event_sha256"] = previous_digest
        raw = canonical_json_bytes(event)
        files[f"memory/v1/events/{event['event_id']}.json"] = raw
        previous_digest = content_digest(raw)
        final_digest = previous_digest

    final_event = ordered_events[-1]
    catalogue = json.loads(files[CATALOGUE_PATH])
    catalogue["generation"] = len(ordered_events)
    catalogue["event_head"] = {
        "sequence": len(ordered_events),
        "event_id": final_event["event_id"],
        "event_sha256": final_digest,
    }
    catalogue["updated_at"] = final_event["created_at"]
    files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)

    ledger = json.loads(files[LEDGER_PATH])
    ledger.update({
        "sequence": len(ordered_events),
        "event_id": final_event["event_id"],
        "event_sha256": final_digest,
        "previous_event_sha256": final_event["previous_event_sha256"],
    })
    files[LEDGER_PATH] = canonical_json_bytes(ledger)

    with pytest.raises(MemoryAuditError, match="relation endpoints are invalid"):
        MemoryAuditor(port).audit()

def test_local_memory_audit_bounds_path_inventory_before_materializing_all_paths(monkeypatch):
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_MEMORY_AUDIT_PATHS", 2)
    port = AuditPort()
    yielded = 0

    def oversized_inventory(commit_sha, prefix="memory/v1/"):
        nonlocal yielded
        assert commit_sha == port.head
        assert prefix == "memory/v1/"
        for index in range(10):
            yielded += 1
            yield f"memory/v1/unknown/{index}"

    port.list_paths = oversized_inventory
    with pytest.raises(
        MemoryAuditError,
        match="configured path inventory limit",
    ):
        MemoryAuditor(port).audit()

    # One-item lookahead rejects the first entry beyond the configured bound.
    assert yielded == 3


def test_local_memory_audit_bounds_aggregate_path_bytes_before_file_reads(monkeypatch):
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_MEMORY_AUDIT_PATH_BYTES", 200)
    port = AuditPort()
    yielded = 0

    def oversized_path_inventory(commit_sha, prefix="memory/v1/"):
        nonlocal yielded
        assert commit_sha == port.head
        assert prefix == "memory/v1/"
        for suffix in ("a" * 80, "b" * 80, "c" * 30):
            yielded += 1
            yield "memory/v1/" + suffix

    port.list_paths = oversized_path_inventory
    with pytest.raises(
        MemoryAuditError,
        match="configured path-byte inventory limit",
    ):
        MemoryAuditor(port).audit()

    assert yielded == 3


@pytest.mark.parametrize(
    "invalid_path",
    [
        "memory/v1/events/../catalogue/current.json",
        "memory/v1/events" + chr(92) + "entry.json",
        "memory/v1/events/" + chr(0) + "entry.json",
        "memory/v1/events//entry.json",
    ],
)
def test_local_memory_audit_rejects_noncanonical_inventory_paths_before_reads(
    invalid_path: str,
) -> None:
    port = AuditPort()

    def invalid_inventory(commit_sha, prefix="memory/v1/"):
        assert commit_sha == port.head
        assert prefix == "memory/v1/"
        yield invalid_path

    port.list_paths = invalid_inventory
    with pytest.raises(MemoryAuditError, match="memory tree returned an invalid path"):
        MemoryAuditor(port).audit()


def test_network_backed_audit_bounds_path_inventory_during_streaming(monkeypatch):
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_MEMORY_AUDIT_PATHS", 2)
    commit_sha = "b" * 40

    class OversizedInventoryPort:
        network_backed = True

        def __init__(self):
            self.yielded_entries = 0

        def iter_file_entries(
            self,
            requested_commit,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert requested_commit == commit_sha
            tree_get_budget.consume()
            for index in range(10):
                self.yielded_entries += 1
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=f"{prefix}objects/sha256/{index:064x}.json",
                    blob_sha="a" * 40,
                    size=1,
                )

        def read_blob_entry(self, entry, *, request_budget):
            raise AssertionError("an oversized inventory must fail before blob reads")

    port = OversizedInventoryPort()

    with pytest.raises(
        MemoryAuditError,
        match="configured path inventory limit",
    ):
        MemoryAuditor(port, max_api_gets=20).audit(
            commit_sha=commit_sha,
        )

    assert port.yielded_entries == 3


@pytest.mark.parametrize(
    "unexpected_path",
    [
        "memory/v1/unknown/orphan.json",
        "memory/v1/schemas/unused.schema.json",
        "memory/v1/catalogue/previous.json",
        "memory/v1/ledger/orphan.json",
    ],
)
def test_memory_audit_rejects_unexpected_legacy_snapshot_paths(unexpected_path):
    port = AuditPort()
    port.snapshots[port.head][unexpected_path] = b"{}"

    with pytest.raises(
        MemoryAuditError,
        match="unexpected path outside supported v1 namespaces",
    ):
        MemoryAuditor(port).audit()


def test_network_audit_rejects_unexpected_path_before_blob_hydration():
    delegate = AuditPort()
    unexpected_path = "memory/v1/schemas/unused.schema.json"
    delegate.snapshots[delegate.head][unexpected_path] = b"{}"
    port = BudgetedNetworkAuditPort(delegate)

    with pytest.raises(
        MemoryAuditError,
        match="unexpected path outside supported v1 namespaces",
    ):
        MemoryAuditor(port).audit(commit_sha=delegate.head)

    assert port.blob_reads == 0
    assert port.legacy_reads == 0


def test_network_backed_audit_read_bounds_path_before_splitting():
    import tracemalloc

    from sfra_memory import auditor as auditor_module

    local_port = AuditPort()
    source = BudgetedNetworkAuditPort(local_port)
    port = auditor_module._BudgetedMemoryAuditPort(
        source,
        max_api_gets=32,
        capabilities={
            "branch_head_with_budget": source.branch_head_with_budget,
            "iter_file_entries": source.iter_file_entries,
            "read_blob_entry": source.read_blob_entry,
        },
        require_branch_head=True,
    )
    commit_sha = local_port.branch_head()
    port.list_paths(commit_sha)
    path = "memory/v1/" + ("xy/" * 300_000) + "xy"

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(MemoryAuditError, match="read path exceeds the configured path length limit"):
            port.read_file(commit_sha, path)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert source.blob_reads == 0


def test_network_backed_audit_enforces_per_path_length_before_blob_hydration():
    import tracemalloc

    from sfra_memory.github_gitdata import MAX_MEMORY_PATH_LENGTH, GitBlobEntry

    commit_sha = "b" * 40
    # 300,000 path components catch a late split-before-limit regression while
    # keeping the input string itself outside traced allocations.
    path = "memory/v1/" + ("xy/" * 300_000) + "xy"

    class OverlongInventoryPort:
        network_backed = True

        def __init__(self):
            self.yielded = 0
            self.blob_reads = 0

        def iter_file_entries(
            self,
            requested_commit,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert requested_commit == commit_sha
            assert prefix == "memory/v1/"
            tree_get_budget.consume()
            self.yielded += 1
            yield GitBlobEntry(
                commit_sha=commit_sha,
                path=path,
                blob_sha="a" * 40,
                size=1,
            )

        def read_blob_entry(self, entry, *, request_budget):
            self.blob_reads += 1
            raise AssertionError("an overlong inventory path must fail before blob hydration")

    port = OverlongInventoryPort()
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(MemoryAuditError, match="configured path length limit"):
            MemoryAuditor(port, max_api_gets=16).audit(commit_sha=commit_sha)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert len(path) > MAX_MEMORY_PATH_LENGTH
    assert port.yielded == 1
    assert port.blob_reads == 0


def test_network_backed_audit_bounds_aggregate_path_bytes(monkeypatch):
    import sfra_memory.auditor as auditor_module
    from sfra_memory.github_gitdata import GitBlobEntry

    monkeypatch.setattr(auditor_module, "_MAX_MEMORY_AUDIT_PATH_BYTES", 200)
    commit_sha = "b" * 40
    paths = [
        f"memory/v1/objects/sha256/{index:064x}.json"
        for index in range(3)
    ]

    class OversizedPathInventoryPort:
        network_backed = True

        def __init__(self):
            self.yielded_paths = []
            self.blob_reads = []

        def iter_file_entries(
            self,
            requested_commit,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert requested_commit == commit_sha
            assert prefix == "memory/v1/"
            tree_get_budget.consume()
            for index, path in enumerate(paths):
                self.yielded_paths.append(path)
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    blob_sha=f"{index + 1:040x}",
                    size=1,
                )

        def read_blob_entry(self, entry, *, request_budget):
            self.blob_reads.append(entry.path)
            raise AssertionError("path-byte exhaustion must fail before blob hydration")

    port = OversizedPathInventoryPort()
    with pytest.raises(
        MemoryAuditError,
        match="configured path-byte inventory limit",
    ):
        MemoryAuditor(port, max_api_gets=16).audit(commit_sha=commit_sha)

    assert len(port.yielded_paths) == 3
    assert sum(len(path.encode("utf-8")) for path in port.yielded_paths[:2]) <= 200
    assert sum(len(path.encode("utf-8")) for path in port.yielded_paths) > 200
    assert port.blob_reads == []

@pytest.mark.parametrize(
    "unexpected_path",
    [
        "memory/v1/events/nested/orphan.json",
        "memory/v1/objects/sha256/nested/orphan.json",
        "memory/v1/taxonomy/orphan.json",
        "memory/v1/interactions/chunks/nested/orphan.json",
        "memory/v1/artifacts/chunks/nested/orphan.json",
    ],
)
def test_memory_audit_rejects_malformed_paths_inside_dynamic_v1_namespaces(unexpected_path):
    port = AuditPort()
    port.snapshots[port.head][unexpected_path] = b"{}"

    with pytest.raises(MemoryAuditError):
        MemoryAuditor(port).audit()

def test_auditor_rejects_non_string_inventory_entries_before_deduplication():
    delegate = AuditPort()

    class UnhashablePath(str):
        __hash__ = None

    class MalformedInventoryPort:
        network_backed = False

        def branch_head(self, branch=BRANCH):
            return delegate.branch_head(branch)

        def read_file(self, commit_sha, path):
            return delegate.read_file(commit_sha, path)

        def list_paths(self, commit_sha, prefix="memory/v1/"):
            return (
                *delegate.list_paths(commit_sha, prefix),
                UnhashablePath("memory/v1/unknown/unhashable.json"),
            )

    with pytest.raises(
        MemoryAuditError,
        match="invalid non-string path",
    ):
        MemoryAuditor(MalformedInventoryPort()).audit()


@pytest.mark.parametrize(
    "capability",
    ("branch_head_with_budget", "iter_file_entries", "read_blob_entry"),
)
def test_network_memory_auditor_normalizes_capability_getter_failures_before_reads(
    capability: str,
) -> None:
    class UnreadableAuditPort:
        network_backed = True

        def __init__(self) -> None:
            self.calls: list[str] = []

        def _branch_head(self, branch: str = BRANCH, *, request_budget):
            self.calls.append("branch-head")
            return "f" * 40

        def _iter_file_entries(
            self,
            commit_sha: str,
            prefix: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.calls.append("path-iterator")
            return iter(())

        def _read_blob_entry(self, entry, *, request_budget):
            self.calls.append("blob-read")
            return b"{}"

        @property
        def branch_head_with_budget(self):
            if capability == "branch_head_with_budget":
                raise RuntimeError("untrusted branch capability getter")
            return self._branch_head

        @property
        def iter_file_entries(self):
            if capability == "iter_file_entries":
                raise RuntimeError("untrusted path iterator capability getter")
            return self._iter_file_entries

        @property
        def read_blob_entry(self):
            if capability == "read_blob_entry":
                raise RuntimeError("untrusted blob reader capability getter")
            return self._read_blob_entry

    port = UnreadableAuditPort()
    exact_commit = None if capability == "branch_head_with_budget" else "f" * 40
    with pytest.raises(
        MemoryAuditError,
        match="network-backed memory audit capability lookup failed",
    ) as exc:
        MemoryAuditor(port, max_api_gets=16).audit(exact_commit)

    assert "untrusted " not in str(exc.value)
    assert port.calls == []

@pytest.mark.parametrize(
    ("path", "expected_error"),
    [
        (CATALOGUE_PATH, "memory catalogue is not stored in canonical JSON form"),
        (LEDGER_PATH, "event ledger head is not stored in canonical JSON form"),
        (
            TAXONOMY_SCHEMA_PATH,
            "facet-taxonomy.schema.json schema is not stored in canonical JSON form",
        ),
        (TAXONOMY_PATH, "taxonomy snapshot is not stored in canonical JSON form"),
    ],
    ids=("catalogue", "ledger-head", "taxonomy-schema", "taxonomy-snapshot"),
)
def test_auditor_rejects_noncanonical_v1_state_documents(
    path: str,
    expected_error: str,
) -> None:
    port = AuditPort()
    raw = port.snapshots[port.head][path]
    parsed = json.loads(raw.decode("utf-8"))
    # Pretty JSON is semantically equivalent, but not the persisted canonical
    # representation. The old Auditor accepted these bytes after json.loads().
    port.snapshots[port.head][path] = (
        json.dumps(parsed, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")

    with pytest.raises(MemoryAuditError, match=expected_error):
        MemoryAuditor(port).audit()


def test_auditor_rejects_noncanonical_schema_bytes_before_schema_validation() -> None:
    port = AuditPort()
    raw = port.snapshots[port.head][EVENT_SCHEMA_PATH]
    port.snapshots[port.head][EVENT_SCHEMA_PATH] = raw + b" "

    with pytest.raises(
        MemoryAuditError,
        match="event.schema.json schema is not stored in canonical JSON form",
    ):
        MemoryAuditor(port).audit()

@pytest.mark.parametrize(
    ("total_size", "part_sizes", "expected_error"),
    [
        (1, (1, 1), "payload manifest chunk sizes exceed its declared total size"),
        (2, (1,), "payload manifest chunk sizes do not equal its declared total size"),
    ],
    ids=("declared-size-overrun", "declared-size-underrun"),
)
def test_auditor_preflights_all_payload_chunk_sizes_before_blob_reads(
    total_size: int,
    part_sizes: tuple[int, ...],
    expected_error: str,
) -> None:
    class TrackingPort:
        def __init__(self) -> None:
            self.reads: list[str] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.reads.append(path)
            return b"x"

    digests = [f"sha256:{letter * 64}" for letter in ("a", "b", "c")]
    parts = [
        {
            "path": f"memory/v1/artifacts/chunks/{digest.split(':', 1)[1]}.bin",
            "sha256": digest,
            "byte_size": byte_size,
        }
        for digest, byte_size in zip(digests, part_sizes)
    ]
    record = {
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": "sha256:" + "d" * 64,
            "byte_size": total_size,
            "parts": parts,
        }
    }
    port = TrackingPort()

    with pytest.raises(MemoryAuditError, match=expected_error):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=port,
            namespace="artifacts",
        )

    assert port.reads == []

def test_auditor_preflights_payload_chunk_reference_limit_before_blob_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_CHUNKS", 1)

    class TrackingPort:
        def __init__(self) -> None:
            self.reads: list[str] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.reads.append(path)
            return b"x"

    digests = ["sha256:" + letter * 64 for letter in ("a", "b")]
    record = {
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": "sha256:" + "c" * 64,
            "byte_size": 2,
            "parts": [
                {
                    "path": f"memory/v1/artifacts/chunks/{digest.split(':', 1)[1]}.bin",
                    "sha256": digest,
                    "byte_size": 1,
                }
                for digest in digests
            ],
        }
    }
    port = TrackingPort()

    with pytest.raises(
        MemoryAuditError,
        match="payload manifest exceeds the configured chunk reference limit",
    ):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=port,
            namespace="artifacts",
        )

    assert port.reads == []

def test_auditor_hashes_artifact_chunks_without_assembling_the_full_payload() -> None:
    import tracemalloc

    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    chunk_values = [
        bytes([index]) * MAX_BLOB_BYTES
        for index in range(12)
    ]
    content_digest_value = content_digest(b"".join(chunk_values))
    descriptors = []
    files = {}
    for chunk in chunk_values:
        digest = content_digest(chunk)
        path = f"memory/v1/artifacts/chunks/{digest.split(':', 1)[1]}.bin"
        descriptors.append({
            "path": path,
            "sha256": digest,
            "byte_size": len(chunk),
        })
        files[path] = chunk
    total_size = sum(len(chunk) for chunk in chunk_values)
    del chunk_values

    class LocalPayloadPort:
        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            return files.get(path)

    record = {
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": content_digest_value,
            "byte_size": total_size,
            "parts": descriptors,
        }
    }

    tracemalloc.start()
    try:
        paths = MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=LocalPayloadPort(),
            namespace="artifacts",
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(paths) == 12
    # The 6 MiB fixture bytes are allocated before tracing. A whole-payload
    # join would add another 6 MiB peak; incremental hashing stays far below it.
    assert peak < 2 * 1024 * 1024



def test_auditor_rejects_bytes_subclasses_before_bool_or_len_in_exact_reads() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

    class Port:
        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            return HostileBytes(b"x")

    with pytest.raises(
        MemoryAuditError,
        match="synthetic exact file is empty or exceeds the configured size limit",
    ):
        MemoryAuditor(Port())._read(
            "a" * 40,
            "memory/v1/synthetic.json",
            "synthetic exact file",
        )


def test_auditor_rejects_bytes_subclasses_before_payload_chunk_len_or_hash() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

    raw = b"x"
    digest = content_digest(raw)
    path = f"memory/v1/artifacts/chunks/{digest.split(':', 1)[1]}.bin"

    class Port:
        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            assert exact_path == path
            return HostileBytes(raw)

    record = {
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": digest,
            "byte_size": len(raw),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(raw)}],
        }
    }

    with pytest.raises(
        MemoryAuditError,
        match="payload chunk integrity verification failed",
    ):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=Port(),
            namespace="artifacts",
        )



def test_auditor_json_object_parser_rejects_hostile_bytes_before_bool_len_or_decode():
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile auditor bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile auditor bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile auditor bytes decode executed")

    with pytest.raises(MemoryAuditError, match="exact built-in bytes"):
        MemoryAuditor._json_object(HostileBytes(b"{}"), "hostile document")





@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
@pytest.mark.parametrize("pinned_commit", [None, "a" * 40])
def test_memory_auditor_rejects_malformed_network_markers_before_any_io(
    network_marker: object,
    is_network_marker: object,
    pinned_commit: str | None,
) -> None:
    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self) -> None:
            self.branch_head_reads = 0
            self.path_inventory_reads = 0
            self.file_reads = 0

        def branch_head(self, branch=BRANCH):
            self.branch_head_reads += 1
            raise AssertionError("malformed network markers must not select local branch-head")

        def list_paths(self, commit_sha, prefix="memory/v1/"):
            self.path_inventory_reads += 1
            raise AssertionError("malformed network markers must not select local inventory")

        def read_file(self, commit_sha, path):
            self.file_reads += 1
            raise AssertionError("malformed network markers must not select local exact reads")

    port = InvalidMarkerPort()
    with pytest.raises(
        MemoryAuditError,
        match="network-backed memory audit requires",
    ):
        MemoryAuditor(port).audit(pinned_commit)

    assert port.branch_head_reads == 0
    assert port.path_inventory_reads == 0
    assert port.file_reads == 0




def test_memory_auditor_rejects_descriptor_backed_false_network_marker_before_io() -> None:
    delegate = AuditPort()

    class DescriptorMarkerPort:
        def __init__(self) -> None:
            self.marker_reads = 0
            self.branch_head_reads = 0
            self.path_inventory_reads = 0
            self.file_reads = 0

        @property
        def network_backed(self):
            self.marker_reads += 1
            return False

        def branch_head(self, branch=BRANCH):
            self.branch_head_reads += 1
            return delegate.branch_head(branch)

        def list_paths(self, commit_sha, prefix="memory/v1/"):
            self.path_inventory_reads += 1
            return delegate.list_paths(commit_sha, prefix)

        def read_file(self, commit_sha, path):
            self.file_reads += 1
            return delegate.read_file(commit_sha, path)

    port = DescriptorMarkerPort()
    with pytest.raises(
        MemoryAuditError,
        match="network-backed memory audit requires",
    ):
        MemoryAuditor(port).audit()

    assert port.marker_reads == 0
    assert port.branch_head_reads == 0
    assert port.path_inventory_reads == 0
    assert port.file_reads == 0


@pytest.mark.parametrize("hook", ["getattr", "getattribute"])
def test_memory_auditor_does_not_accept_dynamic_false_network_marker(hook: str) -> None:
    delegate = AuditPort()

    class DynamicMarkerPort:
        def __init__(self) -> None:
            self.branch_head_reads = 0
            self.path_inventory_reads = 0
            self.file_reads = 0

        def branch_head(self, branch=BRANCH):
            self.branch_head_reads += 1
            return delegate.branch_head(branch)

        def list_paths(self, commit_sha, prefix="memory/v1/"):
            self.path_inventory_reads += 1
            return delegate.list_paths(commit_sha, prefix)

        def read_file(self, commit_sha, path):
            self.file_reads += 1
            return delegate.read_file(commit_sha, path)

    if hook == "getattr":
        class Adapter(DynamicMarkerPort):
            def __getattr__(self, name):
                if name in {"network_backed", "is_network_backed"}:
                    return False
                raise AttributeError(name)
    else:
        class Adapter(DynamicMarkerPort):
            def __getattribute__(self, name):
                if name in {"network_backed", "is_network_backed"}:
                    return False
                return object.__getattribute__(self, name)

    port = Adapter()
    with pytest.raises(
        MemoryAuditError,
        match="network-backed memory audit requires",
    ):
        MemoryAuditor(port).audit()

    assert port.branch_head_reads == 0
    assert port.path_inventory_reads == 0
    assert port.file_reads == 0


def test_memory_auditor_does_not_execute_inventory_descriptors_before_budget_check() -> None:
    class DescriptorInventoryPort:
        network_backed = True

        def __init__(self) -> None:
            self.inventory_getter_reads: list[str] = []

        @property
        def iter_file_entries(self):
            self.inventory_getter_reads.append("iter_file_entries")
            return lambda *args, **kwargs: ()

        @property
        def read_blob_entry(self):
            self.inventory_getter_reads.append("read_blob_entry")
            return lambda *args, **kwargs: b""

    port = DescriptorInventoryPort()
    with pytest.raises(MemoryAuditError):
        MemoryAuditor(port).audit("a" * 40)

    assert port.inventory_getter_reads == []


def test_memory_auditor_does_not_execute_budgeted_reader_descriptors_before_budget_check() -> None:
    class DescriptorBudgetPort:
        network_backed = True

        def __init__(self) -> None:
            self.getter_reads: list[str] = []
            self.local_reads = 0

        @property
        def branch_head_with_budget(self):
            self.getter_reads.append("branch_head_with_budget")
            return lambda *_args, **_kwargs: "a" * 40

        @property
        def read_file_streaming_with_budget(self):
            self.getter_reads.append("read_file_streaming_with_budget")
            return lambda *_args, **_kwargs: b"{}"

        @property
        def iter_file_entries(self):
            self.getter_reads.append("iter_file_entries")
            return lambda *_args, **_kwargs: ()

        @property
        def read_blob_entry(self):
            self.getter_reads.append("read_blob_entry")
            return lambda *_args, **_kwargs: b""

        def branch_head(self, *_args, **_kwargs):
            self.local_reads += 1
            raise AssertionError("network-backed audit must not select local branch-head")

        def list_paths(self, *_args, **_kwargs):
            self.local_reads += 1
            raise AssertionError("network-backed audit must not select local path inventory")

        def read_file(self, *_args, **_kwargs):
            self.local_reads += 1
            raise AssertionError("network-backed audit must not select local exact reads")

    port = DescriptorBudgetPort()
    with pytest.raises(MemoryAuditError):
        MemoryAuditor(port).audit("a" * 40)

    assert port.getter_reads == []
    assert port.local_reads == 0


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)
def test_memory_auditor_json_object_normalizes_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        MemoryAuditError,
        match="synthetic auditor object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryAuditor._json_object(raw, "synthetic auditor object")


def test_memory_auditor_json_object_uses_writer_exact_depth_boundary() -> None:
    accepted = b'{"child":' * 64 + b'0' + b'}' * 64
    parsed = MemoryAuditor._json_object(accepted, "bounded auditor object")
    assert parsed

    rejected = b'{"child":' * 65 + b'0' + b'}' * 65
    with pytest.raises(
        MemoryAuditError,
        match="synthetic auditor object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryAuditor._json_object(rejected, "synthetic auditor object")


def test_memory_auditor_json_object_preflights_writer_item_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_AUDITOR_JSON_ITEMS", 3)
    accepted = b'{"items":[1,2]}'
    assert MemoryAuditor._json_object(accepted, "bounded auditor object")

    rejected = b'{"items":[1,2,3]}'
    with pytest.raises(
        MemoryAuditError,
        match="synthetic auditor object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryAuditor._json_object(rejected, "synthetic auditor object")


def test_memory_auditor_json_object_integer_limit_is_independent_of_cpython_setting() -> None:
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        accepted = b'{"value":' + b"9" * 4300 + b"}"
        parsed = MemoryAuditor._json_object(accepted, "bounded auditor object")
        assert parsed["value"] > 0

        for digit_count in (4301, 5000):
            rejected = b'{"value":' + b"9" * digit_count + b"}"
            with pytest.raises(
                MemoryAuditError,
                match="synthetic auditor object is not valid UTF-8 JSON or exceeds parser bounds",
            ):
                MemoryAuditor._json_object(rejected, "synthetic auditor object")
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_auditor_chunked_interaction_integer_limit_is_independent_of_cpython_setting() -> None:
    class AcceptEntry:
        def validate(self, _entry):
            return None

    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        accepted = b'[{"value":' + b"9" * 4300 + b"}]"
        MemoryAuditor._validate_chunked_interaction_entries(accepted, AcceptEntry())

        rejected = b'[{"value":' + b"9" * 4301 + b"}]"
        with pytest.raises(
            MemoryAuditError,
            match="chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds",
        ):
            MemoryAuditor._validate_chunked_interaction_entries(rejected, AcceptEntry())
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_memory_auditor_json_object_normalizes_canonical_serialization_recursion(
    monkeypatch,
) -> None:
    import sfra_memory.auditor as auditor_module

    def fail_canonicalize(_value):
        raise RecursionError("synthetic Auditor canonical serialization overflow")

    monkeypatch.setattr(auditor_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        MemoryAuditError,
        match="synthetic auditor object cannot be represented as canonical JSON",
    ):
        MemoryAuditor._json_object(
            b'{"value":1}',
            "synthetic auditor object",
            require_canonical=True,
        )


def test_memory_auditor_schema_loader_normalizes_recursive_schema_walker_failures(
    monkeypatch,
) -> None:
    import sfra_memory.auditor as auditor_module

    def fail_check_schema(*_args, **_kwargs):
        raise RecursionError("synthetic Auditor schema recursion overflow")

    monkeypatch.setattr(
        auditor_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )
    with pytest.raises(
        MemoryAuditError,
        match="interaction-record.schema.json is not a valid JSON Schema",
    ):
        MemoryAuditor(AuditPort())._load_schema(
            INITIAL_HEAD,
            "interaction-record.schema.json",
        )


def test_memory_auditor_record_validator_normalizes_recursive_schema_walker_failures() -> None:
    class RecursiveValidator:
        @staticmethod
        def validate(_value):
            raise RecursionError("synthetic record schema recursion overflow")

    with pytest.raises(MemoryAuditError, match="synthetic record failed its versioned schema"):
        MemoryAuditor._validate(RecursiveValidator(), {}, "synthetic record")


def test_local_memory_audit_rejects_oversized_path_before_component_split_allocation(
    monkeypatch,
) -> None:
    import tracemalloc

    from sfra_memory import auditor as auditor_module

    port = AuditPort()
    oversized_path = "memory/v1/" + ("component/" * 50_000)

    def oversized_inventory(commit_sha, prefix="memory/v1/"):
        assert commit_sha == port.head
        assert prefix == "memory/v1/"
        yield oversized_path

    def unexpected_file_read(_commit_sha, _path):
        pytest.fail("oversized path must be rejected before any memory file read")

    port.list_paths = oversized_inventory
    port.read_file = unexpected_file_read
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(
            MemoryAuditError,
            match="configured path length limit",
        ):
            MemoryAuditor(port).audit()
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_local_memory_audit_rejects_nul_path_before_namespace_inventory_validation(
    monkeypatch,
) -> None:
    from sfra_memory import auditor as auditor_module

    port = AuditPort()
    nul_path = "memory/v1/events/" + chr(0) + "entry.json"

    def invalid_inventory(commit_sha, prefix="memory/v1/"):
        assert commit_sha == port.head
        assert prefix == "memory/v1/"
        yield nul_path

    port.list_paths = invalid_inventory

    def unexpected_namespace_validation(_paths):
        pytest.fail("NUL path must be rejected before the general namespace pass")

    monkeypatch.setattr(
        auditor_module.MemoryAuditor,
        "_validate_snapshot_path_inventory",
        staticmethod(unexpected_namespace_validation),
    )

    with pytest.raises(
        MemoryAuditError,
        match="memory tree returned an invalid path",
    ):
        MemoryAuditor(port).audit()



def test_auditor_counts_interaction_metadata_in_shared_json_item_budget(monkeypatch):
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_INTERACTION_JSON_ITEMS", 4)
    record = {
        "entries": [],
        "participants": [{"participant_id": "owner", "role": "user"}],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": "sha256:" + "a" * 64,
            "byte_size": 1,
            "parts": [{
                "path": "memory/v1/interactions/chunks/" + "a" * 64 + ".bin",
                "sha256": "sha256:" + "a" * 64,
                "byte_size": 1,
            }],
        },
    }

    class NoReadPort:
        def read_file(self, *_args, **_kwargs):
            raise AssertionError("metadata item budget must fail before chunk reads")

    # Root fields (2) + participant array element (1) + participant fields (2) = 5.
    with pytest.raises(
        MemoryAuditError,
        match="configured JSON item-count limit",
    ):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=NoReadPort(),
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
        )


def test_auditor_rejects_chunked_interaction_entries_outside_exact_persisted_schema():
    from jsonschema import Draft202012Validator, FormatChecker

    entry = {
        "entry_id": "entry-with-unknown-attachment-field",
        "entry_type": "attachment_ref",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "an attached document",
        "attachments": [
            {
                "media_type": "application/pdf",
                "reference": "attachments/document.pdf",
                "unknown": "must fail the exact item schema",
            }
        ],
    }
    raw = canonical_json_bytes([entry])
    digest = content_digest(raw)
    path = f"memory/v1/interactions/chunks/{digest.split(':', 1)[1]}.bin"
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": digest,
            "byte_size": len(raw),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(raw)}],
        }
    }
    schema = _schema_bundle()[INTERACTION_SCHEMA_PATH]["properties"]["entries"]["items"]
    validator = Draft202012Validator(schema, format_checker=FormatChecker())

    class PayloadPort:
        def read_file(self, commit_sha, exact_path):
            assert commit_sha == "a" * 40
            return raw if exact_path == path else None

    with pytest.raises(
        MemoryAuditError,
        match="chunked interaction transcript entry failed its exact-commit schema",
    ):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=PayloadPort(),
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
            interaction_entry_validator=validator,
        )


def test_auditor_rejects_chunked_interaction_with_nonempty_inline_entries_before_reads():
    entry = {
        "entry_id": "inline-conflict",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "inline copy must not coexist with chunked transcript",
    }
    raw = canonical_json_bytes([entry])
    digest = content_digest(raw)
    path = f"memory/v1/interactions/chunks/{digest.split(':', 1)[1]}.bin"
    record = {
        "entries": [entry],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": digest,
            "byte_size": len(raw),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(raw)}],
        },
    }

    class NoReadPort:
        def read_file(self, *_args, **_kwargs):
            raise AssertionError("conflicting inline entries must fail before chunk reads")

    with pytest.raises(
        MemoryAuditError,
        match="empty inline entries list",
    ):
        MemoryAuditor._check_payload_manifest(
            record,
            head="a" * 40,
            port=NoReadPort(),
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
        )


def test_auditor_bounds_nested_transcript_json_items_with_the_writer_budget(monkeypatch):
    from jsonschema import Draft202012Validator, FormatChecker
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_INTERACTION_JSON_ITEMS", 8)
    schema = _schema_bundle()[INTERACTION_SCHEMA_PATH]["properties"]["entries"]["items"]
    base_validator = Draft202012Validator(schema, format_checker=FormatChecker())

    class CountingValidator:
        def __init__(self):
            self.count = 0

        def validate(self, value):
            self.count += 1
            base_validator.validate(value)

    entry = {
        "entry_id": "nested-budget",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "bounded",
        "tags": ["one", "two", "three"],
    }
    validator = CountingValidator()
    with pytest.raises(
        MemoryAuditError,
        match="configured JSON item-count limit",
    ):
        MemoryAuditor._validate_chunked_interaction_entries(
            canonical_json_bytes([entry]),
            validator,
        )

    # One array element + five entry properties + three tag elements = nine.
    assert validator.count == 0


def test_auditor_streams_chunked_interaction_entries_with_the_writer_item_limit(monkeypatch):
    from jsonschema import Draft202012Validator, FormatChecker
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_INTERACTION_ENTRIES", 1)
    schema = _schema_bundle()[INTERACTION_SCHEMA_PATH]["properties"]["entries"]["items"]
    base_validator = Draft202012Validator(schema, format_checker=FormatChecker())

    class CountingValidator:
        def __init__(self):
            self.count = 0

        def validate(self, value):
            self.count += 1
            base_validator.validate(value)

    first = {
        "entry_id": "one",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "first",
    }
    second = {
        "entry_id": "two",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "second",
    }
    validator = CountingValidator()
    with pytest.raises(
        MemoryAuditError,
        match="configured entry-count limit",
    ):
        MemoryAuditor._validate_chunked_interaction_entries(
            canonical_json_bytes([first, second]),
            validator,
        )
    assert validator.count == 1



def test_auditor_applies_writer_exact_chunked_interaction_json_depth_boundaries():
    from sfra_memory import auditor as auditor_module

    class CountingValidator:
        def __init__(self):
            self.count = 0

        def validate(self, _entry):
            self.count += 1

    def nested_array(levels):
        value = 0
        for _ in range(levels):
            value = [value]
        return value

    def nested_empty_array(levels):
        value = []
        for _ in range(levels - 1):
            value = [value]
        return value

    validator = CountingValidator()

    # entries array (1) + entry object (2) + 61 nested arrays (3..63)
    # leaves a scalar at depth 64, which the Writer accepts.
    scalar_at_64 = canonical_json_bytes([{"value": nested_array(61)}])
    MemoryAuditor._validate_chunked_interaction_entries(scalar_at_64, validator)
    assert validator.count == 1

    # One more nested array places the scalar at 65 and must be rejected.
    scalar_at_65 = canonical_json_bytes([{"value": nested_array(62)}])
    with pytest.raises(MemoryAuditError, match="configured JSON nesting limit"):
        MemoryAuditor._validate_chunked_interaction_entries(scalar_at_65, validator)
    assert validator.count == 1

    # An empty container at depth 63 is the deepest container accepted by Writer.
    container_at_63 = canonical_json_bytes([{"value": nested_empty_array(61)}])
    MemoryAuditor._validate_chunked_interaction_entries(container_at_63, validator)
    assert validator.count == 2

    # An empty container at depth 64 is rejected even though it has no children.
    container_at_64 = canonical_json_bytes([{"value": nested_empty_array(62)}])
    with pytest.raises(MemoryAuditError, match="configured JSON nesting limit"):
        MemoryAuditor._validate_chunked_interaction_entries(container_at_64, validator)
    assert validator.count == 2

    # Brackets and braces, including escaped quotes, inside JSON strings
    # must not contribute to the preflight container-depth count.
    string_entry = {
        "value": 'literal [{{[[ not structure; escaped quote: " ; closing ]}}]'
    }
    MemoryAuditor._validate_chunked_interaction_entries(
        canonical_json_bytes([string_entry]),
        validator,
    )
    assert validator.count == 3


def test_auditor_preflights_nested_item_budget_before_json_decoder_materializes_entry(
    monkeypatch,
):
    from sfra_memory import auditor as auditor_module

    monkeypatch.setattr(auditor_module, "_MAX_INTERACTION_JSON_ITEMS", 8)
    decoder_calls = []

    def unexpected_raw_decode(self, text, index=0):
        decoder_calls.append(index)
        pytest.fail("raw_decode must not materialize an entry above the item budget")

    monkeypatch.setattr(
        auditor_module.json.JSONDecoder,
        "raw_decode",
        unexpected_raw_decode,
    )
    raw = b'[{"entry_id":"oversized","nested":[' + (b"0," * 20) + b"0]}]"

    class NeverValidate:
        def validate(self, _entry):
            pytest.fail("schema validation must not run for an over-budget entry")

    with pytest.raises(
        MemoryAuditError,
        match="configured JSON item-count limit",
    ):
        MemoryAuditor._validate_chunked_interaction_entries(raw, NeverValidate())
    assert decoder_calls == []
