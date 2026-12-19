from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pytest

from sfra_memory.capture import (
    CaptureError,
    build_b1_context_pack_request,
    build_computation_artifact_request,
    preview_computation_artifact_batch,
    preview_computation_artifact,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    write_computation_artifact_to_inbox,
)
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.write_request import MAX_PAYLOAD_BYTES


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


def test_write_to_inbox_rejects_dangling_symlink_root(tmp_path: Path) -> None:
    real_root = tmp_path / "real-inbox"
    dangling = tmp_path / "dangling-inbox"
    dangling.symlink_to(real_root, target_is_directory=True)

    request = build_computation_artifact_request(
        request_id="dangling-inbox-root",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=b"synthetic",
        media_type="application/octet-stream",
    )

    with pytest.raises(CaptureError, match="must not contain symlinks"):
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

    target = tmp_path / "payload.bin"
    target.write_bytes(b"safe")
    original_open = capture_module.os.open
    replaced = False

    def replace_with_fifo_before_open(path_value, flags, *args, **kwargs):
        nonlocal replaced
        if Path(path_value) == target and not replaced:
            target.unlink()
            os.mkfifo(target)
            replaced = True
        return original_open(path_value, flags, *args, **kwargs)

    monkeypatch.setattr(capture_module.os, "open", replace_with_fifo_before_open)

    with pytest.raises(CaptureError, match="changed before reading"):
        capture_module._read_existing_payload_bounded(target, b"safe")

    assert replaced is True


def test_write_to_inbox_rejects_oversized_existing_payload_before_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sfra_memory.capture as capture_module

    payload = b"synthetic"
    request = build_computation_artifact_request(
        request_id="oversized-existing-payload",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    digest = hashlib.sha256(payload).hexdigest()
    inbox = tmp_path / "inbox"
    payloads = inbox / "payloads"
    payloads.mkdir(parents=True)
    existing = payloads / f"{digest}.bin"
    existing.write_bytes(b"x" * (len(payload) + 1))

    def unexpected_read(_descriptor: int, _size: int) -> bytes:
        raise AssertionError("size mismatch must be rejected before os.read")

    monkeypatch.setattr(capture_module.os, "read", unexpected_read)

    with pytest.raises(CaptureError, match="does not match"):
        write_computation_artifact_to_inbox(inbox, request, payload)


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


def test_bounded_capture_json_accounts_for_json_escaping_before_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 24)
    with pytest.raises(
        CaptureError,
        match="configured JSON byte limit",
    ):
        capture_module._bounded_capture_json(
            {"value": chr(1) * 4},
            label="synthetic report",
            maximum_bytes=capture_module.MAX_PAYLOAD_BYTES,
        )


def test_e2_retrieval_report_is_bounded_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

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
        capture_module.build_e2_retrieval_result_request(
            request_id="bounded-e2-report",
            search_report=report,
            source_binding={
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
            },
            producer_version="1.0",
        )


def test_b1_context_pack_is_bounded_before_producer_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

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
        capture_module.build_b1_context_pack_request(
            request_id="bounded-b1-pack",
            context_pack=context_pack,
            source_binding={
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
            },
            producer_version="1.0",
            validate_context_pack=validator,
        )

    assert validator_calls == []


def test_capture_builder_normalizes_short_string_subclasses_before_parsing() -> None:
    class HostileString(str):
        def __len__(self):
            raise AssertionError("overridden __len__ must not run")

        def __hash__(self):
            raise AssertionError("overridden __hash__ must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("overridden replace must not run")

    request = build_computation_artifact_request(
        request_id=HostileString("bounded-string-input"),
        artifact_kind=HostileString("other"),
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=b"synthetic",
        media_type=HostileString("application/octet-stream"),
        created_at=HostileString("2026-12-14T00:00:00Z"),
    )

    assert request["request_id"] == "bounded-string-input"
    assert request["record"]["artifact_kind"] == "other"
    assert request["record"]["created_at"] == "2026-12-14T00:00:00Z"


def test_node_refs_normalizes_string_subclasses_before_deduplication() -> None:
    from sfra_memory.capture import _node_refs

    class HostileHashString(str):
        def __hash__(self):
            raise AssertionError("caller-controlled string hashing must not run")

    digest = "sha256:" + "a" * 64
    refs = _node_refs([
        {"node_id": HostileHashString("node-1"), "content_hash": HostileHashString(digest)},
        {"node_id": "node-1", "content_hash": digest},
    ])

    assert refs == [{"node_id": "node-1", "content_hash": digest}]


def test_digest_refs_preflight_oversized_values_before_regex_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 64)
    oversized = "sha256:" + ("a" * 128)

    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._digest_refs([oversized], "interaction_refs")


