"""Bounded immutable index primitives for the versioned SFRA memory catalogue.

The module defines canonical content-addressed B+ tree nodes, a paired
append-order/membership index, exact-commit page reads, and commit-bound
cursors. The current v2 storage contract remains under RFC review; callers
must not switch live catalogue formats or migrate memory data until that
contract and the matching Store/Auditor integration are separately accepted.

The append-order tree preserves sequence-sensitive facet supersession
semantics. The membership tree represents unique catalogue membership.
Historical root descriptors must remain reachable from the append-only
event history so immutable path-copy nodes are not misclassified as orphans.
"""

from __future__ import annotations

import base64
import bisect
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Sequence

from .canonical import canonical_json_bytes, content_digest
from .github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    _capture_gitdata_budget_capability,
    capture_gitdata_capabilities,
    capture_gitdata_local_readers,
    gitdata_capability_context,
    is_network_backed_gitdata_port,
    _validated_budget_parent_chain,
)

SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# V2 is the legacy unannotated graph. V3 authenticates relative subtree height
# in each immutable node and in its parent/root references.
FORMAT_NODE = "sfra.memory.catalogue-index-node.v2"
FORMAT_NODE_HEIGHT = "sfra.memory.catalogue-index-node.v3"
FORMAT_ROOT = "sfra.memory.catalogue-index-root.v2"
FORMAT_ROOT_HEIGHT = "sfra.memory.catalogue-index-root.v3"
FORMAT_CURSOR = "sfra.memory.catalogue-cursor.v2"
LEGACY_INDEX_NODE_PATH_PREFIX = "memory/v1/catalogue/index-nodes/sha256/"
INDEX_NODE_PATH_PREFIX = "memory/v1/catalogue/index/sha256/"
MAX_CATALOGUE_NODE_FILES_PER_SHARD = 20_000
MAX_PAGE_ENTRIES = 256
# Hard cap for every root-to-leaf descent: 64 edges / at most 65 node levels.
MAX_INDEX_TREE_HEIGHT = 64
# Absolute cap for the rare persisted full-tree scan before a root split.
MAX_INDEX_HEIGHT_SCAN_NODE_VISITS = 8_192
_MAX_CURSOR_TOKEN_CHARS = 512
_MAX_CURSOR_JSON_BYTES = (_MAX_CURSOR_TOKEN_CHARS // 4) * 3
_CURSOR_FIXED_JSON_BYTES = len(
    canonical_json_bytes(
        {
            "format": FORMAT_CURSOR,
            "memory_commit_sha": "0" * 40,
            "next_sequence": 0,
            "root_sha256": "sha256:" + "0" * 64,
            "schema_version": 2,
        }
    )
)
_MAX_CURSOR_SEQUENCE_DIGITS = (
    _MAX_CURSOR_JSON_BYTES - _CURSOR_FIXED_JSON_BYTES + 1
)
_MAX_CURSOR_SEQUENCE_VALUE = 10 ** _MAX_CURSOR_SEQUENCE_DIGITS - 1


class CatalogueIndexError(ValueError):
    """An index identity, ordering, size, or cursor invariant failed."""


_NETWORK_CLASSIFICATION_UNSET = object()


def _safe_isinstance(value: Any, expected_type: type) -> bool:
    """Check caller inputs without consulting a spoofed or hostile __class__."""
    return issubclass(type(value), expected_type)


def _digest(data: bytes) -> str:
    return content_digest(data)


def _normalize_commit_sha(value: object) -> str:
    """Detach a public commit SHA from caller-controlled str subclass hooks."""
    if not _safe_isinstance(value, str) or str.__len__(value) != 40:
        raise CatalogueIndexError("memory commit SHA is invalid")
    normalized = str.__str__(value)
    if type(normalized) is not str or GIT_SHA_RE.fullmatch(normalized) is None:
        raise CatalogueIndexError("memory commit SHA is invalid")
    return normalized


def _api_budget_ancestor(
    tree_get_budget: GitTreeRequestBudget | None,
) -> GitHubGetRequestBudget | None:
    """Return the exact API budget at the root of a bounded Tree budget chain."""
    if tree_get_budget is None:
        return None
    if type(tree_get_budget) is not GitTreeRequestBudget:
        raise CatalogueIndexError("tree_get_budget must be an exact GitTreeRequestBudget")
    try:
        chain = _validated_budget_parent_chain(
            tree_get_budget,
            allow_tree_budgets=True,
        )
    except GitDataError:
        raise CatalogueIndexError(
            "Tree GET budget parent chain is invalid"
        ) from None
    return next(
        (
            budget for budget in chain
            if type(budget) is GitHubGetRequestBudget
        ),
        None,
    )


def _validate_tree_group_snapshot_binding(
    trees: tuple["PersistentBPlusTree", ...],
    expected_commit_sha: object,
    *,
    label: str,
    expected_path_config: tuple[str, bool, bool] | None = None,
    network_backed: Any = _NETWORK_CLASSIFICATION_UNSET,
    budgeted_reader: Any = _NETWORK_CLASSIFICATION_UNSET,
) -> None:
    """Require companion B+ trees to retain one exact commit, port and budget snapshot.

    Adapter capabilities are supplied from the invocation snapshot. The validator
    never re-reads one-shot adapter properties while a later lookup is in flight.
    """
    if type(trees) is not tuple or not trees:
        raise CatalogueIndexError(f"{label} tree group is invalid")
    if any(type(tree) is not PersistentBPlusTree for tree in trees):
        raise CatalogueIndexError(f"{label} contains an unsupported B+ tree")

    persisted = tuple(tree for tree in trees if tree._read_port is not None)
    if not persisted:
        if any(
            tree._read_commit_sha is not None
            or getattr(tree, "_read_tree_get_budget", None) is not None
            or getattr(tree, "_read_api_request_budget", None) is not None
            or getattr(tree, "_read_budgeted_reader", None) is not None
            or tree._read_node_path_prefix != INDEX_NODE_PATH_PREFIX
            or tree._read_node_path_sharded is not True
            or tree._read_path_streaming is not False
            for tree in trees
        ):
            raise CatalogueIndexError(
                f"{label} has detached persisted snapshot binding metadata"
            )
        return
    if len(persisted) != len(trees):
        raise CatalogueIndexError(f"{label} mixes persisted and in-memory B+ trees")
    if expected_commit_sha is None:
        raise CatalogueIndexError(f"{label} has no exact memory commit binding")
    expected = _normalize_commit_sha(expected_commit_sha)

    first = trees[0]
    path_prefix = first._read_node_path_prefix
    path_sharded = first._read_node_path_sharded
    path_streaming = first._read_path_streaming
    if (
        type(path_prefix) is not str
        or type(path_sharded) is not bool
        or type(path_streaming) is not bool
    ):
        raise CatalogueIndexError(f"{label} persisted path configuration is invalid")
    if expected_path_config is not None and (
        type(expected_path_config) is not tuple
        or len(expected_path_config) != 3
        or expected_path_config != (path_prefix, path_sharded, path_streaming)
    ):
        raise CatalogueIndexError(f"{label} persisted path configuration is not canonical")

    tree_get_budget = getattr(first, "_read_tree_get_budget", None)
    request_budget = getattr(first, "_read_api_request_budget", None)
    retained_reader = getattr(first, "_read_budgeted_reader", None)
    if budgeted_reader is _NETWORK_CLASSIFICATION_UNSET:
        budgeted_reader = retained_reader
    if network_backed is _NETWORK_CLASSIFICATION_UNSET:
        retained_network = getattr(
            first,
            "_read_network_backed",
            _NETWORK_CLASSIFICATION_UNSET,
        )
        if retained_network is not _NETWORK_CLASSIFICATION_UNSET:
            # Persisted roots already carry the invocation-time classification.
            # Re-reading optional adapter markers here can consume a one-shot
            # getter or discard an explicit-local bounded reader.
            network_backed = retained_network
        else:
            try:
                captured_network, _captured_reader, _branch_reader = (
                    capture_gitdata_capabilities(
                        first._read_port,
                        read_file_streaming_with_budget=budgeted_reader,
                    )
                )
            except GitDataError:
                raise CatalogueIndexError(
                    f"{label} adapter capabilities could not be captured"
                ) from None
            network_backed = captured_network
    if type(network_backed) is not bool:
        raise CatalogueIndexError(f"{label} network-backed marker is invalid")
    if budgeted_reader is not None and not callable(budgeted_reader):
        raise CatalogueIndexError(f"{label} budgeted exact-read capability is invalid")
    if retained_reader is not budgeted_reader:
        raise CatalogueIndexError(f"{label} tree does not retain its captured budgeted reader")

    try:
        api_ancestor = _api_budget_ancestor(tree_get_budget)
    except CatalogueIndexError:
        raise CatalogueIndexError(f"{label} has an invalid Tree GET budget chain") from None
    if request_budget is not None and (
        type(request_budget) is not GitHubGetRequestBudget
        or api_ancestor is not request_budget
    ):
        raise CatalogueIndexError(
            f"{label} budgets are not bound to the exact API ancestor of the Tree budget"
        )
    if request_budget is None and api_ancestor is not None:
        raise CatalogueIndexError(
            f"{label} is missing the API budget at the root of its Tree budget chain"
        )
    if network_backed and (
        tree_get_budget is None
        or request_budget is None
        or not callable(budgeted_reader)
    ):
        raise CatalogueIndexError(
            f"{label} network-backed reads require a linked API/Tree GET budget pair"
        )
    if tree_get_budget is not None and not path_streaming:
        raise CatalogueIndexError(f"{label} Tree GET budgets require streaming persisted reads")
    if tree_get_budget is not None and not callable(budgeted_reader):
        raise CatalogueIndexError(f"{label} bounded reads require read_file_streaming_with_budget()")

    for tree in trees:
        try:
            tree_commit_sha = _normalize_commit_sha(tree._read_commit_sha)
        except CatalogueIndexError:
            raise CatalogueIndexError(f"{label} tree is not bound to a valid exact memory commit") from None
        if tree_commit_sha != expected:
            raise CatalogueIndexError(f"{label} trees are not all bound to the exact expected memory commit")
        if (
            tree._read_port is not first._read_port
            or getattr(tree, "_read_tree_get_budget", None) is not tree_get_budget
            or getattr(tree, "_read_api_request_budget", None) is not request_budget
            or getattr(tree, "_read_budgeted_reader", None) is not budgeted_reader
        ):
            raise CatalogueIndexError(f"{label} trees do not share one read port and aggregate request budgets")
        if (
            type(tree._read_node_path_prefix) is not str
            or tree._read_node_path_prefix != path_prefix
            or type(tree._read_node_path_sharded) is not bool
            or tree._read_node_path_sharded is not path_sharded
            or type(tree._read_path_streaming) is not bool
            or tree._read_path_streaming is not path_streaming
        ):
            raise CatalogueIndexError(f"{label} trees do not share one persisted path configuration")


def _validate_ref(value: str) -> str:
    if not _safe_isinstance(value, str) or str.__len__(value) != 71:
        raise CatalogueIndexError("catalogue entry must be a full sha256:<64-hex> reference")
    normalized = str.__str__(value)
    if not SHA256_REF_RE.fullmatch(normalized):
        raise CatalogueIndexError("catalogue entry must be a full sha256:<64-hex> reference")
    return normalized
def catalogue_index_node_path(digest: str, *, sharded: bool = True) -> str:
    """Return the canonical path for one catalogue node.

    New nodes use 256 one-byte SHA-256 prefix shards. Flat paths remain
    readable for immutable roots written before sharding.
    """
    digest = _validate_ref(digest)
    if type(sharded) is not bool:
        raise CatalogueIndexError("catalogue index node path mode must be boolean")
    hex_digest = digest.split(":", 1)[1]
    if not sharded:
        return INDEX_NODE_PATH_PREFIX + hex_digest + ".json"
    return INDEX_NODE_PATH_PREFIX + hex_digest[:2] + "/" + hex_digest[2:] + ".json"


@dataclass(frozen=True)
class NodeRef:
    sha256: str
    minimum: int | str
    maximum: int | str
    count: int
    # Authenticated relative height for candidate-v2 nodes. None identifies a
    # legacy node that predates the height-metadata extension.
    height: int | None = None

    def as_json(self) -> dict[str, Any]:
        value = {
            "count": self.count,
            "max": self.maximum,
            "min": self.minimum,
            "sha256": self.sha256,
        }
        if self.height is not None:
            value["height"] = self.height
        return value


class PersistentBPlusTree:
    """Content-addressed B+ tree with bounded nodes and path-copy insertion.

    Each insertion creates only the leaf-to-root path, plus at most one
    sibling per level when a split propagates. Earlier roots remain valid.
    ``nodes`` intentionally retains all created immutable nodes so a test can
    prove that historical roots still resolve.
    """

    def __init__(
        self,
        kind: str,
        *,
        leaf_capacity: int = 256,
        fanout: int = 128,
        height_metadata_enabled: bool = False,
    ) -> None:
        if type(height_metadata_enabled) is not bool:
            raise ValueError("height_metadata_enabled must be a boolean")
        if not _safe_isinstance(kind, str):
            raise ValueError("kind must be 'ordered', 'membership' or 'mapping'")
        kind = str.__str__(kind)
        if kind not in {"ordered", "membership", "mapping"}:
            raise ValueError("kind must be 'ordered', 'membership' or 'mapping'")
        if type(leaf_capacity) is not int or leaf_capacity < 2:
            raise ValueError("leaf_capacity must be an integer >= 2")
        if type(fanout) is not int or fanout < 2:
            raise ValueError("fanout must be an integer >= 2")
        if height_metadata_enabled and fanout < 3:
            raise ValueError("v3 height metadata requires fanout >= 3")
        self.kind = kind
        self.leaf_capacity = leaf_capacity
        self.fanout = fanout
        self.nodes: dict[str, bytes] = {}
        self.refs: dict[str, NodeRef] = {}
        self.created_nodes: dict[str, bytes] = {}
        self._transaction_created: list[str] | None = None
        self._read_port: CatalogueIndexReadPort | None = None
        self._read_commit_sha: str | None = None
        self._read_node_path_prefix = INDEX_NODE_PATH_PREFIX
        # Fresh indexes use one-level SHA-256 prefix sharding. Opening a
        # legacy flat root switches this tree back to flat for all path copies.
        self._read_node_path_sharded = True
        self._read_path_streaming = False
        self._read_tree_get_budget: Any | None = None
        self._read_api_request_budget: Any | None = None
        self._read_budgeted_reader: Any | None = None
        self._read_network_backed = _NETWORK_CLASSIFICATION_UNSET
        self._read_budget_snapshot: tuple[Any, Any | None, Any] | None = None
        self._read_streaming_reader: Any | None = None
        self._read_exact_reader: Any | None = None
        # Height metadata is opt-in because EventLedger and Lineage have
        # separate versioned root contracts. Catalogue v3 enables it explicitly;
        # generic B+ trees remain byte-compatible with their existing consumers.
        self._height_metadata_enabled = height_metadata_enabled
        self.root = self._store_leaf([])
        self._maximum_height_cache: tuple[NodeRef, int] | None = (self.root, 0)

    def _store(
        self,
        payload: dict[str, Any],
        minimum: int | str,
        maximum: int | str,
        count: int,
        *,
        height: int | None = None,
    ) -> NodeRef:
        raw = canonical_json_bytes(payload)
        if len(raw) > MAX_BLOB_BYTES:
            raise CatalogueIndexError("serialized index node exceeds the Git blob size limit")
        sha = _digest(raw)
        if sha not in self.nodes:
            self.nodes[sha] = raw
            self.created_nodes[sha] = raw
            if self._transaction_created is not None:
                self._transaction_created.append(sha)
        ref = NodeRef(sha, minimum, maximum, count, height)
        self.refs[sha] = ref
        return ref

    def _begin_transaction(self) -> None:
        if self._transaction_created is not None:
            raise CatalogueIndexError("nested index mutation transactions are not supported")
        self._transaction_created = []

    def _rollback_transaction(self) -> None:
        if self._transaction_created is None:
            return
        for sha in self._transaction_created:
            self.nodes.pop(sha, None)
            self.refs.pop(sha, None)
            self.created_nodes.pop(sha, None)

    def _finish_transaction(self) -> None:
        self._transaction_created = None

    def _store_leaf(self, entries: Sequence[Any]) -> NodeRef:
        if self.kind == "membership":
            normalized = [entry if _safe_isinstance(entry, str) else entry[0] for entry in entries]
        else:
            normalized = [[entry[0], entry[1]] for entry in entries]
        if normalized:
            minimum = normalized[0] if self.kind == "membership" else normalized[0][0]
            maximum = normalized[-1] if self.kind == "membership" else normalized[-1][0]
        else:
            minimum = maximum = 0 if self.kind == "ordered" else ""
        height = 0 if self._height_metadata_enabled else None
        payload = {
            "entries": normalized,
            "format": FORMAT_NODE_HEIGHT if height is not None else FORMAT_NODE,
            "kind": self.kind,
            "leaf": True,
            "schema_version": 3 if height is not None else 2,
        }
        if height is not None:
            payload["height"] = height
        return self._store(
            payload,
            minimum,
            maximum,
            len(normalized),
            height=height,
        )

    def _store_internal(
        self,
        children: Sequence[NodeRef],
        *,
        is_root: bool = False,
    ) -> NodeRef:
        minimum_children = 2 if is_root else (self.fanout + 1) // 2
        if not minimum_children <= len(children) <= self.fanout:
            raise CatalogueIndexError("internal node fanout is outside the configured bounds")
        for previous, current in zip(children, children[1:]):
            if previous.maximum >= current.minimum:
                raise CatalogueIndexError("child key ranges overlap or are not strictly ordered")
        height: int | None = None
        payload = {
            "children": [child.as_json() for child in children],
            "format": (
                FORMAT_NODE_HEIGHT
                if self._height_metadata_enabled
                else FORMAT_NODE
            ),
            "kind": self.kind,
            "leaf": False,
            "schema_version": 3 if self._height_metadata_enabled else 2,
        }
        if self._height_metadata_enabled:
            child_heights = [child.height for child in children]
            if any(type(child_height) is not int for child_height in child_heights):
                raise CatalogueIndexError(
                    "height-aware index node cannot reference a legacy child without height metadata"
                )
            if any(child_height != child_heights[0] for child_height in child_heights[1:]):
                raise CatalogueIndexError(
                    "index internal node children do not have a uniform authenticated height"
                )
            height = child_heights[0] + 1
            if height > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            payload["height"] = height
        return self._store(
            payload,
            children[0].minimum,
            children[-1].maximum,
            sum(child.count for child in children),
            height=height,
        )


    def _maximum_tree_height(self) -> int:
        """Return the maximum leaf depth across every branch of this immutable tree.

        Root splits increase the depth of every leaf path, not only the branch
        being inserted. Persisted trees are loaded lazily, so the first root
        split performs one bounded DFS and caches the result against the exact
        immutable root descriptor. Subsequent mutations of the same root use
        the cached maximum.
        """
        cached = self._maximum_height_cache
        if cached is not None and cached[0] == self.root:
            return cached[1]

        root = self.root
        if root.height is not None:
            # New candidate-v2 roots authenticate the relative height in the
            # root ref and root node bytes. _load checks all child-height
            # declarations at this node; each child is checked against its own
            # node bytes when a read or path-copy reaches it. Full Auditor
            # traversal checks every edge before a snapshot is accepted.
            self._load(root, is_root=True)
            self._maximum_height_cache = (root, root.height)
            return root.height

        # Legacy roots have no authenticated height. Preserve their bounded
        # full-tree scan rather than guessing from a single branch.
        pending: list[tuple[NodeRef, int]] = [(root, 0)]
        visited_nodes = 0
        maximum_depth = 0
        maximum_node_visits = min(
            max(1, root.count * 2 + 1),
            MAX_INDEX_HEIGHT_SCAN_NODE_VISITS,
        )
        try:
            while pending:
                ref, depth = pending.pop()
                if depth > MAX_INDEX_TREE_HEIGHT:
                    raise CatalogueIndexError(
                        "index tree exceeds the configured height limit"
                    )
                visited_nodes += 1
                if visited_nodes > maximum_node_visits:
                    raise CatalogueIndexError(
                        "index tree exceeds the configured structural node bound"
                    )
                node = self._load(ref, is_root=(ref == root))
                if node["leaf"]:
                    maximum_depth = max(maximum_depth, depth)
                    if maximum_depth >= MAX_INDEX_TREE_HEIGHT:
                        self._maximum_height_cache = (root, MAX_INDEX_TREE_HEIGHT)
                        return MAX_INDEX_TREE_HEIGHT
                else:
                    if depth >= MAX_INDEX_TREE_HEIGHT:
                        raise CatalogueIndexError(
                            "index tree exceeds the configured height limit"
                        )
                    child_descriptors = node["children"]
                    # Bound the traversal frontier before allocating child refs.
                    # The visit ceiling alone is insufficient: a wide node can
                    # enqueue many siblings before the next visit-count check.
                    if (
                        visited_nodes + len(pending) + len(child_descriptors)
                        > maximum_node_visits
                    ):
                        raise CatalogueIndexError(
                            "index tree exceeds the configured structural node bound"
                        )
                    for child_data in reversed(child_descriptors):
                        pending.append((
                            NodeRef(
                                child_data["sha256"],
                                child_data["min"],
                                child_data["max"],
                                child_data["count"],
                                child_data.get("height"),
                            ),
                            depth + 1,
                        ))
            if self.root != root:
                raise CatalogueIndexError(
                    "index root changed during maximum-height verification"
                )
            self._maximum_height_cache = (root, maximum_depth)
            return maximum_depth
        finally:
            # Persisted scans may touch every node. Retain newly-created
            # path-copy blobs but discard fetched old nodes to avoid turning a
            # rare root split into a full-tree in-memory cache.
            if self._read_port is not None:
                self.nodes = {
                    sha: raw
                    for sha, raw in self.nodes.items()
                    if sha in self.created_nodes
                }
                self.refs = {
                    sha: ref_value
                    for sha, ref_value in self.refs.items()
                    if sha in self.created_nodes
                }

    def _publish_root(
        self,
        updated_root: NodeRef,
        planned_height: int | None,
    ) -> None:
        previous_root = self.root
        previous_cache = self._maximum_height_cache
        self.root = updated_root
        if planned_height is not None:
            self._maximum_height_cache = (updated_root, planned_height)
        elif previous_cache is not None and previous_cache[0] == previous_root:
            self._maximum_height_cache = (updated_root, previous_cache[1])
        else:
            self._maximum_height_cache = None


    def _validate_read_budget_binding(self) -> None:
        """Reject a changed Tree/API budget snapshot before lazy network I/O."""
        snapshot = getattr(self, "_read_budget_snapshot", None)
        network_backed = getattr(self, "_read_network_backed", False)
        if snapshot is None:
            if network_backed:
                raise CatalogueIndexError(
                    "persisted B+ tree lost its exact linked API/Tree GET budget pair"
                )
            return
        expected_tree_budget, expected_request_budget, expected_reader = snapshot
        current_tree_budget = getattr(self, "_read_tree_get_budget", None)
        current_request_budget = getattr(self, "_read_api_request_budget", None)
        current_reader = getattr(self, "_read_budgeted_reader", None)
        if (
            current_tree_budget is not expected_tree_budget
            or current_request_budget is not expected_request_budget
            or current_reader is not expected_reader
            or type(current_tree_budget) is not GitTreeRequestBudget
            or not callable(current_reader)
        ):
            raise CatalogueIndexError(
                "persisted B+ tree lost its exact linked API/Tree GET budget pair"
            )
        try:
            api_ancestor = _api_budget_ancestor(current_tree_budget)
        except CatalogueIndexError:
            raise CatalogueIndexError(
                "persisted B+ tree lost its exact linked API/Tree GET budget pair"
            ) from None
        if expected_request_budget is None:
            if api_ancestor is not None or network_backed:
                raise CatalogueIndexError(
                    "persisted B+ tree lost its exact linked API/Tree GET budget pair"
                )
        elif (
            type(expected_request_budget) is not GitHubGetRequestBudget
            or api_ancestor is not expected_request_budget
        ):
            raise CatalogueIndexError(
                "persisted B+ tree lost its exact linked API/Tree GET budget pair"
            )

    def _load(
        self,
        ref: NodeRef,
        *,
        is_root: bool | None = None,
    ) -> dict[str, Any]:
        if is_root is None:
            is_root = ref == self.root
        raw = self.nodes.get(ref.sha256)
        requested_path: str | None = None
        if raw is None and self._read_port is not None and self._read_commit_sha is not None:
            self._validate_read_budget_binding()
            digest_hex = ref.sha256.split(":", 1)[1]
            if self._read_node_path_sharded:
                requested_path = self._read_node_path_prefix + digest_hex[:2] + "/" + digest_hex[2:] + ".json"
            else:
                requested_path = self._read_node_path_prefix + digest_hex + ".json"
            tree_get_budget = getattr(self, "_read_tree_get_budget", None)
            if self._read_network_backed and tree_get_budget is None:
                raise CatalogueIndexError(
                    "network-backed persisted index reads require linked Tree/API GET budgets"
                )
            if tree_get_budget is not None:
                bounded_reader = getattr(self, "_read_budgeted_reader", None)
                if not callable(bounded_reader):
                    raise CatalogueIndexError(
                        "bounded persisted index reads require read_file_streaming_with_budget()"
                    )
                request_budget = getattr(self, "_read_api_request_budget", None)
                if request_budget is None:
                    read_exact = lambda path: bounded_reader(
                        self._read_commit_sha,
                        path,
                        tree_get_budget=tree_get_budget,
                    )
                else:
                    read_exact = lambda path: bounded_reader(
                        self._read_commit_sha,
                        path,
                        tree_get_budget=tree_get_budget,
                        request_budget=request_budget,
                    )
            else:
                streaming_reader = (
                    getattr(self, "_read_streaming_reader", None)
                    if self._read_path_streaming
                    else None
                )
                exact_reader = getattr(self, "_read_exact_reader", None)
                if callable(streaming_reader):
                    read_exact = lambda path: streaming_reader(self._read_commit_sha, path)
                elif callable(exact_reader):
                    read_exact = lambda path: exact_reader(self._read_commit_sha, path)
                else:
                    raise CatalogueIndexError(
                        "persisted index has no captured local exact-path reader"
                    )
            try:
                raw = read_exact(requested_path)
                if (
                    raw is None
                    and is_root
                    and self._read_node_path_sharded
                    and self._read_node_path_prefix == INDEX_NODE_PATH_PREFIX
                ):
                    requested_path = catalogue_index_node_path(ref.sha256, sharded=False)
                    raw = read_exact(requested_path)
                    # A flat root identifies a wholly pre-sharding graph. Avoid a
                    # failed sharded-path lookup for every descendant of that root.
                    if raw is not None and ref.sha256 == self.root.sha256:
                        self._read_node_path_sharded = False
            except GitDataError as exc:
                raise CatalogueIndexError(
                    f"budgeted immutable index-node read failed: {exc}"
                ) from exc
        if raw is None:
            raise CatalogueIndexError(
                f"referenced immutable index node is missing or corrupt at {requested_path or '<local index cache>'}"
            )
        if not _safe_isinstance(raw, bytes) or bytes.__len__(raw) > MAX_BLOB_BYTES:
            raise CatalogueIndexError("referenced immutable index node is missing or corrupt (size/digest check failed)")
        raw = bytes.__bytes__(raw)
        if _digest(raw) != ref.sha256:
            raise CatalogueIndexError("referenced immutable index node is missing or corrupt (size/digest check failed)")
        # Cache only the exact builtin bytes snapshot after its identity check.
        self.nodes[ref.sha256] = raw
        value = _strict_json_object(raw, "catalogue index node")
        is_leaf = value.get("leaf")
        expected_fields = {
            "entries" if is_leaf is True else "children",
            "format",
            "kind",
            "leaf",
            "schema_version",
        }
        actual_fields = set(value)
        has_height = "height" in value
        if has_height:
            expected_fields.add("height")
        if (
            actual_fields != expected_fields
            or has_height != self._height_metadata_enabled
            or value.get("format")
            != (FORMAT_NODE_HEIGHT if has_height else FORMAT_NODE)
            or type(value.get("schema_version")) is not int
            or value.get("schema_version") != (3 if has_height else 2)
            or value.get("kind") != self.kind
            or type(is_leaf) is not bool
        ):
            raise CatalogueIndexError("index node envelope is malformed")

        node_height = value.get("height") if has_height else None
        if has_height:
            if (
                type(node_height) is not int
                or not 0 <= node_height <= MAX_INDEX_TREE_HEIGHT
                or ref.height != node_height
            ):
                raise CatalogueIndexError("index node authenticated height is invalid")
            # V3 root/child descriptors already carry the authenticated height.
            # Keep the caller's NodeRef instead of allocating a duplicate for
            # every loaded node; point lookups should allocate only the selected
            # child reference at each level.
        elif ref.height is not None:
            raise CatalogueIndexError("index node is missing its parent-authenticated height")

        if is_leaf:
            if has_height and node_height != 0:
                raise CatalogueIndexError("index leaf authenticated height must be zero")
            entries = value["entries"]
            if not _safe_isinstance(entries, list) or len(entries) > self.leaf_capacity:
                raise CatalogueIndexError("index leaf entry count is invalid")
            previous: int | str | None = None
            for entry in entries:
                if self.kind == "membership":
                    key = entry
                    _validate_ref(key)
                else:
                    if not _safe_isinstance(entry, list) or len(entry) != 2:
                        raise CatalogueIndexError(f"{self.kind} leaf entry is malformed")
                    key, item_digest = entry
                    if self.kind == "ordered":
                        if type(key) is not int or key < 0:
                            raise CatalogueIndexError("ordered leaf sequence is invalid")
                    else:
                        _validate_ref(key)
                    _validate_ref(item_digest)
                if previous is not None and key <= previous:
                    raise CatalogueIndexError("index leaf keys are not strictly ordered")
                if self.kind == "ordered" and previous is not None and key != previous + 1:
                    raise CatalogueIndexError("ordered leaf sequences are not contiguous")
                previous = key
            if entries:
                minimum, maximum = (
                    (entries[0], entries[-1])
                    if self.kind == "membership"
                    else (entries[0][0], entries[-1][0])
                )
            else:
                minimum, maximum = (0, 0) if self.kind == "ordered" else ("", "")
                if ref.count != 0:
                    raise CatalogueIndexError("empty index leaf has a nonzero parent count")
            actual_count = len(entries)
        else:
            if has_height and node_height < 1:
                raise CatalogueIndexError("index internal node authenticated height is invalid")
            children_json = value["children"]
            minimum_children = 2 if is_root else (self.fanout + 1) // 2
            if (
                not _safe_isinstance(children_json, list)
                or not minimum_children <= len(children_json) <= self.fanout
            ):
                raise CatalogueIndexError("index internal node fanout is invalid")
            total = 0
            minimum: int | str | None = None
            previous_maximum: int | str | None = None
            maximum: int | str | None = None
            for item in children_json:
                expected_child_fields = {"count", "max", "min", "sha256"}
                if has_height:
                    expected_child_fields.add("height")
                if not _safe_isinstance(item, dict) or set(item) != expected_child_fields:
                    raise CatalogueIndexError("index child descriptor is malformed")
                child_sha = item["sha256"]
                child_minimum = item["min"]
                child_maximum = item["max"]
                child_count = item["count"]
                child_height = item.get("height")
                if (
                    not _safe_isinstance(child_sha, str)
                    or not SHA256_REF_RE.fullmatch(child_sha)
                    or type(child_count) is not int
                    or child_count < 1
                    or (
                        has_height
                        and (
                            type(child_height) is not int
                            or child_height != node_height - 1
                        )
                    )
                ):
                    raise CatalogueIndexError("index child identity/count is invalid")
                if self.kind == "ordered":
                    if (
                        type(child_minimum) is not int
                        or type(child_maximum) is not int
                        or child_minimum < 0
                        or child_maximum < child_minimum
                        or child_count != child_maximum - child_minimum + 1
                    ):
                        raise CatalogueIndexError(
                            "ordered child count/range descriptor is invalid or non-contiguous"
                        )
                else:
                    if (
                        not _safe_isinstance(child_minimum, str)
                        or not _safe_isinstance(child_maximum, str)
                        or not SHA256_REF_RE.fullmatch(child_minimum)
                        or not SHA256_REF_RE.fullmatch(child_maximum)
                        or child_minimum > child_maximum
                    ):
                        raise CatalogueIndexError(f"{self.kind} child range descriptor is invalid")
                if previous_maximum is not None:
                    if self.kind == "ordered":
                        if previous_maximum + 1 != child_minimum:
                            raise CatalogueIndexError("ordered child ranges are not contiguous")
                    elif previous_maximum >= child_minimum:
                        raise CatalogueIndexError("membership child ranges overlap")
                if minimum is None:
                    minimum = child_minimum
                previous_maximum = child_maximum
                maximum = child_maximum
                total += child_count
            if minimum is None or maximum is None:
                raise CatalogueIndexError("index internal node has no child range")
            actual_count = total

        if (
            actual_count != ref.count
            or minimum != ref.minimum
            or maximum != ref.maximum
        ):
            raise CatalogueIndexError("index node descriptor count/range mismatch")
        self.refs[ref.sha256] = ref
        return value

    @classmethod
    def from_persisted_root(
        cls,
        kind: str,
        root: NodeRef,
        *,
        leaf_capacity: int,
        fanout: int,
        port: "CatalogueIndexReadPort",
        commit_sha: str,
        node_path_prefix: str = INDEX_NODE_PATH_PREFIX,
        node_path_sharded: bool = False,
        read_path_streaming: bool = False,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
        budgeted_reader: Any | None = None,
        local_reader_snapshot: tuple[Any | None, Any | None] | None = None,
    ) -> "PersistentBPlusTree":
        """Create a lazy mutation view over one immutable exact-commit root."""
        commit_sha = _normalize_commit_sha(commit_sha)
        tree = cls.__new__(cls)
        if not _safe_isinstance(kind, str):
            raise CatalogueIndexError("index kind is invalid")
        kind = str.__str__(kind)
        if kind not in {"ordered", "membership", "mapping"}:
            raise CatalogueIndexError("index kind is invalid")
        if not _safe_isinstance(node_path_prefix, str):
            raise CatalogueIndexError("persisted index node path prefix is invalid")
        node_path_prefix = str.__str__(node_path_prefix)
        if (
            not node_path_prefix.startswith("memory/v1/")
            or not node_path_prefix.endswith("/")
            or ".." in node_path_prefix.split("/")
        ):
            raise CatalogueIndexError("persisted index node path prefix is invalid")
        if type(node_path_sharded) is not bool:
            raise CatalogueIndexError("persisted index node sharding flag is invalid")
        if type(read_path_streaming) is not bool:
            raise CatalogueIndexError("persisted index streaming-read flag is invalid")
        minimum_fanout = 3 if root.height is not None else 2
        if (
            type(leaf_capacity) is not int
            or leaf_capacity < 2
            or type(fanout) is not int
            or fanout < minimum_fanout
        ):
            raise CatalogueIndexError("persisted index node bounds are invalid")
        tree.kind = kind
        tree.leaf_capacity = leaf_capacity
        tree.fanout = fanout
        tree.nodes = {}
        tree.refs = {}
        tree.created_nodes = {}
        tree._transaction_created = None
        tree._read_port = port
        tree._read_commit_sha = commit_sha
        tree._read_node_path_prefix = node_path_prefix
        tree._read_node_path_sharded = node_path_sharded
        tree._read_path_streaming = read_path_streaming
        try:
            if budgeted_reader is None:
                network_backed, budgeted_reader, _ = capture_gitdata_capabilities(port)
            else:
                network_backed, _captured_reader, _ = capture_gitdata_capabilities(
                    port,
                    read_file_streaming_with_budget=budgeted_reader,
                )
        except GitDataError:
            raise CatalogueIndexError(
                "persisted index adapter capabilities could not be captured"
            ) from None
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise CatalogueIndexError(
                "request_budget must be an exact GitHubGetRequestBudget"
            )
        try:
            api_ancestor = _api_budget_ancestor(tree_get_budget)
        except CatalogueIndexError:
            raise
        if tree_get_budget is not None and not read_path_streaming:
            raise CatalogueIndexError(
                "Tree GET budgets require streaming persisted reads"
            )
        if request_budget is None:
            request_budget = api_ancestor
        elif api_ancestor is not request_budget:
            raise CatalogueIndexError(
                "Tree GET budget must be parented to the same API GET budget"
            )
        if network_backed and (tree_get_budget is None or request_budget is None):
            raise CatalogueIndexError(
                "network-backed persisted index reads require linked Tree/API GET budgets"
            )
        if tree_get_budget is not None and not callable(budgeted_reader):
            raise CatalogueIndexError(
                "bounded persisted reads require read_file_streaming_with_budget()"
            )
        if tree_get_budget is None and budgeted_reader is not None and request_budget is not None:
            raise CatalogueIndexError("API request budget requires a Tree GET budget")
        if local_reader_snapshot is None and tree_get_budget is None:
            try:
                local_reader_snapshot = capture_gitdata_local_readers(
                    port,
                    network_backed=network_backed,
                    read_path_streaming=read_path_streaming,
                )
            except GitDataError:
                raise CatalogueIndexError(
                    "persisted index local reader capabilities could not be captured"
                ) from None
        if local_reader_snapshot is None:
            local_reader_snapshot = (None, None)
        if (
            type(local_reader_snapshot) is not tuple
            or len(local_reader_snapshot) != 2
            or any(item is not None and not callable(item) for item in local_reader_snapshot)
        ):
            raise CatalogueIndexError("persisted index local reader snapshot is invalid")
        tree._read_streaming_reader, tree._read_exact_reader = local_reader_snapshot
        tree._read_tree_get_budget = tree_get_budget
        tree._read_api_request_budget = request_budget
        tree._read_budgeted_reader = budgeted_reader
        tree._read_network_backed = network_backed
        tree._read_budget_snapshot = (
            (tree_get_budget, request_budget, budgeted_reader)
            if tree_get_budget is not None
            else None
        )
        tree.root = root
        tree._height_metadata_enabled = root.height is not None
        tree._maximum_height_cache = None
        # Verify only the root envelope now; inserts lazily load each path they touch.
        tree._load(root, is_root=True)
        tree.root = tree.refs.get(root.sha256, root)
        tree._height_metadata_enabled = tree.root.height is not None
        if tree.root.height is not None:
            tree._maximum_height_cache = (tree.root, tree.root.height)
        return tree

    def _insert(
        self,
        ref: NodeRef,
        key: int | str,
        value: str,
        *,
        depth: int = 0,
        is_root: bool = False,
        deepest_path_depth: list[int] | None = None,
    ) -> list[NodeRef]:
        if depth > MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree exceeds the configured height limit")
        if deepest_path_depth is not None and depth > deepest_path_depth[0]:
            deepest_path_depth[0] = depth
        node = self._load(ref, is_root=is_root)
        if node["leaf"]:
            entries = node["entries"]
            keys = entries if self.kind == "membership" else [item[0] for item in entries]
            at = bisect.bisect_left(keys, key)
            if at < len(entries) and keys[at] == key:
                existing_value = entries[at] if self.kind == "membership" else entries[at][1]
                if existing_value == value:
                    return [ref]  # exact replay is idempotent
                raise CatalogueIndexError("a catalogue index key cannot map to two values")
            item = key if self.kind == "membership" else [key, value]
            updated = entries[:at] + [item] + entries[at:]
            if len(updated) <= self.leaf_capacity:
                return [self._store_leaf(updated)]
            middle = len(updated) // 2
            return [self._store_leaf(updated[:middle]), self._store_leaf(updated[middle:])]

        children = [
            NodeRef(
                item["sha256"],
                item["min"],
                item["max"],
                item["count"],
                item.get("height"),
            )
            for item in node["children"]
        ]
        maxima = [child.maximum for child in children]
        at = bisect.bisect_left(maxima, key)
        if at == len(children):
            at -= 1
        replacement = self._insert(
            children[at],
            key,
            value,
            depth=depth + 1,
            is_root=False,
            deepest_path_depth=deepest_path_depth,
        )
        updated_children = children[:at] + replacement + children[at + 1:]
        if len(updated_children) <= self.fanout:
            return [self._store_internal(updated_children, is_root=is_root)]
        middle = len(updated_children) // 2
        return [
            self._store_internal(updated_children[:middle]),
            self._store_internal(updated_children[middle:]),
        ]

    def _replace(
        self,
        ref: NodeRef,
        key: str,
        value: str,
        *,
        is_root: bool = False,
        depth: int = 0,
    ) -> NodeRef:
        """Path-copy one existing mapping value without changing its key or tree bounds."""
        if depth > MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree exceeds the configured height limit")
        node = self._load(ref, is_root=is_root)
        if node["leaf"]:
            entries = node["entries"]
            at = bisect.bisect_left(entries, [key])
            if at >= len(entries) or entries[at][0] != key:
                raise CatalogueIndexError("mapping index replacement key is missing")
            if entries[at][1] == value:
                return ref
            updated = [list(item) for item in entries]
            updated[at] = [key, value]
            return self._store_leaf(updated)

        children = [
            NodeRef(
                item["sha256"],
                item["min"],
                item["max"],
                item["count"],
                item.get("height"),
            )
            for item in node["children"]
        ]
        maxima = [child.maximum for child in children]
        at = bisect.bisect_left(maxima, key)
        if at == len(children):
            at -= 1
        replacement = self._replace(
            children[at],
            key,
            value,
            is_root=False,
            depth=depth + 1,
        )
        if replacement.sha256 == children[at].sha256:
            return ref
        updated_children = list(children)
        updated_children[at] = replacement
        return self._store_internal(updated_children, is_root=is_root)

    def _planned_replace_root(self, key: str, value: str) -> NodeRef:
        """Plan a mapping-value replacement without publishing the new root."""
        if self.kind != "mapping":
            raise CatalogueIndexError("replace is supported only by mapping indexes")
        key = _validate_ref(key)
        value = _validate_ref(value)
        return self._replace(self.root, key, value, is_root=True)

    def append(self, value: str) -> bool:
        """Append a new digest at the next sequence; exact earlier replay is idempotent."""
        if self.kind != "ordered":
            raise CatalogueIndexError("append is supported only by the ordered index")
        value = _validate_ref(value)
        return self.insert(self.root.count, value)
    def _planned_root(
        self,
        key: int | str,
        value: str,
    ) -> tuple[NodeRef, int | None]:
        deepest_path_depth = [0]
        result = self._insert(
            self.root,
            key,
            value,
            is_root=True,
            deepest_path_depth=deepest_path_depth,
        )
        if len(result) == 1:
            return result[0], None
        # A root split adds one edge to every branch. The insertion path may
        # be shallow while an untouched sibling is already at the height cap.
        if deepest_path_depth[0] >= MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree would exceed the configured height limit")
        previous_maximum_height = self._maximum_tree_height()
        if previous_maximum_height >= MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree would exceed the configured height limit")
        return self._store_internal(result, is_root=True), previous_maximum_height + 1
    def insert(self, key: int | str, value: str) -> bool:
        """Insert one key/value pair; return False for an exact replay."""
        if self.kind == "ordered":
            if type(key) is not int or key < 0:
                raise CatalogueIndexError("ordered index keys must be non-negative integer sequences")
            if key > self.root.count:
                raise CatalogueIndexError("ordered index append would create a sequence gap")
            value = _validate_ref(value)
        elif self.kind == "membership":
            if not _safe_isinstance(key, str):
                raise CatalogueIndexError("membership index keys must be strings")
            key = _validate_ref(key)
            value = _validate_ref(value)
            if key != value:
                raise CatalogueIndexError("membership index key and value must be the same digest")
        else:
            if not _safe_isinstance(key, str):
                raise CatalogueIndexError("mapping index keys must be SHA-256 references")
            key = _validate_ref(key)
            value = _validate_ref(value)
        before = self.root.sha256
        owns_transaction = self._transaction_created is None
        if owns_transaction:
            self._begin_transaction()
        try:
            updated_root, planned_height = self._planned_root(key, value)
        except Exception:
            if owns_transaction:
                self._rollback_transaction()
                self._finish_transaction()
            raise
        self._publish_root(updated_root, planned_height)
        if owns_transaction:
            self._finish_transaction()
        return self.root.sha256 != before
    def replace(self, key: str, value: str) -> bool:
        """Replace one existing mapping value while preserving historical roots."""
        if self.kind != "mapping":
            raise CatalogueIndexError("replace is supported only by mapping indexes")
        key = _validate_ref(key)
        value = _validate_ref(value)
        before = self.root.sha256
        owns_transaction = self._transaction_created is None
        if owns_transaction:
            self._begin_transaction()
        try:
            updated_root = self._planned_replace_root(key, value)
        except Exception:
            if owns_transaction:
                self._rollback_transaction()
                self._finish_transaction()
            raise
        # Replacement leaves keys, counts and subtree heights unchanged.
        self._publish_root(updated_root, None)
        if owns_transaction:
            self._finish_transaction()
        return self.root.sha256 != before

    def get(self, key: int | str) -> str | None:
        if self.kind == "ordered":
            if type(key) is not int or key < 0:
                raise CatalogueIndexError(
                    "ordered index keys must be non-negative integer sequences"
                )
        else:
            key = _validate_ref(key)

        ref = self.root
        depth = 0
        while True:
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            node = self._load(ref, is_root=(depth == 0))
            if node["leaf"]:
                entries = node["entries"]
                if self.kind == "membership":
                    at = bisect.bisect_left(entries, key)
                    if at < len(entries) and entries[at] == key:
                        return entries[at]
                else:
                    # Leaf entries are canonical two-item JSON lists. Search
                    # directly with a one-item list prefix instead of
                    # allocating a second list containing every leaf key.
                    at = bisect.bisect_left(entries, [key])
                    if at < len(entries) and entries[at][0] == key:
                        return entries[at][1]
                return None

            # Child descriptors are already sorted by their maximum key.
            # Binary-search them in place and materialize only the selected
            # NodeRef. Building a NodeRef for every sibling and a second
            # maxima array made each random lookup allocate O(fanout) objects.
            children = node["children"]
            low = 0
            high = len(children)
            while low < high:
                middle = (low + high) // 2
                if children[middle]["max"] < key:
                    low = middle + 1
                else:
                    high = middle
            if low == len(children) or key < children[low]["min"]:
                return None
            child = children[low]
            ref = NodeRef(
                child["sha256"],
                child["min"],
                child["max"],
                child["count"],
                child.get("height"),
            )
            depth += 1
    def iter_items(
        self,
        *,
        clear_cache_after_node: bool = False,
        require_uniform_depth: bool = False,
    ) -> Iterator[tuple[int | str, str]]:
        """Stream ordered leaf entries with optional whole-tree depth validation.

        With cache clearing enabled, node metadata is copied into a bounded
        traversal stack or the current bounded leaf batch before the caches
        are cleared. The optional uniform-depth check verifies the B+ invariant
        without materializing per-entry state; memory remains bounded by the
        traversal frontier.
        """
        if type(clear_cache_after_node) is not bool:
            raise CatalogueIndexError("clear_cache_after_node must be a boolean")
        if type(require_uniform_depth) is not bool:
            raise CatalogueIndexError("require_uniform_depth must be a boolean")
        pending = [(self.root, 0)]
        expected_leaf_depth: int | None = None
        while pending:
            ref, depth = pending.pop()
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            node = self._load(ref, is_root=(depth == 0))
            if node["leaf"]:
                if require_uniform_depth:
                    if expected_leaf_depth is None:
                        expected_leaf_depth = depth
                    elif depth != expected_leaf_depth:
                        raise CatalogueIndexError(
                            "index leaves are not at a uniform depth"
                        )
                if self.kind == "membership":
                    entries = tuple((digest, digest) for digest in node["entries"])
                else:
                    entries = tuple((key, value) for key, value in node["entries"])
                if clear_cache_after_node:
                    self.nodes.clear()
                    self.refs.clear()
                yield from entries
            else:
                children = tuple(
                    NodeRef(
                        item["sha256"],
                        item["min"],
                        item["max"],
                        item["count"],
                        item.get("height"),
                    )
                    for item in node["children"]
                )
                if clear_cache_after_node:
                    self.nodes.clear()
                    self.refs.clear()
                pending.extend((child, depth + 1) for child in reversed(children))
    def page(self, start: int, limit: int) -> list[tuple[int | str, str]]:
        """Read a bounded page from the ordered tree by zero-based ordinal."""
        if self.kind != "ordered":
            raise CatalogueIndexError("page reads are supported only by the ordered index")
        if (
            type(start) is not int
            or start < 0
            or type(limit) is not int
            or limit < 1
            or limit > MAX_PAGE_ENTRIES
        ):
            raise CatalogueIndexError("page start/limit are invalid or exceed the bounded page size")
        result: list[tuple[int | str, str]] = []
        self._collect(self.root, start, limit, result)
        return result

    def _collect(
        self,
        ref: NodeRef,
        skip: int,
        remaining: int,
        out: list[tuple[int | str, str]],
        *,
        depth: int = 0,
    ) -> None:
        if depth > MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree exceeds the configured height limit")
        if remaining <= 0 or skip >= ref.count:
            return
        node = self._load(ref, is_root=(depth == 0))
        if node["leaf"]:
            for key, value in node["entries"][skip:skip + remaining]:
                out.append((key, value))
            return
        for child_data in node["children"]:
            child = NodeRef(
                child_data["sha256"],
                child_data["min"],
                child_data["max"],
                child_data["count"],
                child_data.get("height"),
            )
            if skip >= child.count:
                skip -= child.count
                continue
            before = len(out)
            self._collect(child, skip, remaining, out, depth=depth + 1)
            remaining -= len(out) - before
            skip = 0
            if remaining <= 0:
                return
    @classmethod
    def bulk_load(
        cls,
        kind: str,
        items: Iterable[tuple[int | str, str]],
        *,
        leaf_capacity: int = 256,
        fanout: int = 128,
        height_metadata_enabled: bool = False,
    ) -> "PersistentBPlusTree":
        """Build a balanced tree from strictly increasing keys in linear time."""
        tree = cls(
            kind,
            leaf_capacity=leaf_capacity,
            fanout=fanout,
            height_metadata_enabled=height_metadata_enabled,
        )
        initial_root_sha = tree.root.sha256
        leaves: list[NodeRef] = []
        chunk: list[tuple[int | str, str]] = []
        previous: int | str | None = None
        seen = False
        expected_sequence = 0
        for key, value in items:
            if kind == "ordered":
                if type(key) is not int or key < 0:
                    raise CatalogueIndexError("ordered index keys must be non-negative integer sequences")
                if key != expected_sequence:
                    raise CatalogueIndexError("ordered bulk-load sequences must be contiguous from zero")
                expected_sequence += 1
                value = _validate_ref(value)
            elif kind == "membership":
                if not _safe_isinstance(key, str):
                    raise CatalogueIndexError("membership index keys must be strings")
                key = _validate_ref(key)
                value = _validate_ref(value)
                if key != value:
                    raise CatalogueIndexError("membership index key and value must be the same digest")
            else:
                if not _safe_isinstance(key, str):
                    raise CatalogueIndexError("mapping index keys must be SHA-256 references")
                key = _validate_ref(key)
                value = _validate_ref(value)
            if seen and key <= previous:
                raise CatalogueIndexError("bulk-load keys must be strictly increasing and unique")
            seen = True
            previous = key
            chunk.append((key, value))
            if len(chunk) == leaf_capacity:
                leaves.append(tree._store_leaf(chunk))
                chunk = []
        if chunk or not leaves:
            leaves.append(tree._store_leaf(chunk))

        level = leaves
        tree_height = 0
        while len(level) > 1:
            if tree_height >= MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError(
                    "index tree exceeds the configured height limit"
                )
            next_level: list[NodeRef] = []
            group_count = (len(level) + fanout - 1) // fanout
            base_size, remainder = divmod(len(level), group_count)
            offset = 0
            for group_index in range(group_count):
                group_size = base_size + (1 if group_index < remainder else 0)
                next_level.append(
                    tree._store_internal(
                        level[offset:offset + group_size],
                        is_root=(group_count == 1),
                    )
                )
                offset += group_size
            level = next_level
            tree_height += 1
        tree.root = level[0]
        tree._maximum_height_cache = (tree.root, tree_height)
        # The constructor creates an empty placeholder root. For a non-empty
        # bulk load the real root replaces it; do not retain or persist that
        # now-unreachable blob as a created index node.
        if tree.root.sha256 != initial_root_sha:
            tree.nodes.pop(initial_root_sha, None)
            tree.refs.pop(initial_root_sha, None)
            tree.created_nodes.pop(initial_root_sha, None)
        return tree

    @property
    def height(self) -> int:
        if self.root.height is not None:
            self._load(self.root, is_root=True)
            return self.root.height
        height = 0
        ref = self.root
        while True:
            if height > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            node = self._load(ref, is_root=(height == 0))
            if node["leaf"]:
                return height
            first = node["children"][0]
            ref = NodeRef(
                first["sha256"],
                first["min"],
                first["max"],
                first["count"],
                first.get("height"),
            )
            height += 1
    def validate(self, root_sha: str | None = None) -> NodeRef:
        """Verify hashes, node envelopes, ordering, ranges, fanout, and counts."""
        root_hash = self.root.sha256 if root_sha is None else _validate_ref(root_sha)
        root_ref = self.refs.get(root_hash)
        if root_ref is None:
            raise CatalogueIndexError("requested index root is missing")

        expected_leaf_depth: int | None = None

        def visit(ref: NodeRef, *, is_root: bool, depth: int = 0) -> NodeRef:
            nonlocal expected_leaf_depth
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            node = self._load(ref, is_root=is_root)
            if node["leaf"]:
                if expected_leaf_depth is None:
                    expected_leaf_depth = depth
                elif depth != expected_leaf_depth:
                    raise CatalogueIndexError(
                        "index leaves are not at a uniform depth"
                    )
                entries = node.get("entries")
                if not _safe_isinstance(entries, list) or len(entries) > self.leaf_capacity:
                    raise CatalogueIndexError("index leaf entry count is invalid")
                previous: int | str | None = None
                for item in entries:
                    if self.kind == "membership":
                        key = item
                        _validate_ref(key)
                    else:
                        if not _safe_isinstance(item, list) or len(item) != 2:
                            raise CatalogueIndexError(f"{self.kind} index leaf entry is malformed")
                        key, value = item
                        if self.kind == "ordered":
                            if type(key) is not int or key < 0:
                                raise CatalogueIndexError("ordered leaf key is invalid")
                        else:
                            _validate_ref(key)
                        _validate_ref(value)
                    if previous is not None and key <= previous:
                        raise CatalogueIndexError("index leaf keys are not strictly ordered")
                    if self.kind == "ordered" and previous is not None and key != previous + 1:
                        raise CatalogueIndexError("ordered leaf sequences are not contiguous")
                    previous = key
                if entries:
                    if self.kind == "membership":
                        minimum, maximum = entries[0], entries[-1]
                    else:
                        minimum, maximum = entries[0][0], entries[-1][0]
                else:
                    if not is_root:
                        raise CatalogueIndexError("non-root index leaf is empty")
                    minimum = maximum = 0 if self.kind == "ordered" else ""
                actual = NodeRef(
                    ref.sha256,
                    minimum,
                    maximum,
                    len(entries),
                    node.get("height"),
                )
            else:
                children_json = node.get("children")
                minimum_children = 2 if is_root else (self.fanout + 1) // 2
                if (
                    not _safe_isinstance(children_json, list)
                    or not minimum_children <= len(children_json) <= self.fanout
                ):
                    raise CatalogueIndexError("index internal fanout is invalid")
                children: list[NodeRef] = []
                total = 0
                for item in children_json:
                    expected_child_fields = {"count", "max", "min", "sha256"}
                    if "height" in node:
                        expected_child_fields.add("height")
                    if not _safe_isinstance(item, dict) or set(item) != expected_child_fields:
                        raise CatalogueIndexError("index child descriptor is malformed")
                    child = NodeRef(
                        item.get("sha256"),
                        item.get("min"),
                        item.get("max"),
                        item.get("count"),
                        item.get("height"),
                    )
                    if (
                        not _safe_isinstance(child.sha256, str)
                        or not SHA256_REF_RE.fullmatch(child.sha256)
                        or type(child.count) is not int
                        or child.count < 1
                    ):
                        raise CatalogueIndexError("index child identity/count is invalid")
                    if self.kind == "ordered":
                        if (
                            type(child.minimum) is not int
                            or type(child.maximum) is not int
                            or child.minimum < 0
                            or child.maximum < child.minimum
                        ):
                            raise CatalogueIndexError("ordered child range is invalid")
                    elif (
                        not _safe_isinstance(child.minimum, str)
                        or not _safe_isinstance(child.maximum, str)
                        or not SHA256_REF_RE.fullmatch(child.minimum)
                        or not SHA256_REF_RE.fullmatch(child.maximum)
                        or child.minimum > child.maximum
                    ):
                        raise CatalogueIndexError("membership child range is invalid")
                    actual_child = visit(child, is_root=False, depth=depth + 1)
                    if actual_child != child:
                        raise CatalogueIndexError("index child descriptor disagrees with its immutable node")
                    if children:
                        previous_child = children[-1]
                        if self.kind == "ordered":
                            if previous_child.maximum + 1 != child.minimum:
                                raise CatalogueIndexError("ordered child ranges are not contiguous")
                        elif previous_child.maximum >= child.minimum:
                            raise CatalogueIndexError("membership child ranges overlap")
                    children.append(child)
                    total += child.count
                if not children:
                    raise CatalogueIndexError("index internal node has no children")
                actual_height = (
                    children[0].height + 1
                    if children and children[0].height is not None
                    else None
                )
                actual = NodeRef(
                    ref.sha256,
                    children[0].minimum,
                    children[-1].maximum,
                    total,
                    actual_height,
                )
            if actual != ref:
                raise CatalogueIndexError("index node descriptor count/range mismatch")
            return actual

        return visit(root_ref, is_root=True, depth=0)
    def reachable_node_hashes(self, roots: Sequence[str] | None = None) -> set[str]:
        """Return hashes reachable from current or explicitly retained historical roots."""
        pending = (
            [(self.root.sha256, 0)]
            if roots is None
            else [(_validate_ref(root), 0) for root in roots]
        )
        reachable: set[str] = set()
        while pending:
            sha, depth = pending.pop()
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            if sha in reachable:
                continue
            raw = self.nodes.get(sha)
            if (
                raw is None
                or not _safe_isinstance(raw, bytes)
                or bytes.__len__(raw) > MAX_BLOB_BYTES
            ):
                raise CatalogueIndexError("historical root references a missing or corrupt node")
            raw = bytes.__bytes__(raw)
            if _digest(raw) != sha:
                raise CatalogueIndexError("historical root references a missing or corrupt node")
            reachable.add(sha)
            node = json.loads(raw.decode("utf-8"))
            if node.get("leaf") is False:
                pending.extend(
                    (item["sha256"], depth + 1)
                    for item in node.get("children", [])
                )
        return reachable
class CatalogueIndexPair:
    """Pair the ordered stream and unique membership index as one draft update.

    The wrapper plans both immutable paths before publishing either new root,
    mirroring the all-or-nothing catalogue/event commit boundary.
    """

    def __init__(self, ordered: PersistentBPlusTree, membership: PersistentBPlusTree) -> None:
        if ordered.kind != "ordered" or membership.kind != "membership":
            raise CatalogueIndexError("catalogue index requires ordered and membership trees")
        if (
            ordered.leaf_capacity != membership.leaf_capacity
            or ordered.fanout != membership.fanout
        ):
            raise CatalogueIndexError("paired catalogue trees must use identical node bounds")
        if ordered.root.count != membership.root.count:
            raise CatalogueIndexError("ordered and membership indexes have different entry counts")
        self.ordered = ordered
        self.membership = membership

    @classmethod
    def from_root_descriptor(
        cls,
        port: "CatalogueIndexReadPort",
        commit_sha: str,
        root_bytes: bytes,
        *,
        read_path_streaming: bool = False,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
        budgeted_reader: Any | None = None,
        network_backed: Any = _NETWORK_CLASSIFICATION_UNSET,
        branch_head_with_budget: Any | None = None,
        local_reader_snapshot: tuple[Any | None, Any | None] | None = None,
    ) -> "CatalogueIndexPair":
        """Open a lazy append view over a persisted immutable pair of roots."""
        if type(read_path_streaming) is not bool:
            raise CatalogueIndexError("streaming-read flag must be boolean")
        captured_reader = budgeted_reader
        captured_branch_head = branch_head_with_budget
        if captured_branch_head is not None and not callable(captured_branch_head):
            raise CatalogueIndexError(
                "catalogue pair budgeted branch-head capability is invalid"
            )
        if network_backed is _NETWORK_CLASSIFICATION_UNSET:
            try:
                if captured_reader is None:
                    network_backed, captured_reader, captured_branch_head = (
                        capture_gitdata_capabilities(port)
                    )
                else:
                    network_backed, _captured_reader, captured_branch_head = (
                        capture_gitdata_capabilities(
                            port,
                            read_file_streaming_with_budget=captured_reader,
                        )
                    )
            except GitDataError:
                raise CatalogueIndexError(
                    "catalogue pair adapter capabilities could not be captured"
                ) from None
        elif type(network_backed) is not bool:
            raise CatalogueIndexError(
                "catalogue pair network-backed classification is invalid"
            )
        if issubclass(type(port), GitHubGitDataPort):
            network_backed = True
        if network_backed and tree_get_budget is None:
            raise CatalogueIndexError(
                "network-backed Catalogue pairs require linked API/Tree GET budgets"
            )
        if tree_get_budget is not None:
            if captured_reader is None:
                try:
                    # Use the same static descriptor preflight as the primary
                    # GitData snapshot. A property/custom descriptor is
                    # advertised-but-unavailable; never retry it with getattr.
                    captured_reader, _reader_advertised = (
                        _capture_gitdata_budget_capability(
                            port,
                            "read_file_streaming_with_budget",
                        )
                    )
                except GitDataError:
                    raise CatalogueIndexError(
                        "bounded Catalogue page read capability could not be captured"
                    ) from None
            if not callable(captured_reader):
                raise CatalogueIndexError(
                    "bounded Catalogue page reads require read_file_streaming_with_budget()"
                )
        if local_reader_snapshot is not None and (
            type(local_reader_snapshot) is not tuple
            or len(local_reader_snapshot) != 2
            or any(
                reader is not None and not callable(reader)
                for reader in local_reader_snapshot
            )
        ):
            raise CatalogueIndexError("catalogue pair local reader snapshot is invalid")
        if tree_get_budget is None:
            if network_backed and local_reader_snapshot is not None:
                raise CatalogueIndexError(
                    "network-backed Catalogue pairs cannot use a local reader snapshot"
                )
            if local_reader_snapshot is None:
                local_reader_snapshot = capture_gitdata_local_readers(
                    port,
                    network_backed=network_backed,
                    read_path_streaming=read_path_streaming,
                )
        elif local_reader_snapshot is not None:
            raise CatalogueIndexError(
                "local Catalogue reader snapshot cannot be combined with a Tree GET budget"
            )
        # This reader validates only the supplied immutable root descriptor.
        # All actual node reads happen through the two trees below, which reuse
        # the same captured network snapshot, budget pair and exact-read callable.
        reader = PersistentCatalogueIndexReader(
            port,
            commit_sha,
            root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=captured_reader,
            network_backed=network_backed,
        )
        with gitdata_capability_context(
            port,
            snapshot=(network_backed, captured_reader, captured_branch_head),
        ):
            ordered = PersistentBPlusTree.from_persisted_root(
                "ordered",
                reader.ordered_root,
                leaf_capacity=reader.leaf_capacity,
                fanout=reader.fanout,
                port=port,
                commit_sha=commit_sha,
                node_path_prefix=INDEX_NODE_PATH_PREFIX,
                node_path_sharded=True,
                read_path_streaming=read_path_streaming,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                budgeted_reader=captured_reader,
                local_reader_snapshot=local_reader_snapshot,
            )
            membership = PersistentBPlusTree.from_persisted_root(
                "membership",
                reader.membership_root,
                leaf_capacity=reader.leaf_capacity,
                fanout=reader.fanout,
                port=port,
                commit_sha=commit_sha,
                node_path_prefix=INDEX_NODE_PATH_PREFIX,
                node_path_sharded=True,
                read_path_streaming=read_path_streaming,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                budgeted_reader=captured_reader,
                local_reader_snapshot=local_reader_snapshot,
            )
        return cls(ordered, membership)

    @property
    def created_nodes(self) -> dict[str, bytes]:
        return {
            **self.ordered.created_nodes,
            **self.membership.created_nodes,
        }

    @property
    def created_node_paths(self) -> dict[str, bytes]:
        """Return new blobs at the path layout selected by each exact root."""
        paths: dict[str, bytes] = {}
        for tree in (self.ordered, self.membership):
            for digest, raw in tree.created_nodes.items():
                path = catalogue_index_node_path(
                    digest,
                    sharded=tree._read_node_path_sharded,
                )
                if path in paths and paths[path] != raw:
                    raise CatalogueIndexError("created catalogue node path collision")
                paths[path] = raw
        return paths

    def append(self, digest: str) -> bool:
        digest = _validate_ref(digest)
        if self.membership.get(digest) is not None:
            return False

        ordered_started = False
        membership_started = False
        try:
            self.ordered._begin_transaction()
            ordered_started = True
            self.membership._begin_transaction()
            membership_started = True
            sequence = self.ordered.root.count
            ordered_root, ordered_height = self.ordered._planned_root(sequence, digest)
            membership_root, membership_height = self.membership._planned_root(digest, digest)
        except Exception:
            if membership_started:
                self.membership._rollback_transaction()
            if ordered_started:
                self.ordered._rollback_transaction()
            raise
        finally:
            if membership_started:
                self.membership._finish_transaction()
            if ordered_started:
                self.ordered._finish_transaction()

        self.ordered._publish_root(ordered_root, ordered_height)
        self.membership._publish_root(membership_root, membership_height)
        return True
    def validate(self) -> int:
        """Verify both roots and prove every ordered digest has one membership entry."""
        ordered_count = self.ordered.validate().count
        membership_count = self.membership.validate().count
        if ordered_count != membership_count:
            raise CatalogueIndexError("ordered and membership index counts disagree")
        membership_digests = {digest for digest, _value in self.membership.iter_items()}
        if len(membership_digests) != membership_count:
            raise CatalogueIndexError("membership index contains duplicate digest keys")
        expected_sequence = 0
        for sequence, digest in self.ordered.iter_items():
            if sequence != expected_sequence:
                raise CatalogueIndexError("ordered index sequence is not contiguous")
            if digest not in membership_digests:
                raise CatalogueIndexError("ordered entry is missing from the membership index")
            membership_digests.remove(digest)
            expected_sequence += 1
        if membership_digests:
            raise CatalogueIndexError("membership index contains entries absent from the ordered index")
        return ordered_count

    def root_descriptor(self) -> bytes:
        height_metadata_enabled = (
            self.ordered._height_metadata_enabled
            and self.membership._height_metadata_enabled
            and self.ordered.root.height is not None
            and self.membership.root.height is not None
        )
        if self.ordered._height_metadata_enabled != self.membership._height_metadata_enabled:
            raise CatalogueIndexError("paired catalogue trees use mixed node format versions")
        root = canonical_json_bytes(
            {
                "format": FORMAT_ROOT_HEIGHT if height_metadata_enabled else FORMAT_ROOT,
                "fanout": self.ordered.fanout,
                "leaf_capacity": self.ordered.leaf_capacity,
                "membership_key": "object-sha256-ascending-v1",
                "membership_root": self.membership.root.as_json(),
                "max_page_entries": MAX_PAGE_ENTRIES,
                "ordering": "append-sequence-ascending-v1",
                "ordered_root": self.ordered.root.as_json(),
                "record_count": self.ordered.root.count,
                "schema_version": 3 if height_metadata_enabled else 2,
            }
        )
        if len(root) > MAX_BLOB_BYTES:
            raise CatalogueIndexError("catalogue root descriptor exceeds the Git blob size limit")
        return root


def build_catalogue_indexes(
    digests: Sequence[str],
    *,
    leaf_capacity: int = 256,
    fanout: int = 128,
) -> tuple[PersistentBPlusTree, PersistentBPlusTree, bytes]:
    """Build the append-order and uniqueness indexes for synthetic SHA refs."""
    if not _safe_isinstance(digests, Sequence):
        raise CatalogueIndexError("digests must be a finite sequence")
    normalized_digests = [_validate_ref(item) for item in digests]
    if len(set(normalized_digests)) != len(normalized_digests):
        raise CatalogueIndexError("catalogue contains duplicate object SHA-256 references")

    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, digest) for sequence, digest in enumerate(normalized_digests)),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
        height_metadata_enabled=True,
    )
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        ((digest, digest) for digest in sorted(normalized_digests)),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
        height_metadata_enabled=True,
    )
    index = CatalogueIndexPair(ordered, membership)
    return ordered, membership, index.root_descriptor()
