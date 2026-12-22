from __future__ import annotations

import hashlib
import tracemalloc
from dataclasses import dataclass
from types import SimpleNamespace

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import audit_event_ledger_stream
from sfra_memory.github_gitdata import (
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
)
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.store import MemoryStore
from test_store import sample_interaction
from test_store_v3 import _append_args, _candidate_port


INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"
PINNED_EVENT_ID = "public-auditor-resource-envelope"


class StreamingPublicAuditPort:
    """Exact-commit synthetic port whose inventory working set is constant-sized.

    The immutable snapshot and its sorted path tuple are built before tracing
    starts. The iterator then yields one metadata descriptor at a time and
    never materializes a per-prefix path list. Exact reads are in-memory, so
    they consume no synthetic Git Tree GET budget units.
    """

    network_backed = False

    __slots__ = (
        "_commit_sha",
        "_files",
        "_paths",
        "_invocation_budget",
        "_invocation_api_budget",
        "_walk_budgets",
        "_exact_read_budgets",
        "_active_entries",
        "_max_active_entries",
        "_entry_scan_count",
        "_blob_read_count",
        "_exact_read_count",
        "_max_blob_bytes",
    )

    def __init__(self, commit_sha: str, files: dict[str, bytes]) -> None:
        self._commit_sha = commit_sha
        self._files = files
        self._paths = tuple(sorted(files))
        self._invocation_budget: GitTreeRequestBudget | None = None
        self._invocation_api_budget: GitHubGetRequestBudget | None = None
        self._walk_budgets: dict[str, GitTreeRequestBudget] = {}
        self._exact_read_budgets: dict[str, list[GitTreeRequestBudget]] = {}
        self._active_entries = 0
        self._max_active_entries = 0
        self._entry_scan_count = 0
        self._blob_read_count = 0
        self._exact_read_count = 0
        self._max_blob_bytes = 0

    def _check_commit(self, commit_sha: str) -> None:
        if commit_sha != self._commit_sha:
            raise AssertionError("public Auditor escaped its exact immutable commit")

    @staticmethod
    def _git_blob_sha(raw: bytes) -> str:
        header = b"blob " + str(len(raw)).encode("ascii") + bytes([0])
        return hashlib.sha1(header + raw).hexdigest()

    def _bind_budget(self, budget: GitTreeRequestBudget) -> None:
        root = budget
        while type(root.parent) is GitTreeRequestBudget:
            root = root.parent
        api_parent = root.parent
        if api_parent is not None and type(api_parent) is not GitHubGetRequestBudget:
            raise AssertionError("public Auditor Tree budget has an unexpected parent")
        if self._invocation_budget is None:
            self._invocation_budget = root
            self._invocation_api_budget = api_parent
        elif (
            self._invocation_budget is not root
            or self._invocation_api_budget is not api_parent
        ):
            raise AssertionError("public Auditor used more than one invocation budget chain")


    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self._check_commit(commit_sha)
        self._exact_read_count += 1
        return self._files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        self._check_commit(commit_sha)
        self._bind_budget(tree_get_budget)
        if request_budget is not self._invocation_api_budget:
            raise AssertionError("public Auditor exact reads did not reuse the invocation API budget")
        self._exact_read_budgets.setdefault(path, []).append(tree_get_budget)
        self._exact_read_count += 1
        return self._files.get(path)

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ):
        self._check_commit(commit_sha)
        self._bind_budget(tree_get_budget)
        if request_budget is not self._invocation_api_budget:
            raise AssertionError("public Auditor inventory did not reuse the invocation API budget")
        expected_limits = {
            "memory/v1/ledger/v3/payload-chunk-locations/sha256/":
                MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
            "memory/v1/interactions/chunks/":
                MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
            "memory/v1/artifacts/chunks/":
                MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        }
        expected_limit = expected_limits.get(prefix)
        if expected_limit is None or tree_get_budget.limit != expected_limit:
            raise AssertionError("public Auditor requested an unexpected inventory prefix/budget")
        previous = self._walk_budgets.setdefault(prefix, tree_get_budget)
        if previous is not tree_get_budget:
            raise AssertionError("a physical prefix did not reuse its invocation-owned child budget")

        self._entry_scan_count += 1
        for path in self._paths:
            if not path.startswith(prefix):
                continue
            raw = self._files[path]
            entry = SimpleNamespace(
                commit_sha=commit_sha,
                path=path,
                size=len(raw),
                blob_sha=self._git_blob_sha(raw),
            )
            self._active_entries += 1
            self._max_active_entries = max(self._max_active_entries, self._active_entries)
            try:
                yield entry
            finally:
                self._active_entries -= 1

    def read_blob_entry(
        self,
        entry,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes:
        if request_budget is not self._invocation_api_budget:
            raise AssertionError("public Auditor blob read did not reuse the invocation API budget")
        self._check_commit(entry.commit_sha)
        raw = self._files.get(entry.path)
        if (
            not isinstance(raw, bytes)
            or len(raw) != entry.size
            or self._git_blob_sha(raw) != entry.blob_sha
        ):
            raise ValueError("synthetic Git blob entry is missing or inconsistent")
        self._blob_read_count += 1
        self._max_blob_bytes = max(self._max_blob_bytes, len(raw))
        return raw


@dataclass(frozen=True, slots=True)
class PublicAuditMeasurement:
    chunk_count: int
    event_count: int
    descriptor_and_chunk_blob_reads: int
    exact_path_reads: int
    prefix_scans: int
    max_active_entries: int
    inventory_items_scanned: int
    peak_traced_bytes: int
    allocation_sites: tuple[str, ...]


def _build_public_v3_snapshot(chunk_count: int) -> tuple[str, dict[str, bytes]]:
    """Build a v3 corpus with a fixed 32-part manifest per interaction event."""
    parts_per_event = 32
    if (
        type(chunk_count) is not int
        or chunk_count < parts_per_event
        or chunk_count % parts_per_event != 0
    ):
        raise ValueError("chunk_count must be a positive multiple of 32")

    store_port = _candidate_port()
    store = MemoryStore(store_port)
    event_count = chunk_count // parts_per_event
    final_commit: str | None = None

    for event_number in range(event_count):
        record = sample_interaction()
        record["session_id"] = f"resource-session-{event_number:06d}"
        record["sequence"] = event_number + 1
        template = record["entries"][0]
        entries = [
            {
                **template,
                "entry_id": f"resource-turn-{event_number:06d}-{part_number:06d}",
                "content": (
                    f"synthetic resource-envelope event {event_number:06d} "
                    f"fragment {part_number:06d} "
                    + hashlib.sha256(
                        f"resource-chunk-{event_number:06d}-{part_number:06d}".encode("ascii")
                    ).hexdigest() * 2
                ),
            }
            for part_number in range(parts_per_event)
        ]
        encoded_entries = tuple(canonical_json_bytes(entry) for entry in entries)
        # Keep exactly 32 distinct physical chunks per event while preserving
        # the canonical JSON array byte-for-byte. Split only at element
        # boundaries, assigning the opening bracket/comma and final bracket
        # to the corresponding immutable chunk.
        chunks = tuple(
            (b"[" if index == 0 else b",")
            + encoded
            + (b"]" if index == parts_per_event - 1 else b"")
            for index, encoded in enumerate(encoded_entries)
        )
        payload = b"".join(chunks)
        if payload != canonical_json_bytes(entries):
            raise AssertionError("resource chunks do not reconstruct the canonical payload")
        if len(set(chunks)) != parts_per_event:
            raise AssertionError("resource fixture produced duplicate chunk content")
        record["entries"] = entries

        parts: list[PayloadChunkManifestPart] = []
        additional_objects: dict[str, bytes] = {}
        for chunk in chunks:
            digest = content_digest(chunk)
            path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
            if path in additional_objects:
                raise AssertionError("resource fixture produced duplicate chunk content")
            parts.append(
                PayloadChunkManifestPart(
                    path=path,
                    sha256=digest,
                    byte_size=len(chunk),
                    path_scheme=SHA256_PREFIX_2_V1,
                )
            )
            additional_objects[path] = chunk

        record["entries"] = []
        record["transcript_payload"] = build_payload_chunk_manifest_v2(
            namespace="interactions",
            media_type=INTERACTION_MEDIA,
            sha256=content_digest(payload),
            byte_size=len(payload),
            parts=parts,
            expected_media_type=INTERACTION_MEDIA,
        )
        result = store.append_record_v3(
            **_append_args(
                f"{PINNED_EVENT_ID}-{event_number:06d}",
                record,
                additional_objects,
            )
        )
        final_commit = result.commit_sha

    if final_commit is None:
        raise AssertionError("resource fixture did not append an EventLedger event")
    snapshot = store_port.snapshots[final_commit]
    return final_commit, snapshot


def _measure_public_audit(chunk_count: int) -> PublicAuditMeasurement:
    commit_sha, files = _build_public_v3_snapshot(chunk_count)
    port = StreamingPublicAuditPort(commit_sha, files)
    if tracemalloc.is_tracing():
        raise RuntimeError("public Auditor resource test requires exclusive tracemalloc ownership")

    tracemalloc.start()
    try:
        result = audit_event_ledger_stream(
            port,
            commit_sha,
            # One event per forward page keeps the manifest and lazy B+ cache
            # bounded independently of the total event/chunk corpus.
            page_size=1,
            scan_orphan_payload_chunks=True,
        )
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        allocation_sites = tuple(
            str(stat)
            for stat in tracemalloc.take_snapshot().statistics("lineno")[:12]
        )
    finally:
        tracemalloc.stop()

    assert result.complete is True
    assert result.commit_sha == commit_sha
    assert result.event_count == result.verified_event_count == chunk_count // 32
    assert result.payload_chunks_verified == chunk_count
    assert result.payload_chunk_file_count == chunk_count
    assert result.orphan_payload_chunk_file_count == 0
    assert result.inventory_items_scanned == 3 * chunk_count
    assert port._blob_read_count == 2 * chunk_count
    assert port._entry_scan_count == 3
    assert port._max_active_entries == 1
    assert port._active_entries == 0
    assert port._invocation_budget is not None
    assert port._invocation_budget.limit == MAX_V3_PAYLOAD_AUDIT_TREE_GETS
    assert port._invocation_budget.used == 0
    descriptor_prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    interaction_prefix = "memory/v1/interactions/chunks/"
    artifact_prefix = "memory/v1/artifacts/chunks/"
    assert set(port._walk_budgets) == {
        descriptor_prefix,
        interaction_prefix,
        artifact_prefix,
    }
    # Exact-path descriptor resolution must consume the descriptor namespace
    # child, not the broad bootstrap Tree budget. Manifest chunk reads must
    # likewise consume only their own namespace child.
    descriptor_exact_paths = [
        path for path in port._exact_read_budgets
        if path.startswith(descriptor_prefix)
    ]
    interaction_exact_paths = [
        path for path in port._exact_read_budgets
        if path.startswith(interaction_prefix)
    ]
    assert descriptor_exact_paths
    assert interaction_exact_paths
    assert all(
        budget is port._walk_budgets[descriptor_prefix]
        for path in descriptor_exact_paths
        for budget in port._exact_read_budgets[path]
    )
    assert all(
        budget is port._walk_budgets[interaction_prefix]
        for path in interaction_exact_paths
        for budget in port._exact_read_budgets[path]
    )
    assert all(
        budget is port._invocation_budget
        for path, budgets in port._exact_read_budgets.items()
        if not path.startswith((descriptor_prefix, interaction_prefix, artifact_prefix))
        for budget in budgets
    )
    expected_limits = {
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/":
            MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
        "memory/v1/interactions/chunks/":
            MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        "memory/v1/artifacts/chunks/":
            MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    }
    assert all(
        child.parent is port._invocation_budget
        and child.limit == expected_limits[prefix]
        for prefix, child in port._walk_budgets.items()
    )
    assert 0 < port._max_blob_bytes <= MAX_BLOB_BYTES

    return PublicAuditMeasurement(
        chunk_count=chunk_count,
        event_count=result.event_count,
        descriptor_and_chunk_blob_reads=port._blob_read_count,
        exact_path_reads=port._exact_read_count,
        prefix_scans=port._entry_scan_count,
        max_active_entries=port._max_active_entries,
        inventory_items_scanned=result.inventory_items_scanned,
        peak_traced_bytes=peak_bytes,
        allocation_sites=allocation_sites,
    )


def test_public_v3_auditor_allocation_envelope_includes_replay_and_physical_inventory() -> None:
    """An 8x larger exact-commit v3 inventory must keep a bounded working set."""
    small = _measure_public_audit(32)
    large = _measure_public_audit(256)

    assert large.chunk_count == small.chunk_count * 8
    assert large.descriptor_and_chunk_blob_reads == small.descriptor_and_chunk_blob_reads * 8
    assert large.prefix_scans == small.prefix_scans == 3
    assert large.max_active_entries == small.max_active_entries == 1
    assert large.inventory_items_scanned == small.inventory_items_scanned * 8
    assert large.exact_path_reads >= small.exact_path_reads

    # The immutable snapshot/path tuple and Git blobs are prebuilt outside
    # tracemalloc. Each event always has 32 manifest parts, and the public
    # audit advances one event per page, so a larger corpus increases total work
    # without increasing the live manifest/page window. The test measures Python
    # working-set growth, not SQLite native pager allocations or process RSS.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 768 * 1024, (
        "public v3 Auditor Python working set grew with physical inventory: "
        f"32 chunks / 1 event peak={small.peak_traced_bytes} bytes, "
        f"256 chunks / 8 events peak={large.peak_traced_bytes} bytes; "
        f"large current allocation sites={large.allocation_sites}"
    )