def test_digest_refs_deduplicates_linearly_after_normalizing_hostile_strings() -> None:
    from sfra_memory.capture import _digest_refs

    class HostileDigest(str):
        __hash__ = None

        def __eq__(self, other: object) -> bool:
            raise AssertionError("caller-defined digest equality must not run")

        def __ne__(self, other: object) -> bool:
            raise AssertionError("caller-defined digest inequality must not run")

    unique = ["sha256:" + f"{index:064x}" for index in range(128)]
    supplied = [
        HostileDigest(value)
        for digest in unique
        for value in (digest, digest)
    ]

    result = _digest_refs(supplied, "interaction_refs")

    assert result == unique
    assert len(result) == len(unique)
    assert all(type(value) is str for value in result)


def test_reference_helpers_accept_custom_sequences_without_calling_len() -> None:
    from collections.abc import Sequence
    from sfra_memory.capture import _digest_refs, _node_refs

    class OpaqueSequence(Sequence):
        def __init__(self, values):
            self.values = values

        def __len__(self):
            raise AssertionError("custom Sequence.__len__ must not be trusted")

        def __getitem__(self, index):
            if index >= len(self.values):
                raise IndexError
            return self.values[index]

    digest = "sha256:" + "a" * 64
    refs = OpaqueSequence([
        {"node_id": "node-1", "content_hash": digest},
    ])

    assert _node_refs(refs) == [{"node_id": "node-1", "content_hash": digest}]
    assert _digest_refs(OpaqueSequence([digest]), "interaction_refs") == [digest]


def test_digest_refs_bounds_underreported_custom_sequence_with_one_lookahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_JSON_ITEMS", 2)

    class UnderreportedSequence(Sequence):
        def __init__(self):
            self.read = 0

        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index >= 5:
                raise IndexError
            self.read += 1
            return "sha256:" + f"{index:064x}"

    supplied = UnderreportedSequence()
    with pytest.raises(CaptureError, match="configured JSON item-count limit"):
        capture_module._digest_refs(supplied, "interaction_refs")

    # One extra value is consumed to prove that the caller sequence exceeded
    # the cap; enumeration stops immediately after that bounded look-ahead.
    assert supplied.read == 3


@pytest.mark.parametrize("failure_phase", ["iter", "next"])
def test_reference_helpers_normalize_custom_sequence_iteration_errors(
    failure_phase: str,
) -> None:
    from collections.abc import Sequence
    from sfra_memory.capture import _digest_refs

    digest = "sha256:" + "a" * 64

    class BrokenSequence(Sequence):
        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index == 0:
                return digest
            raise IndexError

        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller iterator setup failed")

            def values():
                yield digest
                raise RuntimeError("caller iterator failed during traversal")

            return values()

    with pytest.raises(
        CaptureError,
        match="sequence could not be enumerated safely",
    ):
        _digest_refs(BrokenSequence(), "interaction_refs")



