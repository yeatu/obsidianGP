"""Versioned, bounded sidecar indexes for candidate facet-assignment lineage.

This module is deliberately independent of MemoryStore and the EventLedger writer.
It provides four immutable mapping roots plus content-addressed per-event reference
objects. Callers must publish the updated sidecar HEAD, roots, references and the
ordinary EventLedger update in one expected-head Git commit.

The live v1 Store/Auditor contract remains authoritative. No migration is performed.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .canonical import canonical_json_bytes, content_digest
from .facet_engine import FacetValidationError, assignment_validity_intervals_overlap
from .catalogue_index import (
    CatalogueIndexReadPort,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    NodeRef,
    PersistentBPlusTree,
    SHA256_REF_RE,
)

FACET_ASSIGNMENT_LINEAGE_FORMAT_V1 = "sfra.memory.facet-assignment-lineage-index.v1"
FACET_ASSIGNMENT_LINEAGE_FORMAT = "sfra.memory.facet-assignment-lineage-index.v2"
FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT_V1 = "sfra.memory.facet-assignment-lineage-head.v1"
FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT = "sfra.memory.facet-assignment-lineage-head.v2"
FACET_ASSIGNMENT_LINEAGE_REF_FORMAT = "sfra.memory.facet-assignment-lineage-ref.v1"

FACET_ASSIGNMENT_LINEAGE_HEAD_PATH = (
    "memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json"
)
FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX = (
    "memory/v1/ledger/facet-assignment-lineage/v1/index-nodes/sha256/"
)
FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX = (
    "memory/v1/ledger/facet-assignment-lineage/v1/index-roots/sha256/"
)
FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX = (
    "memory/v1/ledger/facet-assignment-lineage/v1/assignment-refs/sha256/"
)

_SEQUENCE_DOMAIN = b"sfra.memory.facet-assignment-sequence.v1\x00"
_ASSIGNMENT_ID_DOMAIN = b"sfra.memory.facet-assignment-id.v1\x00"
_PREDECESSOR_ID_DOMAIN = b"sfra.memory.facet-assignment-predecessor-id.v1\x00"
_CARDINALITY_GROUP_DOMAIN = b"sfra.memory.facet-assignment-cardinality-group.v1\x00"

_SEQUENCE_KEY_ALGORITHM = "sha256(domain-separated-assignment-event-sequence-v1)"
_ASSIGNMENT_ID_KEY_ALGORITHM = "sha256(domain-separated-assignment-id-v1)"
_PREDECESSOR_KEY_ALGORITHM = "sha256(domain-separated-assignment-predecessor-id-v1)"
_CARDINALITY_GROUP_KEY_ALGORITHM = (
    "sha256(domain-separated-target-type-target-id-facet-id-v1)"
)
_REFERENCE_PATH_ALGORITHM = "sha256-content-addressed-lineage-reference-v1"
FACET_ASSIGNMENT_LINEAGE_SUCCESSOR_KEY_ALGORITHM = _PREDECESSOR_KEY_ALGORITHM

_ACTIVE_CARDINALITY_STATES = frozenset({"proposed", "confirmed", "disputed"})
_REVIEWED_STATES = frozenset({"confirmed", "rejected", "disputed"})


class FacetAssignmentLineageError(ValueError):
    """A facet-assignment lineage mapping or descriptor invariant failed."""


class FacetAssignmentLineageConflict(FacetAssignmentLineageError):
    """An immutable assignment identity or predecessor edge conflicts."""


@dataclass(frozen=True, slots=True)
class FacetAssignmentLineageReference:
    """Small immutable pointer from an assignment event to its payload object."""

    sequence: int
    event_sha256: str
    assignment_sha256: str

    def to_bytes(self) -> bytes:
        _require_positive_sequence(self.sequence)
        _require_sha256(self.event_sha256, "event digest")
        _require_sha256(self.assignment_sha256, "assignment digest")
        return canonical_json_bytes(
            {
                "assignment_sha256": self.assignment_sha256,
                "event_sha256": self.event_sha256,
                "format": FACET_ASSIGNMENT_LINEAGE_REF_FORMAT,
                "schema_version": 1,
                "sequence": self.sequence,
            }
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> "FacetAssignmentLineageReference":
        value = _strict_json_object(raw, "facet-assignment lineage reference")
        if set(value) != {
            "assignment_sha256",
            "event_sha256",
            "format",
            "schema_version",
            "sequence",
        }:
            raise FacetAssignmentLineageError(
                "facet-assignment lineage reference has unexpected fields"
            )
        if (
            value.get("format") != FACET_ASSIGNMENT_LINEAGE_REF_FORMAT
            or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1
        ):
            raise FacetAssignmentLineageError(
                "facet-assignment lineage reference format is unsupported"
            )
        sequence = value.get("sequence")
        _require_positive_sequence(sequence)
        event_sha = value.get("event_sha256")
        assignment_sha = value.get("assignment_sha256")
        _require_sha256(event_sha, "event digest")
        _require_sha256(assignment_sha, "assignment digest")
        return cls(sequence, event_sha, assignment_sha)


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise FacetAssignmentLineageError(
            f"{label} is not valid unambiguous UTF-8 JSON or exceeds parser bounds"
        ) from None
    if not isinstance(value, dict):
        raise FacetAssignmentLineageError(f"{label} is not a canonical JSON object")
    try:
        canonical = canonical_json_bytes(value)
    except (RecursionError, TypeError, ValueError):
        raise FacetAssignmentLineageError(
            f"{label} exceeds canonical JSON serialization bounds"
        ) from None
    if canonical != raw:
        raise FacetAssignmentLineageError(f"{label} is not a canonical JSON object")
    return value


def _require_sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SHA256_REF_RE.fullmatch(value):
        raise FacetAssignmentLineageError(f"{label} must be a full sha256:<64-hex> reference")
    return value


def _require_positive_sequence(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise FacetAssignmentLineageError("assignment event sequence must be a positive integer")
    return value


def _require_nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise FacetAssignmentLineageError(f"{label} must be a non-empty string")
    return value


def _sharded_path(prefix: str, digest: str) -> str:
    _require_sha256(digest, "content identity")
    hex_digest = digest.split(":", 1)[1]
    return prefix + hex_digest[:2] + "/" + hex_digest[2:] + ".json"


def facet_assignment_lineage_node_path(digest: str) -> str:
    return _sharded_path(FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX, digest)


def facet_assignment_lineage_root_path(digest: str) -> str:
    return _sharded_path(FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX, digest)


def facet_assignment_lineage_reference_path(digest: str) -> str:
    return _sharded_path(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX, digest)


def facet_assignment_sequence_key(sequence: int) -> str:
    _require_positive_sequence(sequence)
    return content_digest(_SEQUENCE_DOMAIN + str(sequence).encode("ascii"))


def facet_assignment_id_key(assignment_id: str) -> str:
    _require_sha256(assignment_id, "assignment ID")
    return content_digest(_ASSIGNMENT_ID_DOMAIN + assignment_id.encode("ascii"))


def facet_assignment_predecessor_key(predecessor_id: str) -> str:
    _require_sha256(predecessor_id, "predecessor assignment ID")
    return content_digest(_PREDECESSOR_ID_DOMAIN + predecessor_id.encode("ascii"))


def facet_assignment_cardinality_group_key(
    target_type: str,
    target_id: str,
    facet_id: str,
) -> str:
    group = [
        _require_nonempty_string(target_type, "target type"),
        _require_nonempty_string(target_id, "target ID"),
        _require_nonempty_string(facet_id, "facet ID"),
    ]
    return content_digest(_CARDINALITY_GROUP_DOMAIN + canonical_json_bytes(group))


def cardinality_group_key_for_assignment(
    assignment: Mapping[str, Any],
    *,
    cardinality_one: bool,
) -> str | None:
    """Return the v1 target+facet group for every cardinality-one lineage event."""
    if type(cardinality_one) is not bool:
        raise FacetAssignmentLineageError("cardinality-one flag must be boolean")
    if not cardinality_one or assignment.get("state") not in {
        "proposed", "confirmed", "rejected", "disputed", "superseded",
    }:
        return None
    target = assignment.get("target")
    if not isinstance(target, Mapping):
        raise FacetAssignmentLineageError("facet assignment target must be an object")
    return facet_assignment_cardinality_group_key(
        target.get("target_type"),
        target.get("target_id"),
        assignment.get("facet_id"),
    )


def _mapping_node_ref(value: Any, label: str, total: int) -> NodeRef:
    if not isinstance(value, dict) or set(value) != {"count", "max", "min", "sha256"}:
        raise FacetAssignmentLineageError(f"{label} root descriptor is malformed")
    ref = NodeRef(value.get("sha256"), value.get("min"), value.get("max"), value.get("count"))
    if (
        not isinstance(ref.sha256, str)
        or not SHA256_REF_RE.fullmatch(ref.sha256)
        or type(ref.count) is not int
        or ref.count != total
    ):
        raise FacetAssignmentLineageError(f"{label} root count or identity is invalid")
    if total:
        if (
            not isinstance(ref.minimum, str)
            or not isinstance(ref.maximum, str)
            or not SHA256_REF_RE.fullmatch(ref.minimum)
            or not SHA256_REF_RE.fullmatch(ref.maximum)
            or ref.minimum > ref.maximum
        ):
            raise FacetAssignmentLineageError(f"{label} root key range is invalid")
    elif (ref.minimum, ref.maximum) != ("", ""):
        raise FacetAssignmentLineageError(f"{label} empty root range is invalid")
    return ref


class FacetAssignmentLineageIndex:
    """Atomic draft append over four bounded assignment-lineage mapping roots."""

    def __init__(
        self,
        assignment_sequences: PersistentBPlusTree,
        assignment_ids: PersistentBPlusTree,
        reviewed_successors: PersistentBPlusTree,
        cardinality_groups: PersistentBPlusTree,
        *,
        commit_sha: str | None = None,
        root_sha: str | None = None,
        last_assignment_event_sequence: int | None = None,
        new_references: Mapping[str, bytes] | None = None,
        review_decision_count: int | None = None,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
        network_backed: bool = False,
    ) -> None:
        trees = (
            assignment_sequences,
            assignment_ids,
            reviewed_successors,
            cardinality_groups,
        )
        if any(tree.kind != "mapping" for tree in trees):
            raise FacetAssignmentLineageError("all four lineage roots must be mapping B+ trees")
        bounds = {(tree.leaf_capacity, tree.fanout) for tree in trees}
        if len(bounds) != 1:
            raise FacetAssignmentLineageError("lineage roots must use identical node bounds")
        sequence_count = assignment_sequences.root.count
        if not (
            sequence_count >= assignment_ids.root.count
            and sequence_count >= reviewed_successors.root.count
            and sequence_count >= cardinality_groups.root.count
        ):
            raise FacetAssignmentLineageError("lineage mapping counts are inconsistent")
        if sequence_count == 0:
            if last_assignment_event_sequence is not None:
                raise FacetAssignmentLineageError("empty lineage sequence index has a non-empty tail")
        elif (
            type(last_assignment_event_sequence) is not int
            or last_assignment_event_sequence < sequence_count
        ):
            raise FacetAssignmentLineageError("lineage last sequence is inconsistent with its event count")
        if commit_sha is not None and (
            not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha)
        ):
            raise FacetAssignmentLineageError("lineage memory commit SHA is invalid")
        if root_sha is not None:
            _require_sha256(root_sha, "lineage root digest")
        self.assignment_sequences = assignment_sequences
        self.assignment_ids = assignment_ids
        self.reviewed_successors = reviewed_successors
        self.cardinality_groups = cardinality_groups
        self.commit_sha = commit_sha
        self.root_sha = root_sha
        self.last_assignment_event_sequence = last_assignment_event_sequence
        if review_decision_count is None:
            review_decision_count = reviewed_successors.root.count
        if (
            type(review_decision_count) is not int
            or review_decision_count < 0
            or review_decision_count > reviewed_successors.root.count
        ):
            raise FacetAssignmentLineageError(
                "lineage review-decision count is inconsistent with successor edges"
            )
        self._review_decision_count = review_decision_count
        self._new_references = dict(new_references or {})
        if type(network_backed) is not bool:
            raise FacetAssignmentLineageError("network-backed lineage reader marker is invalid")
        self._tree_get_budget = tree_get_budget
        self._request_budget = request_budget
        self._network_backed = network_backed

    @classmethod
    def create_empty(
        cls,
        *,
        leaf_capacity: int = 256,
        fanout: int = 128,
        commit_sha: str | None = None,
    ) -> "FacetAssignmentLineageIndex":
        trees = [
            PersistentBPlusTree("mapping", leaf_capacity=leaf_capacity, fanout=fanout)
            for _ in range(4)
        ]
        return cls(*trees, commit_sha=commit_sha)

    @classmethod
    def from_root_descriptor(
        cls,
        port: CatalogueIndexReadPort,
        commit_sha: str,
        root_bytes: bytes,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
        network_backed: bool = False,
    ) -> "FacetAssignmentLineageIndex":
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise FacetAssignmentLineageError("lineage memory commit SHA is invalid")
        from .github_gitdata import (
            GitHubGetRequestBudget,
            GitHubGitDataPort,
            GitTreeRequestBudget,
        )

        if type(network_backed) is not bool:
            raise FacetAssignmentLineageError("network-backed lineage reader marker is invalid")
        network_backed = (
            network_backed
            or isinstance(port, GitHubGitDataPort)
            or getattr(port, "network_backed", False) is True
            or getattr(port, "is_network_backed", False) is True
        )
        if tree_get_budget is not None and not isinstance(tree_get_budget, GitTreeRequestBudget):
            raise FacetAssignmentLineageError("lineage reader Tree GET budget is invalid")
        if request_budget is not None:
            if not isinstance(request_budget, GitHubGetRequestBudget) or tree_get_budget is None:
                raise FacetAssignmentLineageError(
                    "lineage reader GitHub GET budget requires a valid Tree GET budget"
                )
            ancestor = tree_get_budget.parent
            while ancestor is not None and ancestor is not request_budget:
                ancestor = ancestor.parent
            if ancestor is None:
                raise FacetAssignmentLineageError(
                    "lineage Tree and GitHub GET budgets must share the same parent chain"
                )
        if network_backed and (
            tree_get_budget is None
            or request_budget is None
            or not callable(getattr(port, "read_file_streaming_with_budget", None))
        ):
            raise FacetAssignmentLineageError(
                "network-backed facet-assignment lineage requires an invocation Tree GET budget "
                "and aggregate GitHub API GET budget plus read_file_streaming_with_budget()"
            )
        if not isinstance(root_bytes, bytes) or not root_bytes or len(root_bytes) > MAX_BLOB_BYTES:
            raise FacetAssignmentLineageError("lineage root is empty or oversized")
        root = _strict_json_object(root_bytes, "facet-assignment lineage root")
        root_format = root.get("format")
        if (
            root_format == FACET_ASSIGNMENT_LINEAGE_FORMAT_V1
            and type(root.get("schema_version")) is int
            and root["schema_version"] == 1
        ):
            required = {
                "assignment_event_count",
                "last_assignment_event_sequence",
                "assignment_event_sequence_key",
                "assignment_event_sequence_root",
                "assignment_id_count",
                "assignment_id_key",
                "assignment_id_root",
                "cardinality_group_count",
                "cardinality_group_key",
                "cardinality_group_root",
                "fanout",
                "format",
                "leaf_capacity",
                "reference_path",
                "reviewed_successor_count",
                "reviewed_successor_key",
                "reviewed_successor_root",
                "schema_version",
            }
            if (
                set(root) != required
                or root.get("assignment_event_sequence_key") != _SEQUENCE_KEY_ALGORITHM
                or root.get("assignment_id_key") != _ASSIGNMENT_ID_KEY_ALGORITHM
                or root.get("reviewed_successor_key") != _PREDECESSOR_KEY_ALGORITHM
                or root.get("cardinality_group_key") != _CARDINALITY_GROUP_KEY_ALGORITHM
                or root.get("reference_path") != _REFERENCE_PATH_ALGORITHM
            ):
                raise FacetAssignmentLineageError(
                    "legacy v1 facet-assignment lineage root descriptor is malformed"
                )
            successor_count = root["reviewed_successor_count"]
            review_decision_count = successor_count
            successor_root = root["reviewed_successor_root"]
        elif (
            root_format == FACET_ASSIGNMENT_LINEAGE_FORMAT
            and type(root.get("schema_version")) is int
            and root["schema_version"] == 2
        ):
            required = {
                "assignment_event_count",
                "last_assignment_event_sequence",
                "assignment_event_sequence_key",
                "assignment_event_sequence_root",
                "assignment_id_count",
                "assignment_id_key",
                "assignment_id_root",
                "cardinality_group_count",
                "cardinality_group_key",
                "cardinality_group_root",
                "fanout",
                "format",
                "leaf_capacity",
                "reference_path",
                "review_decision_count",
                "successor_edge_count",
                "successor_edge_key",
                "successor_edge_root",
                "schema_version",
            }
            if (
                set(root) != required
                or root.get("assignment_event_sequence_key") != _SEQUENCE_KEY_ALGORITHM
                or root.get("assignment_id_key") != _ASSIGNMENT_ID_KEY_ALGORITHM
                or root.get("successor_edge_key") != _PREDECESSOR_KEY_ALGORITHM
                or root.get("cardinality_group_key") != _CARDINALITY_GROUP_KEY_ALGORITHM
                or root.get("reference_path") != _REFERENCE_PATH_ALGORITHM
            ):
                raise FacetAssignmentLineageError(
                    "v2 facet-assignment lineage root descriptor is malformed"
                )
            successor_count = root["successor_edge_count"]
            review_decision_count = root["review_decision_count"]
            successor_root = root["successor_edge_root"]
        else:
            raise FacetAssignmentLineageError(
                "facet-assignment lineage root format or schema version is unsupported"
            )

        count_fields = (
            "assignment_event_count",
            "assignment_id_count",
            "cardinality_group_count",
        )
        for field in count_fields:
            if type(root.get(field)) is not int or root[field] < 0:
                raise FacetAssignmentLineageError(f"lineage root {field} is invalid")
        if (
            type(successor_count) is not int
            or successor_count < 0
            or type(review_decision_count) is not int
            or review_decision_count < 0
            or review_decision_count > successor_count
        ):
            raise FacetAssignmentLineageError(
                "lineage successor and review-decision counts are invalid"
            )
        event_count = root["assignment_event_count"]
        id_count = root["assignment_id_count"]
        group_count = root["cardinality_group_count"]
        if max(id_count, successor_count, group_count) > event_count:
            raise FacetAssignmentLineageError("lineage root counts exceed assignment event count")
        last_sequence = root.get("last_assignment_event_sequence")
        if event_count == 0:
            if last_sequence is not None:
                raise FacetAssignmentLineageError("empty lineage root has a non-empty sequence tail")
        elif type(last_sequence) is not int or last_sequence < event_count:
            raise FacetAssignmentLineageError("lineage root last sequence is inconsistent with its event count")
        leaf_capacity = root.get("leaf_capacity")
        fanout = root.get("fanout")
        if type(leaf_capacity) is not int or leaf_capacity < 2 or type(fanout) is not int or fanout < 2:
            raise FacetAssignmentLineageError("lineage root node bounds are invalid")

        refs = (
            _mapping_node_ref(root["assignment_event_sequence_root"], "assignment sequence", event_count),
            _mapping_node_ref(root["assignment_id_root"], "assignment ID", id_count),
            _mapping_node_ref(successor_root, "successor edge", successor_count),
            _mapping_node_ref(root["cardinality_group_root"], "cardinality group", group_count),
        )
        trees = [
            PersistentBPlusTree.from_persisted_root(
                "mapping",
                node_ref,
                leaf_capacity=leaf_capacity,
                fanout=fanout,
                port=port,
                commit_sha=commit_sha,
                node_path_prefix=FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
                node_path_sharded=True,
                read_path_streaming=True,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            for node_ref in refs
        ]
        return cls(
            *trees,
            commit_sha=commit_sha,
            root_sha=content_digest(root_bytes),
            last_assignment_event_sequence=last_sequence,
            review_decision_count=review_decision_count,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            network_backed=network_backed,
        )

    @property
    def assignment_event_count(self) -> int:
        return self.assignment_sequences.root.count

    @property
    def assignment_id_count(self) -> int:
        return self.assignment_ids.root.count

    @property
    def successor_edge_count(self) -> int:
        """Return all explicit predecessor-to-successor lineage edges."""
        return self.reviewed_successors.root.count

    @property
    def reviewed_successor_count(self) -> int:
        """Return owner review decisions, excluding proposal continuations."""
        return self._review_decision_count

    @property
    def cardinality_group_count(self) -> int:
        return self.cardinality_groups.root.count

    @property
    def created_nodes(self) -> dict[str, bytes]:
        """Return only newly created nodes reachable from the four current roots."""
        result: dict[str, bytes] = {}
        for tree in (
            self.assignment_sequences,
            self.assignment_ids,
            self.reviewed_successors,
            self.cardinality_groups,
        ):
            pending = [tree.root.sha256]
            reachable_created: set[str] = set()
            while pending:
                sha = pending.pop()
                raw = tree.created_nodes.get(sha)
                if raw is None or sha in reachable_created:
                    continue
                reachable_created.add(sha)
                node = _strict_json_object(raw, "new facet-assignment lineage node")
                if node.get("leaf") is False:
                    children = node.get("children")
                    if not isinstance(children, list):
                        raise FacetAssignmentLineageError("new lineage index node children are invalid")
                    pending.extend(item["sha256"] for item in children)
            for sha in reachable_created:
                result[sha] = tree.created_nodes[sha]
        return result

    @property
    def reference_blobs(self) -> dict[str, bytes]:
        """Return newly created content-addressed event reference blobs."""
        return {
            facet_assignment_lineage_reference_path(digest): raw
            for digest, raw in self._new_references.items()
        }

    def _read_reference(self, digest: str) -> FacetAssignmentLineageReference:
        _require_sha256(digest, "lineage reference digest")
        raw = self._new_references.get(digest)
        if raw is None:
            if self.commit_sha is None:
                raise FacetAssignmentLineageError(
                    "lineage reference is not in the draft and no exact-commit reader is available"
                )
            path = facet_assignment_lineage_reference_path(digest)
            port = self.assignment_sequences._read_port
            if port is None:
                raise FacetAssignmentLineageError("lineage reference reader is unavailable")
            budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
            if self._tree_get_budget is not None:
                if not callable(budgeted_reader):
                    raise FacetAssignmentLineageError(
                        "budgeted facet-assignment reference reads require "
                        "read_file_streaming_with_budget()"
                    )
                try:
                    raw = budgeted_reader(
                        self.commit_sha,
                        path,
                        tree_get_budget=self._tree_get_budget,
                        **(
                            {"request_budget": self._request_budget}
                            if self._request_budget is not None
                            else {}
                        ),
                    )
                except Exception as exc:
                    raise FacetAssignmentLineageError(
                        "budgeted facet-assignment reference read failed"
                    ) from exc
            elif self._network_backed:
                raise FacetAssignmentLineageError(
                    "network-backed facet-assignment reference reads require "
                    "the invocation Tree GET budget"
                )
            else:
                streaming_reader = getattr(port, "read_file_streaming", None)
                raw = (
                    streaming_reader(self.commit_sha, path)
                    if callable(streaming_reader)
                    else port.read_file(self.commit_sha, path)
                )
        if raw is None or len(raw) > MAX_BLOB_BYTES or content_digest(raw) != digest:
            raise FacetAssignmentLineageError("lineage reference object is missing or corrupt")
        return FacetAssignmentLineageReference.from_bytes(raw)

    @staticmethod
    def _replacement_root(
        tree: PersistentBPlusTree,
        key: str,
        value: str,
    ) -> NodeRef:
        replacements = tree._insert(tree.root, key, value)
        return replacements[0] if len(replacements) == 1 else tree._store_internal(replacements)

    @staticmethod
    def _replacement_value_root(
        tree: PersistentBPlusTree,
        key: str,
        value: str,
    ) -> NodeRef:
        return tree._replace(tree.root, key, value)

    def append_assignment_event(
        self,
        *,
        sequence: int,
        event_sha256: str,
        assignment_sha256: str,
        assignment_id: str,
        predecessor_assignment_id: str | None = None,
        cardinality_group_key: str | None = None,
        review_decision: bool = True,
    ) -> bool:
        """Index one new assignment event; return False only for an exact sequence replay.

        The caller must already have validated the assignment against the exact
        taxonomy at this event sequence, including review provenance and any
        cardinality-one value comparison. This method enforces immutable index
        identity and the single-successor edge.
        """
        _require_positive_sequence(sequence)
        _require_sha256(event_sha256, "event digest")
        _require_sha256(assignment_sha256, "assignment digest")
        _require_sha256(assignment_id, "assignment ID")
        if predecessor_assignment_id is not None:
            _require_sha256(predecessor_assignment_id, "predecessor assignment ID")
        if cardinality_group_key is not None:
            _require_sha256(cardinality_group_key, "cardinality group key")
        if type(review_decision) is not bool:
            raise FacetAssignmentLineageError("review-decision marker must be boolean")

        reference = FacetAssignmentLineageReference(
            sequence=sequence,
            event_sha256=event_sha256,
            assignment_sha256=assignment_sha256,
        )
        reference_bytes = reference.to_bytes()
        reference_sha = content_digest(reference_bytes)
        sequence_key = facet_assignment_sequence_key(sequence)
        assignment_key = facet_assignment_id_key(assignment_id)
        prior_sequence_ref = self.assignment_sequences.get(sequence_key)
        if prior_sequence_ref is not None:
            if self._read_reference(prior_sequence_ref) == reference:
                return False
            raise FacetAssignmentLineageConflict(
                "assignment event sequence is already bound to another immutable reference"
            )
        if (
            self.last_assignment_event_sequence is not None
            and sequence <= self.last_assignment_event_sequence
        ):
            raise FacetAssignmentLineageConflict(
                "assignment event sequences must be appended in strictly increasing order"
            )

        prior_assignment_ref = self.assignment_ids.get(assignment_key)
        if prior_assignment_ref is not None:
            prior_reference = self._read_reference(prior_assignment_ref)
            if prior_reference.assignment_sha256 != assignment_sha256:
                raise FacetAssignmentLineageConflict(
                    "assignment ID already belongs to a different immutable record"
                )
            if prior_reference.sequence >= sequence:
                raise FacetAssignmentLineageConflict(
                    "assignment ID lineage points to a non-prior event"
                )

        predecessor_key = (
            facet_assignment_predecessor_key(predecessor_assignment_id)
            if predecessor_assignment_id is not None
            else None
        )
        if predecessor_key is not None:
            if predecessor_assignment_id == assignment_id:
                raise FacetAssignmentLineageConflict(
                    "a reviewed assignment cannot supersede itself"
                )
            parent_reference_sha = self.assignment_ids.get(
                facet_assignment_id_key(predecessor_assignment_id)
            )
            if parent_reference_sha is None:
                raise FacetAssignmentLineageConflict(
                    "reviewed assignment predecessor is missing from the lineage index"
                )
            parent_reference = self._read_reference(parent_reference_sha)
            if parent_reference.sequence >= sequence:
                raise FacetAssignmentLineageConflict(
                    "reviewed assignment predecessor must occur at an earlier event sequence"
                )
            existing_successor_sha = self.reviewed_successors.get(predecessor_key)
            if prior_assignment_ref is not None:
                # Repeating an EventRecord for the same immutable successor
                # object is another reference, not a second transition edge.
                # Keep the edge pinned to the first event that introduced this
                # assignment ID, and never increment its review count again.
                if existing_successor_sha is not None:
                    existing_successor_reference = self._read_reference(
                        existing_successor_sha
                    )
                    if existing_successor_reference == prior_reference:
                        # A repeated EventRecord may reference the same immutable
                        # cardinality-one assignment. Reuse the first edge only
                        # while that exact assignment remains the current group
                        # representative; never create a second edge or move the
                        # representative to this later event sequence.
                        if (
                            cardinality_group_key is None
                            or self.cardinality_groups.get(cardinality_group_key)
                            != prior_assignment_ref
                        ):
                            raise FacetAssignmentLineageConflict(
                                "a proposed assignment can have only one reviewed successor"
                            )
                    else:
                        raise FacetAssignmentLineageConflict(
                            "duplicate assignment predecessor edge points to a different event"
                        )
                elif review_decision:
                    # Legacy v1 sidecars could omit proposal-continuation edges,
                    # but an owner-review edge was always indexed.
                    raise FacetAssignmentLineageConflict(
                        "duplicate reviewed assignment is missing its original predecessor edge"
                    )
                duplicate_predecessor_edge = True
            else:
                if existing_successor_sha is not None:
                    raise FacetAssignmentLineageConflict(
                        "a proposed assignment can have only one reviewed successor"
                    )
                duplicate_predecessor_edge = False

        if cardinality_group_key is not None:
            representative_sha = self.cardinality_groups.get(cardinality_group_key)
            if representative_sha is not None:
                representative = self._read_reference(representative_sha)
                if representative.sequence >= sequence:
                    raise FacetAssignmentLineageConflict(
                        "cardinality representative must occur at an earlier event sequence"
                    )

        trees = (
            self.assignment_sequences,
            self.assignment_ids,
            self.reviewed_successors,
            self.cardinality_groups,
        )
        started: list[PersistentBPlusTree] = []
        new_roots: list[NodeRef] = []
        try:
            for tree in trees:
                tree._begin_transaction()
                started.append(tree)

            new_roots.append(
                self._replacement_root(
                    self.assignment_sequences,
                    sequence_key,
                    reference_sha,
                )
            )
            if prior_assignment_ref is None:
                new_roots.append(
                    self._replacement_root(
                        self.assignment_ids,
                        assignment_key,
                        reference_sha,
                    )
                )
            else:
                new_roots.append(self.assignment_ids.root)

            if predecessor_key is not None and not duplicate_predecessor_edge:
                new_roots.append(
                    self._replacement_root(
                        self.reviewed_successors,
                        predecessor_key,
                        reference_sha,
                    )
                )
            else:
                new_roots.append(self.reviewed_successors.root)

            if prior_assignment_ref is not None or cardinality_group_key is None:
                # Another EventRecord may reference an existing immutable
                # assignment object. It is not a transition and must not move
                # the cardinality root away from the latest successor leaf.
                new_roots.append(self.cardinality_groups.root)
            elif self.cardinality_groups.get(cardinality_group_key) is None:
                new_roots.append(
                    self._replacement_root(
                        self.cardinality_groups,
                        cardinality_group_key,
                        reference_sha,
                    )
                )
            else:
                # New writes keep the cardinality root at the current leaf.
                # Legacy sidecar-v1 roots that still point to the first record
                # are read compatibly and normalized by this first new append.
                new_roots.append(
                    self._replacement_value_root(
                        self.cardinality_groups,
                        cardinality_group_key,
                        reference_sha,
                    )
                )
        except Exception:
            for tree in reversed(started):
                tree._rollback_transaction()
            raise
        finally:
            for tree in reversed(started):
                tree._finish_transaction()

        (
            self.assignment_sequences.root,
            self.assignment_ids.root,
            self.reviewed_successors.root,
            self.cardinality_groups.root,
        ) = new_roots
        self._new_references[reference_sha] = reference_bytes
        self.last_assignment_event_sequence = sequence
        if (
            predecessor_key is not None
            and not duplicate_predecessor_edge
            and review_decision
        ):
            self._review_decision_count += 1
        return True

    def verify_assignment_event(
        self,
        *,
        sequence: int,
        event_sha256: str,
        assignment_sha256: str,
        assignment_id: str,
    ) -> FacetAssignmentLineageReference:
        """Resolve one event through sequence and logical-ID roots at the pinned commit."""
        _require_positive_sequence(sequence)
        _require_sha256(event_sha256, "event digest")
        _require_sha256(assignment_sha256, "assignment digest")
        _require_sha256(assignment_id, "assignment ID")
        reference_sha = self.assignment_sequences.get(facet_assignment_sequence_key(sequence))
        if reference_sha is None:
            raise FacetAssignmentLineageError(
                "facet-assignment event is missing from the sequence lineage index"
            )
        reference = self._read_reference(reference_sha)
        if (
            reference.sequence != sequence
            or reference.event_sha256 != event_sha256
            or reference.assignment_sha256 != assignment_sha256
        ):
            raise FacetAssignmentLineageError(
                "facet-assignment sequence lineage reference does not match its event"
            )
        first_assignment_ref = self.assignment_ids.get(facet_assignment_id_key(assignment_id))
        if first_assignment_ref is None:
            raise FacetAssignmentLineageError(
                "facet-assignment logical ID is missing from the lineage index"
            )
        first_assignment = self._read_reference(first_assignment_ref)
        if (
            first_assignment.assignment_sha256 != assignment_sha256
            or first_assignment.sequence > sequence
        ):
            raise FacetAssignmentLineageError(
                "facet-assignment logical ID points to a different or future record"
            )
        return reference

    def read_reference(self, reference_sha256: str) -> FacetAssignmentLineageReference:
        """Resolve one content-addressed reference at this draft or pinned commit."""
        return self._read_reference(reference_sha256)

    def get_assignment_reference(
        self,
        assignment_id: str,
    ) -> FacetAssignmentLineageReference | None:
        digest = self.assignment_ids.get(facet_assignment_id_key(assignment_id))
        return None if digest is None else self._read_reference(digest)

    def get_reviewed_successor_reference(
        self,
        predecessor_assignment_id: str,
    ) -> FacetAssignmentLineageReference | None:
        digest = self.reviewed_successors.get(
            facet_assignment_predecessor_key(predecessor_assignment_id)
        )
        return None if digest is None else self._read_reference(digest)

    def get_cardinality_representative(
        self,
        group_key: str,
    ) -> FacetAssignmentLineageReference | None:
        _require_sha256(group_key, "cardinality group key")
        digest = self.cardinality_groups.get(group_key)
        return None if digest is None else self._read_reference(digest)

    def iter_assignment_sequence_items(self) -> Iterator[tuple[str, str]]:
        return self.assignment_sequences.iter_items()

    def iter_assignment_id_items(self) -> Iterator[tuple[str, str]]:
        return self.assignment_ids.iter_items()

    def iter_reviewed_successor_items(self) -> Iterator[tuple[str, str]]:
        return self.reviewed_successors.iter_items()

    def iter_cardinality_group_items(self) -> Iterator[tuple[str, str]]:
        return self.cardinality_groups.iter_items()

    def root_descriptor(self) -> bytes:
        root = canonical_json_bytes(
            {
                "assignment_event_count": self.assignment_event_count,
                "last_assignment_event_sequence": self.last_assignment_event_sequence,
                "assignment_event_sequence_key": _SEQUENCE_KEY_ALGORITHM,
                "assignment_event_sequence_root": self.assignment_sequences.root.as_json(),
                "assignment_id_count": self.assignment_id_count,
                "assignment_id_key": _ASSIGNMENT_ID_KEY_ALGORITHM,
                "assignment_id_root": self.assignment_ids.root.as_json(),
                "cardinality_group_count": self.cardinality_group_count,
                "cardinality_group_key": _CARDINALITY_GROUP_KEY_ALGORITHM,
                "cardinality_group_root": self.cardinality_groups.root.as_json(),
                "fanout": self.assignment_sequences.fanout,
                "format": FACET_ASSIGNMENT_LINEAGE_FORMAT,
                "leaf_capacity": self.assignment_sequences.leaf_capacity,
                "reference_path": _REFERENCE_PATH_ALGORITHM,
                "review_decision_count": self.reviewed_successor_count,
                "successor_edge_count": self.successor_edge_count,
                "successor_edge_key": _PREDECESSOR_KEY_ALGORITHM,
                "successor_edge_root": self.reviewed_successors.root.as_json(),
                "schema_version": 2,
            }
        )
        if len(root) > MAX_BLOB_BYTES:
            raise FacetAssignmentLineageError(
                "facet-assignment lineage root descriptor exceeds the Git blob size limit"
            )
        return root



def build_facet_assignment_lineage_head(
    *,
    event_count: int,
    event_ledger_root_sha256: str,
    lineage_root_bytes: bytes,
) -> bytes:
    """Build the bounded sidecar HEAD anchored to one exact EventLedger v2 root."""
    if type(event_count) is not int or event_count < 0:
        raise FacetAssignmentLineageError("event ledger count is invalid")
    _require_sha256(event_ledger_root_sha256, "event-ledger root digest")
    if (
        not isinstance(lineage_root_bytes, bytes)
        or not lineage_root_bytes
        or len(lineage_root_bytes) > MAX_BLOB_BYTES
    ):
        raise FacetAssignmentLineageError("lineage root descriptor is empty or oversized")
    lineage_root = _strict_json_object(lineage_root_bytes, "facet-assignment lineage root")
    lineage_format = lineage_root.get("format")
    lineage_schema_version = lineage_root.get("schema_version")
    supported_root = (
        lineage_format == FACET_ASSIGNMENT_LINEAGE_FORMAT_V1
        and type(lineage_schema_version) is int
        and lineage_schema_version == 1
    ) or (
        lineage_format == FACET_ASSIGNMENT_LINEAGE_FORMAT
        and type(lineage_schema_version) is int
        and lineage_schema_version == 2
    )
    if (
        not supported_root
        or type(lineage_root.get("assignment_event_count")) is not int
        or lineage_root["assignment_event_count"] < 0
        or lineage_root["assignment_event_count"] > event_count
    ):
        raise FacetAssignmentLineageError("lineage root format or event count is invalid")
    last_sequence = lineage_root.get("last_assignment_event_sequence")
    assignment_count = lineage_root["assignment_event_count"]
    if (
        (assignment_count == 0 and last_sequence is not None)
        or (
            assignment_count > 0
            and (
                type(last_sequence) is not int
                or last_sequence < assignment_count
                or last_sequence > event_count
            )
        )
    ):
        raise FacetAssignmentLineageError("lineage root sequence tail is inconsistent with EventLedger")
    root_sha = content_digest(lineage_root_bytes)
    head = canonical_json_bytes(
        {
            "assignment_event_count": lineage_root.get("assignment_event_count"),
            "event_count": event_count,
            "event_ledger_root_sha256": event_ledger_root_sha256,
            "format": FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
            "lineage_root_path": facet_assignment_lineage_root_path(root_sha),
            "lineage_root_sha256": root_sha,
            "schema_version": 2,
        }
    )
    if len(head) > MAX_BLOB_BYTES:
        raise FacetAssignmentLineageError("lineage HEAD exceeds the Git blob size limit")
    return head


def validate_facet_assignment_lineage_head(
    raw: bytes,
    *,
    expected_event_count: int,
    expected_event_ledger_root_sha256: str,
) -> dict[str, Any]:
    """Validate that the sidecar HEAD is anchored to the exact EventLedger v2 snapshot."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BLOB_BYTES:
        raise FacetAssignmentLineageError("facet-assignment lineage HEAD is empty or oversized")
    head = _strict_json_object(raw, "facet-assignment lineage HEAD")
    required = {
        "assignment_event_count",
        "event_count",
        "event_ledger_root_sha256",
        "format",
        "lineage_root_path",
        "lineage_root_sha256",
        "schema_version",
    }
    if type(expected_event_count) is not int or expected_event_count < 0:
        raise FacetAssignmentLineageError("expected event-ledger count is invalid")
    _require_sha256(expected_event_ledger_root_sha256, "expected event-ledger root digest")
    if (
        set(head) != required
        or not (
            (
                head.get("format") == FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT_V1
                and type(head.get("schema_version")) is int
                and head["schema_version"] == 1
            )
            or (
                head.get("format") == FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT
                and type(head.get("schema_version")) is int
                and head["schema_version"] == 2
            )
        )
        or type(head.get("event_count")) is not int
        or head["event_count"] != expected_event_count
        or head.get("event_ledger_root_sha256") != expected_event_ledger_root_sha256
        or type(head.get("assignment_event_count")) is not int
        or head["assignment_event_count"] < 0
        or head["assignment_event_count"] > expected_event_count
    ):
        raise FacetAssignmentLineageError(
            "facet-assignment lineage HEAD does not match the exact EventLedger v2 snapshot"
        )
    root_sha = _require_sha256(head.get("lineage_root_sha256"), "lineage root digest")
    if head.get("lineage_root_path") != facet_assignment_lineage_root_path(root_sha):
        raise FacetAssignmentLineageError("facet-assignment lineage HEAD root path is not canonical")
    return head






