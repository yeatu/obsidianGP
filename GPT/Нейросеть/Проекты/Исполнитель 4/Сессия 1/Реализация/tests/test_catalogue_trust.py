from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sfra_memory.catalogue_trust as trust_module
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from typing import Any

from sfra_memory.catalogue_trust import CataloguePathCopyProof
from sfra_memory.historical_index_audit import HistoricalIndexAuditResult

import pytest

from sfra_memory.audit_contract import (
    AuditProfile,
    AuditSnapshot,
    SUPPORTED_AUDIT_PHASES,
    build_audit_report,
)
from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_node_path,
    event_ledger_root_path,
    event_record_path,
    EventLedgerIndexPair,
    event_payload_object_path,
    payload_chunk_key,
)
from sfra_memory.event_ledger_v3_writer_index import EventLedgerV3IndexWriter
from sfra_memory.payload_chunk_location_objects import (
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
    build_payload_chunk_location_object,
)
from sfra_memory.payload_chunks import FLAT_SHA256_V1, SHA256_PREFIX_2_V1
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    facet_assignment_cardinality_group_key,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_root_path,
)
from sfra_memory.github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)
from sfra_memory.catalogue_index import (
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    PersistentBPlusTree,
    build_catalogue_indexes,
    catalogue_index_node_path,
)
from sfra_memory.catalogue_trust import (
    ATTESTATION_VERIFY_TIMEOUT_SECONDS,
    MAX_ATTESTATION_BYTES,
    MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS,
    MAX_VERIFICATION_OUTPUT_BYTES,
    MAX_VERIFICATION_RESULTS,
    CATALOGUE_FAMILIES,
    PREDICATE_TYPE,
    CatalogueTrustError,
    ExactCatalogueSubject,
    GhAttestationVerifier,
    TrustedSignerPolicy,
    VerifiedArtifactAttestation,
    VerifiedCatalogueRootAttestation,
    build_bootstrap_predicate,
    build_successor_predicate,
    verify_catalogue_pair_path_copy,
    verify_catalogue_root_attestation,
    verify_successor_attestation,
)


class _TrackedVerifierStream:
    def __init__(self, value: bytes) -> None:
        self.value = value
        self.offset = 0
        self.requested_sizes: list[int] = []
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        self.requested_sizes.append(size)
        if size < 0:
            size = len(self.value) - self.offset
        result = self.value[self.offset:self.offset + size]
        self.offset += len(result)
        return result

    def close(self) -> None:
        self.closed = True


class _FakeVerifierProcess:
    def __init__(
        self,
        stdout: bytes,
        *,
        returncode: int = 0,
        timeout_once: bool = False,
    ) -> None:
        self.stdout = _TrackedVerifierStream(stdout)
        self.returncode = returncode
        self.timeout_once = timeout_once
        self.wait_timeouts: list[int | None] = []
        self.killed = False

    def wait(self, timeout: int | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if timeout is not None and self.timeout_once:
            self.timeout_once = False
            raise subprocess.TimeoutExpired("gh attestation verify", timeout)
        return self.returncode

    def kill(self) -> None:
        self.killed = True


def _fake_verifier_factory(process, calls: list[tuple[list[str], dict[str, object]]] | None = None):
    def factory(command, **kwargs):
        if calls is not None:
            calls.append((command, kwargs))
        assert kwargs.get("stdout") is subprocess.PIPE
        assert kwargs.get("stderr") is subprocess.DEVNULL
        assert kwargs.get("bufsize") == 0
        return process
    return factory


def digest_number(value: int) -> str:
    return "sha256:" + f"{value:064x}"


def empty_index_root() -> bytes:
    return build_catalogue_indexes([], leaf_capacity=2, fanout=3)[2]


def make_current_bytes(
    root_bytes_by_family: dict[str, bytes],
    *,
    counts: dict[str, int] | None = None,
    generation: int = 0,
    event_head: dict | None = None,
    updated_at: str | None = None,
) -> bytes:
    pointers = {}
    counts = counts or {}
    for family in CATALOGUE_FAMILIES:
        root_bytes = root_bytes_by_family[family]
        root_digest = content_digest(root_bytes)
        pointers[family] = {
            "count": counts.get(family, json.loads(root_bytes)["record_count"]),
            "path": (
                f"memory/v1/catalogue/index-roots/{family}/sha256/"
                f"{root_digest.split(':', 1)[1]}.json"
            ),
            "sha256": root_digest,
        }
    return canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": generation,
        "branch": "sfra-memory",
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": pointers,
        "event_head": event_head,
        "updated_at": updated_at,
    })


def make_subject(
    commit_sha: str,
    *,
    selected_family: str = "knowledge_records",
    selected_root: bytes | None = None,
    selected_count: int = 0,
    generation: int = 0,
    event_head: dict | None = None,
    updated_at: str | None = None,
    root_overrides: dict[str, bytes] | None = None,
    taxonomy_override: dict | None = None,
) -> ExactCatalogueSubject:
    roots = {family: empty_index_root() for family in CATALOGUE_FAMILIES}
    counts = {family: 0 for family in CATALOGUE_FAMILIES}
    if root_overrides is not None:
        for family, root_bytes in root_overrides.items():
            roots[family] = root_bytes
            counts[family] = json.loads(root_bytes)["record_count"]
    if selected_root is not None:
        roots[selected_family] = selected_root
        counts[selected_family] = selected_count
    current = json.loads(
        make_current_bytes(
            roots,
            counts=counts,
            generation=generation,
            event_head=event_head,
            updated_at=updated_at,
        )
    )
    if taxonomy_override is not None:
        current["taxonomy"] = taxonomy_override
    return ExactCatalogueSubject.capture(
        commit_sha,
        canonical_json_bytes(current),
    )


def make_audit_evidence(
    subject: ExactCatalogueSubject,
    *,
    port=None,
    profile: AuditProfile | None = None,
):
    if profile is None:
        profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)

    if port is None:
        def commit_digest(label: str) -> str:
            return content_digest(
                subject.memory_commit_sha.encode("ascii") + b":" + label.encode("ascii")
            )

        event_head_sha256 = commit_digest("event-head")
        event_root_sha256 = commit_digest("event-root")
        lineage_head_sha256 = commit_digest("lineage-head")
        lineage_root_sha256 = {
            "assignment_event_sequence": commit_digest("lineage-sequence"),
            "assignment_id": commit_digest("lineage-id"),
            "reviewed_successor": commit_digest("lineage-successor"),
            "cardinality_group": commit_digest("lineage-cardinality"),
        }
    else:
        files = port.snapshots[subject.memory_commit_sha]
        event_head_raw = files[EVENT_LEDGER_HEAD_PATH]
        event_head = json.loads(event_head_raw.decode("utf-8"))
        event_head_sha256 = content_digest(event_head_raw)
        event_root_sha256 = event_head["root_sha256"]
        lineage_head_raw = files.get(FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
        if lineage_head_raw is None:
            lineage_head_sha256 = None
            lineage_root_sha256 = {
                "assignment_event_sequence": None,
                "assignment_id": None,
                "reviewed_successor": None,
                "cardinality_group": None,
            }
        else:
            lineage_head = json.loads(lineage_head_raw.decode("utf-8"))
            lineage_root_raw = files[lineage_head["lineage_root_path"]]
            lineage_root = json.loads(lineage_root_raw.decode("utf-8"))
            lineage_head_sha256 = content_digest(lineage_head_raw)
            lineage_root_sha256 = {
                "assignment_event_sequence": lineage_root["assignment_event_sequence_root"]["sha256"],
                "assignment_id": lineage_root["assignment_id_root"]["sha256"],
                "reviewed_successor": lineage_root["reviewed_successor_root"]["sha256"],
                "cardinality_group": lineage_root["cardinality_group_root"]["sha256"],
            }

    lineage_descriptor_count = 4 if lineage_head_sha256 is not None else 0
    if lineage_head_sha256 is None:
        lineage_node_count = 0
    elif port is None:
        # The no-port helper synthesizes four distinct root digests for
        # report-contract tests and has no physical tree to inventory.
        lineage_node_count = 4
    else:
        # Physical files are content-addressed and shared by equal roots.
        # Count unique files, not the four root references. Four empty
        # mapping trees all share one canonical empty-leaf blob.
        lineage_node_count = sum(
            exact_path.startswith(FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX)
            for exact_path in files
        )
    snapshot = AuditSnapshot(
        repository="yeatu/obsidianGP",
        memory_commit_sha=subject.memory_commit_sha,
        event_head_sha256=event_head_sha256,
        event_root_sha256=event_root_sha256,
        catalogue_descriptor_sha256=subject.catalogue_current_sha256,
        catalogue_family_root_sha256=dict(subject.family_root_sha256),
        facet_assignment_lineage_head_sha256=lineage_head_sha256,
        facet_assignment_lineage_root_sha256=lineage_root_sha256,
    )
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=profile.required_phases,
    )
    # The audit contract always reports all three physical namespaces.
    # A legacy snapshot without a Lineage sidecar has a zero count, not a
    # missing namespace entry.
    namespace_counts = [
        ("catalogue", 19),
        ("event_ledger", 4),
        ("facet_lineage", lineage_node_count),
    ]
    total_nodes = 23 + lineage_node_count
    historical = HistoricalIndexAuditResult(
        commit_sha=subject.memory_commit_sha,
        root_descriptor_count=6 + lineage_descriptor_count,
        catalogue_root_descriptor_count=4,
        event_ledger_root_descriptor_count=2,
        facet_lineage_root_descriptor_count=lineage_descriptor_count,
        node_file_count=total_nodes,
        reachable_node_count=total_nodes,
        orphan_node_count=0,
        node_total_bytes=8192,
        namespace_node_counts=tuple(namespace_counts),
        tree_get_attempts=19,
        api_get_attempts=31,
    )
    return profile, report, historical


class FakeAttestationVerifier:
    """HMAC is a test-only signature stand-in; production uses GitHub/Sigstore."""

    def __init__(self) -> None:
        self.key = b"synthetic-only-attestation-test-key"

    def sign(
        self,
        subject_bytes: bytes,
        policy: TrustedSignerPolicy,
        predicate: dict,
        *,
        signer_overrides: dict | None = None,
    ) -> bytes:
        signer = {
            "repository": policy.repository,
            "repository_id": policy.repository_id,
            "repository_owner_id": policy.repository_owner_id,
            "workflow": policy.signer_workflow,
            "digest": policy.signer_digest,
        }
        signer.update(signer_overrides or {})
        payload = {
            "subject_name": "current.json",
            "subject_sha256": hashlib.sha256(subject_bytes).hexdigest(),
            "predicate_type": policy.predicate_type,
            "predicate": predicate,
            "signer": signer,
            "signature_verified": True,
            "transparency_verified": True,
        }
        signature = hmac.new(
            self.key,
            canonical_json_bytes(payload),
            hashlib.sha256,
        ).hexdigest()
        return canonical_json_bytes({"payload": payload, "signature": signature})

    def verify(
        self,
        bundle: bytes,
        *,
        subject_bytes: bytes,
        policy: TrustedSignerPolicy,
    ) -> VerifiedArtifactAttestation:
        try:
            envelope = json.loads(bundle.decode("utf-8"))
            payload = envelope["payload"]
            signature = envelope["signature"]
            expected = hmac.new(
                self.key,
                canonical_json_bytes(payload),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError("invalid signature")
            signer = payload["signer"]
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            raise CatalogueTrustError("synthetic verifier rejected unsigned/tampered bundle") from None

        return VerifiedArtifactAttestation(
            bundle_sha256=content_digest(bundle),
            subject_name=payload["subject_name"],
            subject_sha256=payload["subject_sha256"],
            predicate_type=payload["predicate_type"],
            predicate=payload["predicate"],
            signer_repository=signer["repository"],
            signer_repository_id=signer["repository_id"],
            signer_repository_owner_id=signer["repository_owner_id"],
            signer_workflow=signer["workflow"],
            signer_digest=signer["digest"],
            signature_verified=payload["signature_verified"],
            transparency_verified=payload["transparency_verified"],
        )

def make_policy(profile_sha256: str) -> TrustedSignerPolicy:
    return TrustedSignerPolicy(
        repository="yeatu/obsidianGP",
        repository_id="1366399016",
        repository_owner_id="80479754",
        signer_workflow=(
            "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml@refs/heads/main"
        ),
        signer_digest="a" * 40,
        predicate_type=PREDICATE_TYPE,
        audit_profile_sha256=profile_sha256,
    )


class FakeGitDataPort:
    def __init__(self) -> None:
        self.snapshots: dict[str, dict[str, bytes]] = {}
        self.commit_parents: dict[str, str | None] = {}
        self.read_order: list[tuple[str, str]] = []
        self.tree_delta_prefixes: list[str] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.read_order.append((commit_sha, path))
        return self.snapshots[commit_sha].get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def verify_trusted_memory_commit(
        self,
        commit_sha: str,
        *,
        expected_parent_sha: str | None = None,
        request_budget=None,
    ) -> bool:
        return (
            commit_sha in self.snapshots
            and self.commit_parents.get(commit_sha) == expected_parent_sha
        )

    def compare_commit_tree_paths(
        self,
        parent_commit_sha: str,
        child_commit_sha: str,
        prefix: str,
        *,
        tree_get_budget=None,
        request_budget=None,
        max_changed_paths: int = 1024,
    ) -> dict[str, str]:
        self.tree_delta_prefixes.append(prefix)
        parent_files = self.snapshots[parent_commit_sha]
        child_files = self.snapshots[child_commit_sha]
        changed: dict[str, str] = {}
        for file_path in sorted(set(parent_files) | set(child_files)):
            if not file_path.startswith(prefix):
                continue
            before = parent_files.get(file_path)
            after = child_files.get(file_path)
            if before is None:
                changed[file_path] = "added"
            elif after is None:
                changed[file_path] = "removed"
            elif before != after:
                changed[file_path] = "modified"
            if len(changed) > max_changed_paths:
                raise ValueError("synthetic tree delta exceeds the path bound")
        return changed


def seed_pair(
    port: FakeGitDataPort,
    parent_sha: str,
    digests: list[str],
    *,
    leaf_capacity: int = 2,
    fanout: int = 3,
):
    ordered, membership, root_bytes = build_catalogue_indexes(
        digests,
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for node_sha, raw in tree.nodes.items():
            path = catalogue_index_node_path(node_sha, sharded=True)
            files[path] = raw
    port.snapshots[parent_sha] = files
    port.commit_parents[parent_sha] = None
    return root_bytes


def append_pair(
    port: FakeGitDataPort,
    parent_sha: str,
    child_sha: str,
    parent_root_bytes: bytes,
    inserted_digest: str,
):
    pair = CatalogueIndexPair.from_root_descriptor(
        port,
        parent_sha,
        parent_root_bytes,
    )
    assert pair.append(inserted_digest) is True
    child_root_bytes = pair.root_descriptor()
    child_files = dict(port.snapshots[parent_sha])
    changed: dict[str, str] = {}
    for path, raw in pair.created_node_paths.items():
        if path not in child_files:
            changed[path] = "added"
            child_files[path] = raw
        else:
            assert child_files[path] == raw
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha
    return child_root_bytes, changed


def make_synthetic_event(
    event_id: str,
    *,
    record_kind: str = "interaction_record",
    sequence: int = 1,
    previous_event_sha256: str | None = None,
    payload_bytes: bytes | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
):
    payload_raw = (
        payload_bytes
        if payload_bytes is not None
        else b"synthetic event payload " + str(sequence).encode("ascii")
    )
    event_type = {
        "knowledge_record": "knowledge_record_added",
        "interaction_record": "interaction_record_added",
        "computation_artifact": "computation_artifact_added",
        "facet_assignment": "facet_assignment_proposed",
    }[record_kind]
    payload_record = None
    if payload_bytes is not None:
        try:
            payload_record = json.loads(payload_raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("synthetic event payload bytes must be UTF-8 JSON") from None
    if record_kind == "facet_assignment" and type(payload_record) is dict:
        assignment_state = payload_record.get("state")
        if assignment_state in {"confirmed", "rejected", "disputed"}:
            event_type = "facet_assignment_reviewed"
        target = {
            "target_id": payload_record.get("assignment_id"),
            "target_type": "facet_assignment",
        }
        created_at = payload_record.get("created_at", "2026-12-20T12:00:00Z")
    elif record_kind == "computation_artifact":
        target = {"target_id": "synthetic-target", "target_type": "artifact"}
        created_at = (
            payload_record.get("created_at", "2026-12-20T12:00:00Z")
            if type(payload_record) is dict
            else "2026-12-20T12:00:00Z"
        )
    else:
        target = {"target_id": "synthetic-target", "target_type": "interaction"}
        created_at = (
            payload_record.get("created_at", "2026-12-20T12:00:00Z")
            if type(payload_record) is dict
            else "2026-12-20T12:00:00Z"
        )
    if actor_type is None:
        actor_type = "assistant"
    if actor_id is None:
        actor_id = "synthetic-runner"
    event = {
        "actor": {"actor_id": actor_id, "actor_type": actor_type},
        "created_at": created_at,
        "event_id": event_id,
        "event_type": event_type,
        "format": "sfra.memory.event.v1",
        "metadata": {"record_kind": record_kind},
        "payload_sha256": content_digest(payload_raw),
        "previous_event_sha256": previous_event_sha256,
        "schema_version": 1,
        "sequence": sequence,
        "target": target,
    }
    raw = canonical_json_bytes(event)
    return raw, {
        "event_id": event_id,
        "event_sha256": content_digest(raw),
        "sequence": sequence,
    }

def store_catalogue_subject(
    port: FakeGitDataPort,
    subject: ExactCatalogueSubject,
    root_bytes_by_family: dict[str, bytes],
    *,
    event_record_bytes: bytes | tuple[bytes, ...] | None = None,
    event_payload_bytes: bytes | tuple[bytes, ...] | None = None,
    include_empty_lineage: bool = True,
) -> None:
    """Materialize a fake immutable commit with exact Catalogue and EventLedger roots.

    By default, add a valid empty four-root Lineage sidecar bound to the
    EventLedger root. Set include_empty_lineage=False only for regressions
    that model a genuinely legacy commit without the Lineage HEAD or namespace
    objects. Equal empty mapping roots deliberately share one content-addressed
    node blob; audit fixtures must count physical node files, not root refs.
    """
    files = port.snapshots[subject.memory_commit_sha]
    current = json.loads(subject.current_bytes)
    files["memory/v1/catalogue/current.json"] = subject.current_bytes
    empty_root = empty_index_root()
    for family in CATALOGUE_FAMILIES:
        root_bytes = root_bytes_by_family.get(family, empty_root)
        pointer = current["catalogue_indexes"][family]
        assert content_digest(root_bytes) == pointer["sha256"]
        files[pointer["path"]] = root_bytes

    generation = current["generation"]
    if generation == 0:
        assert current.get("event_head") is None
        assert event_record_bytes is None
        event_records: tuple[bytes, ...] = ()
        events = []
    else:
        if type(event_record_bytes) is bytes:
            event_records = (event_record_bytes,)
        else:
            assert type(event_record_bytes) is tuple
            event_records = event_record_bytes
        assert len(event_records) == generation
        events = []
        previous_event_sha = None
        for expected_sequence, raw in enumerate(event_records, start=1):
            event = json.loads(raw.decode("utf-8"))
            assert event["sequence"] == expected_sequence
            assert event["previous_event_sha256"] == previous_event_sha
            event_sha = content_digest(raw)
            events.append((event["event_id"], event_sha))
            files[event_record_path(event_sha)] = raw
            if type(event_payload_bytes) is bytes:
                payload_raw = event_payload_bytes
            elif type(event_payload_bytes) is tuple:
                if len(event_payload_bytes) != len(event_records):
                    raise AssertionError("event payload bytes must match the event count")
                payload_raw = event_payload_bytes[expected_sequence - 1]
            else:
                payload_raw = (
                    b"synthetic event payload "
                    + str(expected_sequence).encode("ascii")
                )
            assert content_digest(payload_raw) == event["payload_sha256"]
            files[event_payload_object_path(event["payload_sha256"])] = payload_raw
            previous_event_sha = event_sha
        catalogue_head = current["event_head"]
        assert type(catalogue_head) is dict
        assert catalogue_head["sequence"] == generation
        assert catalogue_head["event_id"] == event["event_id"]
        assert catalogue_head["event_sha256"] == previous_event_sha

    pair, event_root_bytes = build_event_ledger_indexes(
        events,
        leaf_capacity=2,
        fanout=3,
    )
    for node_digest, node_bytes in pair.created_nodes.items():
        files[event_ledger_node_path(node_digest)] = node_bytes
    event_root_sha = content_digest(event_root_bytes)
    event_root_path = event_ledger_root_path(event_root_sha)
    files[event_root_path] = event_root_bytes
    if generation:
        event_id_digest = event_id_key(event["event_id"])
        event_sha = content_digest(event_records[-1])
        previous_event_sha = json.loads(event_records[-1].decode("utf-8"))["previous_event_sha256"]
    else:
        event_id_digest = None
        event_sha = None
        previous_event_sha = None
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": generation,
        "event_id_key": event_id_digest,
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": previous_event_sha,
        "root_path": event_root_path,
        "root_sha256": event_root_sha,
        "schema_version": 2,
        "sequence": generation,
    })

    if type(include_empty_lineage) is not bool:
        raise AssertionError("include_empty_lineage must be a boolean")
    if include_empty_lineage:
        lineage = FacetAssignmentLineageIndex.create_empty(
            leaf_capacity=2,
            fanout=3,
        )
        lineage_root_bytes = lineage.root_descriptor()
        lineage_root_sha256 = content_digest(lineage_root_bytes)
        for node_sha256, node_bytes in lineage.created_nodes.items():
            files[facet_assignment_lineage_node_path(node_sha256)] = node_bytes
        files[facet_assignment_lineage_root_path(lineage_root_sha256)] = lineage_root_bytes
        files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = build_facet_assignment_lineage_head(
            event_count=generation,
            event_ledger_root_sha256=event_root_sha,
            lineage_root_bytes=lineage_root_bytes,
        )


def test_store_catalogue_subject_materializes_an_exact_empty_lineage_sidecar() -> None:
    port = FakeGitDataPort()
    commit_sha = "f" * 40
    subject = make_subject(commit_sha)
    port.snapshots[commit_sha] = {}

    store_catalogue_subject(port, subject, {})
    files = port.snapshots[commit_sha]

    event_head = json.loads(files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    lineage_head_raw = files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH]
    lineage_head = json.loads(lineage_head_raw.decode("utf-8"))
    lineage_root_path = lineage_head["lineage_root_path"]
    lineage_root_raw = files[lineage_root_path]
    lineage_root = json.loads(lineage_root_raw.decode("utf-8"))

    assert lineage_head["event_count"] == 0
    assert lineage_head["assignment_event_count"] == 0
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]
    assert lineage_head["lineage_root_sha256"] == content_digest(lineage_root_raw)
    assert lineage_root["assignment_event_count"] == 0
    assert lineage_root["last_assignment_event_sequence"] is None

    root_fields = {
        "assignment_event_sequence_root",
        "assignment_id_root",
        "reviewed_successor_root",
        "cardinality_group_root",
    }
    assert set(lineage_root) >= root_fields
    assert len(root_fields) == 4
    lineage_node_paths = {
        exact_path
        for exact_path in files
        if exact_path.startswith(FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX)
    }
    assert len(lineage_node_paths) == 1
    for field in root_fields:
        root_ref = lineage_root[field]
        assert root_ref["count"] == 0
        node_path = facet_assignment_lineage_node_path(root_ref["sha256"])
        assert node_path in lineage_node_paths
        node_raw = files[node_path]
        node = json.loads(node_raw.decode("utf-8"))
        assert content_digest(node_raw) == root_ref["sha256"]
        assert node["kind"] == "mapping"
        assert node["leaf"] is True
        assert node["entries"] == []

    _profile, _report, historical = make_audit_evidence(subject, port=port)
    assert historical.facet_lineage_root_descriptor_count == 4
    assert historical.namespace_node_counts == (
        ("catalogue", 19),
        ("event_ledger", 4),
        ("facet_lineage", 1),
    )
    assert historical.node_file_count == 24
    assert historical.reachable_node_count == 24


