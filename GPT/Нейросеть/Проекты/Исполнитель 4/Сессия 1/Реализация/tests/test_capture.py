from __future__ import annotations

import hashlib
import io
import json
import sqlite3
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
)
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.write_request import MAX_PAYLOAD_BYTES, MAX_REQUEST_BYTES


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


@pytest.mark.parametrize(
    "manifest_raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
        pytest.param(
            b'{"format_version":1,"format_version":1}',
            id="duplicate-json-key",
        ),
    ],
)
def test_e1_snapshot_adapter_normalizes_manifest_json_parser_bounds(
    tmp_path,
    manifest_raw: bytes,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "manifest.json").write_bytes(manifest_raw)
    (state / "structure.sqlite3").write_bytes(b"synthetic sqlite snapshot")

    with pytest.raises(
        CaptureError,
        match="E1 manifest is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-parser-bound",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda _root: (_ for _ in ()).throw(
                AssertionError("invalid E1 manifest must fail before verification")
            ),
        )


def test_e1_snapshot_adapter_bounds_manifest_bytes_before_reading(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    manifest_path = state / "manifest.json"
    manifest_path.write_bytes(b" " * (512 * 1024 + 1))
    (state / "structure.sqlite3").write_bytes(b"synthetic sqlite snapshot")

    with pytest.raises(
        CaptureError,
        match="E1 manifest is unsafe or exceeds the configured size limit",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-oversized-manifest",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda _root: (_ for _ in ()).throw(
                AssertionError("oversized E1 manifest must fail before verification")
            ),
        )


def test_e1_snapshot_adapter_rejects_oversized_database_before_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(b"not-read"),
        "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "executor-1/session",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    (state / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True),
        encoding="utf-8",
    )
    database_path = state / "structure.sqlite3"
    with database_path.open("wb") as database_file:
        database_file.truncate(MAX_PAYLOAD_BYTES + 1)

    original_read_bytes = Path.read_bytes

    def reject_database_read(path: Path) -> bytes:
        if path == database_path:
            raise AssertionError(
                "oversized E1 database must be rejected before reading its bytes"
            )
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reject_database_read)

    with pytest.raises(
        CaptureError,
        match="E1 database snapshot is unsafe or exceeds the configured size limit",
    ):
        build_e1_index_snapshot_request(
            request_id="capture-e1-oversized-database",
            state_dir=tmp_path,
            source_binding=_source_binding(),
            verify_state=lambda _root: (_ for _ in ()).throw(
                AssertionError("oversized E1 database must fail before verification")
            ),
        )


def test_e2_snapshot_adapter_preflights_size_and_exact_bytes_type_before_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_validation(*_args, **_kwargs):
        raise AssertionError("oversized or untrusted E2 bytes must fail before SQLite validation")

    monkeypatch.setattr(
        "sfra_memory.capture._validate_sqlite_snapshot",
        unexpected_validation,
    )

    with pytest.raises(
        CaptureError,
        match="payload exceeds the configured memory writer size limit",
    ):
        build_e2_index_snapshot_request(
            request_id="capture-e2-oversized",
            snapshot_bytes=b"x" * (MAX_PAYLOAD_BYTES + 1),
            source_binding=_source_binding(),
            producer_version="synthetic",
        )

    class LyingBytes(bytes):
        def __len__(self) -> int:
            return 1

    with pytest.raises(
        CaptureError,
        match="E2 snapshot_bytes must be non-empty bytes",
    ):
        build_e2_index_snapshot_request(
            request_id="capture-e2-bytes-subclass",
            snapshot_bytes=LyingBytes(b"synthetic sqlite"),
            source_binding=_source_binding(),
            producer_version="synthetic",
        )


def test_capture_builder_rejects_bytes_subclass_before_length_checks() -> None:
    class LyingBytes(bytes):
        def __len__(self) -> int:
            return 1

        def __bool__(self) -> bool:
            return True

    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        build_computation_artifact_request(
            request_id="capture-bytes-subclass",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=LyingBytes(b"x" * (512 * 1024 + 1)),
            media_type="application/octet-stream",
        )