def encode_cursor(commit_sha: str, root_sha: str, next_sequence: int) -> str:
    if not _safe_isinstance(commit_sha, str) or str.__len__(commit_sha) != 40:
        raise CatalogueIndexError("cursor commit SHA is invalid")
    if not _safe_isinstance(root_sha, str) or str.__len__(root_sha) != 71:
        raise CatalogueIndexError("cursor root SHA is invalid")
    # Check fixed lengths through builtin descriptors before copying any
    # caller-owned str subclass, then normalize before regex or JSON work.
    commit_sha = str.__str__(commit_sha)
    root_sha = str.__str__(root_sha)
    if not GIT_SHA_RE.fullmatch(commit_sha):
        raise CatalogueIndexError("cursor commit SHA is invalid")
    if not SHA256_REF_RE.fullmatch(root_sha):
        raise CatalogueIndexError("cursor root SHA is invalid")
    if type(next_sequence) is not int or next_sequence < 0:
        raise CatalogueIndexError("cursor sequence is invalid")
    # Reject huge sequence integers without materializing their decimal form.
    if next_sequence > _MAX_CURSOR_SEQUENCE_VALUE:
        raise CatalogueIndexError(
            "cursor sequence exceeds the configured token payload limit"
        )
    payload = canonical_json_bytes(
        {
            "format": FORMAT_CURSOR,
            "memory_commit_sha": commit_sha,
            "next_sequence": next_sequence,
            "root_sha256": root_sha,
            "schema_version": 2,
        }
    )
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    if len(token) > _MAX_CURSOR_TOKEN_CHARS:
        raise CatalogueIndexError("cursor token exceeds the configured length limit")
    return token
