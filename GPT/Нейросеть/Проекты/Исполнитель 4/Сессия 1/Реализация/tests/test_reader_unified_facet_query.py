from __future__ import annotations

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory import reader as reader_module
from sfra_memory.reader import MemoryReadError, MemoryReader


HEAD = "9" * 40
BRANCH = "sfra-memory"
CATALOGUE = "memory/v1/catalogue/current.json"
TAXONOMY_PATH = "memory/v1/taxonomy/interaction-query-v1.json"
CREATED_AT = "2026-12-09T12:00:00Z"
INTERACTION_FACET = {"facet_id": "interaction.kind", "value": "interaction.kind.retrieval"}


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "interaction-query",
        "version": 1,
        "status": "review",
        "facets": [{
            "facet_id": "interaction.kind",
            "parent_id": None,
            "label": "Interaction kind",
            "definition": "Synthetic interaction category.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "interaction.kind.retrieval", "label": "Retrieval"}],
            "applies_to": ["interaction"],
            "cardinality": "many",
        }],
    }


def _interaction():
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "private-session-id",
        "sequence": 1,
        "capture_mode": "structured",
        "created_at": CREATED_AT,
        "participants": [{"participant_id": "user", "role": "user"}],
        "entries": [{
            "entry_id": "entry-1",
            "entry_type": "message",
            "created_at": CREATED_AT,
            "content": "Synthetic interaction content that must not leak.",
        }],
        "state": "open",
        "facet_assignments": [],
    }
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    return record


def _assignment(
    taxonomy,
    interaction_id,
    *,
    target_id=None,
    valid_from=None,
    valid_until=None,
):
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "interaction",
            "target_id": target_id or interaction_id,
        },
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": content_digest(canonical_json_bytes(taxonomy)),
        },
        "facet_id": "interaction.kind",
        "value": "interaction.kind.retrieval",
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.9,
        "created_at": CREATED_AT,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-fixture"}],
        "review": None,
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    return assignment


class InteractionFacetPort:
    def __init__(
        self,
        *,
        orphan_assignment=False,
        valid_from=None,
        valid_until=None,
    ):
        taxonomy = _taxonomy()
        record = _interaction()
        assignment = _assignment(
            taxonomy,
            record["interaction_id"],
            target_id=("sha256:" + "1" * 64) if orphan_assignment else None,
            valid_from=valid_from,
            valid_until=valid_until,
        )
        taxonomy_raw = canonical_json_bytes(taxonomy)
        assignment_raw = canonical_json_bytes(assignment)
        record_raw = canonical_json_bytes(record)
        taxonomy_digest = content_digest(taxonomy_raw)
        assignment_digest = content_digest(assignment_raw)
        record_digest = content_digest(record_raw)
        self.files = {
            TAXONOMY_PATH: taxonomy_raw,
            f"memory/v1/objects/sha256/{assignment_digest.split(':', 1)[1]}.json": assignment_raw,
            f"memory/v1/objects/sha256/{record_digest.split(':', 1)[1]}.json": record_raw,
            CATALOGUE: canonical_json_bytes({
                "format": "sfra.memory.catalogue.v1",
                "schema_version": 1,
                "generation": 2,
                "branch": BRANCH,
                "root": "memory/v1",
                "taxonomy": {
                    "taxonomy_id": taxonomy["taxonomy_id"],
                    "version": taxonomy["version"],
                    "path": TAXONOMY_PATH,
                    "sha256": taxonomy_digest,
                    "status": taxonomy["status"],
                },
                "source_snapshots": [],
                "computation_artifacts": [],
                "knowledge_records": [],
                "interaction_records": [record_digest],
                "facet_assignments": [assignment_digest],
                "event_head": {
                    "sequence": 2,
                    "event_id": "interaction-query-fixture",
                    "event_sha256": "sha256:" + "2" * 64,
                },
                "updated_at": CREATED_AT,
            }),
        }
        self.record = record
        self.assignment = assignment

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return HEAD

    def read_file(self, commit_sha, path):
        assert commit_sha == HEAD
        return self.files.get(path)