@pytest.mark.parametrize("failure_phase", ["iter", "next", "getitem"])
def test_bounded_capture_json_normalizes_custom_mapping_access_errors(
    failure_phase: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    class BrokenMapping(Mapping):
        def __len__(self) -> int:
            return 1

        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller mapping iterator setup failed")

            def keys():
                yield "repository"
                if failure_phase == "next":
                    raise RuntimeError("caller mapping iterator failed during traversal")

            return keys()

        def __getitem__(self, key: str):
            if failure_phase == "getitem":
                raise RuntimeError("caller mapping lookup failed")
            assert key == "repository"
            return "yeatu/obsidianGP"

    supplied = BrokenMapping()
    expected_error = (
        "mapping value could not be retrieved safely"
        if failure_phase == "getitem"
        else "mapping could not be enumerated safely"
    )
    with pytest.raises(CaptureError, match=expected_error):
        capture_module._bounded_capture_json(
            supplied,
            label="source_binding",
            maximum_bytes=1024,
        )


def test_bounded_capture_mapping_looks_up_values_with_builtin_normalized_keys() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined key hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined key inequality must not run")

    hostile_key = HostileKey("safe_key")

    class HostileKeyMapping(Mapping):
        def __len__(self) -> int:
            return 1

        def __iter__(self):
            yield hostile_key

        def __getitem__(self, key):
            assert type(key) is str, "lookup must receive the normalized builtin key"
            assert key == "safe_key"
            return "safe_value"

    result, _payload = capture_module._bounded_capture_json(
        HostileKeyMapping(),
        label="custom_mapping",
        maximum_bytes=1024,
    )

    assert result == {"safe_key": "safe_value"}
    assert type(next(iter(result))) is str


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


def test_b1_context_pack_adapter_rejects_validator_mutation() -> None:
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "status": "complete",
        "query": "synthetic query",
        "Included": [],
        "Deferred": [],
        "Known": [],
    }
    validated = []

    def mutating_validator(value):
        validated.append(value)
        value["query"] = "changed after validation"

    with pytest.raises(
        CaptureError,
        match="B1 Context Pack changed during producer validation",
    ):
        build_b1_context_pack_request(
            request_id="capture-b1-mutating-validator",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="1.0.0",
            validate_context_pack=mutating_validator,
        )

    assert len(validated) == 1
    assert pack["query"] == "synthetic query"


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


def test_preview_bounds_request_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 32)

    def unexpected_materialization(_value):
        raise AssertionError("oversized request must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "bounded-preview",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-14T00:00:00Z",
        "target_type": "artifact",
        "record": {"large": "x" * 128},
        "payload_ref": {
            "path": "payloads/" + "a" * 64 + ".bin",
            "sha256": "sha256:" + "a" * 64,
            "byte_size": 1,
            "media_type": "application/octet-stream",
        },
    }

    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module.preview_computation_artifact(request, b"x")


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

    def reject_database_read(_descriptor: int, _byte_count: int) -> bytes:
        raise AssertionError(
            "oversized E1 database must be rejected before reading its bytes"
        )

    # The bounded file reader now consumes an already-open descriptor with
    # os.read, so intercept that exact primitive rather than Path.read_bytes.
    monkeypatch.setattr(os, "read", reject_database_read)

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