def decode_cursor(token: str, *, expected_commit_sha: str, expected_root_sha: str) -> int:
    if not _safe_isinstance(expected_commit_sha, str) or str.__len__(expected_commit_sha) != 40:
        raise CatalogueIndexError("expected cursor commit SHA is invalid")
    if not _safe_isinstance(expected_root_sha, str) or str.__len__(expected_root_sha) != 71:
        raise CatalogueIndexError("expected cursor root SHA is invalid")
    if not _safe_isinstance(token, str):
        raise CatalogueIndexError("cursor token is empty")
    token_length = str.__len__(token)
    if token_length == 0:
        raise CatalogueIndexError("cursor token is empty")
    if token_length > _MAX_CURSOR_TOKEN_CHARS:
        raise CatalogueIndexError("cursor token exceeds the configured length limit")
    expected_commit_sha = str.__str__(expected_commit_sha)
    expected_root_sha = str.__str__(expected_root_sha)
    token = str.__str__(token)
    if not GIT_SHA_RE.fullmatch(expected_commit_sha):
        raise CatalogueIndexError("expected cursor commit SHA is invalid")
    if not SHA256_REF_RE.fullmatch(expected_root_sha):
        raise CatalogueIndexError("expected cursor root SHA is invalid")

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate cursor key")
            result[key] = value
        return result

    try:
        padding = "=" * (-len(token) % 4)
        raw = base64.b64decode(token + padding, altchars=b"-_", validate=True)
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        raise CatalogueIndexError("cursor token is malformed") from None

    try:
        canonical_value = canonical_json_bytes(value)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise CatalogueIndexError("cursor token is malformed") from None

    if (
        base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token
        or not _safe_isinstance(value, dict)
        or canonical_value != raw
        or set(value) != {
            "format",
            "memory_commit_sha",
            "next_sequence",
            "root_sha256",
            "schema_version",
        }
        or value.get("format") != FORMAT_CURSOR
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != 2
        or value.get("memory_commit_sha") != expected_commit_sha
        or value.get("root_sha256") != expected_root_sha
        or type(value.get("next_sequence")) is not int
        or value["next_sequence"] < 0
    ):
        raise CatalogueIndexError("cursor does not belong to the exact memory commit and index root")
    return value["next_sequence"]