def test_e2_retrieval_result_bounds_report_before_node_projection(monkeypatch) -> None:
    import sfra_memory.capture as capture_module

    def unexpected_projection(_values):
        raise AssertionError("oversized report must fail before node projection")

    monkeypatch.setattr(capture_module, "_node_refs", unexpected_projection)
    report = {
        "runtime": "one-shot-memory",
        "integrity": {"ok": True},
        "search": {"results": []},
        "diagnostic": "x" * (MAX_PAYLOAD_BYTES + 1),
    }

    with pytest.raises(
        CaptureError,
        match="E2 retrieval report is invalid or exceeds the configured payload limits",
    ):
        build_e2_retrieval_result_request(
            request_id="capture-e2-oversized-report",
            search_report=report,
            source_binding=_source_binding(),
            producer_version="synthetic",
        )


def test_b1_context_pack_bounds_before_producer_validation() -> None:
    validator_calls = []
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [],
        "Deferred": [],
        "Known": [],
        "oversized": "x" * (MAX_PAYLOAD_BYTES + 1),
    }

    def validator(_value):
        validator_calls.append(True)

    with pytest.raises(
        CaptureError,
        match="B1 Context Pack is invalid or exceeds the configured payload limits",
    ):
        build_b1_context_pack_request(
            request_id="capture-b1-oversized-pack",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="synthetic",
            validate_context_pack=validator,
        )

    assert validator_calls == []


def test_capture_node_reference_iterator_uses_only_one_bounded_lookahead() -> None:
    from collections.abc import Sequence
    import sfra_memory.capture as capture_module

    class ManyReferences(Sequence):
        def __init__(self):
            self.read = 0

        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index >= capture_module._MAX_CAPTURE_REFERENCE_ITEMS + 1:
                raise IndexError
            self.read += 1
            return {
                "node_id": f"node-{index}",
                "content_hash": "sha256:" + "a" * 64,
            }

    refs = ManyReferences()
    with pytest.raises(CaptureError, match="node_refs exceed the configured reference-count limit"):
        capture_module._node_refs(refs)

    # One extra item is the bounded look-ahead needed to detect overflow.
    assert refs.read == capture_module._MAX_CAPTURE_REFERENCE_ITEMS + 1


def test_preview_rejects_bytes_subclass_before_content_validation() -> None:
    payload = b"safe"

    class LyingBytes(bytes):
        def __len__(self) -> int:
            return 1

        def __bool__(self) -> bool:
            return True

    request = build_computation_artifact_request(
        request_id="preview-bytes-subclass",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        preview_computation_artifact(request, LyingBytes(payload))


def test_preview_bounds_untrusted_request_mapping_before_schema_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    # Keep this regression focused on the item-count ceiling; the separate
    # byte-preflight tests exercise the normal request-size budget.
    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 4 * 1024 * 1024)

    class OversizedRequest(Mapping):
        def __init__(self) -> None:
            self.lookups = 0
            self.iterations = 0

        def __iter__(self):
            for index in range(60_000):
                self.iterations += 1
                yield f"untrusted-{index}"

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str):
            self.lookups += 1
            return None

    request = OversizedRequest()
    with pytest.raises(CaptureError, match="write request is invalid or exceeds the configured payload limits"):
        preview_computation_artifact(request, b"safe")

    assert request.iterations == 50_001
    assert request.lookups == 50_000


def test_batch_preview_bounds_sequence_with_underreported_length() -> None:
    from collections.abc import Sequence

    payload = b"batch item"
    requests = [
        build_computation_artifact_request(
            request_id=f"batch-bounded-{index}",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=payload,
            media_type="application/octet-stream",
        )
        for index in range(101)
    ]

    class ManyArtifacts(Sequence):
        def __init__(self) -> None:
            self.read = 0

        def __len__(self) -> int:
            return 1

        def __getitem__(self, index):
            if index >= 101:
                raise IndexError
            self.read += 1
            return (requests[index], payload)

    artifacts = ManyArtifacts()
    with pytest.raises(CaptureError, match="artifact batch must contain between 1 and 100 items"):
        preview_computation_artifact_batch(artifacts)

    assert artifacts.read == 101


def test_write_inbox_rejects_oversized_existing_payload_before_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"same content-addressed bytes"
    root = tmp_path / "inbox" / "v1"
    request = build_computation_artifact_request(
        request_id="capture-existing-oversized-payload",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    payload_path = (
        root / "payloads" / f"{hashlib.sha256(payload).hexdigest()}.bin"
    )
    payload_path.parent.mkdir(parents=True)
    with payload_path.open("wb") as payload_file:
        payload_file.truncate(MAX_PAYLOAD_BYTES + 1)

    original_read_bytes = Path.read_bytes

    def reject_existing_payload_read(path: Path) -> bytes:
        if path == payload_path:
            raise AssertionError("oversized existing payload must fail before read_bytes")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reject_existing_payload_read)

    with pytest.raises(
        CaptureError,
        match="existing content-addressed payload does not match",
    ):
        write_computation_artifact_to_inbox(root, request, payload)