def test_store_catalogue_subject_can_preserve_a_legacy_snapshot_without_lineage() -> None:
    port = FakeGitDataPort()
    commit_sha = "e" * 40
    subject = make_subject(commit_sha)
    port.snapshots[commit_sha] = {}

    store_catalogue_subject(port, subject, {}, include_empty_lineage=False)

    files = port.snapshots[commit_sha]
    assert FACET_ASSIGNMENT_LINEAGE_HEAD_PATH not in files
    assert not any(
        path.startswith(FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX)
        for path in files
    )
    assert not any(
        path.startswith(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
        for path in files
    )
    legacy_profile = AuditProfile(
        required_phases=tuple(
            phase
            for phase in SUPPORTED_AUDIT_PHASES
            if phase != "orphan_assignment_references"
        )
    )
    _profile, _report, historical = make_audit_evidence(
        subject,
        port=port,
        profile=legacy_profile,
    )
    assert historical.facet_lineage_root_descriptor_count == 0
    assert historical.namespace_node_counts == (
        ("catalogue", 19),
        ("event_ledger", 4),
        ("facet_lineage", 0),
    )


def make_bootstrap(
    subject: ExactCatalogueSubject,
    verifier: FakeAttestationVerifier,
    *,
    port=None,
    profile: AuditProfile | None = None,
):
    profile, report, historical = make_audit_evidence(
        subject,
        port=port,
        profile=profile,
    )
    predicate = build_bootstrap_predicate(
        subject,
        expected_repository="yeatu/obsidianGP",
        audit_profile=profile,
        audit_report=report,
        historical_index_result=historical,
    )
    policy = make_policy(profile.sha256)
    bundle = verifier.sign(subject.current_bytes, policy, predicate)
    verified = verify_catalogue_root_attestation(
        bundle,
        subject,
        policy=policy,
        verifier=verifier,
    )
    return policy, bundle, verified, predicate

def test_exact_catalogue_subject_binds_commit_descriptor_and_all_family_roots():
    roots = {family: empty_index_root() for family in CATALOGUE_FAMILIES}
    raw = make_current_bytes(roots)
    subject = ExactCatalogueSubject.capture("1" * 40, raw)

    assert subject.memory_commit_sha == "1" * 40
    assert subject.catalogue_current_sha256 == content_digest(raw)
    assert set(subject.family_root_sha256) == set(CATALOGUE_FAMILIES)
    assert subject.subject_name == "current.json"
    assert subject.subject_sha256 == hashlib.sha256(raw).hexdigest()

    value = json.loads(raw)
    value["catalogue_indexes"]["knowledge_records"]["path"] = "memory/v1/catalogue/other.json"
    with pytest.raises(CatalogueTrustError, match="not canonical"):
        ExactCatalogueSubject.capture("1" * 40, canonical_json_bytes(value))


def test_bootstrap_predicate_rejects_audit_from_another_repository() -> None:
    subject = make_subject("2" * 40)
    profile, report, historical = make_audit_evidence(subject)
    wrong_repository_report = dict(report)
    wrong_snapshot = dict(report["snapshot"])
    wrong_snapshot["repository"] = "another-owner/obsidianGP"
    wrong_repository_report["snapshot"] = wrong_snapshot

    with pytest.raises(CatalogueTrustError, match="not bound to the exact catalogue subject"):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=profile,
            audit_report=wrong_repository_report,
            historical_index_result=historical,
        )


def test_bootstrap_predicate_requires_complete_audit_for_the_exact_commit_and_root():
    subject = make_subject("2" * 40)
    profile, report, historical = make_audit_evidence(subject)

    predicate = build_bootstrap_predicate(
        subject,
        expected_repository="yeatu/obsidianGP",
        audit_profile=profile,
        audit_report=report,
        historical_index_result=historical,
    )
    assert predicate["attestation_kind"] == "bootstrap"
    assert predicate["memory_commit_sha"] == subject.memory_commit_sha
    assert predicate["catalogue_current_sha256"] == subject.catalogue_current_sha256
    assert predicate["completed_phases"] == list(profile.required_phases)
    assert predicate["historical_index_counts"]["orphan_node_count"] == 0

    partial = build_audit_report(
        profile,
        AuditSnapshot(
            repository="yeatu/obsidianGP",
            memory_commit_sha=subject.memory_commit_sha,
            event_head_sha256=digest_number(9001),
            event_root_sha256=digest_number(9002),
            catalogue_descriptor_sha256=subject.catalogue_current_sha256,
            catalogue_family_root_sha256=dict(subject.family_root_sha256),
            facet_assignment_lineage_head_sha256=digest_number(9003),
            facet_assignment_lineage_root_sha256={
                "assignment_event_sequence": digest_number(9101),
                "assignment_id": digest_number(9102),
                "reviewed_successor": digest_number(9103),
                "cardinality_group": digest_number(9104),
            },
        ),
        completed_phases=profile.required_phases[:-1],
    )
    with pytest.raises(CatalogueTrustError, match="did not complete"):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=profile,
            audit_report=partial,
            historical_index_result=historical,
        )


def test_bootstrap_predicate_uses_the_serialized_audit_snapshot_not_later_mapping_gets() -> None:
    subject = make_subject("2" * 40)
    profile, report, historical = make_audit_evidence(subject)
    deceptive_get_calls = []

    class MisleadingReport(dict):
        def get(self, key, default=None):
            deceptive_get_calls.append(key)
            if key == "phase_coverage":
                return {
                    "required": list(profile.required_phases),
                    "completed": [],
                    "incomplete": list(profile.required_phases),
                    "not_requested": [],
                }
            if key == "completion_status":
                return "partial"
            return dict.get(self, key, default)

    # Audit Contract snapshots builtin dict storage directly. Later user .get()
    # callbacks must not be used by trust decisions after serialization.
    predicate = build_bootstrap_predicate(
        subject,
        expected_repository="yeatu/obsidianGP",
        audit_profile=profile,
        audit_report=MisleadingReport(report),
        historical_index_result=historical,
    )

    assert deceptive_get_calls == []
    assert predicate["completed_phases"] == list(profile.required_phases)
    assert predicate["audit_report_sha256"] == content_digest(
        canonical_json_bytes(report)
    )


@pytest.mark.parametrize(
    "override",
    [
        {"orphan_node_count": 1},
        {"reachable_node_count": 26},
        {"commit_sha": "3" * 40},
    ],
)
def test_bootstrap_predicate_refuses_orphan_or_wrong_commit_historical_audit(override):
    subject = make_subject("4" * 40)
    profile, report, historical = make_audit_evidence(subject)
    from dataclasses import replace

    changed = replace(historical, **override)
    with pytest.raises(CatalogueTrustError):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=profile,
            audit_report=report,
            historical_index_result=changed,
        )


def test_bootstrap_predicate_rejects_duck_typed_historical_audit_results() -> None:
    subject = make_subject("4" * 40)
    profile, report, historical = make_audit_evidence(subject)
    fake_result = SimpleNamespace(**{
        field: getattr(historical, field)
        for field in historical.__dataclass_fields__
    })

    with pytest.raises(CatalogueTrustError, match="exact Auditor result type"):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=profile,
            audit_report=report,
            historical_index_result=fake_result,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("root_descriptor_count", True),
        ("catalogue_root_descriptor_count", -1),
        ("event_ledger_root_descriptor_count", "2"),
        ("facet_lineage_root_descriptor_count", 1.5),
        ("node_file_count", -1),
        ("reachable_node_count", 27.0),
        ("node_total_bytes", -1),
        ("tree_get_attempts", 4097),
        ("api_get_attempts", 4097),
        ("namespace_node_counts", (("catalogue", 26), ("event_ledger", 1))),
    ],
)
def test_bootstrap_predicate_rejects_inconsistent_historical_audit_counters(
    field: str,
    value: Any,
) -> None:
    from dataclasses import replace

    subject = make_subject("4" * 40)
    profile, report, historical = make_audit_evidence(subject)
    changed = replace(historical, **{field: value})

    with pytest.raises(CatalogueTrustError):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=profile,
            audit_report=report,
            historical_index_result=changed,
        )


def test_bootstrap_predicate_rejects_duck_typed_audit_profiles() -> None:
    subject = make_subject("4" * 40)
    profile, report, historical = make_audit_evidence(subject)
    fake_profile = SimpleNamespace(
        sha256=profile.sha256,
        required_phases=profile.required_phases,
    )

    with pytest.raises(CatalogueTrustError, match="exact AuditProfile type"):
        build_bootstrap_predicate(
            subject,
            expected_repository="yeatu/obsidianGP",
            audit_profile=fake_profile,
            audit_report=report,
            historical_index_result=historical,
        )


def test_verified_bootstrap_attestation_rejects_a_different_predicate_repository() -> None:
    subject = make_subject("5" * 40)
    verifier = FakeAttestationVerifier()
    policy, _bundle, _verified, predicate = make_bootstrap(subject, verifier)
    wrong_repository_predicate = dict(predicate)
    wrong_repository_predicate["repository"] = "another-owner/obsidianGP"
    bundle = verifier.sign(
        subject.current_bytes,
        policy,
        wrong_repository_predicate,
    )

    with pytest.raises(CatalogueTrustError, match="exact commit/root/profile"):
        verify_catalogue_root_attestation(
            bundle,
            subject,
            policy=policy,
            verifier=verifier,
        )


def test_signed_bootstrap_attestation_requires_trusted_signer_and_exact_subject():
    subject = make_subject("5" * 40)
    verifier = FakeAttestationVerifier()
    policy, bundle, verified, predicate = make_bootstrap(subject, verifier)

    assert verified.subject == subject
    assert verified.predicate["attestation_kind"] == "bootstrap"
    assert verified.bootstrap_bundle_sha256 == verified.bundle_sha256

    forged_signer_bundle = verifier.sign(
        subject.current_bytes,
        policy,
        predicate,
        signer_overrides={"workflow": "yeatu/obsidianGP/.github/workflows/untrusted.yml"},
    )
    with pytest.raises(CatalogueTrustError, match="signer"):
        verify_catalogue_root_attestation(
            forged_signer_bundle,
            subject,
            policy=policy,
            verifier=verifier,
        )

    unsigned_json = canonical_json_bytes({"predicate": predicate})
    with pytest.raises(CatalogueTrustError, match="verifier rejected"):
        verify_catalogue_root_attestation(
            unsigned_json,
            subject,
            policy=policy,
            verifier=verifier,
        )

    stale_subject = ExactCatalogueSubject.capture("6" * 40, subject.current_bytes)
    with pytest.raises(CatalogueTrustError, match="exact commit/root/profile"):
        verify_catalogue_root_attestation(
            bundle,
            stale_subject,
            policy=policy,
            verifier=verifier,
        )