def validate_facet_assignment_lineage_version_pair(
    head: Mapping[str, Any],
    root_bytes: bytes,
) -> dict[str, Any]:
    """Require the sidecar HEAD and root descriptors to use the same schema generation."""
    if not isinstance(head, Mapping):
        raise FacetAssignmentLineageError("facet-assignment lineage HEAD/root version pair is invalid")
    if not isinstance(root_bytes, bytes) or not root_bytes or len(root_bytes) > MAX_BLOB_BYTES:
        raise FacetAssignmentLineageError("facet-assignment lineage root is empty or oversized")

    root = _strict_json_object(root_bytes, "facet-assignment lineage root")
    head_format = head.get("format")
    head_version = head.get("schema_version")
    root_format = root.get("format")
    root_version = root.get("schema_version")

    supported_pairs = (
        (
            FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT_V1,
            1,
            FACET_ASSIGNMENT_LINEAGE_FORMAT_V1,
            1,
        ),
        (
            FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
            2,
            FACET_ASSIGNMENT_LINEAGE_FORMAT,
            2,
        ),
    )
    if not any(
        head_format == expected_head_format
        and type(head_version) is int
        and head_version == expected_head_version
        and root_format == expected_root_format
        and type(root_version) is int
        and root_version == expected_root_version
        for (
            expected_head_format,
            expected_head_version,
            expected_root_format,
            expected_root_version,
        ) in supported_pairs
    ):
        raise FacetAssignmentLineageError(
            "facet-assignment lineage HEAD and root schema versions do not match"
        )
    return root