def test_capture_request_streaming_size_guard_rejects_oversized_metadata() -> None:
    with pytest.raises(
        CaptureError,
        match="producer exceeds the configured size limit",
    ):
        build_computation_artifact_request(
            request_id="capture-request-oversized-producer-version",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={
                "component": "fixture",
                "version": "x" * (512 * 1024),
            },
            payload_bytes=b"small payload",
            media_type="application/octet-stream",
            created_at="2026-12-09T18:00:00Z",
        )


def test_e2_retrieval_projection_enforces_reference_cap_before_builder(monkeypatch) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)

    def unexpected_builder(_refs):
        raise AssertionError("projection cap must reject before the shared builder")

    monkeypatch.setattr(capture_module, "_node_refs", unexpected_builder)
    report = {
        "runtime": "one-shot-memory",
        "integrity": {"ok": True},
        "search": {
            "results": [
                {"node_id": f"node-{index}", "content_hash": "sha256:" + "a" * 64}
                for index in range(3)
            ]
        },
    }

    with pytest.raises(
        CaptureError,
        match="E2 retrieval references exceeds the configured reference-count limit",
    ):
        build_e2_retrieval_result_request(
            request_id="capture-e2-reference-projection-bound",
            search_report=report,
            source_binding=_source_binding(),
            producer_version="synthetic",
        )


def test_b1_context_pack_projection_enforces_reference_cap_before_builder(monkeypatch) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_REFERENCE_ITEMS", 2)

    def unexpected_builder(_refs):
        raise AssertionError("projection cap must reject before the shared builder")

    monkeypatch.setattr(capture_module, "_node_refs", unexpected_builder)
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "Included": [
            {"node_id": f"node-{index}", "content_hash": "sha256:" + "a" * 64}
            for index in range(3)
        ],
        "Deferred": [],
        "Known": [],
    }

    with pytest.raises(
        CaptureError,
        match="B1 Context Pack references exceeds the configured reference-count limit",
    ):
        build_b1_context_pack_request(
            request_id="capture-b1-reference-projection-bound",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="synthetic",
            validate_context_pack=lambda _value: None,
        )