def test_gh_attestation_verifier_pins_repository_signer_digest_and_predicate_type():
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    bundle = b'{"synthetic":"bundle"}'
    output = [{
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "subjectAlternativeName": f"https://github.com/{policy.signer_workflow}",
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        }
    }]
    calls = []
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    verified = GhAttestationVerifier(
        popen_factory=_fake_verifier_factory(process, calls)
    ).verify(
        bundle,
        subject_bytes=subject.current_bytes,
        policy=policy,
    )
    command, kwargs = calls[0]
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert process.wait_timeouts == [ATTESTATION_VERIFY_TIMEOUT_SECONDS]
    assert process.stdout.closed is True
    assert command[0:3] == ["gh", "attestation", "verify"]
    assert command[command.index("--repo") + 1] == policy.repository
    assert command[command.index("--signer-workflow") + 1] == policy.signer_workflow
    assert command[command.index("--signer-digest") + 1] == policy.signer_digest
    assert command[command.index("--predicate-type") + 1] == policy.predicate_type
    assert "--deny-self-hosted-runners" in command
    assert verified.signer_repository_id == policy.repository_id
    assert verified.signer_repository_owner_id == policy.repository_owner_id
    assert verified.signature_verified is True
    assert verified.transparency_verified is True


def test_gh_attestation_verifier_supports_bounded_online_lookup():
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "synthetic-envelope"},
    }
    output = [{
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "subjectAlternativeName": f"https://github.com/{policy.signer_workflow}",
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }]
    calls = []
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    verified = GhAttestationVerifier(
        popen_factory=_fake_verifier_factory(process, calls),
        token="synthetic-github-token",
    ).verify(
        None,
        subject_bytes=subject.current_bytes,
        policy=policy,
    )

    command, kwargs = calls[0]
    assert command[0:3] == ["gh", "attestation", "verify"]
    assert command[command.index("--repo") + 1] == policy.repository
    assert command[command.index("--signer-workflow") + 1] == policy.signer_workflow
    assert command[command.index("--signer-digest") + 1] == policy.signer_digest
    assert command[command.index("--predicate-type") + 1] == policy.predicate_type
    assert command[command.index("--limit") + 1] == str(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS)
    assert kwargs["env"]["GH_TOKEN"] == "synthetic-github-token"
    assert "--deny-self-hosted-runners" in command
    assert "--bundle" not in command
    assert verified.bundle_sha256 == content_digest(
        canonical_json_bytes(attestation_bundle)
    )


def test_online_root_attestation_binds_current_bytes_signer_and_predicate():
    subject = make_subject("7" * 40)
    synthetic_verifier = FakeAttestationVerifier()
    policy, _bundle, _verified, predicate = make_bootstrap(
        subject,
        synthetic_verifier,
    )
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "signed-synthetic-predicate"},
    }
    output = [{
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": predicate,
            },
            "signature": {"certificate": {
                "subjectAlternativeName": f"https://github.com/{policy.signer_workflow}",
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    verified = verify_catalogue_root_attestation(
        None,
        subject,
        policy=policy,
        verifier=GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process),
            token="synthetic-github-token",
        ),
    )

    assert verified.subject == subject
    assert verified.predicate["attestation_kind"] == "bootstrap"
    assert verified.bundle_sha256 == content_digest(
        canonical_json_bytes(attestation_bundle)
    )
    assert verified.bootstrap_bundle_sha256 == verified.bundle_sha256


def test_gitdata_catalogue_attestation_is_fail_closed_without_policy():
    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-token")
    subject = make_subject("9" * 40)

    assert port.verify_catalogue_root_attestation(subject) is None


def test_gitdata_catalogue_attestation_rejects_policy_for_another_repository():
    subject = make_subject("9" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    foreign_policy = TrustedSignerPolicy(
        repository="another-owner/obsidianGP",
        repository_id="1366399017",
        repository_owner_id="80479755",
        signer_workflow=(
            "another-owner/obsidianGP/.github/workflows/sfra-catalogue-audit.yml@refs/heads/main"
        ),
        signer_digest="a" * 40,
        predicate_type=PREDICATE_TYPE,
        audit_profile_sha256=profile.sha256,
    )

    with pytest.raises(ValueError, match="pinned to this exact repository"):
        GitHubGitDataPort(
            "yeatu/obsidianGP",
            "synthetic-token",
            catalogue_trust_policy=foreign_policy,
        )


def test_gitdata_catalogue_attestation_uses_exact_subject_and_shared_bounded_budget():
    subject = make_subject("9" * 40)
    profile, report, historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    predicate = build_bootstrap_predicate(
        subject,
        expected_repository=policy.repository,
        audit_profile=profile,
        audit_report=report,
        historical_index_result=historical,
    )
    bundle_sha256 = content_digest(b"synthetic online attestation object")
    verified_result = VerifiedArtifactAttestation(
        bundle_sha256=bundle_sha256,
        subject_name=subject.subject_name,
        subject_sha256=subject.subject_sha256,
        predicate_type=policy.predicate_type,
        predicate=predicate,
        signer_repository=policy.repository,
        signer_repository_id=policy.repository_id,
        signer_repository_owner_id=policy.repository_owner_id,
        signer_workflow=policy.signer_workflow,
        signer_digest=policy.signer_digest,
        signature_verified=True,
        transparency_verified=True,
    )

    class RecordingVerifier:
        def __init__(self):
            self.calls = []

        def verify(self, bundle, *, subject_bytes, policy):
            self.calls.append((bundle, subject_bytes, policy))
            return verified_result

    verifier = RecordingVerifier()
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "synthetic-token",
        catalogue_trust_policy=policy,
        catalogue_attestation_verifier=verifier,
    )
    budget = GitHubGetRequestBudget(limit=MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS)

    result = port.verify_catalogue_root_attestation(
        subject,
        request_budget=budget,
    )

    assert result.subject == subject
    assert result.bundle_sha256 == bundle_sha256
    assert result.predicate["attestation_kind"] == "bootstrap"
    assert verifier.calls == [(None, subject.current_bytes, policy)]
    assert budget.used == MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS


def test_gitdata_catalogue_attestation_sanitizes_verifier_errors():
    subject = make_subject("9" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)

    class FailingVerifier:
        def verify(self, *_args, **_kwargs):
            raise CatalogueTrustError("sensitive verifier stdout and source path")

    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "synthetic-token",
        catalogue_trust_policy=policy,
        catalogue_attestation_verifier=FailingVerifier(),
    )
    budget = GitHubGetRequestBudget(limit=MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS)

    with pytest.raises(GitDataError) as raised:
        port.verify_catalogue_root_attestation(subject, request_budget=budget)

    assert "sensitive verifier stdout" not in str(raised.value)
    assert "source path" not in str(raised.value)
    assert budget.used == MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS


def test_gitdata_catalogue_attestation_budget_exhaustion_fails_before_verifier():
    subject = make_subject("9" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)

    class RecordingVerifier:
        calls = 0

        def verify(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("verifier must not run after budget exhaustion")

    verifier = RecordingVerifier()
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "synthetic-token",
        catalogue_trust_policy=policy,
        catalogue_attestation_verifier=verifier,
    )
    budget = GitHubGetRequestBudget(
        limit=MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS - 1
    )

    with pytest.raises(GitDataError, match="exceeded its"):
        port.verify_catalogue_root_attestation(subject, request_budget=budget)

    assert verifier.calls == 0
    assert budget.used == MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS - 1


@pytest.mark.parametrize(
    ("certificate_field", "certificate_value"),
    [
        ("sourceRepositoryIdentifier", "999999999"),
        ("sourceRepositoryOwnerIdentifier", "999999998"),
        ("sourceRepositoryIdentifier", None),
        ("sourceRepositoryOwnerIdentifier", None),
    ],
)
def test_gh_attestation_verifier_rejects_same_name_repository_with_different_stable_id(
    certificate_field,
    certificate_value,
):
    subject = make_subject("8" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    certificate = {
        "subjectAlternativeName": f"https://github.com/{policy.signer_workflow}",
        "sourceRepositoryIdentifier": policy.repository_id,
        "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
    }
    if certificate_value is None:
        certificate.pop(certificate_field)
    else:
        certificate[certificate_field] = certificate_value
    output = [{
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": certificate},
            "verifiedTimestamps": [{"kind": "rekor"}],
        }
    }]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    with pytest.raises(CatalogueTrustError, match="unambiguous exact subject"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process)
        ).verify(
            b'{"synthetic":"bundle"}',
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
def test_gh_attestation_verifier_fails_closed_when_github_cli_rejects_bundle():
    subject = make_subject("8" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    process = _FakeVerifierProcess(b"", returncode=1)

    with pytest.raises(CatalogueTrustError, match="signature or signer"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process)
        ).verify(
            b"bad bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
def test_gh_attestation_verifier_rejects_oversized_subject_before_runner() -> None:
    profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)
    policy = make_policy(profile.sha256)
    runner_calls = []

    def popen_factory(*_args, **_kwargs):
        runner_calls.append(True)
        raise AssertionError("runner must not execute for oversized subject")

    with pytest.raises(CatalogueTrustError, match="subject is empty or exceeds"):
        GhAttestationVerifier(popen_factory=popen_factory).verify(
            b"synthetic bundle",
            subject_bytes=b" " * (MAX_ATTESTATION_BYTES + 1),
            policy=policy,
        )

    assert runner_calls == []
def test_gh_attestation_verifier_bounds_stdout_by_utf8_bytes_and_rejects_duplicate_keys() -> None:
    profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)
    policy = make_policy(profile.sha256)
    subject = make_subject("9" * 40)

    oversized_utf8 = _FakeVerifierProcess(
        ("é" * (MAX_VERIFICATION_OUTPUT_BYTES // 2 + 1)).encode("utf-8")
    )
    with pytest.raises(CatalogueTrustError, match="streaming byte limit"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(oversized_utf8)
        ).verify(
            b"synthetic bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
    assert oversized_utf8.stdout.offset == MAX_VERIFICATION_OUTPUT_BYTES + 1
    assert oversized_utf8.killed is True

    duplicate_keys = _FakeVerifierProcess(
        b'[{"verificationResult":{},"verificationResult":{}}]'
    )
    with pytest.raises(CatalogueTrustError, match="duplicate keys"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(duplicate_keys)
        ).verify(
            b"synthetic bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )

    non_finite = _FakeVerifierProcess(b"[NaN]")
    with pytest.raises(CatalogueTrustError, match="duplicate keys/non-finite values"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(non_finite)
        ).verify(
            b"synthetic bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
def test_gh_attestation_verifier_normalizes_subprocess_timeout() -> None:
    profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)
    policy = make_policy(profile.sha256)
    subject = make_subject("a" * 40)
    process = _FakeVerifierProcess(b"", timeout_once=True)

    with pytest.raises(CatalogueTrustError, match="timed out"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process)
        ).verify(
            b"synthetic bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )

    assert process.killed is True
    assert process.wait_timeouts == [ATTESTATION_VERIFY_TIMEOUT_SECONDS, None]
def test_gh_attestation_verifier_rejects_excessive_result_count() -> None:
    profile = AuditProfile(required_phases=SUPPORTED_AUDIT_PHASES)
    policy = make_policy(profile.sha256)
    subject = make_subject("b" * 40)
    process = _FakeVerifierProcess(
        json.dumps([{}] * (MAX_VERIFICATION_RESULTS + 1)).encode("utf-8")
    )

    with pytest.raises(CatalogueTrustError, match="oversized result list"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process)
        ).verify(
            b"synthetic bundle",
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
def test_public_root_verifier_rejects_mutable_backing_for_subject_roots():
    verifier = FakeAttestationVerifier()
    subject = make_subject("8" * 40)
    policy, bundle, _verified, _predicate = make_bootstrap(subject, verifier)
    mutable_roots = dict(subject.family_root_sha256)
    forged = ExactCatalogueSubject(
        memory_commit_sha=subject.memory_commit_sha,
        catalogue_current_sha256=subject.catalogue_current_sha256,
        family_root_sha256=MappingProxyType(mutable_roots),
        current_bytes=subject.current_bytes,
    )
    mutable_roots["knowledge_records"] = digest_number(123456)

    with pytest.raises(CatalogueTrustError, match="not derived from its exact bytes"):
        verify_catalogue_root_attestation(
            bundle,
            forged,
            policy=policy,
            verifier=verifier,
        )


def test_public_root_verifier_rederives_catalogue_subject_from_exact_bytes():
    verifier = FakeAttestationVerifier()
    subject = make_subject("9" * 40)
    policy, bundle, _verified, _predicate = make_bootstrap(subject, verifier)
    forged = ExactCatalogueSubject(
        memory_commit_sha=subject.memory_commit_sha,
        catalogue_current_sha256=digest_number(123456),
        family_root_sha256=subject.family_root_sha256,
        current_bytes=subject.current_bytes,
    )

    with pytest.raises(CatalogueTrustError, match="not derived from its exact bytes"):
        verify_catalogue_root_attestation(
            bundle,
            forged,
            policy=policy,
            verifier=verifier,
        )




def test_catalogue_path_copy_rejects_overridable_budget_subclasses_before_reads():
    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self) -> None:
            return None

    class UnlimitedTreeBudget(GitTreeRequestBudget):
        def consume(self) -> None:
            return None

    port = FakeGitDataPort()
    parent_sha = "1" * 40
    child_sha = "2" * 40
    digest = digest_number(3)

    api_subclass = UnlimitedApiBudget(limit=64, purpose="hostile API budget")
    exact_tree_child = GitTreeRequestBudget(
        limit=128,
        purpose="exact child with hostile API parent",
        parent=GitHubGetRequestBudget(limit=64, purpose="temporary exact API parent"),
    )
    # Exercise post-construction mutation; constructors correctly reject the
    # hostile subclass before the reader boundary can inspect it.
    exact_tree_child.parent = api_subclass
    with pytest.raises(
        CatalogueTrustError,
        match="API budget must be an exact GitHubGetRequestBudget",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest,
            tree_get_budget=exact_tree_child,
            request_budget=api_subclass,
        )

    exact_api = GitHubGetRequestBudget(limit=64, purpose="exact API budget")
    tree_subclass = UnlimitedTreeBudget(
        limit=128,
        purpose="hostile Tree budget",
        parent=exact_api,
    )
    with pytest.raises(
        CatalogueTrustError,
        match="Tree budget must be an exact child",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest,
            tree_get_budget=tree_subclass,
            request_budget=exact_api,
        )

    assert port.read_order == []


def test_catalogue_path_copy_requires_shared_budgets_for_network_backed_ports():
    class NetworkBackedFixturePort(FakeGitDataPort):
        network_backed = True

    port = NetworkBackedFixturePort()
    with pytest.raises(
        CatalogueTrustError,
        match="network-backed Catalogue transitions require shared API and Tree GET budgets",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha="3" * 40,
            child_commit_sha="4" * 40,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest_number(5),
        )
    assert port.read_order == []


def test_path_copy_proof_handles_a_root_split_and_both_catalogue_indexes():
    port = FakeGitDataPort()
    parent_sha = "1" * 40
    child_sha = "2" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(1), digest_number(2)],
        leaf_capacity=2,
        fanout=3,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(3),
    )

    assert json.loads(parent_root)["ordered_root"]["height"] == 0
    assert json.loads(child_root)["ordered_root"]["height"] == 1

    proof = verify_catalogue_pair_path_copy(
        port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(3),
    )
    assert proof.old_record_count == 2
    assert proof.new_record_count == 3
    assert proof.old_root_sha256 == content_digest(parent_root)
    assert proof.new_root_sha256 == content_digest(child_root)
    assert proof.added_node_paths
    assert proof.proof_sha256.startswith("sha256:")


def test_path_copy_proof_reads_changed_paths_and_skips_untouched_sibling_blobs():
    port = FakeGitDataPort()
    parent_sha = "3" * 40
    child_sha = "4" * 40
    values = [digest_number(index) for index in range(1, 65)]
    parent_root = seed_pair(
        port,
        parent_sha,
        values,
        leaf_capacity=2,
        fanout=3,
    )
    parent_descriptor = json.loads(parent_root)
    ordered_root_path = catalogue_index_node_path(
        parent_descriptor["ordered_root"]["sha256"],
        sharded=True,
    )
    ordered_root_node = json.loads(port.snapshots[parent_sha][ordered_root_path])
    assert ordered_root_node["leaf"] is False
    untouched_sibling_sha = ordered_root_node["children"][0]["sha256"]
    untouched_sibling_path = catalogue_index_node_path(
        untouched_sibling_sha,
        sharded=True,
    )

    inserted = digest_number(9999)
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        inserted,
    )
    proof = verify_catalogue_pair_path_copy(
        port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=inserted,
    )

    assert proof.unchanged_sibling_refs > 0
    assert proof.node_reads < len(port.snapshots[parent_sha])
    assert (parent_sha, untouched_sibling_path) not in port.read_order
    assert (child_sha, untouched_sibling_path) not in port.read_order