def test_reader_effective_projection_applies_verified_successor_at_one_as_of_instant():
    class NoReadPort:
        def branch_head(self, branch=BRANCH):
            raise AssertionError("projection must use its already-validated assignment context")

    predecessor = {
        "assignment_id": "sha256:" + "a" * 64,
        "state": "confirmed",
        "valid_from": "2026-12-01T00:00:00Z",
        "valid_until": "2026-12-10T00:00:00Z",
        "supersedes": None,
    }
    successor = {
        "assignment_id": "sha256:" + "b" * 64,
        "state": "confirmed",
        "valid_from": "2026-12-10T00:00:00Z",
        "valid_until": "2026-12-11T00:00:00Z",
        "supersedes": predecessor["assignment_id"],
    }
    reader = MemoryReader(NoReadPort())
    reader._validated_assignment_successor_ids[HEAD] = frozenset({
        successor["assignment_id"],
    })

    before_start = reader._effective_assignment_projection(
        HEAD,
        [predecessor, successor],
        as_of="2026-12-09T23:59:59Z",
    )
    at_start = reader._effective_assignment_projection(
        HEAD,
        [predecessor, successor],
        as_of="2026-12-10T00:00:00Z",
    )
    at_end = reader._effective_assignment_projection(
        HEAD,
        [predecessor, successor],
        as_of="2026-12-11T00:00:00Z",
    )

    assert before_start == [predecessor]
    assert at_start == [successor]
    assert at_end == []


@pytest.mark.parametrize("family", ["knowledge", "interactions"])
def test_query_family_payload_excludes_incompatible_taxonomy_assignments(
    family: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoReadPort:
        def branch_head(self, branch=BRANCH):
            raise AssertionError("query should use the supplied pinned snapshot fixtures")

    current_taxonomy = _taxonomy()
    current_taxonomy["version"] = 2
    current_taxonomy["status"] = "active"
    current_taxonomy["facets"][0]["applies_to"] = ["interaction", "knowledge"]
    def make_assignment(marker: str, taxonomy_digest: str) -> dict:
        item = {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "assignment_id": "sha256:" + marker * 64,
            "target": {
                "target_type": family[:-1] if family == "interactions" else "knowledge",
                "target_id": "sha256:" + "e" * 64,
            },
            "taxonomy": {
                "taxonomy_id": current_taxonomy["taxonomy_id"],
                # Both snapshots deliberately share the same numeric version;
                # compatibility is distinguished by their exact digest.
                "version": current_taxonomy["version"],
                "taxonomy_sha256": taxonomy_digest,
            },
            "facet_id": "interaction.kind",
            "value": "interaction.kind.retrieval",
            "state": "proposed",
            "origin": "rule",
            "confidence": 0.9,
            "created_at": CREATED_AT,
            "valid_from": None,
            "valid_until": None,
            "supersedes": None,
            "evidence": [{"evidence_type": "rule", "reference": "synthetic"}],
            "review": None,
        }
        item["assignment_id"] = logical_record_id(item, "assignment_id")
        return item

    historical = make_assignment("a", "sha256:" + "1" * 64)
    current = make_assignment("b", "sha256:" + "2" * 64)
    if family == "knowledge":
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_id": "sha256:" + "c" * 64,
            "record_kind": "note",
            "created_at": CREATED_AT,
            "source": None,
            "body": {"label": "Synthetic", "content": "not persisted"},
        }
        candidate_id = record["record_id"]
    else:
        record = _interaction()
        candidate_id = record["interaction_id"]
    historical["target"]["target_id"] = candidate_id
    current["target"]["target_id"] = candidate_id
    # Target identity is not part of the assignment logical ID in this fixture
    # until it is recomputed below.
    historical["assignment_id"] = logical_record_id(historical, "assignment_id")
    current["assignment_id"] = logical_record_id(current, "assignment_id")

    candidate = {
        "object_sha256": "sha256:" + "f" * 64,
        "record": record,
        "facet_assignments": [historical, current],
    }
    reader = MemoryReader(NoReadPort())
    reader._validated_assignment_successor_ids[HEAD] = frozenset()
    reader._taxonomy_compatible_assignment_ids[HEAD] = frozenset({
        current["assignment_id"],
    })
    if family == "knowledge":
        monkeypatch.setattr(
            reader,
            "_list_knowledge_records_from_snapshot",
            lambda *_args, **_kwargs: [candidate],
        )
        result = reader._query_knowledge_records_from_snapshot(
            HEAD,
            {"format": "sfra.memory.catalogue.v2"},
            [INTERACTION_FACET],
            states=("proposed",),
            _taxonomy=current_taxonomy,
        )
    else:
        monkeypatch.setattr(
            reader,
            "_list_interactions_from_snapshot",
            lambda *_args, **_kwargs: [candidate],
        )
        result = reader._query_interactions_from_snapshot(
            HEAD,
            {"format": "sfra.memory.catalogue.v2"},
            [INTERACTION_FACET],
            states=("proposed",),
            _taxonomy=current_taxonomy,
        )

    assert result["total_matches"] == 1
    assert len(result["results"]) == 1
    assert result["results"][0]["facet_assignments"] == [current]
    assert all(
        item["assignment_id"] != historical["assignment_id"]
        for item in result["results"][0]["facet_assignments"]
    )


