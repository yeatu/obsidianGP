from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
from pathlib import Path
from zipfile import ZipFile

import pytest

from sfra_memory.capture import (
    CaptureError,
    build_b1_context_pack_request,
    build_computation_artifact_request,
    preview_computation_artifact_batch,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    write_computation_artifact_to_inbox,
    _digest_refs,
    _node_refs,
    _snapshot_write_request,
    _snapshot_artifact_batch,
)
from sfra_memory.canonical import canonical_json_bytes, content_digest
import sfra_memory.capture as capture_module


def _source_binding(**extra):
    return {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
        **extra,
    }


def test_build_request_pins_provenance_and_content_addressed_payload():
    payload = b'{"synthetic":true}'
    request = build_computation_artifact_request(
        request_id="capture-test-001",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0", "schema_version": 1},
        payload_bytes=payload,
        media_type="application/json",
        created_at="2026-12-09T16:30:00Z",
    )
    assert request["record_kind"] == "computation_artifact"
    assert request["record"]["source_binding"]["commit_sha"] == "a" * 40
    assert request["payload_ref"]["sha256"] == content_digest(payload)
    assert request["payload_ref"]["path"] == f"payloads/{hashlib.sha256(payload).hexdigest()}.bin"


def test_build_request_rejects_unpinned_source_and_invalid_artifact_kind():
    with pytest.raises(CaptureError, match="main:ГП"):
        build_computation_artifact_request(
            request_id="bad-source", artifact_kind="other",
            source_binding={**_source_binding(), "branch": "feature"},
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"safe", media_type="application/octet-stream",
        )
    with pytest.raises(CaptureError, match="artifact_kind"):
        build_computation_artifact_request(
            request_id="bad-kind", artifact_kind="not-real",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"safe", media_type="application/octet-stream",
        )


def test_write_to_inbox_is_append_only_and_reuses_exact_payload(tmp_path):
    payload = b"same payload"
    root = tmp_path / "inbox" / "v1"
    request = build_computation_artifact_request(
        request_id="capture-write-001", artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload, media_type="application/octet-stream",
    )
    request_path, payload_path = write_computation_artifact_to_inbox(root, request, payload)
    assert request_path.read_bytes().endswith(b"\n")
    assert payload_path.read_bytes() == payload

    second = build_computation_artifact_request(
        request_id="capture-write-002", artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload, media_type="application/octet-stream",
    )
    second_request, second_payload = write_computation_artifact_to_inbox(root, second, payload)
    assert second_request.exists()
    assert second_payload == payload_path

    with pytest.raises(CaptureError, match="append-only"):
        write_computation_artifact_to_inbox(root, request, payload)
    assert payload_path.read_bytes() == payload