def test_path_copy_proof_rejects_a_forged_untouched_sibling_height():
    port = FakeGitDataPort()
    parent_sha = "5" * 40
    child_sha = "6" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 33)],
        leaf_capacity=2,
        fanout=3,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )

    root = json.loads(child_root)
    root_node_path = catalogue_index_node_path(
        root["ordered_root"]["sha256"],
        sharded=True,
    )
    root_node = json.loads(port.snapshots[child_sha][root_node_path])
    assert root_node["leaf"] is False
    root_node["children"][0]["height"] += 1
    forged_node_bytes = canonical_json_bytes(root_node)
    forged_node_digest = content_digest(forged_node_bytes)
    forged_node_path = catalogue_index_node_path(forged_node_digest, sharded=True)
    port.snapshots[child_sha][forged_node_path] = forged_node_bytes
    changed[forged_node_path] = "added"
    root["ordered_root"]["sha256"] = forged_node_digest
    forged_root_bytes = canonical_json_bytes(root)

    with pytest.raises(CatalogueTrustError):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=forged_root_bytes,
            inserted_digest=digest_number(999),
        )


def test_path_copy_proof_rejects_an_unreferenced_added_index_node():
    port = FakeGitDataPort()
    parent_sha = "7" * 40
    child_sha = "8" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    orphan_ordered, _orphan_membership, _orphan_root = build_catalogue_indexes(
        [digest_number(987654321)],
        leaf_capacity=2,
        fanout=3,
    )
    orphan_sha, orphan_raw = next(iter(orphan_ordered.nodes.items()))
    orphan_path = catalogue_index_node_path(orphan_sha, sharded=True)
    assert orphan_path not in port.snapshots[child_sha]
    port.snapshots[child_sha][orphan_path] = orphan_raw

    with pytest.raises(CatalogueTrustError, match="unreferenced"):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
        )


def test_path_copy_proof_rejects_node_modifications_and_deletions():
    port = FakeGitDataPort()
    parent_sha = "9" * 40
    child_sha = "a" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    path = next(iter(changed))
    original_child_files = dict(port.snapshots[child_sha])
    for status in ("modified", "removed"):
        mutated_child_files = dict(original_child_files)
        if status == "modified":
            mutated_child_files[path] = mutated_child_files[path] + b" "
        else:
            mutated_child_files.pop(path)
        port.snapshots[child_sha] = mutated_child_files
        with pytest.raises(CatalogueTrustError, match="(modification or deletion|strict node validation)"):
            verify_catalogue_pair_path_copy(
                port,
                family="knowledge_records",
                parent_commit_sha=parent_sha,
                child_commit_sha=child_sha,
                parent_root_bytes=parent_root,
                child_root_bytes=child_root,
                inserted_digest=digest_number(999),
            )




def test_online_parent_attestation_reserves_the_full_lookup_budget_before_verification():
    from sfra_memory.catalogue_trust import _charge_online_attestation_lookup

    sufficient = GitHubGetRequestBudget(
        limit=MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS,
        purpose="online parent attestation fixture",
    )
    _charge_online_attestation_lookup(sufficient)
    assert sufficient.used == MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS

    insufficient = GitHubGetRequestBudget(
        limit=MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS - 1,
        purpose="insufficient online parent attestation fixture",
    )
    with pytest.raises(CatalogueTrustError, match="exceeds the remaining API GET budget"):
        _charge_online_attestation_lookup(insufficient)
    assert insufficient.used == 0


def test_successor_attestation_links_parent_bundle_exact_root_and_path_proof():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "b" * 40
    child_sha = "c" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 33)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=32,
    )
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    parent_policy, parent_bundle, parent_attestation, _parent_predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )

    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    proof = verify_catalogue_pair_path_copy(
        port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-33")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=33,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
    )
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(child_subject, port=port)

    mismatched_parent_predicate = trust_module._thaw_verified_json_value(parent_attestation.predicate)
    mismatched_parent_predicate["event_root_sha256"] = digest_number(777001)
    mismatched_parent_bundle = verifier.sign(
        parent_subject.current_bytes,
        parent_policy,
        mismatched_parent_predicate,
    )
    with pytest.raises(
        CatalogueTrustError,
        match="parent audit attestation EventLedger/Lineage snapshot is not bound",
    ):
        build_successor_predicate(
            mismatched_parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=parent_policy,
            verifier=verifier,
        )

    mismatched_child_report = dict(child_audit_report)
    mismatched_child_snapshot = dict(mismatched_child_report["snapshot"])
    mismatched_child_snapshot["event_root_sha256"] = digest_number(777002)
    mismatched_child_report["snapshot"] = mismatched_child_snapshot
    with pytest.raises(
        CatalogueTrustError,
        match="child audit report EventLedger/lineage snapshot is not bound",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=mismatched_child_report,
            historical_index_result=child_historical_audit,
            policy=parent_policy,
            verifier=verifier,
        )

    successor_predicate = build_successor_predicate(
        parent_bundle,
        parent_subject,
        child_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_audit_profile,
        audit_report=child_audit_report,
        historical_index_result=child_historical_audit,
        policy=parent_policy,
        verifier=verifier,
    )

    class UnexpectedVerifier:
        def verify(self, *_args, **_kwargs):
            raise AssertionError("sealed parent attestation must be reused without re-verification")

    reused_parent_predicate = build_successor_predicate(
        None,
        parent_subject,
        child_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_audit_profile,
        audit_report=child_audit_report,
        historical_index_result=child_historical_audit,
        policy=parent_policy,
        verifier=UnexpectedVerifier(),
        verified_parent_attestation=parent_attestation,
    )
    assert reused_parent_predicate == successor_predicate

    unsealed_parent = trust_module.VerifiedCatalogueRootAttestation(
        subject=parent_attestation.subject,
        predicate=parent_attestation.predicate,
        bundle_sha256=parent_attestation.bundle_sha256,
        bootstrap_bundle_sha256=parent_attestation.bootstrap_bundle_sha256,
    )
    with pytest.raises(
        CatalogueTrustError,
        match="preverified parent attestation is not a sealed exact-subject result",
    ):
        build_successor_predicate(
            None,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=parent_policy,
            verifier=UnexpectedVerifier(),
            verified_parent_attestation=unsealed_parent,
        )

    successor_bundle = verifier.sign(
        child_subject.current_bytes,
        parent_policy,
        successor_predicate,
    )
    successor = verify_successor_attestation(
        successor_bundle,
        child_subject,
        parent_bundle=parent_bundle,
        parent_subject=parent_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_audit_profile,
        audit_report=child_audit_report,
        historical_index_result=child_historical_audit,
        policy=parent_policy,
        verifier=verifier,
    )
    assert successor.predicate["attestation_kind"] == "path_copy"
    assert successor.predicate["parent_attestation_bundle_sha256"] == parent_attestation.bundle_sha256
    assert successor.bootstrap_bundle_sha256 == parent_attestation.bundle_sha256
    assert validate_verified_catalogue_root_attestation(successor, child_subject) is True
    # The successor carries a fresh complete audit for the child commit, not
    # the parent bootstrap's EventLedger/Lineage snapshot or historical result.
    assert successor.predicate["audit_report_sha256"] != parent_attestation.predicate["audit_report_sha256"]
    assert successor.predicate["audit_snapshot_sha256"] != parent_attestation.predicate["audit_snapshot_sha256"]
    assert successor.predicate["historical_index_audit_sha256"] != parent_attestation.predicate["historical_index_audit_sha256"]

def test_successor_refuses_parent_audit_as_child_evidence():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "a" * 40
    child_sha = "b" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 5)],
    )
    parent_subject = make_subject(parent_sha, selected_root=parent_root, selected_count=4)
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    parent_profile, parent_report, parent_historical = make_audit_evidence(parent_subject, port=port)
    policy, parent_bundle, _parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )
    child_root, _changed = append_pair(
        port, parent_sha, child_sha, parent_root, digest_number(999)
    )
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-5")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=5,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
    )

    with pytest.raises(CatalogueTrustError, match="not bound to the exact catalogue subject"):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=parent_profile,
            audit_report=parent_report,
            historical_index_result=parent_historical,
            policy=policy,
            verifier=verifier,
        )

def test_successor_builder_does_not_accept_a_caller_constructed_path_copy_proof():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "f" * 40
    child_sha = "0" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 5)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(parent_sha, selected_root=parent_root, selected_count=4)
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    policy, parent_bundle, parent_attestation, _predicate = make_bootstrap(parent_subject, verifier, port=port)
    child_root, changed = append_pair(
        port, parent_sha, child_sha, parent_root, digest_number(999)
    )
    proof = verify_catalogue_pair_path_copy(
        port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
    )
    forged_proof = CataloguePathCopyProof(
        family=proof.family,
        parent_commit_sha=proof.parent_commit_sha,
        child_commit_sha=proof.child_commit_sha,
        inserted_digest=proof.inserted_digest,
        old_root_sha256=proof.old_root_sha256,
        new_root_sha256=proof.new_root_sha256,
        old_ordered_node_sha256=proof.old_ordered_node_sha256,
        new_ordered_node_sha256=proof.new_ordered_node_sha256,
        old_membership_node_sha256=proof.old_membership_node_sha256,
        new_membership_node_sha256=proof.new_membership_node_sha256,
        old_record_count=proof.old_record_count,
        new_record_count=proof.new_record_count,
        node_reads=proof.node_reads,
        unchanged_sibling_refs=proof.unchanged_sibling_refs,
        added_node_paths=proof.added_node_paths,
        proof_sha256=digest_number(123456),
    )
    child_subject = make_subject(child_sha, selected_root=child_root, selected_count=5)
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(child_subject, port=port)

    # The successor API accepts raw, independently verifiable parent evidence
    # and has no proof parameter. A public dataclass instance must never act as
    # a capability, even when every visible field looks plausible.
    with pytest.raises(TypeError, match="unexpected keyword argument 'proof'"):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=policy,
            verifier=verifier,
            proof=forged_proof,
        )

def test_successor_proof_rejects_a_changed_non_selected_family_root():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "1" * 40
    child_sha = "2" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=16,
    )
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    policy, parent_bundle, parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    forged_other_root = build_catalogue_indexes(
        [digest_number(7001)],
        leaf_capacity=2,
        fanout=3,
    )[2]
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-17")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=17,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
        root_overrides={"facet_assignments": forged_other_root},
    )
    store_catalogue_subject(
        port,
        child_subject,
        {
            "knowledge_records": child_root,
            "facet_assignments": forged_other_root,
        },
        event_record_bytes=child_event_bytes,
    )
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(child_subject, port=port)

    with pytest.raises(
        CatalogueTrustError,
        match="(non-selected catalogue family root|non-selected Catalogue family pointer)",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=policy,
            verifier=verifier,
        )

def test_successor_proof_rejects_catalogue_metadata_changes_outside_append_transition():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "3" * 40
    child_sha = "4" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=16,
    )
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    policy, parent_bundle, parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-17")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=17,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
        taxonomy_override={
            "taxonomy_id": "sfra.core",
            "version": 2,
            "path": "memory/v1/taxonomy/core-v2.json",
            "sha256": digest_number(8002),
            "status": "active",
        },
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
    )
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(child_subject, port=port)

    with pytest.raises(
        CatalogueTrustError,
        match="Catalogue metadata outside the append transition",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=policy,
            verifier=verifier,
        )

def test_successor_attestation_refuses_wrong_parent_bundle_or_transition_proof():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "d" * 40
    child_sha = "e" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(parent_sha, selected_root=parent_root, selected_count=16)
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    policy, parent_bundle, parent_attestation, _predicate = make_bootstrap(parent_subject, verifier, port=port)
    child_root, changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    proof = verify_catalogue_pair_path_copy(
        port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-17")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=17,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
    )
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(child_subject, port=port)
    predicate = build_successor_predicate(
        parent_bundle,
        parent_subject,
        child_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_audit_profile,
        audit_report=child_audit_report,
        historical_index_result=child_historical_audit,
        policy=policy,
        verifier=verifier,
    )
    predicate["parent_attestation_bundle_sha256"] = digest_number(123456)
    bundle = verifier.sign(child_subject.current_bytes, policy, predicate)

    with pytest.raises(CatalogueTrustError, match="parent proof"):
        verify_successor_attestation(
            bundle,
            child_subject,
            parent_bundle=parent_bundle,
            parent_subject=parent_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=policy,
            verifier=verifier,
        )


def make_event_ledger_append_delta_fixture(
    port: FakeGitDataPort,
    *,
    prior_event_count: int = 128,
    child_payload_object_bytes: bytes | None = None,
    chunk_refs: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
    chunk_files: dict[str, bytes] | None = None,
    tamper_child_event_node_bytes: bool = False,
    prior_chunk_refs: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
    child_record_kind: str = "interaction_record",
):
    parent_sha = "e" * 40
    child_sha = "f" * 40
    events: list[tuple[str, str]] = []
    event_records: list[bytes] = []
    previous_event_sha = None
    for sequence in range(1, prior_event_count + 1):
        raw, head = make_synthetic_event(
            f"synthetic-prior-event-{sequence}",
            sequence=sequence,
            previous_event_sha256=previous_event_sha,
        )
        events.append((head["event_id"], head["event_sha256"]))
        event_records.append(raw)
        previous_event_sha = head["event_sha256"]

    pair, parent_root_bytes = build_event_ledger_indexes(
        events,
        payload_chunks=prior_chunk_refs,
        leaf_capacity=2,
        fanout=3,
    )
    parent_files: dict[str, bytes] = {}
    for digest, raw in pair.created_nodes.items():
        parent_files[event_ledger_node_path(digest)] = raw
    parent_root_sha = content_digest(parent_root_bytes)
    parent_root_path = event_ledger_root_path(parent_root_sha)
    parent_files[parent_root_path] = parent_root_bytes
    for raw in event_records:
        event = json.loads(raw.decode("utf-8"))
        event_sha = content_digest(raw)
        parent_files[event_record_path(event_sha)] = raw
        payload_raw = (
            b"synthetic event payload "
            + str(event["sequence"]).encode("ascii")
        )
        assert content_digest(payload_raw) == event["payload_sha256"]
        parent_files[event_payload_object_path(event["payload_sha256"])] = payload_raw

    if event_records:
        parent_tail = json.loads(event_records[-1].decode("utf-8"))
        parent_event_id_key = event_id_key(parent_tail["event_id"])
        parent_event_sha = content_digest(event_records[-1])
        parent_previous_sha = parent_tail["previous_event_sha256"]
    else:
        parent_event_id_key = None
        parent_event_sha = None
        parent_previous_sha = None
    parent_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": prior_event_count,
        "event_id_key": parent_event_id_key,
        "event_sha256": parent_event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": parent_previous_sha,
        "root_path": parent_root_path,
        "root_sha256": parent_root_sha,
        "schema_version": 2,
        "sequence": prior_event_count,
    })
    port.snapshots[parent_sha] = parent_files
    port.commit_parents[parent_sha] = None

    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-appended-event",
        record_kind=child_record_kind,
        sequence=prior_event_count + 1,
        previous_event_sha256=parent_event_sha,
        payload_bytes=child_payload_object_bytes,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        parent_sha,
        parent_root_bytes,
    )
    assert pair.append(
        child_event_head["event_id"],
        child_event_head["event_sha256"],
        chunk_refs=chunk_refs,
    )
    child_root_bytes = pair.root_descriptor()
    child_root_sha = content_digest(child_root_bytes)
    child_root_path = event_ledger_root_path(child_root_sha)
    child_files = dict(parent_files)
    event_index_created_nodes: dict[str, bytes] = {}
    for tree in (pair.ordered, pair.event_ids, pair.event_digests):
        event_index_created_nodes.update(tree.created_nodes)
    child_event_index_root_digests = {
        pair.ordered.root.sha256,
        pair.event_ids.root.sha256,
        pair.event_digests.root.sha256,
    }
    tampered_event_node_path = None
    tamperable_digests = [
        digest
        for digest in event_index_created_nodes
        if digest not in child_event_index_root_digests
    ]
    if tamper_child_event_node_bytes:
        assert tamperable_digests
        tampered_event_node_path = event_ledger_node_path(tamperable_digests[0])
    for digest, raw in pair.created_nodes.items():
        node_path = event_ledger_node_path(digest)
        child_files[node_path] = (
            raw + b"\\n"
            if node_path == tampered_event_node_path
            else raw
        )
    child_files[child_root_path] = child_root_bytes
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_payload_raw = (
        child_payload_object_bytes
        if child_payload_object_bytes is not None
        else b"synthetic event payload " + str(child_event["sequence"]).encode("ascii")
    )
    assert content_digest(child_payload_raw) == child_event["payload_sha256"]
    child_files[event_payload_object_path(child_event["payload_sha256"])] = child_payload_raw
    if chunk_files is not None:
        child_files.update(chunk_files)
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": prior_event_count + 1,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": parent_event_sha,
        "root_path": child_root_path,
        "root_sha256": child_root_sha,
        "schema_version": 2,
        "sequence": prior_event_count + 1,
    })
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha
    return {
        "parent_sha": parent_sha,
        "child_sha": child_sha,
        "parent_root_bytes": parent_root_bytes,
        "child_root_bytes": child_root_bytes,
        "child_event": child_event,
        "child_event_raw": child_event_raw,
        "child_event_sha256": child_event_head["event_sha256"],
        "tampered_event_node_path": tampered_event_node_path,
    }