def test_effective_assignment_projection_excludes_old_taxonomy_versions_but_preserves_v1_legacy():
    class NoReadPort:
        def branch_head(self, branch=BRANCH):
            raise AssertionError("projection must use its already-validated assignment context")

    historical_v1 = {
        "assignment_id": "sha256:" + "c" * 64,
        "state": "confirmed",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "taxonomy": {"taxonomy_id": "sfra.core", "version": 1},
    }
    current_v2 = {
        "assignment_id": "sha256:" + "d" * 64,
        "state": "confirmed",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "taxonomy": {"taxonomy_id": "sfra.core", "version": 2},
    }
    reader = MemoryReader(NoReadPort())
    reader._validated_assignment_successor_ids[HEAD] = frozenset()
    instant = "2026-12-14T00:00:00Z"

    # A populated V3 compatibility inventory is authoritative for the final
    # payload as well as for the preceding facet-match decision.
    reader._taxonomy_compatible_assignment_ids[HEAD] = frozenset({
        current_v2["assignment_id"],
    })
    assert reader._effective_assignment_projection(
        HEAD,
        [historical_v1, current_v2],
        as_of=instant,
    ) == [current_v2]

    # An empty V3 inventory means no historical assignment is current-compatible.
    reader._taxonomy_compatible_assignment_ids[HEAD] = frozenset()
    assert reader._effective_assignment_projection(
        HEAD,
        [historical_v1, current_v2],
        as_of=instant,
    ) == []

    # V1/legacy snapshots do not populate the V3 compatibility cache. Preserve
    # their existing projection behavior rather than treating cache absence as
    # an empty current-taxonomy namespace.
    reader._taxonomy_compatible_assignment_ids.pop(HEAD)
    assert reader._effective_assignment_projection(
        HEAD,
        [historical_v1, current_v2],
        as_of=instant,
    ) == [historical_v1, current_v2]


def test_query_interactions_hydrates_catalogue_assignment_and_defaults_to_confirmed_only():
    reader = MemoryReader(InteractionFacetPort())

    default = reader.query_interactions([INTERACTION_FACET])
    proposed = reader.query_interactions(
        [INTERACTION_FACET],
        states=("proposed",),
    )

    assert default["total_matches"] == 0
    assert proposed["memory_commit_sha"] == HEAD
    assert proposed["total_matches"] == 1
    assert len(proposed["results"]) == 1
    assert proposed["results"][0]["facet_assignments"][0]["state"] == "proposed"


def test_query_interactions_applies_half_open_assignment_validity_at_explicit_as_of():
    reader = MemoryReader(InteractionFacetPort(
        valid_from="2026-12-10T00:00:00Z",
        valid_until="2026-12-11T00:00:00Z",
    ))

    before = reader.query_interactions(
        [INTERACTION_FACET],
        states=("proposed",),
        as_of="2026-12-09T23:59:59Z",
    )
    at_start = reader.query_interactions(
        [INTERACTION_FACET],
        states=("proposed",),
        as_of="2026-12-10T00:00:00Z",
    )
    at_end = reader.query_interactions(
        [INTERACTION_FACET],
        states=("proposed",),
        as_of="2026-12-11T00:00:00Z",
    )

    assert before["total_matches"] == 0
    assert at_start["total_matches"] == 1
    assert at_start["as_of"] == "2026-12-10T00:00:00Z"
    assert at_end["total_matches"] == 0