def test_e1_verifier_receives_only_isolated_bounded_snapshot_bytes(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = b"exact bounded snapshot bytes"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "executor-1/session",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode("utf-8")
    (state / "manifest.json").write_bytes(manifest_bytes)
    (state / "structure.sqlite3").write_bytes(database)
    seen_roots: list[Path] = []

    def verifier(root: Path):
        seen_roots.append(root)
        assert root != tmp_path
        assert root != state
        assert (root / "state" / "manifest.json").read_bytes() == manifest_bytes
        assert (root / "state" / "structure.sqlite3").read_bytes() == database
        # Replacing the caller-owned files cannot alter the private snapshot
        # or the bytes that will subsequently be bundled.
        (state / "manifest.json").write_bytes(b"replacement manifest")
        (state / "structure.sqlite3").write_bytes(b"replacement database")
        return manifest

    request, payload = build_e1_index_snapshot_request(
        request_id="capture-e1-isolated-verifier",
        state_dir=tmp_path,
        source_binding=_source_binding(),
        verify_state=verifier,
        created_at="2026-12-09T18:00:00Z",
    )

    assert len(seen_roots) == 1
    assert not seen_roots[0].exists()
    with ZipFile(io.BytesIO(payload)) as archive:
        assert archive.read("state/manifest.json") == manifest_bytes
        assert archive.read("state/structure.sqlite3") == database
    assert request["record"]["source_binding"]["snapshot_id"] == content_digest(database)


def test_producer_schema_integer_is_bounded_before_request_serialization() -> None:
    with pytest.raises(
        CaptureError,
        match="producer.schema_version integer exceeds its configured bound",
    ):
        build_computation_artifact_request(
            request_id="capture-huge-schema-integer",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={
                "component": "fixture",
                "version": "1",
                "schema_version": 1 << 1_000_000,
            },
            payload_bytes=b"small payload",
            media_type="application/octet-stream",
        )


def test_capture_source_binding_normalizes_string_subclasses_before_validation() -> None:
    class LyingComparisonString(str):
        def __ne__(self, other: object) -> bool:
            return False

    source_binding = _source_binding(
        branch=LyingComparisonString("feature"),
        scope=LyingComparisonString("other/"),
    )

    with pytest.raises(CaptureError, match="computation artifacts must bind to main:ГП"):
        build_computation_artifact_request(
            request_id="capture-source-binding-hostile-values",
            artifact_kind="other",
            source_binding=source_binding,
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"synthetic only",
            media_type="application/octet-stream",
        )


def test_capture_source_binding_normalizes_valid_string_subclasses_to_builtin() -> None:
    class HostileEqualityString(str):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("caller equality hook must not run")

        def __ne__(self, other: object) -> bool:
            raise AssertionError("caller inequality hook must not run")

    source_binding = _source_binding(
        repository=HostileEqualityString("yeatu/obsidianGP"),
        branch=HostileEqualityString("main"),
        commit_sha=HostileEqualityString("a" * 40),
        scope=HostileEqualityString("ГП/"),
    )
    request = build_computation_artifact_request(
        request_id="capture-source-binding-normalized-values",
        artifact_kind="other",
        source_binding=source_binding,
        producer={"component": "fixture", "version": "1"},
        payload_bytes=b"synthetic only",
        media_type="application/octet-stream",
    )

    copied = request["record"]["source_binding"]
    assert all(type(copied[key]) is str for key in (
        "repository", "branch", "commit_sha", "scope"
    ))
    assert canonical_json_bytes(copied)


def test_capture_artifact_kind_normalizes_string_subclass_before_set_membership() -> None:
    class LyingKind(str):
        def __hash__(self) -> int:
            return hash("other")

        def __eq__(self, other: object) -> bool:
            return True

        def __ne__(self, other: object) -> bool:
            return False

    with pytest.raises(CaptureError, match="artifact_kind is unsupported"):
        build_computation_artifact_request(
            request_id="capture-hostile-artifact-kind",
            artifact_kind=LyingKind("not-a-supported-kind"),
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"synthetic only",
            media_type="application/octet-stream",
        )


def test_capture_timestamp_normalizes_string_subclass_before_replace() -> None:
    class ForgedTimestamp(str):
        def replace(self, old: str, new: str) -> str:
            return "2026-12-14T00:00:00Z"

        def __ne__(self, other: object) -> bool:
            return False

    with pytest.raises(CaptureError, match="created_at must be an ISO 8601 string"):
        build_computation_artifact_request(
            request_id="capture-hostile-timestamp",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"synthetic only",
            media_type="application/octet-stream",
            created_at=ForgedTimestamp("not-a-date"),
        )


def test_digest_refs_normalize_string_subclasses_before_validation() -> None:
    class LyingDigest(str):
        def __str__(self) -> str:
            return "sha256:" + "a" * 64

        def __eq__(self, other: object) -> bool:
            return True

        def __ne__(self, other: object) -> bool:
            return False

    with pytest.raises(CaptureError, match="interaction_refs entries must be SHA-256 references"):
        build_computation_artifact_request(
            request_id="capture-hostile-digest",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={"component": "fixture", "version": "1"},
            payload_bytes=b"synthetic only",
            media_type="application/octet-stream",
            interaction_refs=[LyingDigest("invalid")],
        )


def test_capture_digest_reference_deduplication_is_linear_for_unhashable_str_subclasses() -> None:
    from sfra_memory.capture import _digest_refs

    class CountingDigest(str):
        comparisons = 0
        __hash__ = None

        def __eq__(self, other: object) -> bool:
            type(self).comparisons += 1
            return str.__eq__(self, other)

    unique = [
        CountingDigest("sha256:" + f"{index:064x}")
        for index in range(128)
    ]
    values = [
        item
        for digest in unique
        for item in (digest, CountingDigest(str(digest)))
    ]

    result = _digest_refs(values, "interaction_refs")

    assert [str(item) for item in result] == [str(item) for item in unique]
    assert CountingDigest.comparisons < len(values)


def test_capture_digest_refs_returns_builtin_strings_before_canonical_validation() -> None:
    from sfra_memory.capture import _digest_refs

    class HostileDigest(str):
        __hash__ = None

        def __eq__(self, other: object) -> bool:
            raise AssertionError("caller-defined digest equality must not run")

        def __ne__(self, other: object) -> bool:
            raise AssertionError("caller-defined digest inequality must not run")

    raw = "sha256:" + "a" * 64
    values = [HostileDigest(raw), HostileDigest(raw)]

    result = _digest_refs(values, "interaction_refs")

    assert len(result) == 1
    assert type(result[0]) is str
    assert result[0] == raw
    assert canonical_json_bytes({"interaction_refs": result}) == (
        b'{"interaction_refs":["' + raw.encode("ascii") + b'"]}'
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("artifact_kind", [], "artifact_kind is unsupported"),
        ("media_type", [], "media_type must be a valid type/subtype"),
    ],
)
def test_capture_builder_rejects_non_string_scalar_contract_fields(
    field: str,
    value: object,
    message: str,
) -> None:
    arguments = {
        "request_id": "capture-non-string-scalar",
        "artifact_kind": "other",
        "source_binding": _source_binding(),
        "producer": {"component": "fixture", "version": "1"},
        "payload_bytes": b"synthetic only",
        "media_type": "application/octet-stream",
    }
    arguments[field] = value

    with pytest.raises(CaptureError, match=message):
        build_computation_artifact_request(**arguments)