def test_successor_rejects_an_event_ledger_head_that_breaks_parent_hash_chain():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "d" * 40
    child_sha = "e" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 5)],
    )
    parent_event_bytes, parent_event_head = make_synthetic_event(
        "synthetic-parent-event",
        sequence=1,
    )
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=4,
        generation=1,
        event_head=parent_event_head,
        updated_at="2026-12-20T11:00:00Z",
    )
    store_catalogue_subject(
        port,
        parent_subject,
        {"knowledge_records": parent_root},
        event_record_bytes=parent_event_bytes,
    )
    policy, parent_bundle, _parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )

    child_root, _changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event(
        "synthetic-broken-chain-event",
        sequence=2,
        previous_event_sha256=parent_event_head["event_sha256"],
    )
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=5,
        generation=2,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=(parent_event_bytes, child_event_bytes),
    )
    child_head = json.loads(port.snapshots[child_sha][EVENT_LEDGER_HEAD_PATH])
    child_head["previous_event_sha256"] = digest_number(777777)
    port.snapshots[child_sha][EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)
    profile, report, historical = make_audit_evidence(child_subject, port=port)

    with pytest.raises(
        CatalogueTrustError,
        match="does not extend the exact parent event hash-chain tail",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=profile,
            audit_report=report,
            historical_index_result=historical,
            policy=policy,
            verifier=verifier,
        )


def test_successor_rejects_a_new_lineage_sidecar_without_a_facet_assignment_event():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "a" * 40
    child_sha = "b" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 5)],
    )
    parent_subject = make_subject(parent_sha, selected_root=parent_root, selected_count=4)
    store_catalogue_subject(
        port,
        parent_subject,
        {"knowledge_records": parent_root},
        include_empty_lineage=False,
    )
    # A trusted bootstrap must use the complete current audit profile.
    # The child scenario below is what exercises the legacy no-sidecar case.
    policy, parent_bundle, _parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )

    child_root, _changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event(
        "synthetic-non-assignment-event",
        record_kind="interaction_record",
    )
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=5,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
        include_empty_lineage=False,
    )

    lineage = FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=2,
        fanout=3,
    )
    lineage_root_bytes = lineage.root_descriptor()
    lineage_root_sha = content_digest(lineage_root_bytes)
    child_event_head_raw = json.loads(
        port.snapshots[child_sha][EVENT_LEDGER_HEAD_PATH]
    )
    port.snapshots[child_sha][facet_assignment_lineage_root_path(lineage_root_sha)] = (
        lineage_root_bytes
    )
    port.snapshots[child_sha][FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = (
        build_facet_assignment_lineage_head(
            event_count=1,
            event_ledger_root_sha256=child_event_head_raw["root_sha256"],
            lineage_root_bytes=lineage_root_bytes,
        )
    )
    profile, report, historical = make_audit_evidence(
        child_subject,
        port=port,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="sidecar presence without an assignment event",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=profile,
            audit_report=report,
            historical_index_result=historical,
            policy=policy,
            verifier=verifier,
        )



def test_successor_accepts_one_exact_facet_assignment_event_and_lineage_append() -> None:
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "c" * 40
    child_sha = "d" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 5)],
    )

    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-20T11:00:00Z",
        "parent_taxonomy": None,
        "description": "Synthetic exact taxonomy for Lineage successor tests.",
        "facets": [
            {
                "facet_id": "role",
                "parent_id": None,
                "label": "Role",
                "definition": "A synthetic assignment role.",
                "kind": "classification",
                "value_type": "string",
                "values": [],
                "applies_to": ["entity"],
                "cardinality": "one",
            }
        ],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy_pointer = {
        "taxonomy_id": "sfra.core",
        "version": 1,
        "path": taxonomy_path,
        "sha256": taxonomy_sha,
        "status": "draft",
    }
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=4,
        taxonomy_override=taxonomy_pointer,
    )
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    port.snapshots[parent_sha][taxonomy_path] = taxonomy_raw
    policy, parent_bundle, parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )

    child_root, _changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "assignment_id": "placeholder",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "taxonomy_sha256": taxonomy_sha,
        },
        "target": {
            "target_type": "entity",
            "target_id": "synthetic-target",
            "content_hash": None,
            "source_commit_sha": None,
        },
        "facet_id": "role",
        "state": "proposed",
        "origin": "model",
        "confidence": 0.9,
        "created_at": "2026-12-20T12:00:00Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"kind": "synthetic-fixture"}],
        "review": None,
        "value": "author",
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_raw = canonical_json_bytes(assignment)
    child_event_bytes, child_event_head = make_synthetic_event(
        "synthetic-facet-assignment-event",
        record_kind="facet_assignment",
        sequence=1,
        payload_bytes=assignment_raw,
    )
    child_event = json.loads(child_event_bytes.decode("utf-8"))
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=5,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:00:00Z",
        taxonomy_override=taxonomy_pointer,
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
        event_payload_bytes=assignment_raw,
        include_empty_lineage=False,
    )

    assignment_id = assignment["assignment_id"]
    assignment_sha = child_event["payload_sha256"]
    group_key = facet_assignment_cardinality_group_key(
        assignment["target"]["target_type"],
        assignment["target"]["target_id"],
        assignment["facet_id"],
    )
    lineage = FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=2,
        fanout=3,
    )
    assert lineage.append_assignment_event(
        sequence=1,
        event_sha256=child_event_head["event_sha256"],
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )
    lineage_root_bytes = lineage.root_descriptor()
    lineage_root_sha = content_digest(lineage_root_bytes)
    child_files = port.snapshots[child_sha]
    for node_digest, node_bytes in lineage.created_nodes.items():
        child_files[facet_assignment_lineage_node_path(node_digest)] = node_bytes
    child_files.update(lineage.reference_blobs)
    child_files[facet_assignment_lineage_root_path(lineage_root_sha)] = lineage_root_bytes
    child_event_head_raw = json.loads(child_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    lineage_head_raw = build_facet_assignment_lineage_head(
        event_count=1,
        event_ledger_root_sha256=child_event_head_raw["root_sha256"],
        lineage_root_bytes=lineage_root_bytes,
    )
    child_files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = lineage_head_raw

    child_profile, child_report, child_historical = make_audit_evidence(
        child_subject,
        port=port,
    )
    predicate = build_successor_predicate(
        parent_bundle,
        parent_subject,
        child_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_profile,
        audit_report=child_report,
        historical_index_result=child_historical,
        policy=policy,
        verifier=verifier,
    )
    bundle = verifier.sign(child_subject.current_bytes, policy, predicate)
    verified = verify_successor_attestation(
        bundle,
        child_subject,
        parent_bundle=parent_bundle,
        parent_subject=parent_subject,
        port=port,
        family="knowledge_records",
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        parent_root_bytes=parent_root,
        child_root_bytes=child_root,
        inserted_digest=digest_number(999),
        audit_profile=child_profile,
        audit_report=child_report,
        historical_index_result=child_historical,
        policy=policy,
        verifier=verifier,
    )

    assert verified.predicate["attestation_kind"] == "path_copy"
    assert verified.predicate["event_head_sha256"] == content_digest(child_event_head_raw)
    assert verified.predicate["event_root_sha256"] == child_event_head_raw["root_sha256"]
    assert verified.predicate["facet_assignment_lineage_head_sha256"] == content_digest(
        lineage_head_raw
    )
    assert verified.predicate["facet_assignment_lineage_root_sha256"] == {
        "assignment_event_sequence": lineage.assignment_sequences.root.sha256,
        "assignment_id": lineage.assignment_ids.root.sha256,
        "reviewed_successor": lineage.reviewed_successors.root.sha256,
        "cardinality_group": lineage.cardinality_groups.root.sha256,
    }
    assert verified.predicate["event_ledger_transition_sha256"] == predicate[
        "event_ledger_transition_sha256"
    ]
    assert verified.bootstrap_bundle_sha256 == parent_attestation.bundle_sha256


def test_gitdata_catalogue_attestation_requires_shared_budget_before_online_verifier():
    subject = make_subject("9" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)

    class RecordingVerifier:
        calls = 0

        def verify(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("online verifier must not run without a shared GET budget")

    verifier = RecordingVerifier()
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "synthetic-token",
        catalogue_trust_policy=policy,
        catalogue_attestation_verifier=verifier,
    )

    with pytest.raises(GitDataError, match="requires a shared GET request budget"):
        port.verify_catalogue_root_attestation(subject)

    assert verifier.calls == 0


@pytest.mark.parametrize("phase_mutation", ["duplicate", "unsupported"])
def test_signed_bootstrap_attestation_rejects_duplicate_or_unsupported_phases(
    phase_mutation: str,
) -> None:
    subject = make_subject("4" * 40)
    verifier = FakeAttestationVerifier()
    policy, _bundle, _verified, predicate = make_bootstrap(subject, verifier)
    forged_predicate = dict(predicate)
    phases = list(forged_predicate["required_phases"])
    if phase_mutation == "duplicate":
        phases.append(phases[0])
    else:
        phases.append("unrecognized-audit-phase")
    forged_predicate["required_phases"] = phases
    forged_predicate["completed_phases"] = list(phases)
    forged_bundle = verifier.sign(
        subject.current_bytes,
        policy,
        forged_predicate,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="complete phase coverage",
    ):
        verify_catalogue_root_attestation(
            forged_bundle,
            subject,
            policy=policy,
            verifier=verifier,
        )


def test_verified_attestation_validates_and_retains_one_detached_predicate_snapshot(
    monkeypatch,
) -> None:
    subject = make_subject("9" * 40)
    profile, report, historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    predicate = build_bootstrap_predicate(
        subject,
        expected_repository=policy.repository,
        audit_profile=profile,
        audit_report=report,
        historical_index_result=historical,
    )
    signer = FakeAttestationVerifier()
    bundle = signer.sign(subject.current_bytes, policy, predicate)

    class AliasingVerifier:
        counts_alias = None
        phases_alias = None
        roots_alias = None

        def verify(self, received_bundle, *, subject_bytes, policy):
            result = signer.verify(
                received_bundle,
                subject_bytes=subject_bytes,
                policy=policy,
            )
            self.counts_alias = result.predicate["historical_index_counts"]
            self.phases_alias = result.predicate["completed_phases"]
            self.roots_alias = result.predicate["catalogue_family_root_sha256"]
            return result

    verifier = AliasingVerifier()
    original_validate = trust_module._validate_predicate
    observed_predicate = []

    def mutate_verifier_aliases_after_validation(
        candidate_predicate,
        candidate_subject,
        candidate_policy,
    ):
        observed_predicate.append(candidate_predicate)
        kind = original_validate(
            candidate_predicate,
            candidate_subject,
            candidate_policy,
        )
        verifier.counts_alias["node_file_count"] = 999_999
        verifier.phases_alias.append("unverified-late-phase")
        verifier.roots_alias["knowledge_records"] = content_digest(b"forged root")
        return kind

    monkeypatch.setattr(
        trust_module,
        "_validate_predicate",
        mutate_verifier_aliases_after_validation,
    )
    verified = trust_module.verify_catalogue_root_attestation(
        bundle,
        subject,
        policy=policy,
        verifier=verifier,
    )

    assert observed_predicate
    assert observed_predicate[0]["historical_index_counts"] is not verifier.counts_alias
    assert verified.predicate["historical_index_counts"]["node_file_count"] == (
        predicate["historical_index_counts"]["node_file_count"]
    )
    assert verified.predicate["completed_phases"] == tuple(predicate["completed_phases"])
    assert verified.predicate["catalogue_family_root_sha256"]["knowledge_records"] == (
        predicate["catalogue_family_root_sha256"]["knowledge_records"]
    )
    assert trust_module.validate_verified_catalogue_root_attestation(verified, subject) is True

    with pytest.raises(TypeError):
        verified.predicate["historical_index_counts"]["node_file_count"] = 1
    with pytest.raises(AttributeError):
        verified.predicate["completed_phases"].append("mutable")


def test_event_ledger_index_delta_proves_bounded_append_across_all_three_event_roots():
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(port, prior_event_count=128)

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["node_reads"] < 100
    assert proof["unchanged_sibling_refs"] > 0


def test_event_ledger_delta_proves_root_split_for_all_event_indexes():
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(port, prior_event_count=2)

    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    for root_name in ("ordered_root", "event_id_index_root", "event_digest_root"):
        parent_ref = parent_root[root_name]
        child_ref = child_root[root_name]
        parent_node_path = event_ledger_node_path(parent_ref["sha256"])
        child_node_path = event_ledger_node_path(child_ref["sha256"])
        parent_node = json.loads(
            port.snapshots[fixture["parent_sha"]][parent_node_path].decode("utf-8")
        )
        child_node = json.loads(
            port.snapshots[fixture["child_sha"]][child_node_path].decode("utf-8")
        )
        assert parent_node["leaf"] is True
        assert child_node["leaf"] is False

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["node_reads"] < 100
    assert proof["unchanged_sibling_refs"] == 0


def test_event_ledger_legacy_root_split_stops_at_the_shared_node_read_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=486,
    )
    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    event_tree_root_names = (
        "ordered_root",
        "event_id_index_root",
        "event_digest_root",
    )
    for name in event_tree_root_names:
        assert parent_root[name].get("height") is None
        assert child_root[name].get("height") is None

    parent_ordered_node = json.loads(
        port.snapshots[fixture["parent_sha"]][
            event_ledger_node_path(parent_root["ordered_root"]["sha256"])
        ].decode("utf-8")
    )
    child_ordered_node = json.loads(
        port.snapshots[fixture["child_sha"]][
            event_ledger_node_path(child_root["ordered_root"]["sha256"])
        ].decode("utf-8")
    )
    assert parent_ordered_node["leaf"] is False
    assert len(parent_ordered_node["children"]) == 3
    assert child_ordered_node["leaf"] is False
    assert len(child_ordered_node["children"]) == 2

    event_tree_roots = {
        parent_root[name]["sha256"] for name in event_tree_root_names
    } | {
        child_root[name]["sha256"] for name in event_tree_root_names
    }

    observed_node_reads = 0
    original_load = PersistentBPlusTree._load

    def count_event_tree_node_reads(
        tree: PersistentBPlusTree,
        ref,
        *,
        is_root: bool | None = None,
    ):
        nonlocal observed_node_reads
        tree_root = getattr(tree, "root", None)
        if (
            tree_root is not None
            and tree_root.sha256 in event_tree_roots
            and ref.sha256 not in tree.nodes
        ):
            observed_node_reads += 1
        return original_load(tree, ref, is_root=is_root)

    monkeypatch.setattr(
        PersistentBPlusTree,
        "_load",
        count_event_tree_node_reads,
    )
    with pytest.raises(
        CatalogueTrustError,
        match="EventLedger append proof exceeded its B\\+ node-read ceiling",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )

    assert observed_node_reads <= trust_module.MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS


def test_event_ledger_index_delta_rejects_tampered_new_path_copy_node_bytes() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=128,
        tamper_child_event_node_bytes=True,
    )
    assert fixture["tampered_event_node_path"] is not None

    with pytest.raises(
        CatalogueTrustError,
        match="child EventLedger append node differs from deterministic parent path-copy output",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )


def test_event_ledger_index_delta_rejects_unreferenced_added_node_blob():
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(port, prior_event_count=32)
    orphan_raw = canonical_json_bytes({
        "format": "sfra.memory.index-node.v2",
        "kind": "mapping",
        "leaf": True,
        "schema_version": 2,
        "entries": [[digest_number(88001), digest_number(88002)]],
    })
    orphan_path = event_ledger_node_path(content_digest(orphan_raw))
    port.snapshots[fixture["child_sha"]][orphan_path] = orphan_raw

    with pytest.raises(
        CatalogueTrustError,
        match="namespace delta contains an unexpected addition",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )


def test_event_ledger_index_delta_rejects_a_changed_payload_chunk_root():
    port = FakeGitDataPort()
    fixture = make_event_ledger_append_delta_fixture(port, prior_event_count=8)
    chunked_pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        fixture["parent_sha"],
        fixture["parent_root_bytes"],
    )
    assert chunked_pair.append(
        fixture["child_event"]["event_id"],
        fixture["child_event_sha256"],
        chunk_refs=[("interactions", digest_number(99001))],
    )
    changed_child_root = chunked_pair.root_descriptor()
    changed_child_sha = content_digest(changed_child_root)
    changed_child_path = event_ledger_root_path(changed_child_sha)
    child_files = port.snapshots[fixture["child_sha"]]
    # Keep the tampered child descriptor structurally readable so the proof
    # reaches the intended payload-map mismatch rather than missing B+ nodes.
    for digest, raw in chunked_pair.created_nodes.items():
        child_files[event_ledger_node_path(digest)] = raw
    child_files[changed_child_path] = changed_child_root
    child_head = json.loads(child_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    child_head["root_path"] = changed_child_path
    child_head["root_sha256"] = changed_child_sha
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)

    with pytest.raises(
        CatalogueTrustError,
        match="payload chunks",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            changed_child_root,
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )


def test_event_ledger_payload_map_root_split_stops_at_shared_node_read_ceiling() -> None:
    port = FakeGitDataPort()
    chunk_raw = canonical_json_bytes([{"role": "user", "content": "bounded payload-map root split"}])
    chunk_sha = content_digest(chunk_raw)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + chunk_sha.split(":", 1)[1]
        + ".bin"
    )
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": chunk_sha,
            "byte_size": len(chunk_raw),
            "parts": [{
                "path": chunk_path,
                "sha256": chunk_sha,
                "byte_size": len(chunk_raw),
            }],
        },
    }
    # 1,458 prior values produce a perfect 3-ary legacy mapping tree:
    # 729 full leaves and three children at every internal level. Inserting
    # one new key splits the leaf, every ancestor and finally the root.
    prior_chunk_refs = [
        ("interactions", digest_number(value))
        for value in range(1, 1459)
    ]
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=canonical_json_bytes(record),
        chunk_refs=[("interactions", chunk_sha)],
        chunk_files={chunk_path: chunk_raw},
        prior_chunk_refs=prior_chunk_refs,
    )

    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    parent_payload_ref = parent_root["payload_chunk_root"]
    child_payload_ref = child_root["payload_chunk_root"]
    assert parent_payload_ref.get("height") is None
    assert child_payload_ref.get("height") is None
    parent_payload_node = json.loads(
        port.snapshots[fixture["parent_sha"]][
            event_ledger_node_path(parent_payload_ref["sha256"])
        ].decode("utf-8")
    )
    child_payload_node = json.loads(
        port.snapshots[fixture["child_sha"]][
            event_ledger_node_path(child_payload_ref["sha256"])
        ].decode("utf-8")
    )
    assert parent_payload_node["leaf"] is False
    assert len(parent_payload_node["children"]) == 3
    assert child_payload_node["leaf"] is False
    assert len(child_payload_node["children"]) == 2

    tree_root_names = (
        "ordered_root",
        "event_id_index_root",
        "event_digest_root",
        "payload_chunk_root",
    )
    observed_roots = {
        parent_root[name]["sha256"] for name in tree_root_names
    } | {
        child_root[name]["sha256"] for name in tree_root_names
    }
    observed_node_reads = 0
    original_load = PersistentBPlusTree._load

    def count_event_ledger_node_reads(
        tree: PersistentBPlusTree,
        ref,
        *,
        is_root: bool | None = None,
    ):
        nonlocal observed_node_reads
        tree_root = getattr(tree, "root", None)
        if (
            tree_root is not None
            and tree_root.sha256 in observed_roots
            and ref.sha256 not in tree.nodes
        ):
            observed_node_reads += 1
        return original_load(tree, ref, is_root=is_root)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            PersistentBPlusTree,
            "_load",
            count_event_ledger_node_reads,
        )
        with pytest.raises(
            CatalogueTrustError,
            match="successor payload map proof exceeded its shared B\\+ node-read ceiling",
        ):
            trust_module._verify_event_ledger_index_append_delta(
                port,
                fixture["parent_sha"],
                fixture["child_sha"],
                fixture["parent_root_bytes"],
                fixture["child_root_bytes"],
                fixture["child_event"],
                fixture["child_event_sha256"],
                tree_get_budget=None,
                request_budget=None,
            )

    assert observed_node_reads <= trust_module.MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS


def test_event_ledger_payload_delta_proves_exact_v2_manifest_insert() -> None:
    port = FakeGitDataPort()
    chunk_raw = canonical_json_bytes([{"role": "user", "content": "bounded v2 chunk"}])
    chunk_sha = content_digest(chunk_raw)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + chunk_sha.split(":", 1)[1]
        + ".bin"
    )
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": chunk_sha,
            "byte_size": len(chunk_raw),
            "parts": [{
                "path": chunk_path,
                "sha256": chunk_sha,
                "byte_size": len(chunk_raw),
            }],
        },
    }
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=canonical_json_bytes(record),
        chunk_refs=[("interactions", chunk_sha)],
        chunk_files={chunk_path: chunk_raw},
    )

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 1
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 1
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1