def test_query_interactions_rejects_naive_as_of_before_snapshot_lookup():
    class NoReadPort:
        def branch_head(self, branch=BRANCH):
            raise AssertionError("invalid as_of must fail before resolving a snapshot")

    reader = MemoryReader(NoReadPort())
    with pytest.raises(ValueError, match="timezone-aware RFC3339"):
        reader.query_interactions(
            [INTERACTION_FACET],
            states=("proposed",),
            as_of="2026-12-10T00:00:00",
        )


def test_query_interactions_fails_closed_on_orphaned_catalogue_assignment():
    reader = MemoryReader(InteractionFacetPort(orphan_assignment=True))
    with pytest.raises(MemoryReadError, match="missing interaction"):
        reader.query_interactions([INTERACTION_FACET], states=("proposed",))


def _knowledge_item(created_at, marker):
    return {
        "object_sha256": "sha256:" + marker * 64,
        "record": {
            "record_id": "sha256:" + marker * 64,
            "record_kind": "knowledge_note",
            "created_at": created_at,
            "source": None,
            "body": {"label": "Synthetic knowledge", "content": "private knowledge"},
        },
        "facet_assignments": [],
    }


def _artifact_item(created_at, marker):
    return {
        "object_sha256": "sha256:" + marker * 64,
        "record": {
            "artifact_id": "sha256:" + marker * 64,
            "artifact_kind": "b1_context_pack",
            "created_at": created_at,
        },
        "facet_assignments": [],
    }


def test_query_memory_merges_three_families_on_one_pinned_commit(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())
    calls = []

    def fake_knowledge(head, catalogue, required_facets=(), **kwargs):
        calls.append(("knowledge", head, kwargs.get("as_of")))
        return {
            "memory_commit_sha": head,
            "taxonomy_id": "interaction-query",
            "taxonomy_version": 1,
            "results": [
                _knowledge_item("2026-12-09T12:00:01Z", "a"),
                _knowledge_item("2026-12-09T12:00:02Z", "b"),
            ],
            "total_matches": 2,
        }

    def fake_artifacts(head, catalogue, **kwargs):
        calls.append(("artifacts", head, kwargs.get("as_of")))
        return [_artifact_item("2026-12-09T12:00:03Z", "c")]

    monkeypatch.setattr(reader, "_query_knowledge_records_from_snapshot", fake_knowledge)
    monkeypatch.setattr(reader, "_query_artifacts_from_snapshot", fake_artifacts)

    result = reader.query_memory_records(
        [INTERACTION_FACET],
        states=("proposed",),
        families=("knowledge", "interactions", "artifacts"),
        limit=10,
        commit_sha=HEAD,
        as_of="2026-12-10T03:00:00+03:00",
    )

    assert result["memory_commit_sha"] == HEAD
    assert result["as_of"] == "2026-12-10T00:00:00Z"
    assert result["families"] == ["knowledge", "interactions", "artifacts"]
    assert result["family_match_counts"] == {
        "knowledge": 2,
        "interactions": 1,
        "artifacts": 1,
    }
    assert result["match_count"] == 4
    assert result["total_matches"] == 4
    assert result["candidate_window_full"] is False
    assert [item["family"] for item in result["results"]] == [
        "artifacts", "knowledge", "knowledge", "interactions"
    ]
    assert calls == [
        ("knowledge", HEAD, "2026-12-10T00:00:00Z"),
        ("artifacts", HEAD, "2026-12-10T00:00:00Z"),
    ]