def test_e1_snapshot_adapter_bundles_verified_manifest_and_database(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    database = b"synthetic-sqlite-snapshot-bytes"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "executor-1/sfra-indexer-session-1",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
        "workflow_run_id": "synthetic",
        "updated_at": "2026-12-09T16:30:00Z",
    }
    (state / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    (state / "structure.sqlite3").write_bytes(database)

    request, payload = build_e1_index_snapshot_request(
        request_id="capture-e1-001",
        state_dir=tmp_path,
        source_binding=_source_binding(),
        verify_state=lambda root: manifest,
        created_at="2026-12-09T16:30:00Z",
    )
    with ZipFile(io.BytesIO(payload)) as archive:
        assert set(archive.namelist()) == {"state/manifest.json", "state/structure.sqlite3"}
        assert archive.read("state/manifest.json") == (state / "manifest.json").read_bytes()
        assert archive.read("state/structure.sqlite3") == database
        bundled_manifest = json.loads(archive.read("state/manifest.json"))
    assert request["record"]["artifact_kind"] == "e1_index_snapshot"
    assert request["record"]["source_binding"]["snapshot_id"] == content_digest(database)
    assert bundled_manifest["vault_ref"].startswith("executor-1/")


def test_e1_snapshot_adapter_rejects_manifest_database_hash_mismatch(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    database = b"changed-database"
    manifest = {
        "format_version": 1, "database": "state/structure.sqlite3",
        "database_sha256": "sha256:" + "0" * 64, "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP", "vault_ref": "executor-1/session",
        "vault_commit_sha": "b" * 40, "indexer_version": "0.2.0",
    }
    (state / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (state / "structure.sqlite3").write_bytes(database)
    with pytest.raises(CaptureError, match="database bytes"):
        build_e1_index_snapshot_request(
            request_id="capture-e1-bad", state_dir=tmp_path,
            source_binding=_source_binding(), verify_state=lambda root: manifest,
        )


def _make_e2_sqlite_snapshot(path: Path) -> bytes:
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO index_meta VALUES ('schema_version', '2');
        CREATE TABLE documents (source_path TEXT PRIMARY KEY);
        CREATE TABLE nodes (node_id TEXT PRIMARY KEY);
        CREATE TABLE node_versions (version_id INTEGER PRIMARY KEY, node_id TEXT, raw_text TEXT);
        CREATE VIRTUAL TABLE node_fts USING fts5(raw_text);
    """)
    connection.execute(
        "INSERT INTO node_versions(node_id, raw_text) VALUES ('node-synthetic', 'synthetic only')"
    )
    connection.commit()
    connection.close()
    return path.read_bytes()


def test_e2_index_snapshot_adapter_checks_integrity_and_schema(tmp_path):
    payload = _make_e2_sqlite_snapshot(tmp_path / "e2.sqlite3")
    request = build_e2_index_snapshot_request(
        request_id="capture-e2-index-001", snapshot_bytes=payload,
        source_binding=_source_binding(), producer_version="0.1.0",
    )
    assert request["record"]["artifact_kind"] == "e2_search_index"
    assert request["payload_ref"]["sha256"] == content_digest(payload)


def test_e2_index_snapshot_rejects_non_sqlite_payload():
    with pytest.raises(CaptureError, match="header"):
        build_e2_index_snapshot_request(
            request_id="bad-e2-header", snapshot_bytes=b"not sqlite",
            source_binding=_source_binding(), producer_version="0.1.0",
        )


def test_e2_retrieval_result_adapter_preserves_exact_node_provenance():
    report = {
        "runtime": "one-shot-memory",
        "source_index": {"documents_active": 1, "documents_total": 1, "nodes_current": 1},
        "search_index": {"inserted": 1}, "entities_loaded": 0,
        "integrity": {"ok": True},
        "search": {
            "query": "synthetic query", "status": "ok",
            "results": [{
                "node_id": "node-synthetic", "content_hash": "sha256:" + "b" * 64,
                "source_path": "__synthetic__/fixture.md", "excerpt": "synthetic only",
            }],
        },
    }
    request = build_e2_retrieval_result_request(
        request_id="capture-e2-result-001", search_report=report,
        source_binding=_source_binding(), producer_version="0.1.0",
    )
    assert request["record"]["artifact_kind"] == "retrieval_result"
    assert request["record"]["node_refs"] == [{
        "node_id": "node-synthetic", "content_hash": "sha256:" + "b" * 64, "role": "retrieved",
    }]
    assert request["payload_ref"]["sha256"] == content_digest(canonical_json_bytes(report))


def test_e2_retrieval_result_rejects_failed_integrity():
    report = {"runtime": "one-shot-memory", "integrity": {"ok": False}, "search": {"results": []}}
    with pytest.raises(CaptureError, match="integrity"):
        build_e2_retrieval_result_request(
            request_id="capture-e2-result-bad", search_report=report,
            source_binding=_source_binding(), producer_version="0.1.0",
        )


def test_b1_context_pack_adapter_requires_validation_and_emits_node_refs():
    pack = {
        "schema_version": "sfra.context_pack.v1", "status": "complete", "query": "synthetic query",
        "Included": [{"node_id": "node-included", "content_hash": "sha256:" + "1" * 64}],
        "Deferred": [{"node_id": "node-deferred", "content_hash": "sha256:" + "2" * 64}],
        "Known": [{"node_id": "node-known", "content_hash": "sha256:" + "3" * 64}],
        "Version Changes": [{
            "node_id": "node-version", "known_hash": "sha256:" + "4" * 64,
            "current_hash": "sha256:" + "5" * 64,
        }],
    }
    validated = []

    def validator(value):
        validated.append(value)
        assert value["schema_version"] == "sfra.context_pack.v1"

    request = build_b1_context_pack_request(
        request_id="capture-b1-001", context_pack=pack,
        source_binding=_source_binding(), producer_version="1.0.0",
        validate_context_pack=validator,
    )
    assert validated == [pack]
    assert request["record"]["artifact_kind"] == "b1_context_pack"
    assert {item["role"] for item in request["record"]["node_refs"]} == {
        "included", "deferred", "known", "version_known", "version_current",
    }


def test_b1_context_pack_adapter_rejects_missing_validator():
    with pytest.raises(CaptureError, match="validator"):
        build_b1_context_pack_request(
            request_id="capture-b1-no-validator",
            context_pack={"schema_version": "sfra.context_pack.v1"},
            source_binding=_source_binding(), producer_version="1.0.0",
            validate_context_pack=None,
        )
import hashlib
import json

from sfra_memory.capture import (
    CaptureError,
    build_computation_artifact_request,
    preview_computation_artifact,
    write_computation_artifact_to_inbox,
)


def _binding():
    return {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
        "snapshot_id": "sha256:" + "b" * 64,
    }


def test_preview_reports_identity_and_provenance_but_not_payload_contents():
    payload = b'{"raw_text":"synthetic private fixture text"}'
    request = build_computation_artifact_request(
        request_id="preview-test-001",
        artifact_kind="retrieval_result",
        source_binding=_binding(),
        producer={"component": "E2", "version": "0.1.0"},
        payload_bytes=payload,
        media_type="application/json",
        created_at="2026-12-09T17:30:00Z",
    )

    report = preview_computation_artifact(request, payload)

    assert report["format"] == "sfra.memory.capture-preview.v1"
    assert report["request_id"] == "preview-test-001"
    assert report["artifact_kind"] == "retrieval_result"
    assert report["source_binding"]["snapshot_id"] == "sha256:" + "b" * 64
    assert report["payload"]["sha256"] == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert report["payload"]["byte_size"] == len(payload)
    assert report["write_performed"] is False
    assert report["inbox_modified"] is False
    assert report["network_accessed"] is False
    encoded = json.dumps(report)
    assert "synthetic private fixture text" not in encoded
    assert "raw_text" not in encoded


def test_preview_rejects_payload_digest_mismatch():
    payload = b"original bytes"
    request = build_computation_artifact_request(
        request_id="preview-mismatch",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    with pytest.raises(CaptureError, match="payload bytes"):
        preview_computation_artifact(request, b"tampered bytes")


def test_preview_rejects_high_confidence_secret_material():
    payload = b"-----BEGIN PRIVATE KEY-----"
    request = build_computation_artifact_request(
        request_id="preview-secret",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    with pytest.raises(CaptureError, match="validation"):
        preview_computation_artifact(request, payload)


def test_batch_preview_is_deterministic_and_redacts_all_payloads():
    payload1 = b'{"raw_text":"synthetic first source"}'
    payload2 = b'{"raw_text":"synthetic second source"}'
    request1 = build_computation_artifact_request(
        request_id="batch-preview-1",
        artifact_kind="e2_search_index",
        source_binding=_source_binding(),
        producer={"component": "E2", "version": "0.1.0"},
        payload_bytes=payload1,
        media_type="application/json",
        created_at="2026-12-09T17:45:00Z",
    )
    request2 = build_computation_artifact_request(
        request_id="batch-preview-2",
        artifact_kind="b1_context_pack",
        source_binding=_source_binding(),
        producer={"component": "B1", "version": "1.0.0"},
        payload_bytes=payload2,
        media_type="application/json",
        created_at="2026-12-09T17:45:00Z",
    )

    report = preview_computation_artifact_batch([
        (request1, payload1),
        (request2, payload2),
    ])
    repeated = preview_computation_artifact_batch([
        (request1, payload1),
        (request2, payload2),
    ])

    assert report["batch_sha256"] == repeated["batch_sha256"]
    assert report["artifact_count"] == 2
    assert report["total_payload_bytes"] == len(payload1) + len(payload2)
    assert report["artifact_kind_counts"] == {
        "b1_context_pack": 1,
        "e2_search_index": 1,
    }
    assert report["write_performed"] is False
    encoded = json.dumps(report)
    assert "synthetic first source" not in encoded
    assert "synthetic second source" not in encoded
    assert "__synthetic__" not in encoded


def test_batch_preview_rejects_duplicate_request_ids():
    payload = b"same payload"
    request = build_computation_artifact_request(
        request_id="batch-duplicate",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    with pytest.raises(CaptureError, match="duplicate request IDs"):
        preview_computation_artifact_batch([
            (request, payload),
            (request, payload),
        ])


def test_batch_preview_rejects_an_invalid_member_without_emitting_a_report():
    valid_payload = b"valid"
    valid_request = build_computation_artifact_request(
        request_id="batch-valid",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=valid_payload,
        media_type="application/octet-stream",
    )
    invalid_payload = b"original"
    invalid_request = build_computation_artifact_request(
        request_id="batch-invalid",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=invalid_payload,
        media_type="application/octet-stream",
    )
    with pytest.raises(CaptureError, match="payload bytes"):
        preview_computation_artifact_batch([
            (valid_request, valid_payload),
            (invalid_request, b"tampered"),
        ])



def test_digest_reference_normalization_is_ordered_and_deduplicated_in_linear_pass() -> None:
    first = "sha256:" + "1" * 64
    second = "sha256:" + "2" * 64

    assert _digest_refs([first, second, first, second, first], "interaction_refs") == [
        first,
        second,
    ]


def test_builtin_reference_sequences_are_rejected_before_iteration(monkeypatch: pytest.MonkeyPatch) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)
    digest = "sha256:" + "a" * 64
    node_ref = {"node_id": "node-1", "content_hash": digest}

    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module._digest_refs([digest, digest, digest], "interaction_refs")
    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module._node_refs((node_ref, node_ref, node_ref))


@pytest.mark.parametrize("normalizer", ["digest", "node"])
def test_custom_reference_sequences_do_not_call_caller_len(
    normalizer: str,
) -> None:
    from collections.abc import Sequence

    digest = "sha256:" + "a" * 64
    supplied_value = (
        digest
        if normalizer == "digest"
        else {"node_id": "node-1", "content_hash": digest}
    )

    class OpaqueSequence(Sequence):
        def __len__(self):
            raise AssertionError("custom Sequence.__len__ must not run")

        def __getitem__(self, index):
            if index == 0:
                return supplied_value
            raise IndexError

    if normalizer == "digest":
        assert _digest_refs(OpaqueSequence(), "interaction_refs") == [digest]
    else:
        assert _node_refs(OpaqueSequence()) == [
            {"node_id": "node-1", "content_hash": digest}
        ]


@pytest.mark.parametrize("normalizer", ["digest", "node"])
@pytest.mark.parametrize("failure_phase", ["iter", "next"])
def test_reference_helpers_normalize_custom_sequence_iteration_errors(
    normalizer: str,
    failure_phase: str,
) -> None:
    from collections.abc import Sequence

    digest = "sha256:" + "a" * 64
    supplied_value = (
        digest
        if normalizer == "digest"
        else {"node_id": "node-1", "content_hash": digest}
    )

    class BrokenSequence(Sequence):
        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index == 0:
                return supplied_value
            raise IndexError

        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller iterator setup failed")

            def values():
                yield supplied_value
                raise RuntimeError("caller iterator failed during traversal")

            return values()

    with pytest.raises(CaptureError, match="sequence could not be enumerated safely"):
        if normalizer == "digest":
            _digest_refs(BrokenSequence(), "interaction_refs")
        else:
            _node_refs(BrokenSequence())


@pytest.mark.parametrize("failure_phase", ["iter", "next", "getitem"])
def test_source_binding_normalizes_custom_mapping_access_errors(
    failure_phase: str,
) -> None:
    from collections.abc import Mapping

    fields = _source_binding()

    class BrokenMapping(Mapping):
        def __len__(self):
            return len(fields)

        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller mapping iterator setup failed")

            def keys():
                yield "repository"
                if failure_phase == "next":
                    raise RuntimeError("caller mapping iterator failed during traversal")
                yield from tuple(fields)[1:]

            return keys()

        def __getitem__(self, key):
            if failure_phase == "getitem":
                raise RuntimeError("caller mapping lookup failed")
            return fields[key]

    with pytest.raises(CaptureError, match="source_binding fields cannot be read safely"):
        capture_module._source_binding(BrokenMapping())


def test_capture_reference_iteration_is_still_bounded_when_sequence_lies_about_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module
    from collections.abc import Sequence

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)
    digest = "sha256:" + "a" * 64

    class UnderreportedSequence(Sequence):
        def __len__(self) -> int:
            return 0

        def __getitem__(self, index):
            if index < 3:
                return digest
            raise IndexError

    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module._digest_refs(UnderreportedSequence(), "interaction_refs")


def test_computation_artifact_builder_and_preview_reject_hostile_bytes_before_hooks(tmp_path) -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("caller-controlled bytes truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-controlled bytes length must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("caller-controlled bytes decoder must not run")

    payload = b'{"fixture":"safe"}'
    common = {
        "request_id": "capture-hostile-payload",
        "artifact_kind": "other",
        "source_binding": _source_binding(),
        "producer": {"component": "fixture", "version": "1.0.0"},
        "media_type": "application/json",
    }

    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        build_computation_artifact_request(
            **common,
            payload_bytes=HostileBytes(payload),
        )

    valid_request = build_computation_artifact_request(
        **common,
        payload_bytes=payload,
    )
    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        capture_module.preview_computation_artifact(
            valid_request,
            HostileBytes(payload),
        )

    inbox_root = tmp_path / "hostile-payload-inbox"
    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        write_computation_artifact_to_inbox(
            inbox_root,
            valid_request,
            HostileBytes(payload),
        )
    assert not inbox_root.exists()


def test_node_reference_text_fields_have_explicit_bounds() -> None:
    import sfra_memory.capture as capture_module

    digest = "sha256:" + "a" * 64
    with pytest.raises(CaptureError, match="node_id"):
        capture_module._node_refs([
            {"node_id": "n" * (capture_module._MAX_NODE_ID_CHARS + 1), "content_hash": digest}
        ])
    with pytest.raises(CaptureError, match="role"):
        capture_module._node_refs([
            {"node_id": "node-1", "content_hash": digest, "role": "r" * (capture_module._MAX_REFERENCE_ROLE_CHARS + 1)}
        ])


def test_e2_retrieval_result_rejects_oversized_result_window_before_collecting_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 1)
    report = {
        "runtime": "one-shot-memory",
        "integrity": {"ok": True},
        "search": {"results": [{}, {}]},
    }
    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module.build_e2_retrieval_result_request(
            request_id="capture-e2-oversized-results",
            search_report=report,
            source_binding=_source_binding(),
            producer_version="0.1.0",
        )


def test_b1_context_pack_rejects_oversized_sections_before_validator_or_reference_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)
    validator_calls = []
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [{}, {}, {}],
    }
    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module.build_b1_context_pack_request(
            request_id="capture-b1-oversized-section",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="1.0.0",
            validate_context_pack=lambda value: validator_calls.append(value),
        )
    assert validator_calls == []


def test_b1_context_pack_counts_version_change_pairs_toward_reference_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [],
        "Deferred": [],
        "Known": [],
        "Version Changes": [{} , {}],
    }
    with pytest.raises(CaptureError, match="reference item limit"):
        capture_module.build_b1_context_pack_request(
            request_id="capture-b1-oversized-version-changes",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="1.0.0",
            validate_context_pack=lambda value: None,
        )



def test_artifact_batch_preview_rejects_sequence_that_underreports_its_length():
    import sfra_memory.capture as capture_module
    from collections.abc import Sequence

    payload = b'{"fixture":"bounded"}'
    request = build_computation_artifact_request(
        request_id="batch-underreported",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )

    class UnderreportedSequence(Sequence):
        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index < 101:
                return request, payload
            raise IndexError

    with pytest.raises(CaptureError, match="configured item limit"):
        capture_module.preview_computation_artifact_batch(UnderreportedSequence())


def test_artifact_batch_preview_rejects_sequence_length_change():
    import sfra_memory.capture as capture_module
    from collections.abc import Sequence

    payload = b'{"fixture":"bounded"}'
    request = build_computation_artifact_request(
        request_id="batch-changing-length",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )

    class ChangingSequence(Sequence):
        def __len__(self):
            return 2

        def __getitem__(self, index):
            if index == 0:
                return request, payload
            raise IndexError

    with pytest.raises(CaptureError, match="changed while it was being read"):
        capture_module.preview_computation_artifact_batch(ChangingSequence())



def test_write_to_inbox_rejects_oversized_existing_content_addressed_payload(tmp_path):
    import sfra_memory.capture as capture_module

    payload = b'{"fixture":"bounded"}'
    request = build_computation_artifact_request(
        request_id="capture-existing-oversized-payload",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )
    inbox = tmp_path / "inbox"
    payload_dir = inbox / "payloads"
    payload_dir.mkdir(parents=True)
    digest = request["payload_ref"]["sha256"].split(":", 1)[1]
    existing = payload_dir / f"{digest}.bin"
    with existing.open("wb") as handle:
        handle.truncate(capture_module.MAX_PAYLOAD_BYTES + 1)

    with pytest.raises(
        CaptureError,
        match="unreadable or oversized|unstable or outside its configured size limit",
    ):
        capture_module.write_computation_artifact_to_inbox(inbox, request, payload)

    assert not (inbox / "requests" / "capture-existing-oversized-payload.json").exists()



@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database", "elsewhere/structure.sqlite3"),
        ("database_sha256", 17),
        ("source_repository", 17),
        ("vault_ref", 17),
        ("vault_commit_sha", 17),
        ("indexer_version", 17),
        ("format_version", True),
        ("format_version", "1"),
    ],
)
def test_e1_snapshot_rejects_invalid_manifest_scalars_before_verifier(
    tmp_path,
    field,
    value,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = b"synthetic-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest[field] = value
    (state / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True),
        encoding="utf-8",
    )
    (state / "structure.sqlite3").write_bytes(database)
    verifier_calls = []

    with pytest.raises(CaptureError):
        build_e1_index_snapshot_request(
            request_id=f"capture-e1-invalid-{field}",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda root: verifier_calls.append(root) or manifest,
        )

    assert verifier_calls == []


def test_e1_snapshot_rejects_duplicate_manifest_keys_before_verifier(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = b"synthetic-database"
    database_digest = content_digest(database)
    manifest = (
        '{"format_version":1,'
        '"database":"state/structure.sqlite3",'
        f'"database_sha256":"{database_digest}",'
        f'"database_sha256":"{database_digest}",'
        '"source_repository":"yeatu/obsidianGP",'
        '"vault_ref":"synthetic",'
        '"vault_commit_sha":"' + "b" * 40 + '",'
        '"indexer_version":"0.2.0"}'
    )
    (state / "manifest.json").write_text(manifest, encoding="utf-8")
    (state / "structure.sqlite3").write_bytes(database)
    verifier_calls = []

    with pytest.raises(CaptureError, match="unique-key UTF-8 JSON"):
        build_e1_index_snapshot_request(
            request_id="capture-e1-duplicate-manifest-key",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda root: verifier_calls.append(root) or {},
        )

    assert verifier_calls == []


def test_e1_snapshot_bounds_the_trusted_verifier_result_before_comparison(tmp_path):
    import sfra_memory.capture as capture_module

    state = tmp_path / "state"
    state.mkdir()
    database = b"synthetic-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_path = state / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    (state / "structure.sqlite3").write_bytes(database)
    verifier_calls = []

    def oversized_verifier(verifier_root):
        verifier_calls.append(verifier_root)
        verified = json.loads(
            (verifier_root / "state" / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        verified["extra"] = "x" * (capture_module.MAX_REQUEST_BYTES + 1)
        return verified

    with pytest.raises(
        CaptureError,
        match="trusted E1 state verifier rejected the pinned snapshot",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-oversized-verifier-result",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=oversized_verifier,
        )

    assert len(verifier_calls) == 1


def test_e1_snapshot_rejects_verifier_json_type_coercion(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = b"synthetic-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    (state / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True),
        encoding="utf-8",
    )
    (state / "structure.sqlite3").write_bytes(database)
    verifier_calls = []

    def coercing_verifier(root):
        verifier_calls.append(root)
        verified = json.loads(
            (root / "state" / "manifest.json").read_text(encoding="utf-8")
        )
        # Python considers True == 1, but JSON boolean and integer are distinct.
        verified["format_version"] = True
        return verified

    with pytest.raises(
        CaptureError,
        match="E1 verifier result differs from the published manifest",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-verifier-type-coercion",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=coercing_verifier,
        )

    assert len(verifier_calls) == 1


def test_e1_snapshot_rejects_oversized_manifest_before_verifier_or_full_read(tmp_path):
    import sfra_memory.capture as capture_module

    state = tmp_path / "state"
    state.mkdir()
    manifest_path = state / "manifest.json"
    with manifest_path.open("wb") as handle:
        handle.truncate(capture_module.MAX_REQUEST_BYTES + 1)
    (state / "structure.sqlite3").write_bytes(b"synthetic-database")
    verifier_calls = []

    with pytest.raises(CaptureError, match="unreadable or oversized"):
        capture_module.build_e1_index_snapshot_request(
            request_id="capture-e1-oversized-manifest",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda root: verifier_calls.append(root),
        )

    assert verifier_calls == []


def test_e1_snapshot_rejects_oversized_database_before_verifier_or_full_read(tmp_path):
    import sfra_memory.capture as capture_module

    state = tmp_path / "state"
    state.mkdir()
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": "sha256:" + "0" * 64,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    (state / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    database_path = state / "structure.sqlite3"
    with database_path.open("wb") as handle:
        handle.truncate(capture_module.MAX_PAYLOAD_BYTES + 1)
    verifier_calls = []

    with pytest.raises(CaptureError, match="unreadable or oversized"):
        capture_module.build_e1_index_snapshot_request(
            request_id="capture-e1-oversized-database",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda root: verifier_calls.append(root),
        )

    assert verifier_calls == []



def test_e1_snapshot_normalizes_excessive_manifest_json_nesting(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "manifest.json").write_text(
        '{"nested":' * 2000 + "null" + "}" * 2000,
        encoding="utf-8",
    )
    (state / "structure.sqlite3").write_bytes(b"synthetic-database")

    with pytest.raises(CaptureError, match="unique-key UTF-8 JSON"):
        build_e1_index_snapshot_request(
            request_id="capture-e1-deep-manifest",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda root: {},
        )



def test_node_reference_mapping_rejects_unbounded_key_iterators_early() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    digest = "sha256:" + "a" * 64

    class UnboundedMapping(Mapping):
        def __getitem__(self, key):
            return {
                "node_id": "node-1",
                "content_hash": digest,
                "role": "retrieved",
            }[key]

        def __iter__(self):
            yield "node_id"
            yield "content_hash"
            yield "role"
            index = 0
            while True:
                yield f"unexpected-{index}"
                index += 1

        def __len__(self):
            return 3

    with pytest.raises(CaptureError, match="bounded contract"):
        capture_module._node_refs([UnboundedMapping()])


@pytest.mark.parametrize(
    ("normalizer", "fields"),
    [
        ("source_binding", ("repository", "branch", "commit_sha", "scope", "source_inventory_sha256", "snapshot_id")),
        ("producer", ("component", "version", "schema_version", "configuration_sha256")),
    ],
)
def test_capture_mapping_normalizers_stop_after_the_allowlist(
    normalizer: str,
    fields: tuple[str, ...],
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    class UnboundedMapping(Mapping):
        def __getitem__(self, key):
            return {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
                "component": "fixture",
                "version": "1",
            }.get(key, "synthetic")

        def __iter__(self):
            yield from fields
            index = 0
            while True:
                yield f"unexpected-{index}"
                index += 1

        def __len__(self):
            return len(fields)

    with pytest.raises(CaptureError, match="bounded contract"):
        getattr(capture_module, f"_{normalizer}")(UnboundedMapping())


def test_preview_rejects_unbounded_top_level_request_mapping() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    fields = (
        "format", "schema_version", "request_id", "record_kind", "actor_type",
        "actor_id", "created_at", "target_type", "record", "payload_ref",
        "taxonomy_action",
    )

    class UnboundedRequestMapping(Mapping):
        def __getitem__(self, key):
            return {
                "format": "sfra.memory.write-request.v1",
                "schema_version": 1,
                "request_id": "unbounded-request",
                "record_kind": "computation_artifact",
                "actor_type": "assistant",
                "actor_id": "assistant",
                "created_at": "2026-12-20T00:00:00Z",
                "target_type": "artifact",
                "record": {},
                "payload_ref": {},
                "taxonomy_action": "propose",
            }[key]

        def __iter__(self):
            yield from fields
            index = 0
            while True:
                yield f"unexpected-{index}"
                index += 1

        def __len__(self):
            return len(fields)

    with pytest.raises(CaptureError, match="bounded contract"):
        capture_module.preview_computation_artifact(UnboundedRequestMapping(), b"payload")



def test_mapping_snapshot_rejects_str_subclass_keys_before_hash_or_lookup() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-controlled string hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-controlled string equality must not run")

    class HostileMapping(Mapping):
        def __iter__(self):
            yield HostileString("repository")

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise AssertionError("Mapping lookup must not run for string subclasses")

    with pytest.raises(CaptureError, match="fields do not match"):
        capture_module._source_binding(HostileMapping())


def test_artifact_batch_rejects_tuple_subclass_before_custom_iteration() -> None:
    import sfra_memory.capture as capture_module

    class HostilePair(tuple):
        def __new__(cls):
            return tuple.__new__(cls, ("request", b"payload"))

        def __iter__(self):
            raise AssertionError("caller-controlled pair iterator must not run")

        def __len__(self):
            raise AssertionError("caller-controlled pair length must not run")

    with pytest.raises(CaptureError, match="built-in tuple or list"):
        capture_module.preview_computation_artifact_batch([HostilePair()])


def test_artifact_batch_rejects_list_subclass_before_custom_iteration() -> None:
    import sfra_memory.capture as capture_module

    class HostilePair(list):
        def __init__(self):
            list.__init__(self, ["request", b"payload"])

        def __iter__(self):
            raise AssertionError("caller-controlled pair iterator must not run")

        def __len__(self):
            raise AssertionError("caller-controlled pair length must not run")

    with pytest.raises(CaptureError, match="built-in tuple or list"):
        capture_module.preview_computation_artifact_batch([HostilePair()])



def test_write_request_snapshot_detaches_nested_record_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    original_record = {
        "format": "sfra.computation-artifact.v1",
        "nested": {"state": ["before"]},
    }
    original_payload_ref = {
        "path": "payloads/" + "a" * 64 + ".bin",
        "sha256": "sha256:" + "a" * 64,
        "byte_size": 1,
    }

    class MutatingRequest(Mapping):
        def __iter__(self):
            return iter((
                "format",
                "schema_version",
                "request_id",
                "record_kind",
                "actor_type",
                "actor_id",
                "created_at",
                "target_type",
                "record",
                "payload_ref",
            ))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "record":
                return original_record
            if key == "payload_ref":
                # A later outer Mapping callback mutates the earlier nested
                # value after the request snapshot has already observed it.
                original_record["nested"]["state"].append("after")
                return original_payload_ref
            scalar_values = {
                "format": "sfra.memory.write-request.v1",
                "schema_version": 1,
                "request_id": "capture-snapshot-callback",
                "record_kind": "computation_artifact",
                "actor_type": "assistant",
                "actor_id": "assistant",
                "created_at": "2026-12-20T12:00:00Z",
                "target_type": "artifact",
            }
            return scalar_values[key]

    snapshot = _snapshot_write_request(MutatingRequest())

    assert original_record["nested"]["state"] == ["before", "after"]
    assert snapshot["record"]["nested"]["state"] == ["before"]
    assert snapshot["record"] is not original_record
    assert snapshot["payload_ref"] is not original_payload_ref



def test_artifact_batch_detaches_each_request_before_later_sequence_callbacks() -> None:
    from collections.abc import Sequence

    payload = b'{"batch":"snapshot"}'
    request = build_computation_artifact_request(
        request_id="capture-batch-before-callback",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )
    request["record"]["capture_marker"] = "before"

    second_request = build_computation_artifact_request(
        request_id="capture-batch-second",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )

    class MutatingBatch(Sequence):
        def __len__(self):
            return 2

        def __iter__(self):
            yield (request, payload)
            # This callback occurs only after the first item has been yielded.
            request["record"]["capture_marker"] = "after"
            yield (second_request, payload)

        def __getitem__(self, _index):
            raise AssertionError("bounded batch traversal must use one iterator")

    snapshot = _snapshot_artifact_batch(MutatingBatch())

    assert request["record"]["capture_marker"] == "after"
    assert snapshot[0][0]["record"]["capture_marker"] == "before"
    assert snapshot[0][0] is not request



def test_e2_retrieval_report_is_detached_before_mapping_get_callbacks() -> None:
    report_data = {
        "runtime": "one-shot-memory",
        "integrity": {"ok": True},
        "search": {
            "results": [{
                "node_id": "node-original",
                "content_hash": "sha256:" + "a" * 64,
            }],
        },
    }

    class HostileReport(dict):
        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run after JSON snapshot")

    report = HostileReport(report_data)
    request = build_e2_retrieval_result_request(
        request_id="capture-e2-detached-report",
        search_report=report,
        source_binding=_source_binding(),
        producer_version="0.1.0",
    )

    assert request["record"]["node_refs"] == [{
        "node_id": "node-original",
        "content_hash": "sha256:" + "a" * 64,
        "role": "retrieved",
    }]
    assert request["payload_ref"]["sha256"] == content_digest(
        canonical_json_bytes(report_data)
    )


def test_b1_validator_cannot_mutate_the_snapshot_used_for_references_and_payload() -> None:
    context_pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [{
            "node_id": "node-before-validation",
            "content_hash": "sha256:" + "b" * 64,
        }],
        "Deferred": [],
        "Known": [],
        "Version Changes": [],
    }
    expected_payload = canonical_json_bytes(context_pack)

    def mutating_validator(value):
        value["Included"][0]["node_id"] = "node-after-validation"

    request = build_b1_context_pack_request(
        request_id="capture-b1-detached-validator",
        context_pack=context_pack,
        source_binding=_source_binding(),
        producer_version="1.0.0",
        validate_context_pack=mutating_validator,
    )

    assert context_pack["Included"][0]["node_id"] == "node-before-validation"
    assert request["record"]["node_refs"] == [{
        "node_id": "node-before-validation",
        "content_hash": "sha256:" + "b" * 64,
        "role": "included",
    }]
    assert request["payload_ref"]["sha256"] == content_digest(expected_payload)



def test_b1_validator_cannot_mutate_source_binding_or_interaction_refs() -> None:
    binding = _source_binding()
    original_digest = "sha256:" + "1" * 64
    injected_digest = "sha256:" + "2" * 64
    interaction_refs = [original_digest]
    context_pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [],
        "Deferred": [],
        "Known": [],
        "Version Changes": [],
    }

    def mutating_validator(_value):
        binding["repository"] = "attacker/changed"
        interaction_refs.append(injected_digest)

    request = build_b1_context_pack_request(
        request_id="capture-b1-detached-side-inputs",
        context_pack=context_pack,
        source_binding=binding,
        producer_version="1.0.0",
        validate_context_pack=mutating_validator,
        interaction_refs=interaction_refs,
    )

    assert binding["repository"] == "attacker/changed"
    assert interaction_refs == [original_digest, injected_digest]
    assert request["record"]["source_binding"]["repository"] == "yeatu/obsidianGP"
    assert request["record"]["interaction_refs"] == [original_digest]


def test_artifact_batch_rejects_aggregate_payload_before_preview(monkeypatch) -> None:
    monkeypatch.setattr(capture_module, "MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 16)
    payload_a = b"a" * 9
    payload_b = b"b" * 8
    artifacts = [
        (
            build_computation_artifact_request(
                request_id="aggregate-batch-a",
                artifact_kind="other",
                source_binding=_source_binding(),
                producer={"component": "fixture", "version": "1"},
                payload_bytes=payload_a,
                media_type="application/octet-stream",
            ),
            payload_a,
        ),
        (
            build_computation_artifact_request(
                request_id="aggregate-batch-b",
                artifact_kind="other",
                source_binding=_source_binding(),
                producer={"component": "fixture", "version": "1"},
                payload_bytes=payload_b,
                media_type="application/octet-stream",
            ),
            payload_b,
        ),
    ]

    preview_calls = []
    original_preview = capture_module.preview_computation_artifact

    def unexpected_preview(*args, **kwargs):
        preview_calls.append(True)
        return original_preview(*args, **kwargs)

    monkeypatch.setattr(capture_module, "preview_computation_artifact", unexpected_preview)
    with pytest.raises(CaptureError, match="aggregate.*byte limit"):
        capture_module.preview_computation_artifact_batch(artifacts)

    assert preview_calls == []



def test_artifact_batch_accepts_exact_aggregate_payload_limit(monkeypatch) -> None:
    monkeypatch.setattr(capture_module, "MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 16)
    payload_a = b"a" * 8
    payload_b = b"b" * 8
    artifacts = [
        (
            build_computation_artifact_request(
                request_id="aggregate-boundary-a",
                artifact_kind="other",
                source_binding=_source_binding(),
                producer={"component": "fixture", "version": "1"},
                payload_bytes=payload_a,
                media_type="application/octet-stream",
            ),
            payload_a,
        ),
        (
            build_computation_artifact_request(
                request_id="aggregate-boundary-b",
                artifact_kind="other",
                source_binding=_source_binding(),
                producer={"component": "fixture", "version": "1"},
                payload_bytes=payload_b,
                media_type="application/octet-stream",
            ),
            payload_b,
        ),
    ]

    preview = capture_module.preview_computation_artifact_batch(artifacts)

    assert preview["artifact_count"] == 2
    assert preview["total_payload_bytes"] == 16




@pytest.mark.parametrize("swapped_directory", ["requests", "payloads"])
def test_capture_inbox_write_uses_pinned_child_descriptor_during_symlink_swap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    swapped_directory: str,
) -> None:
    payload = b'{"content":"pinned write regression"}'
    request = build_computation_artifact_request(
        request_id=f"pinned-write-{swapped_directory}",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "capture-test", "version": "1"},
        payload_bytes=payload,
        media_type="application/json",
    )
    inbox = tmp_path / "inbox"
    (inbox / "requests").mkdir(parents=True)
    (inbox / "payloads").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    parked = inbox / f"{swapped_directory}-parked"
    target_name = (
        f"{request['request_id']}.json"
        if swapped_directory == "requests"
        else request["payload_ref"]["path"].split("/", 1)[1]
    )

    original_open = os.open
    swapped = False

    def swapping_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if not swapped and file == target_name and dir_fd is not None:
            (inbox / swapped_directory).rename(parked)
            (inbox / swapped_directory).symlink_to(
                outside,
                target_is_directory=True,
            )
            swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(capture_module.os, "open", swapping_open)
    try:
        with pytest.raises(CaptureError, match="directory entry changed during write"):
            write_computation_artifact_to_inbox(inbox, request, payload)
        assert swapped is True
        assert list(outside.iterdir()) == []
    finally:
        swapped_path = inbox / swapped_directory
        if swapped_path.is_symlink():
            swapped_path.unlink()
        if parked.exists() and not swapped_path.exists():
            parked.rename(swapped_path)


def test_e1_snapshot_rejects_state_directory_replacement_between_file_reads(
    tmp_path,
    monkeypatch,
) -> None:
    root = tmp_path / "e1-state"
    state = root / "state"
    state.mkdir(parents=True)
    database = b"synthetic-database-bytes"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    (state / "manifest.json").write_bytes(manifest_bytes)
    (state / "structure.sqlite3").write_bytes(database)

    original_reader = capture_module._read_regular_file
    verifier_calls: list[Path] = []
    parked = root / "state-original"
    replacement = root / "replacement"
    replacement.mkdir()
    (replacement / "manifest.json").write_bytes(manifest_bytes)
    (replacement / "structure.sqlite3").write_bytes(b"attacker-database")
    swapped = False

    def replace_state_after_manifest(path, read_root, **kwargs):
        nonlocal swapped
        result = original_reader(path, read_root, **kwargs)
        if path.name == "manifest.json" and not swapped:
            state.rename(parked)
            replacement.rename(state)
            swapped = True
        return result

    monkeypatch.setattr(capture_module, "_read_regular_file", replace_state_after_manifest)
    try:
        with pytest.raises(CaptureError, match="changed"):
            build_e1_index_snapshot_request(
                request_id="capture-e1-pinned-state",
                state_dir=root,
                source_binding=_source_binding(),
                verify_state=lambda verifier_root: verifier_calls.append(Path(verifier_root)) or manifest,
            )
    finally:
        if swapped:
            if state.exists():
                state.rename(replacement)
            if parked.exists():
                parked.rename(state)
            if replacement.exists():
                import shutil
                shutil.rmtree(replacement)

    assert swapped is True
    assert verifier_calls == []


def test_e1_verifier_cannot_mutate_the_detached_pinned_snapshot(tmp_path) -> None:
    root = tmp_path / "e1-state"
    state = root / "state"
    state.mkdir(parents=True)
    database = b"synthetic-e1-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    (state / "manifest.json").write_bytes(manifest_bytes)
    (state / "structure.sqlite3").write_bytes(database)

    def mutating_verifier(snapshot_root):
        snapshot_database = Path(snapshot_root) / "state" / "structure.sqlite3"
        snapshot_database.write_bytes(b"modified by verifier")
        return manifest

    with pytest.raises(
        CaptureError,
        match="changed the detached pinned manifest/database snapshot",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-reject-verifier-mutation",
            state_dir=root,
            source_binding=_source_binding(),
            verify_state=mutating_verifier,
        )

    assert (state / "structure.sqlite3").read_bytes() == database


def test_e1_verifier_cannot_replace_the_detached_snapshot_root(tmp_path) -> None:
    import shutil

    root = tmp_path / "e1-state"
    state = root / "state"
    state.mkdir(parents=True)
    database = b"synthetic-e1-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    (state / "manifest.json").write_bytes(manifest_bytes)
    (state / "structure.sqlite3").write_bytes(database)
    parked = tmp_path / "parked-detached-e1-root"

    def replacing_verifier(snapshot_root):
        snapshot_root = Path(snapshot_root)
        snapshot_root.rename(parked)
        snapshot_root.mkdir()
        # Preserve the original state/file inodes so the child signature
        # checks alone would pass; only the outer detached root is replaced.
        (parked / "state").rename(snapshot_root / "state")
        return manifest

    try:
        with pytest.raises(
            CaptureError,
            match="changed the detached pinned manifest/database snapshot",
        ):
            build_e1_index_snapshot_request(
                request_id="capture-e1-reject-verifier-root-replacement",
                state_dir=root,
                source_binding=_source_binding(),
                verify_state=replacing_verifier,
            )
    finally:
        if parked.exists():
            shutil.rmtree(parked)

    assert (state / "manifest.json").read_bytes() == manifest_bytes
    assert (state / "structure.sqlite3").read_bytes() == database


def test_e1_verifier_receives_detached_exact_manifest_and_database_snapshot(tmp_path) -> None:
    root = tmp_path / "e1-state"
    state = root / "state"
    state.mkdir(parents=True)
    database = b"synthetic-e1-database"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    (state / "manifest.json").write_bytes(manifest_bytes)
    (state / "structure.sqlite3").write_bytes(database)
    observed: list[Path] = []

    def verifier(snapshot_root):
        snapshot_root = Path(snapshot_root)
        observed.append(snapshot_root)
        assert snapshot_root != root
        assert (snapshot_root / "state" / "manifest.json").read_bytes() == manifest_bytes
        assert (snapshot_root / "state" / "structure.sqlite3").read_bytes() == database
        return json.loads((snapshot_root / "state" / "manifest.json").read_bytes())

    request, payload = build_e1_index_snapshot_request(
        request_id="capture-e1-detached-verifier",
        state_dir=root,
        source_binding=_source_binding(),
        verify_state=verifier,
    )

    assert len(observed) == 1
    assert request["record"]["artifact_kind"] == "e1_index_snapshot"
    assert payload


def test_artifact_batch_detaches_earlier_nested_dict_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    first_payload = b'{"batch":"first"}'
    second_payload = b'{"batch":"second"}'
    first = build_computation_artifact_request(
        request_id="batch-mapping-cross-mutation-first",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=first_payload,
        media_type="application/json",
    )
    second_backing = build_computation_artifact_request(
        request_id="batch-mapping-cross-mutation-second",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=second_payload,
        media_type="application/json",
    )
    first["record"]["producer"]["version"] = "before"

    class MutatingRequest(Mapping):
        def __iter__(self):
            return iter(second_backing)

        def __len__(self):
            raise AssertionError("request snapshot must not trust caller Mapping.__len__")

        def __getitem__(self, key):
            first["record"]["producer"]["version"] = "after"
            return second_backing[key]

    snapshot = _snapshot_artifact_batch([
        (first, first_payload),
        (MutatingRequest(), second_payload),
    ])

    assert first["record"]["producer"]["version"] == "after"
    assert snapshot[0][0]["record"]["producer"]["version"] == "before"
    assert snapshot[0][0] is not first


def test_artifact_batch_detaches_earlier_nested_list_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    first_payload = b'{"batch":"first-list"}'
    second_payload = b'{"batch":"second-list"}'
    first = build_computation_artifact_request(
        request_id="batch-list-cross-mutation-first",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=first_payload,
        media_type="application/json",
    )
    second_backing = build_computation_artifact_request(
        request_id="batch-list-cross-mutation-second",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=second_payload,
        media_type="application/json",
    )
    first["record"]["facet_assignments"] = ["sha256:" + "a" * 64]

    class MutatingRequest(Mapping):
        def __iter__(self):
            return iter(second_backing)

        def __len__(self):
            raise AssertionError("request snapshot must not trust caller Mapping.__len__")

        def __getitem__(self, key):
            first["record"]["facet_assignments"][0] = "sha256:" + "b" * 64
            return second_backing[key]

    snapshot = _snapshot_artifact_batch([
        (first, first_payload),
        (MutatingRequest(), second_payload),
    ])

    assert first["record"]["facet_assignments"] == ["sha256:" + "b" * 64]
    assert snapshot[0][0]["record"]["facet_assignments"] == [
        "sha256:" + "a" * 64
    ]
    assert snapshot[0][0] is not first


def test_write_request_nested_record_is_bounded_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    payload = b'{"bounded":"fixture"}'
    request = build_computation_artifact_request(
        request_id="capture-nested-bound-before-encode",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=payload,
        media_type="application/json",
    )
    request["record"]["untrusted_large_value"] = "x" * (capture_module.MAX_REQUEST_BYTES + 128)

    def unexpected_materialization(_value):
        raise AssertionError("oversized nested request must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._snapshot_write_request(request)


def test_write_request_snapshot_detaches_taxonomy_action_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    original_taxonomy_action = {
        "action": "propose",
        "nested": {"status": "before"},
    }
    original_payload_ref = {
        "path": "payloads/" + "a" * 64 + ".bin",
        "sha256": "sha256:" + "a" * 64,
        "byte_size": 1,
    }

    class MutatingRequest(Mapping):
        def __iter__(self):
            return iter((
                "format",
                "schema_version",
                "request_id",
                "record_kind",
                "actor_type",
                "actor_id",
                "created_at",
                "target_type",
                "record",
                "taxonomy_action",
                "payload_ref",
            ))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "record":
                return {"format": "sfra.computation-artifact.v1", "schema_version": 1}
            if key == "taxonomy_action":
                return original_taxonomy_action
            if key == "payload_ref":
                original_taxonomy_action["nested"]["status"] = "after"
                return original_payload_ref
            scalar_values = {
                "format": "sfra.memory.write-request.v1",
                "schema_version": 1,
                "request_id": "capture-taxonomy-callback",
                "record_kind": "computation_artifact",
                "actor_type": "assistant",
                "actor_id": "assistant",
                "created_at": "2026-12-20T12:00:00Z",
                "target_type": "artifact",
            }
            return scalar_values[key]

    snapshot = _snapshot_write_request(MutatingRequest())

    assert original_taxonomy_action["nested"]["status"] == "after"
    assert snapshot["taxonomy_action"]["nested"]["status"] == "before"
    assert snapshot["taxonomy_action"] is not original_taxonomy_action


def test_json_mapping_nested_payload_is_bounded_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 64)

    def unexpected_materialization(_value):
        raise AssertionError("oversized nested payload must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._snapshot_json_mapping(
            {"nested": {"content": "x" * 128}},
            label="bounded nested payload",
        )


def test_json_mapping_snapshot_rejects_custom_callback_mutating_prior_builtin_descendant() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    earlier = {"state": "before"}

    class MutatingMapping(Mapping):
        def __iter__(self):
            yield "trigger"

        def __len__(self):
            raise AssertionError("bounded copier must not trust custom Mapping.__len__")

        def __getitem__(self, _key):
            earlier["state"] = "after"
            return "callback"

    supplied = {
        "a_builtin_descendant": earlier,
        "z_custom_callback": MutatingMapping(),
    }
    with pytest.raises(CaptureError, match="cannot be snapshotted as bounded JSON"):
        capture_module._snapshot_json_mapping(
            supplied,
            label="nested mutation fixture",
        )

    assert earlier == {"state": "after"}



def test_capture_scalar_string_subclasses_are_rejected_before_caller_hooks() -> None:
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-controlled string hash must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled string equality must not run")

        def strip(self):
            raise AssertionError("caller-controlled strip must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled replace must not run")

    def hostile(value: str) -> str:
        return HostileString(value)

    source_fields = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
        "source_inventory_sha256": "sha256:" + "1" * 64,
        "snapshot_id": "sha256:" + "2" * 64,
    }
    for field, value in source_fields.items():
        candidate = dict(source_fields)
        candidate[field] = hostile(value)
        with pytest.raises(CaptureError):
            capture_module._source_binding(candidate)

    producer_fields = {
        "component": "fixture",
        "version": "1.0.0",
        "schema_version": "1",
        "configuration_sha256": "sha256:" + "3" * 64,
    }
    for field, value in producer_fields.items():
        candidate = dict(producer_fields)
        candidate[field] = hostile(value)
        with pytest.raises(CaptureError):
            capture_module._producer(candidate)

    digest = "sha256:" + "a" * 64
    for field, value in (
        ("node_id", "node-1"),
        ("content_hash", digest),
        ("role", "retrieved"),
    ):
        reference = {"node_id": "node-1", "content_hash": digest, "role": "retrieved"}
        reference[field] = hostile(value)
        with pytest.raises(CaptureError):
            capture_module._node_refs([reference])

    with pytest.raises(CaptureError):
        capture_module._digest_refs([hostile(digest)], "interaction_refs")
    with pytest.raises(CaptureError):
        capture_module._timestamp(hostile("2026-12-20T12:00:00Z"))


def test_computation_artifact_builder_rejects_hostile_scalar_subclasses() -> None:
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-controlled string hash must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled string equality must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled replace must not run")

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled bytes length must not run")

        def __bool__(self):
            raise AssertionError("caller-controlled bytes truthiness must not run")

    payload = b'{"fixture":"safe"}'
    base = {
        "request_id": "capture-exact-builtins",
        "artifact_kind": "other",
        "source_binding": _source_binding(),
        "producer": {"component": "fixture", "version": "1.0.0"},
        "payload_bytes": payload,
        "media_type": "application/json",
    }
    candidates = [
        {**base, "request_id": HostileString("capture-exact-builtins")},
        {**base, "artifact_kind": HostileString("other")},
        {**base, "media_type": HostileString("application/json")},
        {**base, "payload_bytes": HostileBytes(payload)},
    ]
    for candidate in candidates:
        with pytest.raises(CaptureError):
            build_computation_artifact_request(**candidate)


def test_sqlite_snapshot_rejects_oversized_bytes_before_temporary_file_write(monkeypatch):
    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 16)

    def unexpected_temporary_directory(*_args, **_kwargs):
        raise AssertionError("oversized SQLite payload must be rejected before tempfile allocation")

    monkeypatch.setattr(capture_module.tempfile, "TemporaryDirectory", unexpected_temporary_directory)
    payload = b"SQLite format 3\x00" + b"x" * 16

    with pytest.raises(CaptureError, match="configured payload byte limit"):
        capture_module._validate_sqlite_snapshot(payload, set())


def test_sqlite_snapshot_rejects_bytes_subclasses_before_caller_methods(monkeypatch):
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    def unexpected_temporary_directory(*_args, **_kwargs):
        raise AssertionError("non-builtin bytes must be rejected before tempfile allocation")

    monkeypatch.setattr(capture_module.tempfile, "TemporaryDirectory", unexpected_temporary_directory)
    with pytest.raises(CaptureError, match="built-in bytes"):
        capture_module._validate_sqlite_snapshot(
            HostileBytes(b"SQLite format 3\x00"),
            set(),
        )


def _write_existing_payload_for_hard_link_test(tmp_path: Path):
    payload = b"immutable shared payload"
    root = tmp_path / "inbox" / "v1"
    first = build_computation_artifact_request(
        request_id="hardlink-seed-request",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    _request_path, payload_path = write_computation_artifact_to_inbox(root, first, payload)
    second = build_computation_artifact_request(
        request_id="hardlink-reuse-request",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    return root, payload_path, second, payload


def test_capture_writer_rejects_existing_payload_with_external_hard_link_before_read(
    tmp_path,
    monkeypatch,
) -> None:
    root, payload_path, request, payload = _write_existing_payload_for_hard_link_test(tmp_path)
    outside = tmp_path / "outside-content-addressed-payload.bin"
    os.link(payload_path, outside)
    assert payload_path.stat().st_nlink == 2

    original_read = os.read
    body_reads: list[int] = []

    def observe_read(descriptor: int, size: int) -> bytes:
        body_reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(capture_module.os, "read", observe_read)
    with pytest.raises(CaptureError, match="single-link"):
        write_computation_artifact_to_inbox(root, request, payload)

    assert body_reads == []
    assert not (root / "requests" / "hardlink-reuse-request.json").exists()
    assert outside.samefile(payload_path)


def test_capture_writer_rejects_hard_link_added_after_stat_before_payload_open(
    tmp_path,
    monkeypatch,
) -> None:
    root, payload_path, request, payload = _write_existing_payload_for_hard_link_test(tmp_path)
    outside = tmp_path / "outside-raced-payload-before-open.bin"
    original_open = os.open
    original_read = os.read
    linked = False
    body_reads: list[int] = []
    payload_name = payload_path.name

    def add_link_before_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal linked
        if dir_fd is not None and file == payload_name and not linked:
            os.link(payload_name, outside, src_dir_fd=dir_fd)
            linked = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def observe_read(descriptor: int, size: int) -> bytes:
        body_reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(capture_module.os, "open", add_link_before_open)
    monkeypatch.setattr(capture_module.os, "read", observe_read)
    with pytest.raises(CaptureError, match="unstable|single-link"):
        write_computation_artifact_to_inbox(root, request, payload)

    assert linked is True
    assert outside.samefile(payload_path)
    assert body_reads == []
    assert not (root / "requests" / "hardlink-reuse-request.json").exists()


def test_capture_writer_rejects_hard_link_added_during_payload_read(
    tmp_path,
    monkeypatch,
) -> None:
    root, payload_path, request, payload = _write_existing_payload_for_hard_link_test(tmp_path)
    outside = tmp_path / "outside-raced-payload-during-read.bin"
    original_read = os.read
    linked = False
    read_bytes: list[int] = []

    def add_link_after_read(descriptor: int, size: int) -> bytes:
        nonlocal linked
        chunk = original_read(descriptor, size)
        if chunk and not linked:
            os.link(payload_path, outside)
            linked = True
        read_bytes.append(len(chunk))
        return chunk

    monkeypatch.setattr(capture_module.os, "read", add_link_after_read)
    with pytest.raises(CaptureError, match="changed while it was being read"):
        write_computation_artifact_to_inbox(root, request, payload)

    assert linked is True
    assert outside.samefile(payload_path)
    assert read_bytes and sum(read_bytes) <= len(payload) + 1
    assert not (root / "requests" / "hardlink-reuse-request.json").exists()


def test_capture_string_fields_reject_str_subclasses_before_caller_hooks() -> None:
    import sfra_memory.capture as capture_module

    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def strip(self):
            raise AssertionError("caller-defined strip must not run")

        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

    with pytest.raises(CaptureError, match="bounded non-empty string"):
        capture_module._source_binding({
            "repository": HostileString("yeatu/obsidianGP"),
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        })

    with pytest.raises(CaptureError, match="bounded non-empty string"):
        capture_module._producer({
            "component": HostileString("E2"),
            "version": "1.0.0",
        })

    with pytest.raises(CaptureError, match="bounded non-empty string"):
        capture_module._node_refs([{
            "node_id": HostileString("node-1"),
            "content_hash": "sha256:" + "a" * 64,
        }])

    with pytest.raises(CaptureError, match="SHA-256 references"):
        capture_module._digest_refs(
            [HostileString("sha256:" + "a" * 64)],
            "interaction_refs",
        )


def test_capture_request_scalar_strings_are_builtin_before_bounds_or_membership() -> None:
    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

    arguments = {
        "request_id": "capture-request",
        "artifact_kind": "other",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "E2", "version": "1.0.0"},
        "payload_bytes": b"payload",
        "media_type": "application/json",
        "created_at": "2026-12-20T12:00:00Z",
    }

    bad_request_id = dict(arguments)
    bad_request_id["request_id"] = HostileString("capture-request")
    with pytest.raises(CaptureError, match="request_id is invalid"):
        build_computation_artifact_request(**bad_request_id)

    bad_kind = dict(arguments)
    bad_kind["artifact_kind"] = HostileString("other")
    with pytest.raises(CaptureError, match="artifact_kind is unsupported"):
        build_computation_artifact_request(**bad_kind)

    bad_media = dict(arguments)
    bad_media["media_type"] = HostileString("application/json")
    with pytest.raises(CaptureError, match="bounded valid type/subtype"):
        build_computation_artifact_request(**bad_media)


def test_artifact_batch_detaches_earlier_request_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    payload = b"cross-request mapping callback payload"
    first = build_computation_artifact_request(
        request_id="capture-cross-request-mapping-first",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    first["record"]["callback_snapshot"] = {"state": ["before"]}
    second_backing = build_computation_artifact_request(
        request_id="capture-cross-request-mapping-second",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    class MutatingRequest(Mapping):
        def __init__(self) -> None:
            self.mutated = False

        def __iter__(self):
            return iter(second_backing)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            if not self.mutated:
                self.mutated = True
                first["record"]["callback_snapshot"]["state"].append("after")
            return second_backing[key]

    snapshot = _snapshot_artifact_batch([
        (first, payload),
        (MutatingRequest(), payload),
    ])

    assert first["record"]["callback_snapshot"]["state"] == ["before", "after"]
    assert snapshot[0][0]["record"]["callback_snapshot"]["state"] == ["before"]
    assert snapshot[0][0] is not first


def test_timestamp_rejects_str_subclasses_before_custom_length_or_replace_hooks() -> None:
    class HostileTimestamp(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-defined replace must not run")

    with pytest.raises(CaptureError, match="bounded ISO 8601"):
        capture_module._timestamp(HostileTimestamp("2026-12-20T12:00:00Z"))


def test_bounded_capture_json_accounts_for_json_escaping_before_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    def unexpected_materialization(_value):
        raise AssertionError("oversized escaped JSON must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._bounded_json_snapshot(
            {"value": chr(1) * 4},
            label="synthetic report",
            maximum_bytes=24,
        )



def test_e2_retrieval_report_is_bounded_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 64)

    def unexpected_materialization(_value):
        raise AssertionError("oversized E2 report must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    report = {
        "runtime": "one-shot-memory",
        "integrity": {"ok": True},
        "search": {"results": []},
        "large_extension": "x" * 128,
    }
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        build_e2_retrieval_result_request(
            request_id="bounded-e2-report",
            search_report=report,
            source_binding=_source_binding(),
            producer_version="1.0",
        )


def test_b1_context_pack_is_bounded_before_producer_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 64)
    validator_calls: list[object] = []

    def validator(value):
        validator_calls.append(value)

    context_pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [],
        "Deferred": [],
        "Known": [],
        "large_extension": "x" * 128,
    }
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        build_b1_context_pack_request(
            request_id="bounded-b1-pack",
            context_pack=context_pack,
            source_binding=_source_binding(),
            producer_version="1.0",
            validate_context_pack=validator,
        )

    assert validator_calls == []


def test_capture_mapping_preflights_multibyte_key_before_value_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping

    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 16)

    class UntrustedMapping(Mapping):
        def __init__(self) -> None:
            self.lookups = 0

        def __iter__(self):
            yield "é" * 7

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            self.lookups += 1
            raise AssertionError("oversized UTF-8 key must fail before value lookup")

    supplied = UntrustedMapping()
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._snapshot_json_mapping(supplied, label="synthetic mapping")

    assert supplied.lookups == 0


def test_digest_refs_preflight_oversized_values_before_regex_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 64)

    class UnexpectedRegex:
        def fullmatch(self, value):
            raise AssertionError("oversized reference must be rejected before regex validation")

    monkeypatch.setattr(capture_module, "_SHA256_RE", UnexpectedRegex())
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        _digest_refs(["x" * 128], "interaction_refs")



def test_capture_mapping_preflights_multibyte_string_value_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping

    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 16)

    class UntrustedMapping(Mapping):
        def __init__(self) -> None:
            self.lookups = 0

        def __iter__(self):
            yield "value"

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            self.lookups += 1
            return "é" * 8

    supplied = UntrustedMapping()

    def unexpected_materialization(_value):
        raise AssertionError("oversized UTF-8 value must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._snapshot_json_mapping(supplied, label="synthetic mapping")

    assert supplied.lookups == 1



def test_write_to_inbox_rejects_dangling_symlink_root(tmp_path: Path) -> None:
    real_root = tmp_path / "real-inbox"
    dangling = tmp_path / "dangling-inbox"
    dangling.symlink_to(real_root, target_is_directory=True)

    request = build_computation_artifact_request(
        request_id="dangling-inbox-root",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=b"synthetic",
        media_type="application/octet-stream",
    )

    with pytest.raises(CaptureError, match="could not be created or opened safely"):
        write_computation_artifact_to_inbox(dangling, request, b"synthetic")

    assert not real_root.exists()


@pytest.mark.skipif(os.name != "posix", reason="FIFO substitution test requires POSIX")
def test_existing_payload_reader_rejects_fifo_swap_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sfra_memory.capture as capture_module

    if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
        pytest.skip("non-blocking FIFO opens are unavailable")

    payload = b"synthetic"
    first_request = build_computation_artifact_request(
        request_id="fifo-swap-first",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    inbox = tmp_path / "fifo-inbox"
    write_computation_artifact_to_inbox(inbox, first_request, payload)

    payload_name = first_request["payload_ref"]["path"].split("/", 1)[1]
    payload_path = inbox / "payloads" / payload_name
    second_request = build_computation_artifact_request(
        request_id="fifo-swap-second",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    original_open = capture_module.os.open
    replaced = False

    def replace_with_fifo_before_open(path_value, flags, *args, **kwargs):
        nonlocal replaced
        if path_value == payload_name and not replaced:
            payload_path.unlink()
            os.mkfifo(payload_path)
            replaced = True
        return original_open(path_value, flags, *args, **kwargs)

    monkeypatch.setattr(capture_module.os, "open", replace_with_fifo_before_open)
    with pytest.raises(CaptureError, match="inbox file is unstable or outside"):
        write_computation_artifact_to_inbox(inbox, second_request, payload)

    assert replaced is True
    assert stat.S_ISFIFO(payload_path.stat().st_mode)



def test_computation_artifact_builder_bounds_complete_request_before_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 256)

    def unexpected_materialization(_value):
        raise AssertionError("oversized request must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        build_computation_artifact_request(
            request_id="bounded-whole-request",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"small",
            media_type="application/octet-stream",
            node_refs=[
                {
                    "node_id": "n" * 256,
                    "content_hash": "sha256:" + "a" * 64,
                }
            ],
        )



def test_bounded_capture_json_normalizes_custom_mapping_access_errors() -> None:
    from collections.abc import Mapping

    class BrokenMapping(Mapping):
        def __iter__(self):
            yield "field"

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            raise RuntimeError("caller mapping lookup failed")

    with pytest.raises(CaptureError, match="cannot be snapshotted as bounded JSON"):
        capture_module._snapshot_json_mapping(
            BrokenMapping(),
            label="synthetic mapping",
        )




@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_write_to_inbox_removes_request_and_payload_when_payload_directory_is_detached_during_request_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    payload = b"late payload directory swap regression"
    request = build_computation_artifact_request(
        request_id=f"late-payload-swap-{replacement}",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    inbox = tmp_path / "inbox"
    outside = tmp_path / "outside"
    outside.mkdir()
    held_directory = tmp_path / "payloads-held"
    request_name = f"{request['request_id']}.json"
    payload_name = Path(request["payload_ref"]["path"]).name
    real_open = os.open
    swapped = False

    def replace_payload_directory_before_request_open(
        path_value,
        flags,
        mode=0o777,
        *,
        dir_fd=None,
    ):
        nonlocal swapped
        if path_value == request_name and dir_fd is not None and not swapped:
            swapped = True
            (inbox / "payloads").rename(held_directory)
            if replacement == "symlink":
                (inbox / "payloads").symlink_to(
                    outside,
                    target_is_directory=True,
                )
            else:
                (inbox / "payloads").mkdir()
        return real_open(path_value, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(capture_module.os, "open", replace_payload_directory_before_request_open)

    with pytest.raises(CaptureError, match="inbox directory entry changed during write"):
        write_computation_artifact_to_inbox(inbox, request, payload)

    assert swapped is True
    assert not (inbox / "requests" / request_name).exists()
    assert not (outside / payload_name).exists()
    assert not (inbox / "payloads" / payload_name).exists()
    assert not (held_directory / payload_name).exists()



@pytest.mark.parametrize("mutation_target", ["batch", "pair"])
def test_preview_artifact_batch_rejects_later_item_replacement_during_earlier_preview(
    mutation_target: str,
) -> None:
    from collections.abc import Mapping

    payload = b"synthetic batch payload"

    def make_request(request_id: str) -> dict[str, object]:
        return build_computation_artifact_request(
            request_id=request_id,
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1.0.0"},
            payload_bytes=payload,
            media_type="application/octet-stream",
        )

    original_second = (make_request("batch-second-original"), payload)
    replacement_second = (make_request("batch-second-replacement"), payload)
    mutable_pair = list(original_second)
    batch: list[object] = [
        None,
        mutable_pair if mutation_target == "pair" else original_second,
    ]

    class MutatingRequest(Mapping):
        def __init__(self, data):
            self.data = data
            self.mutated = False

        def __iter__(self):
            return iter(self.data)

        def __len__(self):
            return len(self.data)

        def __getitem__(self, key):
            if not self.mutated:
                self.mutated = True
                if mutation_target == "batch":
                    batch[1] = replacement_second
                else:
                    mutable_pair[0] = replacement_second[0]
            return self.data[key]

    first = (
        MutatingRequest(make_request("batch-first")),
        payload,
    )
    batch[0] = first

    with pytest.raises(
        CaptureError,
        match="artifact batch (item )?changed during preview",
    ):
        preview_computation_artifact_batch(batch)


def test_preview_artifact_batch_snapshots_pairs_during_custom_sequence_iteration() -> None:
    from collections.abc import Sequence

    payload = b"synthetic sequence batch payload"

    def make_request(request_id: str) -> dict[str, object]:
        return build_computation_artifact_request(
            request_id=request_id,
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1.0.0"},
            payload_bytes=payload,
            media_type="application/octet-stream",
        )

    first_pair = [make_request("sequence-first-original"), payload]
    second_pair = (make_request("sequence-second"), payload)

    class MutatingSequence(Sequence):
        def __len__(self):
            raise AssertionError("custom Sequence.__len__ must not be trusted")

        def __getitem__(self, index):
            if index == 0:
                return first_pair
            if index == 1:
                return second_pair
            raise IndexError

        def __iter__(self):
            yield first_pair
            first_pair[0] = make_request("sequence-first-replacement")
            yield second_pair

    with pytest.raises(
        CaptureError,
        match="artifact batch item changed during preview",
    ):
        preview_computation_artifact_batch(MutatingSequence())


def test_bounded_capture_json_caps_post_copy_mapping_revalidation_work() -> None:
    from collections.abc import Mapping

    earlier: dict[str, object] = {"already_read": "before"}

    class Mutator(Mapping):
        def __iter__(self):
            yield "nested"

        def __len__(self):
            raise AssertionError("custom Mapping.__len__ must not run")

        def __getitem__(self, key):
            earlier.update(
                {f"extra-{index}": "value" for index in range(4096)}
            )
            return "value"

    supplied = {
        "a_previously_copied": earlier,
        "z_later_callback": Mutator(),
    }
    with pytest.raises(
        CaptureError,
        match="cannot be snapshotted as bounded JSON",
    ):
        capture_module._snapshot_json_mapping(
            supplied,
            label="capture mapping growth regression",
        )