def test_event_ledger_payload_delta_proves_v2_multi_insert_and_payload_index_root_split() -> None:
    port = FakeGitDataPort()
    transcript_raw = canonical_json_bytes([
        {"role": "user", "content": "first bounded v2 entry"},
        {"role": "assistant", "content": "second bounded v2 entry"},
        {"role": "user", "content": "third bounded v2 entry"},
    ])
    first = len(transcript_raw) // 3
    second = 2 * len(transcript_raw) // 3
    chunks = (
        transcript_raw[:first],
        transcript_raw[first:second],
        transcript_raw[second:],
    )
    assert all(chunks)
    assert len(set(chunks)) == 3

    parts = []
    chunk_refs = []
    chunk_files = {}
    for chunk in chunks:
        chunk_sha = content_digest(chunk)
        chunk_path = (
            "memory/v1/interactions/chunks/"
            + chunk_sha.split(":", 1)[1]
            + ".bin"
        )
        parts.append({
            "path": chunk_path,
            "sha256": chunk_sha,
            "byte_size": len(chunk),
        })
        chunk_refs.append(("interactions", chunk_sha))
        chunk_files[chunk_path] = chunk

    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": content_digest(transcript_raw),
            "byte_size": len(transcript_raw),
            "parts": parts,
        },
    }
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=canonical_json_bytes(record),
        chunk_refs=chunk_refs,
        chunk_files=chunk_files,
    )

    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    payload_root_ref = child_root["payload_chunk_root"]
    payload_root_raw = port.snapshots[fixture["child_sha"]][
        event_ledger_node_path(payload_root_ref["sha256"])
    ]
    assert json.loads(payload_root_raw.decode("utf-8"))["leaf"] is False

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 3
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 3
    assert proof["payload_chunk_delta"]["node_reads"] < 100
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def test_event_ledger_payload_delta_proves_v2_reused_immutable_chunks() -> None:
    port = FakeGitDataPort()
    chunk_raw = canonical_json_bytes([
        {"role": "user", "content": "reused bounded v2 payload"}
    ])
    chunk_sha = content_digest(chunk_raw)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + chunk_sha.split(":", 1)[1]
        + ".bin"
    )
    record_raw = canonical_json_bytes({
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": chunk_sha,
            "byte_size": len(chunk_raw),
            "parts": [{
                "path": chunk_path,
                "sha256": chunk_sha,
                "byte_size": len(chunk_raw),
            }],
        },
    })
    first = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=record_raw,
        chunk_refs=[("interactions", chunk_sha)],
        chunk_files={chunk_path: chunk_raw},
    )

    parent_sha = first["child_sha"]
    child_sha = "9" * 40
    parent_files = port.snapshots[parent_sha]
    parent_head = json.loads(parent_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    parent_root_bytes = first["child_root_bytes"]
    reused_payload_raw = parent_files[
        event_payload_object_path(first["child_event"]["payload_sha256"])
    ]
    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-v2-reused-chunk-event",
        sequence=parent_head["event_count"] + 1,
        previous_event_sha256=parent_head["event_sha256"],
        payload_bytes=reused_payload_raw,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        parent_sha,
        parent_root_bytes,
    )
    assert pair.append(
        child_event_head["event_id"],
        child_event_head["event_sha256"],
        chunk_refs=[("interactions", chunk_sha)],
    )
    child_root_bytes = pair.root_descriptor()
    child_root_sha = content_digest(child_root_bytes)
    child_files = dict(parent_files)
    for digest, raw in pair.created_nodes.items():
        child_files[event_ledger_node_path(digest)] = raw
    child_files[event_ledger_root_path(child_root_sha)] = child_root_bytes
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_files[event_payload_object_path(child_event["payload_sha256"])] = reused_payload_raw
    child_head = dict(parent_head)
    child_head.update({
        "event_count": parent_head["event_count"] + 1,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "previous_event_sha256": parent_head["event_sha256"],
        "root_path": event_ledger_root_path(child_root_sha),
        "root_sha256": child_root_sha,
        "sequence": parent_head["event_count"] + 1,
    })
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha

    parent_root = json.loads(parent_root_bytes.decode("utf-8"))
    child_root = json.loads(child_root_bytes.decode("utf-8"))
    assert parent_root["payload_chunk_root"] == child_root["payload_chunk_root"]
    assert child_files[chunk_path] == parent_files[chunk_path]

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        parent_sha,
        child_sha,
        parent_root_bytes,
        child_root_bytes,
        child_event,
        child_event_head["event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 0
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 0
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1




def test_event_ledger_payload_delta_proves_v2_artifact_multi_insert_and_root_split() -> None:
    port = FakeGitDataPort()
    chunks = (
        b"first immutable artifact part",
        b"second immutable artifact part",
        b"third immutable artifact part",
    )
    aggregate = b"".join(chunks)
    parts = []
    chunk_refs = []
    chunk_files = {}
    for chunk in chunks:
        chunk_sha = content_digest(chunk)
        chunk_path = (
            "memory/v1/artifacts/chunks/"
            + chunk_sha.split(":", 1)[1]
            + ".bin"
        )
        parts.append({
            "path": chunk_path,
            "sha256": chunk_sha,
            "byte_size": len(chunk),
        })
        chunk_refs.append(("artifacts", chunk_sha))
        chunk_files[chunk_path] = chunk

    artifact_record = {
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": content_digest(aggregate),
            "byte_size": len(aggregate),
            "parts": parts,
        },
    }
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=canonical_json_bytes(artifact_record),
        chunk_refs=chunk_refs,
        chunk_files=chunk_files,
        child_record_kind="computation_artifact",
    )

    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    payload_root_ref = child_root["payload_chunk_root"]
    payload_root_raw = port.snapshots[fixture["child_sha"]][
        event_ledger_node_path(payload_root_ref["sha256"])
    ]
    assert json.loads(payload_root_raw.decode("utf-8"))["leaf"] is False

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 3
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 3
    assert proof["payload_chunk_delta"]["node_reads"] < 100
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def test_event_ledger_payload_delta_proves_v2_artifact_reuses_immutable_chunks() -> None:
    port = FakeGitDataPort()
    chunk_raw = b"reused immutable artifact payload"
    chunk_sha = content_digest(chunk_raw)
    chunk_path = (
        "memory/v1/artifacts/chunks/"
        + chunk_sha.split(":", 1)[1]
        + ".bin"
    )
    artifact_record = canonical_json_bytes({
        "payload": {
            "media_type": "application/octet-stream",
            "sha256": chunk_sha,
            "byte_size": len(chunk_raw),
            "parts": [{
                "path": chunk_path,
                "sha256": chunk_sha,
                "byte_size": len(chunk_raw),
            }],
        },
    })
    first = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=artifact_record,
        chunk_refs=[("artifacts", chunk_sha)],
        chunk_files={chunk_path: chunk_raw},
        child_record_kind="computation_artifact",
    )

    parent_sha = first["child_sha"]
    child_sha = "9" * 40
    parent_files = port.snapshots[parent_sha]
    parent_head = json.loads(parent_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    parent_root_bytes = first["child_root_bytes"]
    reused_payload_raw = parent_files[
        event_payload_object_path(first["child_event"]["payload_sha256"])
    ]
    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-v2-reused-artifact-chunk-event",
        record_kind="computation_artifact",
        sequence=parent_head["event_count"] + 1,
        previous_event_sha256=parent_head["event_sha256"],
        payload_bytes=reused_payload_raw,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        parent_sha,
        parent_root_bytes,
    )
    assert pair.append(
        child_event_head["event_id"],
        child_event_head["event_sha256"],
        chunk_refs=[("artifacts", chunk_sha)],
    )
    child_root_bytes = pair.root_descriptor()
    child_root_sha = content_digest(child_root_bytes)
    child_files = dict(parent_files)
    for digest, raw in pair.created_nodes.items():
        child_files[event_ledger_node_path(digest)] = raw
    child_files[event_ledger_root_path(child_root_sha)] = child_root_bytes
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_files[event_payload_object_path(child_event["payload_sha256"])] = reused_payload_raw
    child_head = dict(parent_head)
    child_head.update({
        "event_count": parent_head["event_count"] + 1,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "previous_event_sha256": parent_head["event_sha256"],
        "root_path": event_ledger_root_path(child_root_sha),
        "root_sha256": child_root_sha,
        "sequence": parent_head["event_count"] + 1,
    })
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha

    parent_root = json.loads(parent_root_bytes.decode("utf-8"))
    child_root = json.loads(child_root_bytes.decode("utf-8"))
    assert parent_root["payload_chunk_root"] == child_root["payload_chunk_root"]
    assert child_files[chunk_path] == parent_files[chunk_path]

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        parent_sha,
        child_sha,
        parent_root_bytes,
        child_root_bytes,
        child_event,
        child_event_head["event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 0
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 0
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1




def test_event_ledger_payload_delta_accepts_positive_legacy_v2_root_split_scan() -> None:
    port = FakeGitDataPort()
    candidate_chunks = [
        (
            content_digest(canonical_json_bytes([
                {"role": "user", "content": f"legacy prior payload candidate {value}"}
            ])),
            canonical_json_bytes([
                {"role": "user", "content": f"legacy prior payload candidate {value}"}
            ]),
        )
        for value in range(1, 65)
    ]
    ordered_candidates = sorted(
        candidate_chunks,
        key=lambda item: payload_chunk_key("interactions", item[0]),
    )
    # Six sorted references fill three leaves and the legacy root's full
    # fanout. The seventh (largest) key must split the rightmost leaf and root.
    prior_chunk_refs = [
        ("interactions", digest)
        for digest, _raw in ordered_candidates[:6]
    ]
    child_chunk_sha, child_chunk_raw = ordered_candidates[6]
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + child_chunk_sha.split(":", 1)[1]
        + ".bin"
    )
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": child_chunk_sha,
            "byte_size": len(child_chunk_raw),
            "parts": [{
                "path": chunk_path,
                "sha256": child_chunk_sha,
                "byte_size": len(child_chunk_raw),
            }],
        },
    }
    fixture = make_event_ledger_append_delta_fixture(
        port,
        prior_event_count=8,
        child_payload_object_bytes=canonical_json_bytes(record),
        chunk_refs=[("interactions", child_chunk_sha)],
        chunk_files={chunk_path: child_chunk_raw},
        prior_chunk_refs=prior_chunk_refs,
    )

    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    parent_ref = parent_root["payload_chunk_root"]
    child_ref = child_root["payload_chunk_root"]
    assert parent_ref.get("height") is None
    assert child_ref.get("height") is None

    parent_root_node = json.loads(
        port.snapshots[fixture["parent_sha"]][
            event_ledger_node_path(parent_ref["sha256"])
        ].decode("utf-8")
    )
    assert parent_root_node["leaf"] is False
    assert len(parent_root_node["children"]) == 3
    rightmost_parent_leaf = json.loads(
        port.snapshots[fixture["parent_sha"]][
            event_ledger_node_path(parent_root_node["children"][-1]["sha256"])
        ].decode("utf-8")
    )
    assert rightmost_parent_leaf["leaf"] is True
    assert len(rightmost_parent_leaf["entries"]) == 2

    child_root_node = json.loads(
        port.snapshots[fixture["child_sha"]][
            event_ledger_node_path(child_ref["sha256"])
        ].decode("utf-8")
    )
    assert child_root_node["leaf"] is False
    assert len(child_root_node["children"]) == 2

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 2
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 1
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 1
    assert proof["payload_chunk_delta"]["node_reads"] < 100
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def make_event_ledger_v3_chunked_append_fixture(
    port: FakeGitDataPort,
    *,
    corrupt_aggregate_digest: bool = False,
    namespace: str = "interactions",
):
    base = make_event_ledger_append_delta_fixture(port, prior_event_count=8)
    parent_sha = base["parent_sha"]
    child_sha = base["child_sha"]
    parent_files = port.snapshots[parent_sha]

    parent_root_v2 = base["parent_root_bytes"]
    parent_root_value = json.loads(parent_root_v2.decode("utf-8"))
    parent_root_value["format"] = "sfra.memory.event-ledger-index.v3"
    parent_root_value["schema_version"] = 3
    parent_root_value["payload_chunk_value"] = (
        "sha256-reference-to-sfra.memory.payload-chunk-location.v1"
    )
    parent_root_v3 = canonical_json_bytes(parent_root_value)
    old_root_path = event_ledger_root_path(content_digest(parent_root_v2))
    parent_files.pop(old_root_path, None)
    parent_root_sha = content_digest(parent_root_v3)
    parent_root_path = event_ledger_root_path(parent_root_sha)
    parent_files[parent_root_path] = parent_root_v3
    parent_head = json.loads(parent_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    parent_head["root_path"] = parent_root_path
    parent_head["root_sha256"] = parent_root_sha
    parent_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(parent_head)
    port.snapshots[parent_sha] = parent_files

    if namespace not in {"interactions", "artifacts"}:
        raise ValueError("synthetic v3 fixture namespace is unsupported")
    record_kind = (
        "interaction_record"
        if namespace == "interactions"
        else "computation_artifact"
    )
    manifest_key = (
        "transcript_payload"
        if namespace == "interactions"
        else "payload"
    )
    transcript_bytes = canonical_json_bytes([
        {"role": "user", "content": "bounded multi-chunk v3 payload"}
    ])
    chunk_count = 3
    chunks = [
        transcript_bytes[index * len(transcript_bytes) // chunk_count:
                         (index + 1) * len(transcript_bytes) // chunk_count]
        for index in range(chunk_count)
    ]
    parts = []
    locations = []
    chunk_files = {}
    for chunk in chunks:
        chunk_sha = content_digest(chunk)
        location = build_payload_chunk_location_object(
            namespace,
            chunk_sha,
            SHA256_PREFIX_2_V1,
        )
        locations.append(location)
        parts.append({
            "path": location.location.path,
            "sha256": chunk_sha,
            "byte_size": len(chunk),
        })
        chunk_files[location.location.path] = chunk

    manifest_value = {
        "format": "sfra.memory.payload-chunk-manifest.v2",
        "schema_version": 2,
        "sha256": (
            content_digest(b"incorrect aggregate digest")
            if corrupt_aggregate_digest
            else content_digest(transcript_bytes)
        ),
        "byte_size": len(transcript_bytes),
        "parts": [
            {
                "path": part["path"],
                "sha256": part["sha256"],
                "byte_size": part["byte_size"],
                "path_scheme": SHA256_PREFIX_2_V1,
            }
            for part in parts
        ],
    }
    manifest_value["media_type"] = (
        "application/vnd.sfra.interaction-entries+json"
        if namespace == "interactions"
        else "application/octet-stream"
    )
    record = {manifest_key: manifest_value}
    if namespace == "interactions":
        record["entries"] = []
    payload_object_raw = canonical_json_bytes(record)
    parent_event_sha = parent_head["event_sha256"]
    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-v3-chunked-event",
        record_kind=record_kind,
        sequence=parent_head["event_count"] + 1,
        previous_event_sha256=parent_event_sha,
        payload_bytes=payload_object_raw,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    writer = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        parent_sha,
        parent_root_v3,
    )
    writer.append_event(
        child_event["event_id"],
        child_event_head["event_sha256"],
        chunk_locations=[
            (namespace, part["sha256"], location.sha256)
            for part, location in zip(parts, locations, strict=True)
        ],
    )
    updates = writer.pending_updates()
    child_root_v3 = writer.root_descriptor()
    child_root_sha = content_digest(child_root_v3)
    child_root_path = event_ledger_root_path(child_root_sha)
    child_files = dict(parent_files)
    child_files.update(updates)
    child_files[child_root_path] = child_root_v3
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_files[event_payload_object_path(child_event["payload_sha256"])] = payload_object_raw
    for location in locations:
        child_files[location.path] = location.raw
    child_files.update(chunk_files)
    child_head = dict(parent_head)
    child_head.update({
        "event_count": parent_head["event_count"] + 1,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "previous_event_sha256": parent_event_sha,
        "root_path": child_root_path,
        "root_sha256": child_root_sha,
        "sequence": parent_head["event_count"] + 1,
    })
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha
    return {
        "parent_sha": parent_sha,
        "child_sha": child_sha,
        "parent_root_bytes": parent_root_v3,
        "child_root_bytes": child_root_v3,
        "child_event": child_event,
        "child_event_sha256": child_event_head["event_sha256"],
    }


def make_event_ledger_v3_reused_chunk_append_fixture(
    port: FakeGitDataPort,
    *,
    namespace: str = "interactions",
):
    if namespace not in {"interactions", "artifacts"}:
        raise ValueError("synthetic v3 reuse fixture namespace is unsupported")
    first = make_event_ledger_v3_chunked_append_fixture(port, namespace=namespace)
    parent_sha = first["child_sha"]
    child_sha = "9" * 40
    parent_files = port.snapshots[parent_sha]
    parent_head = json.loads(parent_files[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    parent_root_bytes = first["child_root_bytes"]
    payload_object_raw = parent_files[
        event_payload_object_path(first["child_event"]["payload_sha256"])
    ]
    payload_record = json.loads(payload_object_raw.decode("utf-8"))
    manifest_key = "transcript_payload" if namespace == "interactions" else "payload"
    record_kind = "interaction_record" if namespace == "interactions" else "computation_artifact"
    manifest = payload_record[manifest_key]
    chunk_locations = []
    for part in manifest["parts"]:
        location = build_payload_chunk_location_object(
            namespace,
            part["sha256"],
            SHA256_PREFIX_2_V1,
        )
        assert parent_files[location.path] == location.raw
        assert type(parent_files.get(location.location.path)) is bytes
        chunk_locations.append(
            (namespace, part["sha256"], location.sha256)
        )

    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-v3-reused-chunk-event",
        record_kind=record_kind,
        sequence=parent_head["event_count"] + 1,
        previous_event_sha256=parent_head["event_sha256"],
        payload_bytes=payload_object_raw,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    writer = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        parent_sha,
        parent_root_bytes,
    )
    writer.append_event(
        child_event["event_id"],
        child_event_head["event_sha256"],
        chunk_locations=chunk_locations,
    )
    child_root_bytes = writer.root_descriptor()
    child_root_sha = content_digest(child_root_bytes)
    child_files = dict(parent_files)
    child_files.update(writer.pending_updates())
    child_files[event_ledger_root_path(child_root_sha)] = child_root_bytes
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_files[event_payload_object_path(child_event["payload_sha256"])] = payload_object_raw
    child_head = dict(parent_head)
    child_head.update({
        "event_count": parent_head["event_count"] + 1,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "previous_event_sha256": parent_head["event_sha256"],
        "root_path": event_ledger_root_path(child_root_sha),
        "root_sha256": child_root_sha,
        "sequence": parent_head["event_count"] + 1,
    })
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(child_head)
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha
    return {
        "parent_sha": parent_sha,
        "child_sha": child_sha,
        "parent_root_bytes": parent_root_bytes,
        "child_root_bytes": child_root_bytes,
        "child_event": child_event,
        "child_event_sha256": child_event_head["event_sha256"],
    }


def test_event_ledger_payload_delta_proves_v3_reused_immutable_chunks() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_reused_chunk_append_fixture(port)

    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    assert parent_root["payload_chunk_root"] == child_root["payload_chunk_root"]

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 3
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 0
    assert proof["payload_chunk_delta"]["new_location_descriptor_count"] == 0
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 0
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def test_event_ledger_payload_delta_proves_v3_multi_insert_and_root_split() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_chunked_append_fixture(port)

    parent_head, _, parent_root = trust_module._load_exact_event_ledger_head(
        port,
        fixture["parent_sha"],
        tree_get_budget=None,
        request_budget=None,
    )
    child_head, _, child_root = trust_module._load_exact_event_ledger_head(
        port,
        fixture["child_sha"],
        tree_get_budget=None,
        request_budget=None,
    )
    assert parent_head["event_count"] + 1 == child_head["event_count"]
    assert json.loads(parent_root.decode("utf-8"))["schema_version"] == 3
    assert json.loads(child_root.decode("utf-8"))["schema_version"] == 3

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 3
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 3
    assert proof["payload_chunk_delta"]["new_location_descriptor_count"] == 3
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 3
    assert proof["payload_chunk_delta"]["node_reads"] < 100
    child_root_value = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    payload_root_ref = child_root_value["payload_chunk_root"]
    payload_root_raw = port.snapshots[fixture["child_sha"]][
        event_ledger_node_path(payload_root_ref["sha256"])
    ]
    assert json.loads(payload_root_raw.decode("utf-8"))["leaf"] is False
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def test_event_ledger_payload_delta_proves_v3_artifact_multichunk_append() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_chunked_append_fixture(
        port,
        namespace="artifacts",
    )
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    payload_root_ref = child_root["payload_chunk_root"]
    payload_root_raw = port.snapshots[fixture["child_sha"]][
        event_ledger_node_path(payload_root_ref["sha256"])
    ]
    assert json.loads(payload_root_raw.decode("utf-8"))["leaf"] is False

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 3
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 3
    assert proof["payload_chunk_delta"]["new_location_descriptor_count"] == 3
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 3




def test_event_ledger_payload_delta_proves_v3_artifact_reuses_immutable_chunks() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_reused_chunk_append_fixture(
        port,
        namespace="artifacts",
    )
    parent_root = json.loads(fixture["parent_root_bytes"].decode("utf-8"))
    child_root = json.loads(fixture["child_root_bytes"].decode("utf-8"))
    assert parent_root["payload_chunk_root"] == child_root["payload_chunk_root"]

    parent_files = port.snapshots[fixture["parent_sha"]]
    child_files = port.snapshots[fixture["child_sha"]]
    parent_payload = json.loads(
        parent_files[
            event_payload_object_path(fixture["child_event"]["payload_sha256"])
        ].decode("utf-8")
    )
    manifest = parent_payload["payload"]
    for part in manifest["parts"]:
        descriptor = build_payload_chunk_location_object(
            "artifacts",
            part["sha256"],
            SHA256_PREFIX_2_V1,
        )
        assert parent_files[descriptor.path] == child_files[descriptor.path] == descriptor.raw
        assert parent_files[descriptor.location.path] == child_files[descriptor.location.path]

    proof = trust_module._verify_event_ledger_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_root_bytes"],
        fixture["child_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["payload_chunk_delta"]["schema_version"] == 3
    assert proof["payload_chunk_delta"]["inserted_reference_count"] == 0
    assert proof["payload_chunk_delta"]["new_location_descriptor_count"] == 0
    assert proof["payload_chunk_delta"]["new_chunk_file_count"] == 0
    assert port.tree_delta_prefixes.count("memory/v1/artifacts/chunks/") == 1
    assert port.tree_delta_prefixes.count("memory/v1/interactions/chunks/") == 1
    assert port.tree_delta_prefixes.count(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX) == 1


def test_event_ledger_payload_delta_rejects_a_mismatched_v3_manifest_aggregate_digest() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_chunked_append_fixture(
        port,
        corrupt_aggregate_digest=True,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="payload manifest parts or aggregate bytes are invalid",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )




@pytest.mark.parametrize("namespace", ["interactions", "artifacts"])
def test_event_ledger_payload_delta_rejects_an_unreferenced_v3_physical_chunk(
    namespace: str,
) -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_chunked_append_fixture(port)
    orphan_raw = b"orphan physical payload chunk without a location descriptor"
    orphan_sha = content_digest(orphan_raw)
    orphan_path = (
        f"memory/v1/{namespace}/chunks/"
        + orphan_sha.split(":", 1)[1]
        + ".bin"
    )
    port.snapshots[fixture["child_sha"]][orphan_path] = orphan_raw

    with pytest.raises(
        CatalogueTrustError,
        match="namespace delta contains an unexpected addition",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )


def test_event_ledger_payload_delta_rejects_an_unreferenced_v3_location_object() -> None:
    port = FakeGitDataPort()
    fixture = make_event_ledger_v3_chunked_append_fixture(port)
    orphan = build_payload_chunk_location_object(
        "artifacts",
        content_digest(b"orphan payload chunk"),
        FLAT_SHA256_V1,
    )
    port.snapshots[fixture["child_sha"]][orphan.path] = orphan.raw

    with pytest.raises(
        CatalogueTrustError,
        match="namespace delta contains an unexpected addition",
    ):
        trust_module._verify_event_ledger_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_root_bytes"],
            fixture["child_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            tree_get_budget=None,
            request_budget=None,
        )


def make_lineage_index_append_delta_fixture(
    port: FakeGitDataPort,
    *,
    reviewed_successor: bool = False,
    reviewer_mismatch: bool = False,
):
    parent_sha = "7" * 40
    child_sha = "8" * 40
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-20T11:00:00Z",
        "parent_taxonomy": None,
        "description": "Synthetic exact taxonomy for Lineage path-copy tests.",
        "facets": [
            {
                "facet_id": "role",
                "parent_id": None,
                "label": "Role",
                "definition": "A synthetic assignment role.",
                "kind": "classification",
                "value_type": "string",
                "values": [],
                "applies_to": ["entity"],
                "cardinality": "one",
            }
        ],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy_pointer = {
        "taxonomy_id": "sfra.core",
        "version": 1,
        "path": taxonomy_path,
        "sha256": taxonomy_sha,
        "status": "draft",
    }

    def make_assignment(number: int) -> tuple[dict[str, Any], bytes]:
        record: dict[str, Any] = {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "assignment_id": "placeholder",
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 1,
                "taxonomy_sha256": taxonomy_sha,
            },
            "target": {
                "target_type": "entity",
                "target_id": f"entity-{number}",
                "content_hash": None,
                "source_commit_sha": None,
            },
            "facet_id": "role",
            "state": "proposed",
            "origin": "model",
            "confidence": 0.9,
            "created_at": "2026-12-20T12:00:00Z",
            "valid_from": None,
            "valid_until": None,
            "supersedes": None,
            "evidence": [{"kind": "synthetic-fixture"}],
            "review": None,
            "value": "author",
        }
        record["assignment_id"] = logical_record_id(record, "assignment_id")
        return record, canonical_json_bytes(record)

    parent_records: list[dict[str, Any]] = []
    parent_payloads: list[bytes] = []
    parent_event_records: list[bytes] = []
    parent_events: list[tuple[str, str]] = []
    previous_event_sha: str | None = None
    for sequence in (1, 2):
        record, payload_raw = make_assignment(sequence)
        event_raw, event_head = make_synthetic_event(
            f"synthetic-lineage-parent-{sequence}",
            record_kind="facet_assignment",
            sequence=sequence,
            previous_event_sha256=previous_event_sha,
            payload_bytes=payload_raw,
        )
        parent_records.append(record)
        parent_payloads.append(payload_raw)
        parent_event_records.append(event_raw)
        parent_events.append((event_head["event_id"], event_head["event_sha256"]))
        previous_event_sha = event_head["event_sha256"]

    event_pair, parent_event_root_bytes = build_event_ledger_indexes(
        parent_events,
        leaf_capacity=2,
        fanout=3,
    )
    parent_files: dict[str, bytes] = {taxonomy_path: taxonomy_raw}
    for digest, raw in event_pair.created_nodes.items():
        parent_files[event_ledger_node_path(digest)] = raw
    parent_event_root_sha = content_digest(parent_event_root_bytes)
    parent_event_root_path = event_ledger_root_path(parent_event_root_sha)
    parent_files[parent_event_root_path] = parent_event_root_bytes
    for event_raw, payload_raw in zip(parent_event_records, parent_payloads):
        event = json.loads(event_raw.decode("utf-8"))
        event_sha = content_digest(event_raw)
        parent_files[event_record_path(event_sha)] = event_raw
        parent_files[event_payload_object_path(event["payload_sha256"])] = payload_raw
    parent_tail = json.loads(parent_event_records[-1].decode("utf-8"))
    parent_event_head_raw = canonical_json_bytes({
        "event_count": 2,
        "event_id_key": event_id_key(parent_tail["event_id"]),
        "event_sha256": content_digest(parent_event_records[-1]),
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": parent_tail["previous_event_sha256"],
        "root_path": parent_event_root_path,
        "root_sha256": parent_event_root_sha,
        "schema_version": 2,
        "sequence": 2,
    })
    parent_files[EVENT_LEDGER_HEAD_PATH] = parent_event_head_raw

    parent_lineage = FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=2,
        fanout=3,
    )
    for sequence, (record, event_raw) in enumerate(
        zip(parent_records, parent_event_records),
        start=1,
    ):
        event = json.loads(event_raw.decode("utf-8"))
        group_key = facet_assignment_cardinality_group_key(
            "entity",
            record["target"]["target_id"],
            "role",
        )
        assert parent_lineage.append_assignment_event(
            sequence=sequence,
            event_sha256=content_digest(event_raw),
            assignment_sha256=event["payload_sha256"],
            assignment_id=record["assignment_id"],
            cardinality_group_key=group_key,
        )
    parent_lineage_root_bytes = parent_lineage.root_descriptor()
    parent_lineage_root_sha = content_digest(parent_lineage_root_bytes)
    for digest, raw in parent_lineage.created_nodes.items():
        parent_files[facet_assignment_lineage_node_path(digest)] = raw
    parent_files.update(parent_lineage.reference_blobs)
    parent_files[facet_assignment_lineage_root_path(parent_lineage_root_sha)] = (
        parent_lineage_root_bytes
    )
    parent_lineage_head_raw = build_facet_assignment_lineage_head(
        event_count=2,
        event_ledger_root_sha256=parent_event_root_sha,
        lineage_root_bytes=parent_lineage_root_bytes,
    )
    parent_files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = parent_lineage_head_raw
    port.snapshots[parent_sha] = parent_files
    port.commit_parents[parent_sha] = None

    child_record, child_payload_raw = make_assignment(3)
    predecessor_assignment_id = None
    child_actor_type = "assistant"
    child_actor_id = "synthetic-runner"
    if reviewed_successor:
        predecessor = parent_records[0]
        child_record["target"] = dict(predecessor["target"])
        child_record["taxonomy"] = dict(predecessor["taxonomy"])
        child_record["facet_id"] = predecessor["facet_id"]
        child_record["value"] = predecessor["value"]
        child_record["state"] = "rejected"
        child_record["origin"] = "reviewer"
        child_record["supersedes"] = predecessor["assignment_id"]
        child_record["created_at"] = "2026-12-20T12:30:00Z"
        child_record["review"] = {
            "reviewer": "someone-else" if reviewer_mismatch else "synthetic-reviewer",
            "reviewed_at": child_record["created_at"],
            "outcome": "rejected",
        }
        child_record["assignment_id"] = "placeholder"
        child_record["assignment_id"] = logical_record_id(child_record, "assignment_id")
        child_payload_raw = canonical_json_bytes(child_record)
        predecessor_assignment_id = predecessor["assignment_id"]
        child_actor_type = "user"
        child_actor_id = "synthetic-reviewer"
    child_event_raw, child_event_head = make_synthetic_event(
        "synthetic-lineage-child-3",
        record_kind="facet_assignment",
        sequence=3,
        previous_event_sha256=content_digest(parent_event_records[-1]),
        payload_bytes=child_payload_raw,
        actor_type=child_actor_type,
        actor_id=child_actor_id,
    )
    child_event = json.loads(child_event_raw.decode("utf-8"))
    event_pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        parent_sha,
        parent_event_root_bytes,
    )
    assert event_pair.append(
        child_event_head["event_id"],
        child_event_head["event_sha256"],
    )
    child_event_root_bytes = event_pair.root_descriptor()
    child_event_root_sha = content_digest(child_event_root_bytes)
    child_event_root_path = event_ledger_root_path(child_event_root_sha)
    child_files = dict(parent_files)
    for digest, raw in event_pair.created_nodes.items():
        child_files[event_ledger_node_path(digest)] = raw
    child_files[child_event_root_path] = child_event_root_bytes
    child_files[event_record_path(child_event_head["event_sha256"])] = child_event_raw
    child_files[event_payload_object_path(child_event["payload_sha256"])] = child_payload_raw
    child_files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": 3,
        "event_id_key": event_id_key(child_event["event_id"]),
        "event_sha256": child_event_head["event_sha256"],
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": child_event["previous_event_sha256"],
        "root_path": child_event_root_path,
        "root_sha256": child_event_root_sha,
        "schema_version": 2,
        "sequence": 3,
    })
    port.snapshots[child_sha] = child_files
    port.commit_parents[child_sha] = parent_sha

    child_lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        parent_sha,
        parent_lineage_root_bytes,
    )
    group_key = facet_assignment_cardinality_group_key(
        "entity",
        child_record["target"]["target_id"],
        "role",
    )
    assert child_lineage.append_assignment_event(
        sequence=3,
        event_sha256=child_event_head["event_sha256"],
        assignment_sha256=child_event["payload_sha256"],
        assignment_id=child_record["assignment_id"],
        predecessor_assignment_id=predecessor_assignment_id,
        cardinality_group_key=group_key,
    )
    child_lineage_root_bytes = child_lineage.root_descriptor()
    child_lineage_root_sha = content_digest(child_lineage_root_bytes)
    for digest, raw in child_lineage.created_nodes.items():
        child_files[facet_assignment_lineage_node_path(digest)] = raw
    child_files.update(child_lineage.reference_blobs)
    child_files[facet_assignment_lineage_root_path(child_lineage_root_sha)] = (
        child_lineage_root_bytes
    )
    child_lineage_head_raw = build_facet_assignment_lineage_head(
        event_count=3,
        event_ledger_root_sha256=child_event_root_sha,
        lineage_root_bytes=child_lineage_root_bytes,
    )
    child_files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = child_lineage_head_raw

    return {
        "parent_sha": parent_sha,
        "child_sha": child_sha,
        "parent_lineage_root_bytes": parent_lineage_root_bytes,
        "child_lineage_root_bytes": child_lineage_root_bytes,
        "parent_lineage_head_raw": parent_lineage_head_raw,
        "child_lineage_head_raw": child_lineage_head_raw,
        "child_event": child_event,
        "child_event_sha256": child_event_head["event_sha256"],
        "child_payload_record": child_record,
        "parent_current": {"taxonomy": taxonomy_pointer},
    }