def test_query_memory_reports_a_lower_bound_when_artifact_window_is_full(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())

    def fake_knowledge(head, catalogue, required_facets=(), **kwargs):
        return {
            "memory_commit_sha": head,
            "taxonomy_id": "interaction-query",
            "taxonomy_version": 1,
            "results": [_knowledge_item("2026-12-09T12:00:01Z", "a")],
            "total_matches": 2,
        }

    def fake_artifacts(head, catalogue, **kwargs):
        return [_artifact_item(f"2026-12-09T12:00:{i:02d}Z", "c") for i in range(1, 2)]

    monkeypatch.setattr(reader, "_query_knowledge_records_from_snapshot", fake_knowledge)
    monkeypatch.setattr(reader, "_query_artifacts_from_snapshot", fake_artifacts)

    result = reader.query_memory_records(
        [INTERACTION_FACET],
        families=("knowledge", "artifacts"),
        limit=1,
        commit_sha=HEAD,
    )

    assert result["total_matches"] is None
    assert result["total_matches_lower_bound"] == 3
    assert result["candidate_window_full"] is True
    assert result["match_count"] == 1


def test_query_memory_rejects_duplicate_or_empty_families():
    reader = MemoryReader(InteractionFacetPort())
    with pytest.raises(ValueError, match="families"):
        reader.query_memory_records([INTERACTION_FACET], families=())
    with pytest.raises(ValueError, match="families"):
        reader.query_memory_records([INTERACTION_FACET], families=("knowledge", "knowledge"))

def _interaction_item(created_at, marker):
    return {
        "object_sha256": "sha256:" + marker * 64,
        "record": {
            "interaction_id": "sha256:" + marker * 64,
            "created_at": created_at,
            "session_id": "session-" + marker,
            "sequence": 1,
            "state": "open",
        },
        "facet_assignments": [],
    }


def test_family_queries_select_newest_created_records_before_applying_limit(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())
    taxonomy = _taxonomy()
    knowledge_items = [
        _knowledge_item("2026-12-09T10:00:00+09:00", "a"),
        _knowledge_item("2026-12-09T02:00:00Z", "b"),
        _knowledge_item("2026-12-09T01:30:00Z", "c"),
    ]
    interaction_items = [
        _interaction_item("2026-12-09T10:00:00+09:00", "d"),
        _interaction_item("2026-12-09T02:00:00Z", "e"),
        _interaction_item("2026-12-09T01:30:00Z", "f"),
    ]

    monkeypatch.setattr(reader, "_load_current_taxonomy", lambda head, catalogue: taxonomy)
    monkeypatch.setattr(
        reader,
        "_list_knowledge_records_from_snapshot",
        lambda head, catalogue, **kwargs: knowledge_items,
    )
    monkeypatch.setattr(
        reader,
        "_list_interactions_from_snapshot",
        lambda head, catalogue, **kwargs: interaction_items,
    )
    monkeypatch.setattr(
        reader_module,
        "filter_candidates_by_facets",
        lambda candidates, *args, **kwargs: list(candidates),
    )

    knowledge = reader.query_knowledge_records(limit=2)
    interactions = reader.query_interactions(limit=2)

    assert [item["object_sha256"][-1] for item in knowledge["results"]] == ["b", "c"]
    assert [item["object_sha256"][-1] for item in interactions["results"]] == ["e", "f"]