def test_e1_snapshot_adapter_verifies_and_bundles_only_the_captured_bytes(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = b"captured sqlite snapshot bytes"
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
    verifier_roots: list[Path] = []

    def verify_snapshot(verification_root: Path):
        verifier_roots.append(verification_root)
        assert verification_root != tmp_path
        assert (
            verification_root / "state" / "manifest.json"
        ).read_bytes() == manifest_bytes
        assert (
            verification_root / "state" / "structure.sqlite3"
        ).read_bytes() == database

        # Mutate the caller-owned files while verification runs. The returned
        # archive must still contain only the exact bytes captured at preflight.
        (state / "manifest.json").write_bytes(b"replacement manifest")
        (state / "structure.sqlite3").write_bytes(b"replacement database")
        return manifest

    request, payload = build_e1_index_snapshot_request(
        request_id="capture-e1-private-verifier-snapshot",
        state_dir=tmp_path,
        source_binding=_source_binding(),
        verify_state=verify_snapshot,
        created_at="2026-12-09T18:00:00Z",
    )

    assert len(verifier_roots) == 1
    assert not verifier_roots[0].exists()
    with ZipFile(io.BytesIO(payload)) as archive:
        assert archive.read("state/manifest.json") == manifest_bytes
        assert archive.read("state/structure.sqlite3") == database
    assert request["record"]["source_binding"]["snapshot_id"] == content_digest(database)


def test_write_to_inbox_rejects_symlinked_existing_payload(
    tmp_path: Path,
) -> None:
    payload = b"expected payload"
    request = build_computation_artifact_request(
        request_id="symlinked-existing-payload",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    inbox = tmp_path / "inbox"
    payloads = inbox / "payloads"
    payloads.mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (payloads / f"{digest}.bin").symlink_to(outside)

    with pytest.raises(
        CaptureError,
        match="existing content-addressed payload is unsafe or does not match",
    ):
        write_computation_artifact_to_inbox(inbox, request, payload)

    assert outside.read_bytes() == payload
    assert not (inbox / "requests" / "symlinked-existing-payload.json").exists()


@pytest.mark.parametrize(
    ("directory_name", "replacement"),
    [
        ("requests", "symlink"),
        ("requests", "directory"),
        ("payloads", "symlink"),
        ("payloads", "directory"),
    ],
)
def test_write_to_inbox_rejects_parent_directory_swap_before_file_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory_name: str,
    replacement: str,
) -> None:
    import sfra_memory.capture as capture_module

    if not capture_module._SUPPORTS_OPEN_DIR_FD:
        pytest.skip("descriptor-relative no-follow directory opens are unavailable")

    payload = b"descriptor-relative write regression"
    request = build_computation_artifact_request(
        request_id=f"parent-swap-{directory_name}-{replacement}",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    inbox = tmp_path / "inbox"
    outside = tmp_path / "outside"
    outside.mkdir()
    held_directory = tmp_path / f"{directory_name}-held"
    real_open = os.open
    swapped = False

    def replace_directory_before_open(
        path,
        flags,
        mode=0o777,
        *,
        dir_fd=None,
    ):
        nonlocal swapped
        if path == directory_name and dir_fd is not None and not swapped:
            swapped = True
            (inbox / directory_name).rename(held_directory)
            if replacement == "symlink":
                (inbox / directory_name).symlink_to(
                    outside,
                    target_is_directory=True,
                )
            else:
                (inbox / directory_name).mkdir()
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(capture_module.os, "open", replace_directory_before_open)

    with pytest.raises(CaptureError, match="inbox directory"):
        write_computation_artifact_to_inbox(inbox, request, payload)

    assert swapped is True
    payload_name = Path(request["payload_ref"]["path"]).name
    assert not (outside / payload_name).exists()
    assert not (inbox / "requests" / f"{request['request_id']}.json").exists()
    assert not (inbox / "payloads" / payload_name).exists()


@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_write_to_inbox_removes_request_when_payload_directory_is_detached_during_request_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    import sfra_memory.capture as capture_module

    if not capture_module._SUPPORTS_OPEN_DIR_FD:
        pytest.skip("descriptor-relative no-follow directory opens are unavailable")

    payload = b"late payload directory swap regression"
    request = build_computation_artifact_request(
        request_id=f"late-payload-swap-{replacement}",
        artifact_kind="other",
        source_binding=_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )
    inbox = tmp_path / "inbox"
    outside = tmp_path / "outside"
    outside.mkdir()
    held_directory = tmp_path / "payloads-held"
    request_name = f"{request['request_id']}.json"
    real_open = os.open
    swapped = False

    def replace_payload_directory_before_request_open(
        path,
        flags,
        mode=0o777,
        *,
        dir_fd=None,
    ):
        nonlocal swapped
        if path == request_name and dir_fd is not None and not swapped:
            swapped = True
            (inbox / "payloads").rename(held_directory)
            if replacement == "symlink":
                (inbox / "payloads").symlink_to(
                    outside,
                    target_is_directory=True,
                )
            else:
                (inbox / "payloads").mkdir()
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(
        capture_module.os,
        "open",
        replace_payload_directory_before_request_open,
    )

    with pytest.raises(CaptureError, match="inbox directory changed"):
        write_computation_artifact_to_inbox(inbox, request, payload)

    payload_name = Path(request["payload_ref"]["path"]).name
    assert swapped is True
    assert not (inbox / "requests" / request_name).exists()
    assert not (outside / payload_name).exists()
    assert not (inbox / "payloads" / payload_name).exists()
    assert not (held_directory / payload_name).exists()


def test_batch_preview_caps_custom_sequence_without_trusting_its_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence as SequenceABC
    import sfra_memory.capture as capture_module

    class UnboundedSequence(SequenceABC):
        def __init__(self) -> None:
            self.reads = 0
            self.length_calls = 0

        def __len__(self) -> int:
            self.length_calls += 1
            return 1

        def __getitem__(self, index: int):
            if index < 0:
                raise IndexError
            self.reads += 1
            return (index, b"x")

    def preview_stub(request, payload):
        return {
            "request_id": f"request-{request}",
            "artifact_kind": "other",
            "payload": {"byte_size": len(payload)},
        }

    monkeypatch.setattr(capture_module, "preview_computation_artifact", preview_stub)
    artifacts = UnboundedSequence()

    with pytest.raises(
        capture_module.CaptureError,
        match="artifact batch must contain between 1 and 100 items",
    ):
        capture_module.preview_computation_artifact_batch(artifacts)

    assert artifacts.length_calls == 0
    assert artifacts.reads == 101


def test_computation_artifact_payload_apis_reject_bytes_subclasses_before_size_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_PAYLOAD_BYTES", 4)

    class LyingBytes(bytes):
        def __len__(self) -> int:
            return 1

    oversized = LyingBytes(b"oversized")
    common = {
        "artifact_kind": "other",
        "source_binding": _binding(),
        "producer": {"component": "fixture", "version": "1"},
        "media_type": "application/octet-stream",
    }

    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        build_computation_artifact_request(
            request_id="reject-bytes-subclass",
            **common,
            payload_bytes=oversized,
        )

    valid_payload = b"safe"
    request = build_computation_artifact_request(
        request_id="preview-reject-bytes-subclass",
        **common,
        payload_bytes=valid_payload,
    )
    with pytest.raises(CaptureError, match="payload_bytes must be non-empty bytes"):
        preview_computation_artifact(request, oversized)



def test_preview_batch_preflights_aggregate_payload_limit_before_hashing_any_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 10)
    visited: list[int] = []

    def fake_preview(request, payload, *, _snapshot_guards=None):
        visited.append(bytes.__len__(payload))
        return {
            "request_id": request["request_id"],
            "artifact_kind": "other",
            "payload": {"byte_size": bytes.__len__(payload)},
        }

    monkeypatch.setattr(capture_module, "preview_computation_artifact", fake_preview)
    artifacts = [
        ({"request_id": "aggregate-one"}, b"123456"),
        ({"request_id": "aggregate-two"}, b"abcdef"),
    ]

    with pytest.raises(CaptureError, match="aggregate payload size limit"):
        capture_module.preview_computation_artifact_batch(artifacts)

    # The complete batch is snapshotted and its aggregate byte budget is
    # proven before any request is previewed or any payload is hashed.
    assert visited == []



def test_capture_mapping_rejects_oversized_key_before_value_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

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
    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module._source_binding(supplied)

    assert supplied.lookups == []


def test_capture_mapping_preflights_multibyte_key_before_value_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 16)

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
        capture_module._source_binding(supplied)

    assert supplied.lookups == 0