_MAX_CATALOGUE_JSON_DEPTH = 64
_MAX_CATALOGUE_INTEGER_TOKEN_DIGITS = 4_300


def _catalogue_integer_decimal(value: int) -> str:
    """Format a bounded integer without CPython's process-wide digit limit."""
    negative = value < 0
    remaining = -value if negative else value
    if remaining == 0:
        return "0"
    chunks: list[int] = []
    while remaining:
        remaining, chunk = divmod(remaining, 1_000_000_000)
        chunks.append(chunk)
    prefix = "-" if negative else ""
    return prefix + str(chunks[-1]) + "".join(
        f"{chunk:09d}" for chunk in reversed(chunks[:-1])
    )


def _strict_canonical_json_bytes(value: Any) -> bytes:
    """Canonicalize parsed JSON while keeping large-integer formatting local."""
    def encode(item: Any, depth: int = 0) -> bytes:
        if depth > _MAX_CATALOGUE_JSON_DEPTH:
            raise ValueError("JSON nesting exceeds the configured depth limit")
        if item is None:
            return b"null"
        if item is True:
            return b"true"
        if item is False:
            return b"false"
        if type(item) is int:
            return _catalogue_integer_decimal(item).encode("ascii")
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError("non-finite JSON number")
            return json.dumps(
                item,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        if type(item) is str:
            return canonical_json_bytes(item)
        if type(item) is list:
            result = b"[" + b",".join(encode(child, depth + 1) for child in item) + b"]"
            if len(result) > MAX_BLOB_BYTES:
                raise ValueError("canonical JSON exceeds the Git blob size limit")
            return result
        if type(item) is dict:
            members: list[bytes] = []
            for key in sorted(item):
                if type(key) is not str:
                    raise ValueError("JSON object key is not a built-in string")
                members.append(
                    canonical_json_bytes(key) + b":" + encode(item[key], depth + 1)
                )
            result = b"{" + b",".join(members) + b"}"
            if len(result) > MAX_BLOB_BYTES:
                raise ValueError("canonical JSON exceeds the Git blob size limit")
            return result
        raise ValueError("unsupported parsed JSON value")

    return encode(value)


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if not _safe_isinstance(raw, bytes) or bytes.__len__(raw) > MAX_BLOB_BYTES:
        raise CatalogueIndexError(f"{label} is not valid unambiguous UTF-8 JSON")
    raw = bytes.__bytes__(raw)

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def preflight_json_depth(text: str) -> None:
        depth = 0
        in_string = False
        escaped = False
        for character in text:
            if in_string:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    in_string = False
                continue
            if character == '"':
                in_string = True
            elif character == "{" or character == "[":
                depth += 1
                if depth > _MAX_CATALOGUE_JSON_DEPTH:
                    raise ValueError("JSON nesting exceeds the configured depth limit")
            elif character == "}" or character == "]":
                if depth:
                    depth -= 1

    def parse_integer(token: str) -> int:
        negative = token.startswith("-")
        digits = token[1:] if negative else token
        if len(digits) > _MAX_CATALOGUE_INTEGER_TOKEN_DIGITS:
            raise ValueError("JSON integer exceeds the configured digit limit")
        value = 0
        for offset in range(0, len(digits), 9):
            chunk = digits[offset:offset + 9]
            value = value * (10 ** len(chunk)) + int(chunk)
        return -value if negative else value

    def parse_float(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("JSON number is outside the finite float range")
        return value

    def reject_constant(token: str) -> None:
        raise ValueError(f"{token} is not a JSON number")

    try:
        text = raw.decode("utf-8", errors="strict")
        preflight_json_depth(text)
        value = json.loads(
            text,
            object_pairs_hook=reject_duplicate_keys,
            parse_int=parse_integer,
            parse_float=parse_float,
            parse_constant=reject_constant,
        )
        if not _safe_isinstance(value, dict):
            raise ValueError("root JSON value must be an object")
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        raise CatalogueIndexError(
            f"{label} is not valid unambiguous UTF-8 JSON or exceeds parser bounds"
        ) from None

    try:
        canonical = _strict_canonical_json_bytes(value)
    except Exception:
        # Parsing succeeded. A canonicalizer failure is an integrity failure,
        # not a malformed JSON parser failure. Keep the two boundaries distinct.
        raise CatalogueIndexError(f"{label} is not canonical JSON") from None
    if canonical != raw:
        raise CatalogueIndexError(f"{label} is not canonical JSON")
    return value


class CatalogueIndexReadPort:
    """Structural protocol for an exact-commit, read-only GitDataPort."""

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        raise NotImplementedError


class PersistentCatalogueIndexReader:
    """Read bounded legacy-v2 and height-aware v3 catalogue pages from one Git commit.

    The root descriptor is supplied from the catalogue already read at
    commit_sha. Each requested tree node is fetched by its content digest from
    the same commit. Page reads do not load preceding payload objects or
    materialize the complete index.
    """

    def __init__(
        self,
        port: CatalogueIndexReadPort,
        commit_sha: str,
        root_bytes: bytes,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
        budgeted_reader: Any = _NETWORK_CLASSIFICATION_UNSET,
        network_backed: Any = _NETWORK_CLASSIFICATION_UNSET,
    ) -> None:
        commit_sha = _normalize_commit_sha(commit_sha)
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise CatalogueIndexError("catalogue page Tree GET budget is invalid")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise CatalogueIndexError("catalogue page API GET budget is invalid")
        if (tree_get_budget is None) != (request_budget is None):
            raise CatalogueIndexError("catalogue page requires a linked API/Tree GET budget pair")
        if tree_get_budget is not None:
            try:
                from .github_gitdata import _validate_tree_request_budget_chain
                _validate_tree_request_budget_chain(tree_get_budget, request_budget)
            except ValueError:
                raise CatalogueIndexError(
                    "catalogue page Tree GET budget is not linked to its API budget"
                ) from None
        if network_backed is _NETWORK_CLASSIFICATION_UNSET or budgeted_reader is _NETWORK_CLASSIFICATION_UNSET:
            try:
                if budgeted_reader is _NETWORK_CLASSIFICATION_UNSET:
                    captured_network_backed, captured_budgeted_reader, _branch_head_reader = (
                        capture_gitdata_capabilities(port)
                    )
                    budgeted_reader = captured_budgeted_reader
                else:
                    captured_network_backed, _captured_reader, _branch_head_reader = (
                        capture_gitdata_capabilities(
                            port,
                            read_file_streaming_with_budget=budgeted_reader,
                        )
                    )
            except GitDataError:
                raise CatalogueIndexError(
                    "catalogue page adapter capabilities could not be captured"
                ) from None
            if network_backed is _NETWORK_CLASSIFICATION_UNSET:
                network_backed = captured_network_backed
            elif type(network_backed) is not bool:
                raise CatalogueIndexError(
                    "catalogue page adapter network classification is invalid"
                )
            else:
                network_backed = network_backed or captured_network_backed
        elif type(network_backed) is not bool:
            raise CatalogueIndexError(
                "catalogue page adapter network classification is invalid"
            )
        if issubclass(type(port), GitHubGitDataPort):
            # Never allow a caller-supplied snapshot to downgrade the concrete
            # GitHub adapter's known network-backed classification.
            network_backed = True
        if tree_get_budget is not None:
            if not callable(budgeted_reader):
                raise CatalogueIndexError(
                    "bounded Catalogue page reads require read_file_streaming_with_budget()"
                )
        elif budgeted_reader is not None:
            raise CatalogueIndexError(
                "budgeted Catalogue page reader requires an invocation Tree GET budget"
            )
        if not _safe_isinstance(root_bytes, bytes):
            raise CatalogueIndexError("catalogue index root is empty or exceeds the Git blob size limit")
        root_size = bytes.__len__(root_bytes)
        if root_size == 0 or root_size > MAX_BLOB_BYTES:
            raise CatalogueIndexError("catalogue index root is empty or exceeds the Git blob size limit")
        root_bytes = bytes.__bytes__(root_bytes)
        root = _strict_json_object(root_bytes, "catalogue index root")
        required = {
            "fanout",
            "format",
            "leaf_capacity",
            "membership_key",
            "membership_root",
            "max_page_entries",
            "ordering",
            "ordered_root",
            "record_count",
            "schema_version",
        }
        root_format = root.get("format")
        height_metadata_enabled = root_format == FORMAT_ROOT_HEIGHT
        if (
            set(root) != required
            or root_format not in {FORMAT_ROOT, FORMAT_ROOT_HEIGHT}
            or type(root.get("schema_version")) is not int
            or root.get("schema_version") != (3 if height_metadata_enabled else 2)
            or type(root.get("fanout")) is not int
            or root["fanout"] < (3 if height_metadata_enabled else 2)
            or type(root.get("leaf_capacity")) is not int
            or root["leaf_capacity"] < 2
            or type(root.get("max_page_entries")) is not int
            or not 1 <= root["max_page_entries"] <= MAX_PAGE_ENTRIES
            or type(root.get("record_count")) is not int
            or root["record_count"] < 0
            or root.get("membership_key") != "object-sha256-ascending-v1"
            or root.get("ordering") != "append-sequence-ascending-v1"
        ):
            raise CatalogueIndexError("catalogue index root descriptor is malformed")
        self.port = port
        self.commit_sha = commit_sha
        self._tree_get_budget = tree_get_budget
        self._request_budget = request_budget
        self._budgeted_reader = budgeted_reader
        self._network_backed = network_backed
        self.root_bytes = root_bytes
        self.root_sha = _digest(root_bytes)
        self.fanout = root["fanout"]
        self.leaf_capacity = root["leaf_capacity"]
        self.max_page_entries = root["max_page_entries"]
        self.record_count = root["record_count"]
        self.height_metadata_enabled = height_metadata_enabled
        self._node_path_sharded_by_kind = {"ordered": True, "membership": True}
        self.ordered_root = self._parse_ref(root["ordered_root"], "ordered root")
        self.membership_root = self._parse_ref(root["membership_root"], "membership root")
        if height_metadata_enabled != (
            self.ordered_root.height is not None and self.membership_root.height is not None
        ):
            raise CatalogueIndexError("catalogue root height metadata is missing or mixed")
        if not height_metadata_enabled and (
            self.ordered_root.height is not None
            or self.membership_root.height is not None
        ):
            raise CatalogueIndexError("legacy catalogue root cannot carry v3 height metadata")
        if self.ordered_root.count != self.record_count or self.membership_root.count != self.record_count:
            raise CatalogueIndexError("catalogue index root counts disagree")
        if self.record_count:
            if (
                type(self.ordered_root.minimum) is not int
                or type(self.ordered_root.maximum) is not int
                or self.ordered_root.minimum != 0
                or self.ordered_root.maximum != self.record_count - 1
            ):
                raise CatalogueIndexError("ordered root range disagrees with its record count")
            _validate_ref(self.membership_root.minimum)
            _validate_ref(self.membership_root.maximum)
            if self.membership_root.minimum > self.membership_root.maximum:
                raise CatalogueIndexError("membership root range is invalid")
        else:
            if (self.ordered_root.minimum, self.ordered_root.maximum) != (0, 0):
                raise CatalogueIndexError("empty ordered root range is invalid")
            if (self.membership_root.minimum, self.membership_root.maximum) != ("", ""):
                raise CatalogueIndexError("empty membership root range is invalid")

        self._read_snapshot = (
            self.port,
            self.commit_sha,
            self._tree_get_budget,
            self._request_budget,
            self._budgeted_reader,
            self._network_backed,
            self.root_bytes,
            self.root_sha,
            self.fanout,
            self.leaf_capacity,
            self.max_page_entries,
            self.record_count,
            self.height_metadata_enabled,
            self.ordered_root,
            self.membership_root,
        )

    def _validate_read_snapshot(self) -> None:
        snapshot = getattr(self, "_read_snapshot", None)
        current = (
            self.port,
            self.commit_sha,
            self._tree_get_budget,
            self._request_budget,
            self._budgeted_reader,
            self._network_backed,
            self.root_bytes,
            self.root_sha,
            self.fanout,
            self.leaf_capacity,
            self.max_page_entries,
            self.record_count,
            self.height_metadata_enabled,
            self.ordered_root,
            self.membership_root,
        )
        if (
            type(snapshot) is not tuple
            or len(snapshot) != len(current)
            or any(value is not expected for value, expected in zip(current, snapshot))
        ):
            raise CatalogueIndexError(
                "persistent Catalogue reader exact-commit/budget snapshot was replaced"
            )
        tree_budget = self._tree_get_budget
        request_budget = self._request_budget
        if tree_budget is None:
            if request_budget is not None or self._budgeted_reader is not None:
                raise CatalogueIndexError(
                    "persistent Catalogue reader requires a linked API/Tree GET budget pair"
                )
            if self._network_backed:
                raise CatalogueIndexError(
                    "network-backed Catalogue pages require linked API/Tree GET budgets and budgeted exact reads"
                )
            return
        try:
            from .github_gitdata import _validate_tree_request_budget_chain
            _validate_tree_request_budget_chain(tree_budget, request_budget)
        except ValueError:
            raise CatalogueIndexError(
                "persistent Catalogue reader lost its exact linked API/Tree GET budget pair"
            ) from None
        if not callable(self._budgeted_reader):
            raise CatalogueIndexError(
                "persistent Catalogue reader lost its exact linked API/Tree GET budget pair"
            )

    @staticmethod
    def _parse_ref(value: Any, label: str) -> NodeRef:
        if not _safe_isinstance(value, dict) or set(value) not in (
            {"count", "max", "min", "sha256"},
            {"count", "height", "max", "min", "sha256"},
        ):
            raise CatalogueIndexError(f"{label} descriptor is malformed")
        ref = NodeRef(
            value["sha256"],
            value["min"],
            value["max"],
            value["count"],
            value.get("height"),
        )
        if (
            not _safe_isinstance(ref.sha256, str)
            or not SHA256_REF_RE.fullmatch(ref.sha256)
            or type(ref.count) is not int
            or ref.count < 0
            or (
                ref.height is not None
                and (
                    type(ref.height) is not int
                    or not 0 <= ref.height <= MAX_INDEX_TREE_HEIGHT
                )
            )
        ):
            raise CatalogueIndexError(f"{label} identity/count/height is invalid")
        return ref

    def _read_node(self, ref: NodeRef, kind: str, *, is_root: bool = False) -> dict[str, Any]:
        self._validate_read_snapshot()
        if kind not in {"ordered", "membership"}:
            raise CatalogueIndexError("requested catalogue index kind is invalid")
        if kind == "ordered" and (
            type(ref.minimum) is not int
            or type(ref.maximum) is not int
            or ref.count < 0
            or (
                ref.count == 0
                and (ref.minimum, ref.maximum) != (0, 0)
            )
            or (
                ref.count > 0
                and (
                    ref.maximum < ref.minimum
                    or ref.maximum - ref.minimum + 1 != ref.count
                )
            )
        ):
            raise CatalogueIndexError(
                "ordered index child count does not match its contiguous sequence range"
            )
        path = catalogue_index_node_path(
            ref.sha256,
            sharded=self._node_path_sharded_by_kind[kind],
        )
        if not path.startswith(INDEX_NODE_PATH_PREFIX) or ".." in path.split("/"):
            raise CatalogueIndexError("index node path escaped the fixed index prefix")
        if self._network_backed and self._tree_get_budget is None:
            raise CatalogueIndexError(
                "network-backed Catalogue pages require linked API/Tree GET budgets and budgeted exact reads"
            )
        if self._tree_get_budget is not None:
            budgeted_reader = self._budgeted_reader
            if not callable(budgeted_reader):
                raise CatalogueIndexError(
                    "bounded Catalogue page reads require read_file_streaming_with_budget()"
                )

            def read_exact(node_path: str) -> bytes | None:
                return budgeted_reader(
                    self.commit_sha,
                    node_path,
                    tree_get_budget=self._tree_get_budget,
                    request_budget=self._request_budget,
                )
        else:
            streaming_reader = getattr(self.port, "read_file_streaming", None)

            def read_exact(node_path: str) -> bytes | None:
                if callable(streaming_reader):
                    return streaming_reader(self.commit_sha, node_path)
                return self.port.read_file(self.commit_sha, node_path)

        raw = read_exact(path)
        if raw is None and is_root and self._node_path_sharded_by_kind[kind]:
            legacy_path = catalogue_index_node_path(ref.sha256, sharded=False)
            raw = read_exact(legacy_path)
            if raw is not None:
                path = legacy_path
                if is_root:
                    self._node_path_sharded_by_kind[kind] = False
        if not _safe_isinstance(raw, bytes):
            raise CatalogueIndexError("referenced index node is missing or exceeds the Git blob limit")
        raw_size = bytes.__len__(raw)
        if raw_size == 0 or raw_size > MAX_BLOB_BYTES:
            raise CatalogueIndexError("referenced index node is missing or exceeds the Git blob limit")
        raw = bytes.__bytes__(raw)
        if _digest(raw) != ref.sha256:
            raise CatalogueIndexError("referenced index node digest verification failed")
        node = _strict_json_object(raw, "catalogue index node")
        leaf = node.get("leaf")
        expected_fields = {
            "entries" if leaf is True else "children",
            "format",
            "kind",
            "leaf",
            "schema_version",
        }
        has_height = "height" in node
        if has_height:
            expected_fields.add("height")
        if (
            set(node) != expected_fields
            or has_height != self.height_metadata_enabled
            or node.get("format")
            != (FORMAT_NODE_HEIGHT if has_height else FORMAT_NODE)
            or type(node.get("schema_version")) is not int
            or node.get("schema_version") != (3 if has_height else 2)
            or node.get("kind") != kind
            or type(leaf) is not bool
        ):
            raise CatalogueIndexError("index node envelope is malformed")

        node_height = node.get("height") if has_height else None
        if has_height:
            if (
                type(node_height) is not int
                or not 0 <= node_height <= MAX_INDEX_TREE_HEIGHT
                or (ref.height is not None and ref.height != node_height)
            ):
                raise CatalogueIndexError("index node authenticated height is invalid")
        elif ref.height is not None:
            raise CatalogueIndexError("index node is missing its parent-authenticated height")

        if leaf:
            if has_height and node_height != 0:
                raise CatalogueIndexError("index leaf authenticated height must be zero")
            entries = node["entries"]
            if not _safe_isinstance(entries, list) or len(entries) > self.leaf_capacity:
                raise CatalogueIndexError("index leaf entry count is invalid")
            previous: int | str | None = None
            for item in entries:
                if kind == "ordered":
                    if not _safe_isinstance(item, list) or len(item) != 2:
                        raise CatalogueIndexError("ordered leaf entry is malformed")
                    key, value = item
                    if type(key) is not int or key < 0:
                        raise CatalogueIndexError("ordered leaf sequence is invalid")
                    _validate_ref(value)
                else:
                    key = item
                    _validate_ref(key)
                if previous is not None and key <= previous:
                    raise CatalogueIndexError("index leaf keys are not strictly ordered")
                if kind == "ordered" and previous is not None and key != previous + 1:
                    raise CatalogueIndexError("ordered leaf sequence is not contiguous")
                previous = key
            if entries:
                minimum, maximum = (
                    (entries[0], entries[-1])
                    if kind == "membership"
                    else (entries[0][0], entries[-1][0])
                )
            else:
                if not is_root:
                    raise CatalogueIndexError("non-root index leaf is empty")
                minimum, maximum = ((0, 0) if kind == "ordered" else ("", ""))
            actual = NodeRef(
                ref.sha256,
                minimum,
                maximum,
                len(entries),
                node_height,
            )
        else:
            if has_height and node_height < 1:
                raise CatalogueIndexError("index internal node authenticated height is invalid")
            children = node["children"]
            minimum_children = 2 if is_root else (self.fanout + 1) // 2
            if (
                not _safe_isinstance(children, list)
                or not minimum_children <= len(children) <= self.fanout
            ):
                raise CatalogueIndexError("index internal node fanout is invalid")
            child_refs = [self._parse_ref(child, "child") for child in children]
            total = 0
            for child in child_refs:
                if (
                    has_height
                    and (
                        type(child.height) is not int
                        or child.height != node_height - 1
                    )
                ) or (not has_height and child.height is not None):
                    raise CatalogueIndexError(
                        "index child authenticated height disagrees with its parent"
                    )
                if child.count < 1:
                    raise CatalogueIndexError("index child count must be positive")
                if kind == "ordered":
                    if (
                        type(child.minimum) is not int
                        or type(child.maximum) is not int
                        or child.minimum < 0
                        or child.maximum < child.minimum
                    ):
                        raise CatalogueIndexError("ordered child range descriptor is invalid")
                elif (
                    not _safe_isinstance(child.minimum, str)
                    or not _safe_isinstance(child.maximum, str)
                    or not SHA256_REF_RE.fullmatch(child.minimum)
                    or not SHA256_REF_RE.fullmatch(child.maximum)
                    or child.minimum > child.maximum
                ):
                    raise CatalogueIndexError("membership child range descriptor is invalid")
            for previous, child in zip(child_refs, child_refs[1:]):
                if kind == "ordered":
                    if (
                        type(previous.minimum) is not int
                        or type(previous.maximum) is not int
                        or type(child.minimum) is not int
                        or type(child.maximum) is not int
                        or previous.maximum + 1 != child.minimum
                    ):
                        raise CatalogueIndexError("ordered child ranges are invalid or non-contiguous")
                elif (
                    not _safe_isinstance(previous.minimum, str)
                    or not _safe_isinstance(previous.maximum, str)
                    or not _safe_isinstance(child.minimum, str)
                    or not _safe_isinstance(child.maximum, str)
                    or not SHA256_REF_RE.fullmatch(previous.minimum)
                    or not SHA256_REF_RE.fullmatch(previous.maximum)
                    or not SHA256_REF_RE.fullmatch(child.minimum)
                    or not SHA256_REF_RE.fullmatch(child.maximum)
                    or previous.maximum >= child.minimum
                ):
                    raise CatalogueIndexError("membership child ranges are invalid or overlapping")
            for child in child_refs:
                total += child.count
            actual = NodeRef(
                ref.sha256,
                child_refs[0].minimum,
                child_refs[-1].maximum,
                total,
                node_height,
            )
        if actual != ref:
            raise CatalogueIndexError("index node count/range disagrees with its parent descriptor")
        return node

    def page(self, start: int, limit: int) -> list[tuple[int, str]]:
        """Read at most limit ordered references from this exact commit."""
        self._validate_read_snapshot()
        if (
            type(start) is not int
            or start < 0
            or type(limit) is not int
            or not 1 <= limit <= self.max_page_entries
        ):
            raise CatalogueIndexError("catalogue page bounds are invalid")
        if start > self.record_count:
            raise CatalogueIndexError("catalogue page start exceeds the record count")
        if start == self.record_count:
            return []
        out: list[tuple[int, str]] = []
        self._collect_page(self.ordered_root, start, limit, out, is_root=True, depth=0)
        return out
    def _collect_page(
        self,
        ref: NodeRef,
        skip: int,
        remaining: int,
        out: list[tuple[int, str]],
        *,
        is_root: bool = False,
        depth: int = 0,
    ) -> None:
        if depth > MAX_INDEX_TREE_HEIGHT:
            raise CatalogueIndexError("index tree exceeds the configured height limit")
        if remaining <= 0 or skip >= ref.count:
            return
        node = self._read_node(ref, "ordered", is_root=is_root)
        if node["leaf"]:
            for sequence, digest in node["entries"][skip:skip + remaining]:
                out.append((sequence, digest))
            return
        for child in node["children"]:
            child_ref = self._parse_ref(child, "child")
            if skip >= child_ref.count:
                skip -= child_ref.count
                continue
            before = len(out)
            self._collect_page(child_ref, skip, remaining, out, depth=depth + 1)
            remaining -= len(out) - before
            skip = 0
            if remaining <= 0:
                return
    def contains(self, digest: str) -> bool:
        """Check membership by following one root-to-leaf path at the pinned commit."""
        self._validate_read_snapshot()
        digest = _validate_ref(digest)
        ref = self.membership_root
        is_root = True
        depth = 0
        while True:
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueIndexError("index tree exceeds the configured height limit")
            node = self._read_node(ref, "membership", is_root=is_root)
            if node["leaf"]:
                keys = node["entries"]
                at = bisect.bisect_left(keys, digest)
                return at < len(keys) and keys[at] == digest
            child_refs = [self._parse_ref(child, "child") for child in node["children"]]
            maxima = [child.maximum for child in child_refs]
            at = bisect.bisect_left(maxima, digest)
            if at == len(child_refs) or digest < child_refs[at].minimum:
                return False
            ref = child_refs[at]
            is_root = False
            depth += 1
    def cursor(self, next_sequence: int) -> str:
        """Create a continuation token pinned to this exact commit and root descriptor."""
        self._validate_read_snapshot()
        if type(next_sequence) is not int or not 0 <= next_sequence <= self.record_count:
            raise CatalogueIndexError("cursor sequence is outside the catalogue record count")
        return encode_cursor(self.commit_sha, self.root_sha, next_sequence)

    def page_from_cursor(self, token: str, limit: int) -> dict[str, Any]:
        """Read one page and return a cursor for the same exact memory snapshot."""
        self._validate_read_snapshot()
        start = decode_cursor(
            token,
            expected_commit_sha=self.commit_sha,
            expected_root_sha=self.root_sha,
        )
        items = self.page(start, limit)
        next_sequence = start + len(items)
        next_token = self.cursor(next_sequence) if next_sequence < self.record_count else None
        return {"items": items, "next_cursor": next_token}