def test_capture_mapping_preflights_metadata_bytes_before_copy() -> None:
    from sfra_memory.capture import CaptureError, _source_binding

    oversized = "x" * (MAX_REQUEST_BYTES + 1)
    with pytest.raises(CaptureError, match="source_binding exceeds the configured size limit"):
        _source_binding({
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
            "snapshot_id": oversized,
        })


def test_bounded_capture_payload_preflights_bytes_before_canonical_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module
    from sfra_memory.capture import _bounded_capture_json_payload

    def unexpected_serialization(*_args, **_kwargs):
        raise AssertionError("oversized capture payload must fail during bounded copy")

    monkeypatch.setattr(store_module, "_iter_canonical_json_bytes", unexpected_serialization)

    with pytest.raises(
        CaptureError,
        match="B1 Context Pack is invalid or exceeds the configured payload limits",
    ):
        _bounded_capture_json_payload(
            {"schema_version": "sfra.context_pack.v1", "text": "x" * 128},
            label="B1 Context Pack",
            maximum_bytes=64,
        )


def test_capture_mapping_rejects_oversized_key_before_value_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module
    from sfra_memory.capture import _source_binding

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 16)

    class OversizedKey(str):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("oversized key must be rejected before equality")

    class UntrustedMapping(Mapping):
        def __init__(self) -> None:
            self.lookups: list[str] = []
            self.key = OversizedKey("k" * 128)

        def __iter__(self):
            yield self.key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            self.lookups.append(key)
            raise AssertionError("oversized key must fail before value lookup")

    supplied = UntrustedMapping()
    with pytest.raises(
        CaptureError,
        match="source_binding exceeds the configured size limit",
    ):
        _source_binding(supplied)

    assert supplied.lookups == []


def test_capture_mapping_preflights_multibyte_key_bytes_before_value_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module
    from sfra_memory.capture import _source_binding

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 16)

    class UntrustedMapping(Mapping):
        def __init__(self) -> None:
            self.lookups = 0

        def __iter__(self):
            # Seven two-byte code points fit the code-point lower bound but
            # exceed the UTF-8 key budget once quotes are included.
            yield "é" * 7

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            self.lookups += 1
            raise AssertionError("oversized UTF-8 key must fail before value lookup")

    supplied = UntrustedMapping()
    with pytest.raises(
        CaptureError,
        match="source_binding exceeds the configured size limit",
    ):
        _source_binding(supplied)

    assert supplied.lookups == 0


def test_capture_mapping_preflights_multibyte_string_value_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module
    from sfra_memory.capture import CaptureError, build_computation_artifact_request

    # Leave room for source_binding; the producer value alone exceeds this cap.
    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 256)

    class UntrustedUnicode(str):
        def __len__(self) -> int:
            raise AssertionError("caller __len__ must not run")

        def __iter__(self):
            raise AssertionError("caller __iter__ must not run")

    with pytest.raises(
        CaptureError,
        match="producer exceeds the configured size limit",
    ):
        build_computation_artifact_request(
            request_id="capture-multibyte-value-preflight",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={
                "component": "fixture",
                "version": UntrustedUnicode("é" * 140),
            },
            payload_bytes=b"small payload",
            media_type="application/octet-stream",
            created_at="2026-12-09T18:00:00Z",
        )