def validate_cardinality_one_assignment(
    index: FacetAssignmentLineageIndex,
    assignment: Mapping[str, Any],
    *,
    cardinality_one: bool,
    load_assignment: Callable[[str], Mapping[str, Any]],
    prior_reference: FacetAssignmentLineageReference | None = None,
    use_prior_reference: bool = False,
    event_sequence: int | None = None,
    taxonomy_continuity_validated: bool = False,
) -> None:
    """Validate one cardinality-one transition with bounded point reads.

    Normal appends resolve the group's current leaf from the cardinality root.
    New writes keep that root at the latest transition; an older sidecar-v1
    root that still points to the first record is followed once and normalized
    by the next append.

    Streaming audits pass the immediately preceding event reference from a
    compact per-group state map. This keeps full replay linear in EventLedger
    events instead of rescanning every predecessor chain for every event.
    """
    group_key = cardinality_group_key_for_assignment(
        assignment,
        cardinality_one=cardinality_one,
    )
    if group_key is None:
        return
    if type(use_prior_reference) is not bool:
        raise FacetAssignmentLineageError("explicit prior-reference flag must be boolean")
    if type(taxonomy_continuity_validated) is not bool:
        raise FacetAssignmentLineageError("taxonomy-continuity validation flag must be boolean")
    if prior_reference is not None and not isinstance(
        prior_reference,
        FacetAssignmentLineageReference,
    ):
        raise FacetAssignmentLineageError("cardinality prior reference is invalid")
    if event_sequence is not None and (
        type(event_sequence) is not int or event_sequence < 1
    ):
        raise FacetAssignmentLineageError("cardinality event sequence is invalid")

    # A distinct EventRecord may repeat an earlier immutable assignment ID.
    # Such a duplicate is not a transition from the group's current leaf. The
    # sequence lets append and audit distinguish it from the original event
    # being processed at its own position in the stream.
    current_id = assignment.get("assignment_id")
    if event_sequence is not None and isinstance(current_id, str):
        existing_reference = index.get_assignment_reference(current_id)
        if existing_reference is not None:
            if existing_reference.sequence > event_sequence:
                raise FacetAssignmentLineageError(
                    "assignment ID lineage points to a future cardinality event"
                )
            if existing_reference.sequence < event_sequence:
                existing = load_assignment(existing_reference.assignment_sha256)
                if not isinstance(existing, Mapping):
                    raise FacetAssignmentLineageError(
                        "repeated assignment ID object is invalid"
                    )
                try:
                    exact_duplicate = (
                        canonical_json_bytes(existing)
                        == canonical_json_bytes(assignment)
                    )
                except (TypeError, ValueError, RecursionError) as exc:
                    raise FacetAssignmentLineageError(
                        "repeated assignment ID payload cannot be compared"
                    ) from exc
                if not exact_duplicate:
                    raise FacetAssignmentLineageConflict(
                        "repeated assignment ID does not preserve its immutable cardinality payload"
                    )
                return

    if use_prior_reference:
        reference = prior_reference
    else:
        reference = index.get_cardinality_representative(group_key)
        if reference is not None:
            # A newly written root points at the current leaf. A v1-compatible
            # legacy root may still point at the first event, so follow that
            # chain once. A middle node (both predecessor and successor) is
            # never a valid root anchor.
            root_assignment = load_assignment(reference.assignment_sha256)
            if not isinstance(root_assignment, Mapping):
                raise FacetAssignmentLineageError("cardinality root assignment is invalid")
            root_id = root_assignment.get("assignment_id")
            if not isinstance(root_id, str):
                raise FacetAssignmentLineageError("cardinality root assignment ID is invalid")
            root_predecessor = root_assignment.get("supersedes")
            root_successor = index.get_reviewed_successor_reference(root_id)
            if root_predecessor is not None and root_successor is not None:
                raise FacetAssignmentLineageError(
                    "cardinality root points to a middle assignment transition"
                )
            steps = 0
            while root_successor is not None:
                steps += 1
                if steps > 300_000:
                    raise FacetAssignmentLineageError(
                        "legacy cardinality root successor chain exceeds the bounded transition limit"
                    )
                if root_successor.sequence <= reference.sequence:
                    raise FacetAssignmentLineageError(
                        "cardinality successor sequence is not strictly increasing"
                    )
                reference = root_successor
                prior = load_assignment(reference.assignment_sha256)
                if not isinstance(prior, Mapping):
                    raise FacetAssignmentLineageError(
                        "cardinality successor assignment is invalid"
                    )
                prior_id = prior.get("assignment_id")
                if not isinstance(prior_id, str):
                    raise FacetAssignmentLineageError(
                        "cardinality successor assignment ID is invalid"
                    )
                root_successor = index.get_reviewed_successor_reference(prior_id)

    if reference is None:
        # The first member of a cardinality-one group must be a standalone
        # proposal. Reviewed/terminal records always require a predecessor.
        if assignment.get("state") != "proposed" or assignment.get("supersedes") is not None:
            raise FacetAssignmentLineageConflict(
                "first single-cardinality assignment must be an unlinked proposal"
            )
        return

    prior = load_assignment(reference.assignment_sha256)
    if not isinstance(prior, Mapping):
        raise FacetAssignmentLineageError("cardinality representative object is invalid")
    prior_id = prior.get("assignment_id")
    prior_state = prior.get("state")
    current_id = assignment.get("assignment_id")
    current_state = assignment.get("state")
    predecessor_id = assignment.get("supersedes")

    # Taxonomy revisions are independent assignment domains. A first proposal
    # under a strictly newer revision starts a fresh cardinality leaf without
    # an implicit cross-version predecessor edge. Existing assignment objects
    # and their EventRecord references remain immutable and auditable; callers
    # must validate the new taxonomy against the exact event-time snapshot.
    prior_taxonomy = prior.get("taxonomy")
    current_taxonomy = assignment.get("taxonomy")
    if prior_taxonomy != current_taxonomy:
        prior_taxonomy_id = (
            prior_taxonomy.get("taxonomy_id")
            if isinstance(prior_taxonomy, Mapping)
            else None
        )
        current_taxonomy_id = (
            current_taxonomy.get("taxonomy_id")
            if isinstance(current_taxonomy, Mapping)
            else None
        )
        prior_taxonomy_version = (
            prior_taxonomy.get("version")
            if isinstance(prior_taxonomy, Mapping)
            else None
        )
        current_taxonomy_version = (
            current_taxonomy.get("version")
            if isinstance(current_taxonomy, Mapping)
            else None
        )
        if taxonomy_continuity_validated:
            # The caller has independently verified the exact taxonomy
            # parent/review chain and assignment-semantic continuity. Keep
            # cardinality scoped to the same target/facet group, but require
            # the successor to continue the current representative explicitly.
            if predecessor_id != prior_id:
                raise FacetAssignmentLineageConflict(
                    "taxonomy-compatible assignment must link to the exact current group predecessor"
                )
        elif (
            prior_taxonomy_id == current_taxonomy_id
            and isinstance(prior_taxonomy_id, str)
            and type(prior_taxonomy_version) is int
            and type(current_taxonomy_version) is int
            and current_taxonomy_version > prior_taxonomy_version
            and current_state == "proposed"
            and predecessor_id is None
        ):
            return
        else:
            raise FacetAssignmentLineageConflict(
                "taxonomy-version changes require a new unlinked proposal in a newer revision"
            )

    # The sidecar permits the same immutable assignment object to be referenced
    # by more than one distinct EventRecord. Such an exact duplicate is not a
    # successor transition and must not invent a self-predecessor edge.
    if isinstance(current_id, str) and prior_id == current_id:
        if prior.get("value") != assignment.get("value") or prior_state != current_state:
            raise FacetAssignmentLineageConflict(
                "repeated assignment ID does not preserve its immutable cardinality payload"
            )
        return

    if prior_state in {"rejected", "superseded"}:
        if current_state != "proposed" or predecessor_id != prior_id:
            raise FacetAssignmentLineageConflict(
                "single-cardinality facet requires a new proposal linked to its terminal predecessor"
            )
        return

    if prior_state not in _ACTIVE_CARDINALITY_STATES:
        raise FacetAssignmentLineageError(
            "cardinality representative has an unsupported assignment state"
        )

    if current_state not in {
        "proposed", "confirmed", "rejected", "disputed", "superseded",
    }:
        raise FacetAssignmentLineageError(
            "cardinality assignment state is unsupported"
        )
    if predecessor_id != prior_id:
        raise FacetAssignmentLineageConflict(
            "single-cardinality assignment must link to the current group predecessor"
        )
    if prior.get("value") != assignment.get("value"):
        try:
            overlaps = assignment_validity_intervals_overlap(prior, assignment)
        except FacetValidationError as exc:
            raise FacetAssignmentLineageError(
                "cardinality assignment validity interval is invalid"
            ) from exc
        if overlaps:
            if current_state == "proposed" and predecessor_id == prior_id:
                raise FacetAssignmentLineageConflict(
                    "successor proposal cannot change an active cardinality-one value during an overlapping validity window"
                )
            raise FacetAssignmentLineageConflict(
                "single-cardinality facet already has a different active value during an overlapping validity window"
            )