def test_capture_mapping_preflights_multibyte_string_value_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 256)

    class UntrustedUnicode(str):
        def __len__(self) -> int:
            raise AssertionError("caller __len__ must not run")

        def __iter__(self):
            raise AssertionError("caller __iter__ must not run")

    with pytest.raises(CaptureError, match="producer.*configured JSON byte limit"):
        capture_module.build_computation_artifact_request(
            request_id="capture-multibyte-value-preflight",
            artifact_kind="other",
            source_binding=_source_binding(),
            producer={
                "component": "fixture",
                "version": UntrustedUnicode("é" * 140),
            },
            payload_bytes=b"small payload",
            media_type="application/octet-stream",
            created_at="2026-12-14T00:00:00Z",
        )



@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_bounded_capture_json_rejects_late_in_place_mutation_of_copied_containers(
    container_kind: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    if container_kind == "mapping":
        earlier: dict[str, object] = {"already_read": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier["already_read"] = "after"
                return "value"

        expected_message = "mapping changed during JSON normalization"
    else:
        earlier_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier_list[0] = "after"
                return "value"

        earlier = earlier_list
        expected_message = "array changed size or contents during JSON normalization"

    supplied = {
        "a_previously_copied": earlier,
        "z_later_callback": Mutator(),
    }
    with pytest.raises(CaptureError, match=expected_message):
        capture_module._bounded_capture_json(
            supplied,
            label="capture snapshot regression",
            maximum_bytes=4096,
        )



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

    with pytest.raises(CaptureError, match="artifact batch (item )?changed during preview"):
        preview_computation_artifact_batch(batch)



def test_bounded_capture_json_caps_post_copy_mapping_revalidation_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_JSON_ITEMS", 128)
    earlier: dict[str, object] = {"already_read": "before"}

    class Mutator(Mapping):
        def __iter__(self):
            yield "nested"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            earlier.update({f"extra-{index}": "value" for index in range(4096)})
            return "value"

    supplied = {
        "a_previously_copied": earlier,
        "z_later_callback": Mutator(),
    }
    with pytest.raises(
        CaptureError,
        match="mapping changed during JSON normalization",
    ):
        capture_module._bounded_capture_json(
            supplied,
            label="capture mapping growth regression",
            maximum_bytes=4096,
        )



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

    with pytest.raises(CaptureError, match="artifact batch item changed during preview"):
        preview_computation_artifact_batch(MutatingSequence())

def test_bounded_capture_json_rejects_mutated_nested_builtin_dict() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    nested = {"state": "original"}

    class MutatingMapping(Mapping):
        def __len__(self) -> int:
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            nested["state"] = "changed"
            return "nested value"

    supplied = [MutatingMapping(), nested]
    with pytest.raises(
        CaptureError,
        match="mapping changed during JSON normalization",
    ):
        capture_module._bounded_capture_json(
            supplied,
            label="nested_builtin_graph",
            maximum_bytes=1024,
        )


def test_bounded_capture_json_rejects_custom_sequence_mutating_prior_builtin_item() -> None:
    from collections.abc import Sequence
    import sfra_memory.capture as capture_module

    nested = {"state": "original"}

    class MutatingSequence(Sequence):
        def __len__(self):
            raise AssertionError("caller-defined Sequence.__len__ must not run")

        def __getitem__(self, index):
            if index == 0:
                return nested
            if index == 1:
                return "next"
            raise IndexError

        def __iter__(self):
            yield nested
            nested["state"] = "changed"
            yield "next"

    with pytest.raises(
        CaptureError,
        match="mapping changed during JSON normalization",
    ):
        capture_module._bounded_capture_json(
            MutatingSequence(),
            label="custom_sequence",
            maximum_bytes=1024,
        )


def test_bounded_capture_json_rejects_mutated_child_from_custom_parent_mapping() -> None:
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    nested = {"state": "original"}

    class MutatingMapping(Mapping):
        def __len__(self) -> int:
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            nested["state"] = "changed"
            return "nested value"

    class ParentMapping(Mapping):
        def __len__(self) -> int:
            return 2

        def __iter__(self):
            yield "a"
            yield "b"

        def __getitem__(self, key):
            return nested if key == "a" else MutatingMapping()

    with pytest.raises(
        CaptureError,
        match="mapping changed during JSON normalization",
    ):
        capture_module._bounded_capture_json(
            ParentMapping(),
            label="custom_parent_mapping",
            maximum_bytes=1024,
        )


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


def test_b1_context_pack_adapter_rejects_validator_mutation() -> None:
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "status": "complete",
        "query": "synthetic query",
        "Included": [],
        "Deferred": [],
        "Known": [],
    }
    validated = []

    def mutating_validator(value):
        validated.append(value)
        value["query"] = "changed after validation"

    with pytest.raises(
        CaptureError,
        match="B1 Context Pack changed during producer validation",
    ):
        build_b1_context_pack_request(
            request_id="capture-b1-mutating-validator",
            context_pack=pack,
            source_binding=_source_binding(),
            producer_version="1.0.0",
            validate_context_pack=mutating_validator,
        )

    assert len(validated) == 1
    assert pack["query"] == "synthetic query"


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


def test_preview_bounds_request_before_canonical_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.capture as capture_module

    monkeypatch.setattr(capture_module, "MAX_REQUEST_BYTES", 32)

    def unexpected_materialization(_value):
        raise AssertionError("oversized request must fail before canonical materialization")

    monkeypatch.setattr(capture_module, "canonical_json_bytes", unexpected_materialization)
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "bounded-preview",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-14T00:00:00Z",
        "target_type": "artifact",
        "record": {"large": "x" * 128},
        "payload_ref": {
            "path": "payloads/" + "a" * 64 + ".bin",
            "sha256": "sha256:" + "a" * 64,
            "byte_size": 1,
            "media_type": "application/octet-stream",
        },
    }

    with pytest.raises(CaptureError, match="configured JSON byte limit"):
        capture_module.preview_computation_artifact(request, b"x")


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