def test_reader_preserves_absent_and_empty_taxonomy_compatibility_inventories(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())
    taxonomy = _taxonomy()
    catalogue = {
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "knowledge_records": [],
        "interaction_records": [],
        "computation_artifacts": [],
        "facet_assignments": [],
    }
    monkeypatch.setattr(
        reader,
        "_snapshot",
        lambda commit_sha=None, **kwargs: (HEAD, catalogue),
    )
    monkeypatch.setattr(
        reader,
        "_load_current_taxonomy",
        lambda head, current_catalogue: taxonomy,
    )
    monkeypatch.setattr(
        reader,
        "_list_knowledge_records_from_snapshot",
        lambda head, current_catalogue, **kwargs: [_knowledge_item(CREATED_AT, "a")],
    )
    monkeypatch.setattr(
        reader,
        "_list_interactions_from_snapshot",
        lambda head, current_catalogue, **kwargs: [_interaction_item(CREATED_AT, "b")],
    )
    monkeypatch.setattr(
        reader,
        "_catalogue_family_digests",
        lambda head, current_catalogue, family, maximum: [],
    )

    observed = []

    def capture_compatibility_inventory(candidates, *args, **kwargs):
        observed.append(kwargs["taxonomy_compatible_assignment_ids"])
        return list(candidates)

    monkeypatch.setattr(
        reader_module,
        "filter_candidates_by_facets",
        capture_compatibility_inventory,
    )

    # The legacy V1 path has no EventLedger compatibility inventory.
    reader.query_knowledge_records([INTERACTION_FACET])
    reader.query_interactions([INTERACTION_FACET])
    reader.query_artifacts(required_facets=[INTERACTION_FACET])
    assert observed == [None, None, None]

    # Once the V3 replay has established an empty inventory, it is authoritative.
    reader._taxonomy_compatible_assignment_ids[HEAD] = frozenset()
    observed.clear()
    reader.query_knowledge_records([INTERACTION_FACET])
    reader.query_interactions([INTERACTION_FACET])
    reader.query_artifacts(required_facets=[INTERACTION_FACET])
    assert observed == [frozenset(), frozenset(), frozenset()]


def test_artifact_query_scans_bounded_family_before_selecting_newest_window(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())
    artifacts = []
    artifacts_by_digest = {}
    for marker, created_at in (
        ("a", "2026-12-09T10:00:00+09:00"),
        ("b", "2026-12-09T01:30:00Z"),
        ("c", "2026-12-09T02:00:00Z"),
        ("d", None),
    ):
        record = {
            "format": "sfra.computation-artifact.v1",
            "artifact_kind": "b1_context_pack",
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "scope": "synthetic",
                "commit_sha": "a" * 40,
            },
            "producer": {"component": "synthetic-test", "version": "1"},
            "node_refs": [],
            "interaction_refs": [],
        }
        if created_at is not None:
            record["created_at"] = created_at
        record["artifact_id"] = logical_record_id(record, "artifact_id")
        digest = content_digest(canonical_json_bytes(record))
        artifacts.append(digest)
        artifacts_by_digest[digest] = record

    # Deliberately make catalogue append order differ from creation-time order.
    reader._snapshot = lambda commit_sha=None, **kwargs: (
        HEAD,
        {
            "format": "sfra.memory.catalogue.v1",
            "schema_version": 1,
            "computation_artifacts": [artifacts[0], artifacts[1], artifacts[2], artifacts[3]],
            "facet_assignments": [],
        },
    )
    reader._load_object = lambda head, digest: artifacts_by_digest[digest]
    monkeypatch.setattr(reader, "_load_current_taxonomy", lambda head, catalogue: _taxonomy())
    monkeypatch.setattr(
        reader_module,
        "filter_candidates_by_facets",
        lambda candidates, *args, **kwargs: list(candidates),
    )

    # The no-filter path retains only the newest limit in an O(limit) heap.
    no_filter_result = reader.query_artifacts(limit=2)
    no_filter_full_result = reader.query_artifacts(limit=4)

    # Facet filtering must apply the same newest-first ordering after filtering.
    result = reader.query_artifacts(required_facets=[INTERACTION_FACET], limit=2)
    full_result = reader.query_artifacts(required_facets=[INTERACTION_FACET], limit=4)

    expected = [artifacts[2], artifacts[1], artifacts[0], artifacts[3]]
    assert [item["object_sha256"] for item in no_filter_result] == expected[:2]
    assert [item["object_sha256"] for item in no_filter_full_result] == expected
    assert [item["object_sha256"] for item in result] == expected[:2]
    assert [item["object_sha256"] for item in full_result] == expected