def test_lineage_append_delta_proves_bounded_four_root_path_copy_and_splits():
    port = FakeGitDataPort()
    fixture = make_lineage_index_append_delta_fixture(port)

    proof = trust_module._verify_facet_assignment_lineage_index_append_delta(
        port,
        fixture["parent_sha"],
        fixture["child_sha"],
        fixture["parent_lineage_root_bytes"],
        fixture["child_lineage_root_bytes"],
        fixture["child_event"],
        fixture["child_event_sha256"],
        fixture["child_payload_record"],
        fixture["parent_current"],
        parent_lineage_head_raw=fixture["parent_lineage_head_raw"],
        child_lineage_head_raw=fixture["child_lineage_head_raw"],
        tree_get_budget=None,
        request_budget=None,
    )

    assert proof["sha256"].startswith("sha256:")
    assert proof["node_reads"] < 100
    # The parent is one root leaf with two entries. Splitting it into two
    # child leaves replaces that whole leaf, so no untouched sibling reference exists.
    assert proof["unchanged_sibling_refs"] == 0
    assert proof["tree_proofs"]["assignment_event_sequence"]["new_height"] == 1
    assert proof["tree_proofs"]["assignment_id"]["new_height"] == 1
    assert proof["tree_proofs"]["cardinality_group"]["new_height"] == 1
    assert proof["tree_proofs"]["reviewed_successor"]["old_root_sha256"] == (
        proof["tree_proofs"]["reviewed_successor"]["new_root_sha256"]
    )


def test_lineage_append_delta_rejects_unreferenced_added_node_blob():
    port = FakeGitDataPort()
    fixture = make_lineage_index_append_delta_fixture(port)
    orphan_raw = canonical_json_bytes({"format": "synthetic-unreferenced-lineage-node"})
    orphan_path = facet_assignment_lineage_node_path(content_digest(orphan_raw))
    port.snapshots[fixture["child_sha"]][orphan_path] = orphan_raw

    with pytest.raises(
        CatalogueTrustError,
        match="Lineage namespace delta contains an unexpected addition",
    ):
        trust_module._verify_facet_assignment_lineage_index_append_delta(
            port,
            fixture["parent_sha"],
            fixture["child_sha"],
            fixture["parent_lineage_root_bytes"],
            fixture["child_lineage_root_bytes"],
            fixture["child_event"],
            fixture["child_event_sha256"],
            fixture["child_payload_record"],
            fixture["parent_current"],
            parent_lineage_head_raw=fixture["parent_lineage_head_raw"],
            child_lineage_head_raw=fixture["child_lineage_head_raw"],
            tree_get_budget=None,
            request_budget=None,
        )


def test_lineage_noop_delta_allows_only_head_reanchor_and_rejects_orphan_nodes():
    port = FakeGitDataPort()
    fixture = make_lineage_index_append_delta_fixture(port)
    non_assignment_child_sha = "9" * 40
    child_files = dict(port.snapshots[fixture["parent_sha"]])
    child_lineage_head = build_facet_assignment_lineage_head(
        event_count=3,
        event_ledger_root_sha256=digest_number(99001),
        lineage_root_bytes=fixture["parent_lineage_root_bytes"],
    )
    child_files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = child_lineage_head
    port.snapshots[non_assignment_child_sha] = child_files
    port.commit_parents[non_assignment_child_sha] = fixture["parent_sha"]

    trust_module._verify_lineage_namespace_noop(
        port,
        fixture["parent_sha"],
        non_assignment_child_sha,
        parent_lineage_head_raw=fixture["parent_lineage_head_raw"],
        child_lineage_head_raw=child_lineage_head,
        tree_get_budget=None,
        request_budget=None,
    )

    orphan_raw = canonical_json_bytes({"format": "synthetic-unreferenced-lineage-node"})
    orphan_path = facet_assignment_lineage_node_path(content_digest(orphan_raw))
    child_files[orphan_path] = orphan_raw
    with pytest.raises(
        CatalogueTrustError,
        match="non-assignment successor changed the exact Lineage node/root/reference namespace",
    ):
        trust_module._verify_lineage_namespace_noop(
            port,
            fixture["parent_sha"],
            non_assignment_child_sha,
            parent_lineage_head_raw=fixture["parent_lineage_head_raw"],
            child_lineage_head_raw=child_lineage_head,
            tree_get_budget=None,
            request_budget=None,
        )


def test_catalogue_path_copy_rejects_budget_pair_without_budgeted_reader_before_reads() -> None:
    port = FakeGitDataPort()
    api_budget = GitHubGetRequestBudget(
        limit=64,
        purpose="path-copy adapter capability regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=128,
        purpose="path-copy adapter capability regression",
        parent=api_budget,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="budgeted Catalogue transitions require an exact linked API/Tree pair and read_file_streaming_with_budget",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha="3" * 40,
            child_commit_sha="4" * 40,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest_number(5),
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.read_order == []
    assert api_budget.used == 0
    assert tree_budget.used == 0


def test_counting_path_copy_reader_rejects_adapter_removed_after_initialization(
    monkeypatch,
) -> None:
    port = FakeGitDataPort()
    api_budget = GitHubGetRequestBudget(
        limit=64,
        purpose="path-copy adapter mutation regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=128,
        purpose="path-copy adapter mutation regression",
        parent=api_budget,
    )

    def budgeted_reader(
        _commit_sha: str,
        _path: str,
        *,
        tree_get_budget,
        request_budget,
    ) -> bytes:
        raise AssertionError("adapter is removed before the read")

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        budgeted_reader,
        raising=False,
    )
    reader = trust_module._CountingReadPort(
        port,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    # Capability may disappear after construction. A budgeted read must fail
    # closed and must not fall back to ordinary streaming or read_file().
    monkeypatch.delattr(
        port,
        "read_file_streaming_with_budget",
        raising=False,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="budgeted Catalogue path-copy read requires the exact budget-aware adapter",
    ):
        reader.read_file("6" * 40, "memory/v1/events/example.json")

    assert port.read_order == []
    assert api_budget.used == 0
    assert tree_budget.used == 0


def test_exact_commit_reader_rejects_budget_pair_without_budgeted_adapter_before_reads() -> None:
    port = FakeGitDataPort()
    api_budget = GitHubGetRequestBudget(
        limit=64,
        purpose="exact commit adapter capability regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=128,
        purpose="exact commit adapter capability regression",
        parent=api_budget,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="budgeted Catalogue transitions require an exact linked API/Tree pair and read_file_streaming_with_budget",
    ):
        trust_module._read_exact_commit_file(
            port,
            "5" * 40,
            "memory/v1/events/example.json",
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.read_order == []
    assert api_budget.used == 0
    assert tree_budget.used == 0


def test_catalogue_path_copy_treats_budget_capable_adapter_as_network_backed() -> None:
    class BudgetCapableFixturePort(FakeGitDataPort):
        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget,
            request_budget,
        ) -> bytes | None:
            raise AssertionError("budget-capable adapter must not be called without budgets")

    port = BudgetCapableFixturePort()
    with pytest.raises(
        CatalogueTrustError,
        match="network-backed Catalogue transitions require shared API and Tree GET budgets",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha="6" * 40,
            child_commit_sha="7" * 40,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest_number(8),
        )

    assert port.read_order == []


def test_catalogue_path_copy_rejects_branch_budget_capability_without_file_budget_reader() -> None:
    class BranchBudgetOnlyPort(FakeGitDataPort):
        def branch_head_with_budget(self, branch: str, *, request_budget):
            raise AssertionError("branch-budget-only adapter must fail before branch reads")

    port = BranchBudgetOnlyPort()
    with pytest.raises(
        CatalogueTrustError,
        match="network-backed Catalogue transitions require shared API and Tree GET budgets",
    ):
        verify_catalogue_pair_path_copy(
            port,
            family="knowledge_records",
            parent_commit_sha="8" * 40,
            child_commit_sha="9" * 40,
            parent_root_bytes=b"{}",
            child_root_bytes=b"{}",
            inserted_digest=digest_number(10),
        )
    assert port.read_order == []


def test_gh_attestation_verifier_rejects_signer_workflow_path_prefix_collision():
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "synthetic-envelope"},
    }
    output = [{
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "subjectAlternativeName": (
                    f"https://github.com/{policy.signer_workflow.split('@', 1)[0]}-attacker.yml@refs/heads/main"
                ),
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    with pytest.raises(
        CatalogueTrustError,
        match="one unambiguous exact subject",
    ):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process, []),
            token="synthetic-github-token",
        ).verify(
            None,
            subject_bytes=subject.current_bytes,
            policy=policy,
        )


def test_gh_attestation_verifier_rejects_online_lookup_at_result_ceiling():
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "synthetic-envelope"},
    }
    exact = {
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }
    output = [exact] + [{} for _ in range(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS - 1)]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    with pytest.raises(
        CatalogueTrustError,
        match="reached its bounded result ceiling",
    ):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process, []),
            token="synthetic-github-token",
        ).verify(
            None,
            subject_bytes=subject.current_bytes,
            policy=policy,
        )


def test_successor_rejects_catalogue_timestamp_not_bound_to_appended_event():
    verifier = FakeAttestationVerifier()
    port = FakeGitDataPort()
    parent_sha = "3" * 40
    child_sha = "4" * 40
    parent_root = seed_pair(
        port,
        parent_sha,
        [digest_number(index) for index in range(1, 17)],
        leaf_capacity=2,
        fanout=3,
    )
    parent_subject = make_subject(
        parent_sha,
        selected_root=parent_root,
        selected_count=16,
    )
    store_catalogue_subject(port, parent_subject, {"knowledge_records": parent_root})
    policy, parent_bundle, _parent_attestation, _predicate = make_bootstrap(
        parent_subject,
        verifier,
        port=port,
    )

    child_root, _changed = append_pair(
        port,
        parent_sha,
        child_sha,
        parent_root,
        digest_number(999),
    )
    child_event_bytes, child_event_head = make_synthetic_event("synthetic-event-17")
    child_subject = make_subject(
        child_sha,
        selected_root=child_root,
        selected_count=17,
        generation=1,
        event_head=child_event_head,
        updated_at="2026-12-20T12:30:00Z",
    )
    store_catalogue_subject(
        port,
        child_subject,
        {"knowledge_records": child_root},
        event_record_bytes=child_event_bytes,
    )
    child_audit_profile, child_audit_report, child_historical_audit = make_audit_evidence(
        child_subject,
        port=port,
    )

    with pytest.raises(
        CatalogueTrustError,
        match="does not match its EventLedger event timestamp",
    ):
        build_successor_predicate(
            parent_bundle,
            parent_subject,
            child_subject,
            port=port,
            family="knowledge_records",
            parent_commit_sha=parent_sha,
            child_commit_sha=child_sha,
            parent_root_bytes=parent_root,
            child_root_bytes=child_root,
            inserted_digest=digest_number(999),
            audit_profile=child_audit_profile,
            audit_report=child_audit_report,
            historical_index_result=child_historical_audit,
            policy=policy,
            verifier=verifier,
        )


def test_trusted_signer_policy_requires_an_exact_branch_ref() -> None:
    profile, _report, _historical = make_audit_evidence(
        make_subject("7" * 40)
    )
    with pytest.raises(
        CatalogueTrustError,
        match="must pin an exact repository workflow path and refs/heads/main",
    ):
        TrustedSignerPolicy(
            repository="yeatu/obsidianGP",
            repository_id="1366399016",
            repository_owner_id="80479754",
            signer_workflow=(
                "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml"
            ),
            signer_digest="a" * 40,
            predicate_type=PREDICATE_TYPE,
            audit_profile_sha256=profile.sha256,
        )


def test_gh_attestation_verifier_rejects_signer_workflow_ref_prefix_collision() -> None:
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "synthetic-envelope"},
    }
    attestation_bundle_bytes = canonical_json_bytes(attestation_bundle)
    output = [{
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "subjectAlternativeName": (
                    "https://github.com/"
                    + policy.signer_workflow.rsplit("@", 1)[0]
                    + "@refs/heads/main-branch-attacker"
                ),
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    with pytest.raises(CatalogueTrustError, match="one unambiguous exact subject"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process, [])
        ).verify(
            attestation_bundle_bytes,
            subject_bytes=subject.current_bytes,
            policy=policy,
        )


def test_gh_attestation_verifier_rejects_wrong_signer_workflow_ref() -> None:
    subject = make_subject("7" * 40)
    profile, _report, _historical = make_audit_evidence(subject)
    policy = make_policy(profile.sha256)
    attestation_bundle = {
        "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.1",
        "verificationMaterial": {"synthetic": True},
        "dsseEnvelope": {"payload": "synthetic-envelope"},
    }
    attestation_bundle_bytes = canonical_json_bytes(attestation_bundle)
    output = [{
        "attestation": attestation_bundle,
        "verificationResult": {
            "statement": {
                "subject": [{
                    "name": "current.json",
                    "digest": {"sha256": subject.subject_sha256},
                }],
                "predicateType": policy.predicate_type,
                "predicate": {"synthetic": True},
            },
            "signature": {"certificate": {
                "subjectAlternativeName": (
                    "https://github.com/"
                    + policy.signer_workflow.rsplit("@", 1)[0]
                    + "@refs/heads/release"
                ),
                "sourceRepositoryIdentifier": policy.repository_id,
                "sourceRepositoryOwnerIdentifier": policy.repository_owner_id,
            }},
            "verifiedTimestamps": [{"kind": "rekor"}],
        },
    }]
    process = _FakeVerifierProcess(json.dumps(output).encode("utf-8"))

    with pytest.raises(CatalogueTrustError, match="one unambiguous exact subject"):
        GhAttestationVerifier(
            popen_factory=_fake_verifier_factory(process, [])
        ).verify(
            attestation_bundle_bytes,
            subject_bytes=subject.current_bytes,
            policy=policy,
        )



@pytest.mark.parametrize(
    "workflow_path",
    [
        "yeatu/obsidianGP/scripts/sfra-catalogue-audit.yml@refs/heads/main",
        "yeatu/obsidianGP/.github/workflows/../sfra-catalogue-audit.yml@refs/heads/main",
        "yeatu/obsidianGP/.github/workflows//sfra-catalogue-audit.yml@refs/heads/main",
        "yeatu/obsidianGP/.github/workflows/" + chr(127) + "audit.yml@refs/heads/main",
        "yeatu/obsidianGP/.github/workflows/sfra" + chr(92) + "audit.yml@refs/heads/main",
        "yeatu/obsidianGP/.github/workflows/sfra" + chr(160) + "audit.yml@refs/heads/main",
    ],
)
def test_trusted_signer_policy_rejects_noncanonical_workflow_paths(
    workflow_path: str,
) -> None:
    profile, _report, _historical = make_audit_evidence(
        make_subject("7" * 40)
    )
    with pytest.raises(
        CatalogueTrustError,
        match="must pin an exact repository workflow path and refs/heads/main",
    ):
        TrustedSignerPolicy(
            repository="yeatu/obsidianGP",
            repository_id="1366399016",
            repository_owner_id="80479754",
            signer_workflow=workflow_path,
            signer_digest="a" * 40,
            predicate_type=PREDICATE_TYPE,
            audit_profile_sha256=profile.sha256,
        )