def test_bounded_capture_json_caps_builtin_graph_revalidation_after_callback_growth() -> None:
    import tracemalloc
    from collections.abc import Mapping
    import sfra_memory.capture as capture_module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(capture_module, "_MAX_CAPTURE_JSON_ITEMS", 128)
    earlier: dict[str, object] = {"already_read": "before"}

    class Mutator(Mapping):
        verification_baseline = 0

        def __iter__(self):
            yield "nested"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            earlier.update({f"extra-{index}": "value" for index in range(4096)})
            tracemalloc.reset_peak()
            self.verification_baseline = tracemalloc.get_traced_memory()[0]
            return "value"

    mutator = Mutator()
    supplied = {
        "a_previously_copied": earlier,
        "z_later_callback": mutator,
    }
    tracing_before = tracemalloc.is_tracing()
    if not tracing_before:
        tracemalloc.start()
    try:
        with pytest.raises(CaptureError, match="mapping changed during JSON normalization"):
            capture_module._bounded_capture_json(
                supplied,
                label="capture mapping growth regression",
                maximum_bytes=4096,
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - mutator.verification_baseline < 1_000_000
    finally:
        if not tracing_before:
            tracemalloc.stop()
        monkeypatch.undo()




@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_preview_artifact_batch_rejects_later_request_mutating_earlier_nested_snapshot(
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    payload_one = b"first batch artifact payload"
    payload_two = b"second batch artifact payload"
    first = build_computation_artifact_request(
        request_id=f"batch-cross-request-first-{container_kind}",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=payload_one,
        media_type="application/octet-stream",
    )
    second_backing = build_computation_artifact_request(
        request_id=f"batch-cross-request-second-{container_kind}",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=payload_two,
        media_type="application/octet-stream",
    )

    if container_kind == "mapping":
        earlier = first["record"]["producer"]

        def mutate() -> None:
            earlier["version"] = "mutated-after-first-preview"

        expected_message = "mapping changed during JSON normalization"
    else:
        first["record"]["facet_assignments"] = ["sha256:" + "a" * 64]
        earlier = first["record"]["facet_assignments"]

        def mutate() -> None:
            earlier[0] = "sha256:" + "b" * 64

        expected_message = "array changed size or contents during JSON normalization"

    class MutatingRequest(Mapping):
        def __init__(self) -> None:
            self.mutated = False

        def __iter__(self):
            return iter(second_backing)

        def __len__(self):
            return len(second_backing)

        def __getitem__(self, key):
            if not self.mutated:
                self.mutated = True
                mutate()
            return second_backing[key]

    with pytest.raises(CaptureError, match=expected_message):
        preview_computation_artifact_batch([
            (first, payload_one),
            (MutatingRequest(), payload_two),
        ])


def test_preview_computation_artifact_rejects_hostile_snapshot_guard_collectors() -> None:
    payload = b"synthetic capture payload"
    request = build_computation_artifact_request(
        request_id="capture-hostile-snapshot-collector",
        artifact_kind="other",
        source_binding=_source_binding(),
        producer={"component": "fixture", "version": "1.0.0"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    class HostileCollector(list):
        def extend(self, values):
            raise AssertionError("caller-defined snapshot collector extend must not run")

        def __iter__(self):
            raise AssertionError("caller-defined snapshot collector iteration must not run")

    class HostileCollectorPair(tuple):
        def __getitem__(self, index):
            raise AssertionError("caller-defined snapshot collector indexing must not run")

        def __iter__(self):
            raise AssertionError("caller-defined snapshot collector iteration must not run")

    hostile_values = (
        HostileCollector(),
        HostileCollectorPair(([], [])),
        (HostileCollector(), []),
    )
    for collector in hostile_values:
        with pytest.raises(
            CaptureError,
            match="snapshot guard collector must be a built-in tuple of built-in lists",
        ):
            preview_computation_artifact(
                request,
                payload,
                _snapshot_guards=collector,
            )