def test_query_memory_sorts_legacy_candidates_without_string_timestamps_last(monkeypatch):
    reader = MemoryReader(InteractionFacetPort())
    legacy = _knowledge_item("2026-12-09T12:00:00Z", "a")
    legacy["record"]["created_at"] = None
    dated = _knowledge_item("2026-12-09T12:00:02Z", "b")

    def fake_knowledge(head, catalogue, required_facets=(), **kwargs):
        return {
            "memory_commit_sha": head,
            "taxonomy_id": "interaction-query",
            "taxonomy_version": 1,
            "results": [legacy, dated],
            "total_matches": 2,
        }

    def fake_artifacts(head, catalogue, **kwargs):
        return [_artifact_item("2026-12-09T10:00:00+09:00", "c")]

    monkeypatch.setattr(reader, "_query_knowledge_records_from_snapshot", fake_knowledge)
    monkeypatch.setattr(reader, "_query_artifacts_from_snapshot", fake_artifacts)

    result = reader.query_memory_records(
        [INTERACTION_FACET],
        families=("knowledge", "artifacts"),
        limit=3,
        commit_sha=HEAD,
    )

    assert [item["object_sha256"] for item in result["results"]] == [
        "sha256:" + "b" * 64,
        "sha256:" + "c" * 64,
        "sha256:" + "a" * 64,
    ]

def test_newest_candidate_sort_compares_timezone_offsets_as_absolute_time():
    earlier_utc = _knowledge_item("2026-12-09T12:00:00+02:00", "a")
    later_utc = _knowledge_item("2026-12-09T09:30:00-01:00", "b")

    # Lexicographic string order puts the +02:00 timestamp first, although it
    # represents 10:00 UTC and is 30 minutes earlier than the -01:00 timestamp.
    selected = reader_module._sort_candidates_newest([earlier_utc, later_utc])

    assert [item["object_sha256"][-1] for item in selected] == ["b", "a"]

@pytest.mark.parametrize(
    "created_at",
    ["not-an-iso-timestamp", "2026-12-09T12:00:00"],
)
def test_newest_candidate_sort_rejects_invalid_or_timezone_naive_timestamps(created_at: str) -> None:
    malformed = _knowledge_item(created_at, "a")

    with pytest.raises(MemoryReadError, match="created_at"):
        reader_module._sort_candidates_newest([malformed])

@pytest.mark.parametrize(
    "created_at",
    [
        "0001-01-01T00:00:00+14:00",
        "9999-12-31T23:59:59-14:00",
    ],
)
def test_newest_candidate_sort_normalizes_utc_range_overflow(created_at: str) -> None:
    unrepresentable = _knowledge_item(created_at, "a")

    with pytest.raises(MemoryReadError, match="representable timezone-aware"):
        reader_module._sort_candidates_newest([unrepresentable])


def test_query_memory_passes_one_normalized_as_of_instant_to_all_families(monkeypatch):
    from sfra_memory.reader import MemoryReader

    reader = MemoryReader.__new__(MemoryReader)
    observed = {}
    pinned_head = "a" * 40
    taxonomy = {"taxonomy_id": "sfra.core", "version": 1}

    monkeypatch.setattr(
        reader,
        "_snapshot",
        lambda commit_sha=None, allow_v2=False: (pinned_head, {"format": "sfra.memory.catalogue.v1"}),
    )
    monkeypatch.setattr(
        reader,
        "_load_current_taxonomy",
        lambda head, catalogue: taxonomy,
    )

    def knowledge(*args, **kwargs):
        observed["knowledge"] = kwargs["as_of"]
        return {"results": [], "total_matches": 0}

    def interactions(*args, **kwargs):
        observed["interactions"] = kwargs["as_of"]
        return {"results": [], "total_matches": 0}

    def artifacts(*args, **kwargs):
        observed["artifacts"] = kwargs["as_of"]
        return []

    monkeypatch.setattr(reader, "_query_knowledge_records_from_snapshot", knowledge)
    monkeypatch.setattr(reader, "_query_interactions_from_snapshot", interactions)
    monkeypatch.setattr(reader, "_query_artifacts_from_snapshot", artifacts)

    result = reader.query_memory_records(
        [{"facet_id": "knowledge.kind", "value": "knowledge.observation"}],
        families=("knowledge", "interactions", "artifacts"),
        as_of="2026-12-10T02:30:00+02:30",
    )

    expected = "2026-12-10T00:00:00Z"
    assert observed == {
        "knowledge": expected,
        "interactions": expected,
        "artifacts": expected,
    }
    assert result["as_of"] == expected
    assert result["memory_commit_sha"] == pinned_head
