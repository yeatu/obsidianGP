"""Exact-commit reachability audit for retained candidate B+ index roots.

Every canonical root descriptor retained below the candidate root namespaces is
treated as a historical root. The audit recursively validates its B+ nodes and
reconciles the union of reachable node digests with the physical node files.
Temporary SQLite tables keep repository-wide identity bookkeeping off the
Python heap; node bytes are read through exact Git blob entries when available.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
import tempfile
from typing import Any, Callable, Iterator, Mapping, Protocol

from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import (
    CatalogueIndexError,
    GIT_SHA_RE,
    INDEX_NODE_PATH_PREFIX,
    MAX_CATALOGUE_NODE_FILES_PER_SHARD,
    MAX_PAGE_ENTRIES,
    NodeRef,
    PersistentBPlusTree,
    PersistentCatalogueIndexReader,
    SHA256_REF_RE,
)
from .catalogue_object_audit import CATALOGUE_FAMILIES, CATALOGUE_V2_PATH
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_LEDGER_ROOT_PATH_PREFIX,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    event_id_key,
    event_ledger_root_path,
    event_sequence_key,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    facet_assignment_lineage_root_path,
    validate_facet_assignment_lineage_head,
)
from .github_gitdata import (
    MAX_BLOB_BYTES,
    MAX_PENDING_TREE_NODES,
    GitBlobEntry,
    MEMORY_BRANCH,
    MEMORY_ROOT,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)


CATALOGUE_NODE_PREFIXES = tuple(dict.fromkeys((
    INDEX_NODE_PATH_PREFIX,
    "memory/v1/catalogue/index-nodes/sha256/",
)))
EVENT_NODE_PREFIXES = (EVENT_LEDGER_NODE_PATH_PREFIX,)
LINEAGE_NODE_PREFIXES = (FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,)
# Keep the auditor's path gate independent of adapter implementation.
# This intentionally matches GitData's 4,096-character memory-path ceiling.
# Keep aligned with GitData's 4,096-character memory-path contract while
# validating adapter output independently at the Auditor boundary.
MAX_HISTORICAL_AUDIT_PATH_LENGTH = 4_096
# Bound the combined UTF-8 path bytes retained in the disk-backed inventory.
MAX_HISTORICAL_INDEX_AUDIT_PATH_BYTES = 512 * 1024 * 1024
MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS = 4_096
MAX_HISTORICAL_INDEX_AUDIT_API_GETS = 4_096
# Leave headroom below GitHub's 900 REST secondary-limit points per minute.
DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS = 800
# Bound every retained B+ root traversal independently of the inventory frontier.
MAX_HISTORICAL_INDEX_TREE_HEIGHT = 64

CATALOGUE_ROOT_PREFIXES = tuple(
    (
        f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/",
        family,
    )
    for family in CATALOGUE_FAMILIES
)


class HistoricalIndexAuditError(RuntimeError):
    """A retained candidate B+ root or immutable node failed exact-commit audit."""


class HistoricalIndexAuditPort(Protocol):
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]: ...


@dataclass(frozen=True, slots=True)
class HistoricalIndexAuditResult:
    """Content-free summary of one complete retained-root reachability audit."""

    commit_sha: str
    root_descriptor_count: int
    catalogue_root_descriptor_count: int
    event_ledger_root_descriptor_count: int
    facet_lineage_root_descriptor_count: int
    node_file_count: int
    reachable_node_count: int
    orphan_node_count: int
    node_total_bytes: int
    namespace_node_counts: tuple[tuple[str, int], ...]
    tree_get_attempts: int
    api_get_attempts: int


@dataclass(frozen=True, slots=True)
class _HistoricalIndexAuditAdapterCapabilities:
    """One immutable snapshot of the adapter surface used by a single audit."""

    network_backed: bool
    iter_file_entries: Callable[..., Any] | None
    read_blob_entry: Callable[..., Any] | None
    read_file_streaming_with_budget: Callable[..., Any] | None
    iter_paths: Callable[..., Any] | None
    read_file_streaming: Callable[..., Any] | None
    read_file: Callable[..., Any] | None
    lookup_errors: frozenset[str]


def _snapshot_historical_index_audit_capabilities(
    port: object,
) -> _HistoricalIndexAuditAdapterCapabilities:
    """Resolve adapter markers and read capabilities once before any I/O."""
    marker_values: list[object] = []
    marker_lookup_failed = False
    for marker in ("network_backed", "is_network_backed"):
        try:
            marker_values.append(getattr(port, marker, None))
        except Exception:
            marker_lookup_failed = True
            break

    capability_names = (
        "iter_file_entries",
        "read_blob_entry",
        "read_file_streaming_with_budget",
    )
    required_capabilities = {
        "iter_file_entries",
        "read_blob_entry",
        "read_file_streaming_with_budget",
    }
    resolved: dict[str, Callable[..., Any] | None] = {}
    lookup_errors: set[str] = set()
    for name in capability_names:
        try:
            value = getattr(port, name, None)
        except Exception:
            if name in required_capabilities:
                raise HistoricalIndexAuditError(
                    "historical index audit adapter capability lookup failed"
                ) from None
            lookup_errors.add(name)
            value = None
        resolved[name] = value if callable(value) else None

    # Inspect the concrete runtime type; isinstance() may invoke a caller-controlled __class__ property.
    if issubclass(type(port), GitHubGitDataPort) or marker_lookup_failed:
        network_backed = True
    elif any(value is True for value in marker_values):
        network_backed = True
    elif any(value is False for value in marker_values):
        network_backed = False
    else:
        try:
            branch_head_reader = getattr(port, "branch_head_with_budget", None)
        except Exception:
            network_backed = True
        else:
            network_backed = (
                callable(branch_head_reader)
                or resolved["read_file_streaming_with_budget"] is not None
                or resolved["iter_file_entries"] is not None
                or resolved["read_blob_entry"] is not None
            )

    # Only resolve local path-based fallbacks when this adapter is local
    # and does not expose the immutable Git blob-entry interface. When blob
    # entries exist they already provide both paths and bytes; when a
    # budget-aware exact reader exists it replaces the unbudgeted local readers.
    if (
        not network_backed
        and resolved["iter_file_entries"] is None
        and resolved["read_blob_entry"] is None
    ):
        try:
            value = getattr(port, "iter_paths", None)
        except Exception:
            lookup_errors.add("iter_paths")
            value = None
        resolved["iter_paths"] = value if callable(value) else None

        if resolved["read_file_streaming_with_budget"] is None:
            for name in ("read_file_streaming", "read_file"):
                try:
                    value = getattr(port, name, None)
                except Exception:
                    lookup_errors.add(name)
                    value = None
                resolved[name] = value if callable(value) else None

    return _HistoricalIndexAuditAdapterCapabilities(
        network_backed=network_backed,
        iter_file_entries=resolved["iter_file_entries"],
        read_blob_entry=resolved["read_blob_entry"],
        read_file_streaming_with_budget=resolved["read_file_streaming_with_budget"],
        iter_paths=resolved.get("iter_paths"),
        read_file_streaming=resolved.get("read_file_streaming"),
        read_file=resolved.get("read_file"),
        lookup_errors=frozenset(lookup_errors),
    )


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate JSON key")
            value[key] = item
        return value

    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicates,
        )
        if not isinstance(value, dict) or canonical_json_bytes(value) != raw:
            raise ValueError("non-canonical object")
        return value
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        raise HistoricalIndexAuditError(
            f"{label} is not a canonical UTF-8 JSON object"
        ) from None


def _digest_from_path(
    path: object,
    prefix: str,
    *,
    allow_flat: bool,
    allow_sharded: bool,
    allow_two_level_sharded: bool = False,
    label: str,
) -> str:
    if type(path) is not str or not path.startswith(prefix):
        raise HistoricalIndexAuditError(f"{label} path is outside its fixed namespace")
    relative = path[len(prefix):]
    flat = re.fullmatch(r"([0-9a-f]{64})\.json", relative)
    sharded = re.fullmatch(r"([0-9a-f]{2})/([0-9a-f]{62})\.json", relative)
    two_level_sharded = re.fullmatch(
        r"([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{60})\.json",
        relative,
    )
    if flat and allow_flat:
        return "sha256:" + flat.group(1)
    if two_level_sharded and allow_two_level_sharded:
        return "sha256:" + "".join(two_level_sharded.groups())
    if sharded and allow_sharded:
        return "sha256:" + sharded.group(1) + sharded.group(2)
    raise HistoricalIndexAuditError(
        f"{label} path is not a canonical content-addressed file path"
    )


def _is_safe_exact_inventory_path(path: object, prefix: str) -> bool:
    """Check untrusted adapter paths before preflight callbacks or blob reads."""
    if type(path) is not str or len(path) > MAX_HISTORICAL_AUDIT_PATH_LENGTH:
        return False
    try:
        path.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return (
        path.startswith(prefix)
        and "\\" not in path
        and "\x00" not in path
        and not any(part in {"", ".", ".."} for part in path.split("/"))
    )


def _iter_exact_files(
    capabilities: _HistoricalIndexAuditAdapterCapabilities,
    commit_sha: str,
    prefix: str,
    *,
    label: str,
    tree_get_budget: GitTreeRequestBudget,
    request_budget: GitHubGetRequestBudget,
    network_backed: bool,
    before_read: Callable[[str, int | None], None] | None = None,
) -> Iterator[tuple[str, bytes]]:
    entry_iterator = capabilities.iter_file_entries
    blob_reader = capabilities.read_blob_entry
    has_iterator = entry_iterator is not None
    has_reader = blob_reader is not None
    if network_backed and not (
        has_iterator
        and has_reader
        and capabilities.read_file_streaming_with_budget is not None
    ):
        raise HistoricalIndexAuditError(
            f"{label} on a network-backed adapter requires iter_file_entries(), "
            "read_blob_entry() and read_file_streaming_with_budget()"
        )
    if has_iterator != has_reader:
        raise HistoricalIndexAuditError(
            f"{label} adapter exposes an incomplete exact Git blob-entry interface"
        )

    if has_iterator:
        try:
            if network_backed:
                entries = entry_iterator(
                    commit_sha,
                    prefix,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
            else:
                entries = entry_iterator(
                    commit_sha,
                    prefix,
                    tree_get_budget=tree_get_budget,
                )
            for entry in entries:
                if type(entry) is not GitBlobEntry:
                    raise HistoricalIndexAuditError(
                        f"{label} iterator returned a non-canonical GitBlobEntry descriptor"
                    )
                path = entry.path
                entry_commit = entry.commit_sha
                blob_sha = entry.blob_sha
                size = entry.size
                if (
                    type(entry_commit) is not str
                    or entry_commit != commit_sha
                    or not _is_safe_exact_inventory_path(path, prefix)
                    or type(blob_sha) is not str
                    or not GIT_SHA_RE.fullmatch(blob_sha)
                    or (
                        size is not None
                        and (
                            type(size) is not int
                            or size < 1
                            or size > MAX_BLOB_BYTES
                        )
                    )
                ):
                    raise HistoricalIndexAuditError(
                        f"{label} iterator returned an invalid or differently pinned entry"
                    )
                if before_read is not None:
                    before_read(path, size)
                raw = (
                    blob_reader(entry, request_budget=request_budget)
                    if network_backed else blob_reader(entry)
                )
                if (
                    type(raw) is not bytes
                    or not raw
                    or len(raw) > MAX_BLOB_BYTES
                    or (size is not None and len(raw) != size)
                ):
                    raise HistoricalIndexAuditError(
                        f"{label} blob does not match its exact-commit tree entry"
                    )
                yield path, raw
        except HistoricalIndexAuditError:
            raise
        except Exception:
            raise HistoricalIndexAuditError(
                f"{label} exact Git blob-entry traversal failed"
            ) from None
        return

    if network_backed:
        raise HistoricalIndexAuditError(
            f"{label} on a network-backed adapter requires iter_file_entries() "
            "and read_blob_entry() with the shared Tree GET budget"
        )
    if "iter_paths" in capabilities.lookup_errors:
        raise HistoricalIndexAuditError(
            f"{label} adapter capability lookup failed"
        ) from None
    iterator = capabilities.iter_paths
    if iterator is None:
        raise HistoricalIndexAuditError(
            f"{label} requires exact-commit iter_paths() or Git blob-entry streaming"
        )
    budgeted_reader = capabilities.read_file_streaming_with_budget
    if budgeted_reader is not None:
        reader = lambda commit, path: budgeted_reader(
            commit,
            path,
            tree_get_budget=tree_get_budget,
        )
    else:
        if "read_file_streaming" in capabilities.lookup_errors:
            raise HistoricalIndexAuditError(
                f"{label} adapter capability lookup failed"
            ) from None
        reader = capabilities.read_file_streaming
        if reader is None:
            if "read_file" in capabilities.lookup_errors:
                raise HistoricalIndexAuditError(
                    f"{label} adapter capability lookup failed"
                ) from None
            reader = capabilities.read_file
        if reader is None:
            raise HistoricalIndexAuditError(
                f"{label} adapter does not expose a callable exact-file reader"
            )
    try:
        for path in iterator(commit_sha, prefix):
            if not _is_safe_exact_inventory_path(path, prefix):
                raise HistoricalIndexAuditError(
                    f"{label} iterator returned a path outside its fixed namespace or path bounds"
                )
            if before_read is not None:
                before_read(path, None)
            raw = reader(commit_sha, path)
            if (
                type(raw) is not bytes
                or not raw
                or len(raw) > MAX_BLOB_BYTES
            ):
                raise HistoricalIndexAuditError(
                    f"{label} file is missing, empty or oversized"
                )
            yield path, raw
    except HistoricalIndexAuditError:
        raise
    except Exception:
        raise HistoricalIndexAuditError(
            f"{label} exact-commit path traversal failed"
        ) from None


class _SQLiteNodePort:
    """Resolve tree-reader point lookups from the disk-backed exact node inventory."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        commit_sha: str,
        namespace: str,
        prefixes: tuple[str, ...],
    ) -> None:
        self.connection = connection
        self.commit_sha = commit_sha
        self.namespace = namespace
        self.prefixes = prefixes

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != self.commit_sha:
            raise HistoricalIndexAuditError("B+ traversal escaped its pinned memory commit")
        digest = None
        for prefix in self.prefixes:
            if path.startswith(prefix):
                digest = _digest_from_path(
                    path,
                    prefix,
                    allow_flat=True,
                    allow_sharded=True,
                    allow_two_level_sharded=self.namespace == "catalogue",
                    label="B+ node lookup",
                )
                break
        if digest is None:
            raise HistoricalIndexAuditError("B+ node lookup escaped its fixed namespace")
        row = self.connection.execute(
            "SELECT raw FROM node_files WHERE namespace = ? AND digest = ?",
            (self.namespace, digest),
        ).fetchone()
        return None if row is None else bytes(row[0])

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def _walk_tree(
    connection: sqlite3.Connection,
    namespace: str,
    tree: PersistentBPlusTree,
    *,
    max_pending_nodes: int,
    max_reachable_nodes: int,
) -> int:
    """Validate every node under one retained root and record disk-backed reachability.

    The optional v3 relative height travels alongside NodeRef rather than being
    read from the reference object. This keeps the auditor compatible with the
    v2 four-field NodeRef while preserving the parent-authenticated height
    expectation when v3 nodes are available.
    """
    pending: list[
        tuple[
            NodeRef,
            bool,
            bool,
            int,
            tuple[tuple[str, int | None], ...] | None,
            int | None,
        ]
    ] = [(
        tree.root,
        True,
        False,
        0,
        None,
        getattr(tree.root, "height", None),
    )]
    tree.nodes.clear()
    tree.refs.clear()
    newly_reachable = 0
    expected_leaf_depth: int | None = None

    while pending:
        if len(pending) > max_pending_nodes:
            raise HistoricalIndexAuditError(
                "historical B+ traversal exceeded its pending-node frontier bound"
            )
        ref, is_root, exiting, depth, children, expected_height = pending.pop()
        if depth > MAX_HISTORICAL_INDEX_TREE_HEIGHT:
            raise HistoricalIndexAuditError(
                "historical B+ traversal exceeded its configured tree-height limit"
            )
        descriptor = canonical_json_bytes(ref.as_json())
        row = connection.execute(
            """
            SELECT descriptor, state, subtree_height, node_is_leaf, node_arity
            FROM reachable_nodes
            WHERE namespace = ? AND kind = ? AND digest = ?
            """,
            (namespace, tree.kind, ref.sha256),
        ).fetchone()

        if exiting:
            if row is None or row[1] != 1 or not children:
                raise HistoricalIndexAuditError("historical B+ traversal lost an active node")
            child_heights: list[int] = []
            for child_sha, child_expected_height in children:
                child_row = connection.execute(
                    """
                    SELECT state, subtree_height
                    FROM reachable_nodes
                    WHERE namespace = ? AND kind = ? AND digest = ?
                    """,
                    (
                        namespace,
                        tree.kind,
                        child_sha,
                    ),
                ).fetchone()
                if (
                    child_row is None
                    or child_row[0] != 2
                    or type(child_row[1]) is not int
                ):
                    raise HistoricalIndexAuditError(
                        "historical B+ traversal lost a completed child node"
                    )
                if (
                    child_expected_height is not None
                    and child_expected_height != child_row[1]
                ):
                    raise HistoricalIndexAuditError(
                        "historical B+ child authenticated height disagrees with its immutable node"
                    )
                child_heights.append(child_row[1])
            if any(height != child_heights[0] for height in child_heights[1:]):
                raise HistoricalIndexAuditError(
                    "historical B+ tree leaves are not at a uniform depth"
                )
            subtree_height = child_heights[0] + 1
            if expected_height is not None and expected_height != subtree_height:
                raise HistoricalIndexAuditError(
                    "historical B+ node authenticated height disagrees with its audited subtree"
                )
            absolute_leaf_depth = depth + subtree_height
            if absolute_leaf_depth > MAX_HISTORICAL_INDEX_TREE_HEIGHT:
                raise HistoricalIndexAuditError(
                    "historical B+ traversal exceeded its configured tree-height limit"
                )
            if expected_leaf_depth is None:
                expected_leaf_depth = absolute_leaf_depth
            elif absolute_leaf_depth != expected_leaf_depth:
                raise HistoricalIndexAuditError(
                    "historical B+ tree leaves are not at a uniform depth"
                )
            connection.execute(
                """
                UPDATE reachable_nodes
                SET state = 2, subtree_height = ?
                WHERE namespace = ? AND kind = ? AND digest = ?
                """,
                (subtree_height, namespace, tree.kind, ref.sha256),
            )
            tree.nodes.clear()
            tree.refs.clear()
            continue

        if row is not None:
            if bytes(row[0]) != descriptor:
                raise HistoricalIndexAuditError(
                    "one immutable B+ node is referenced by conflicting range/count descriptors"
                )
            if row[1] == 1:
                raise HistoricalIndexAuditError("historical B+ index contains a cycle")
            if type(row[2]) is not int:
                raise HistoricalIndexAuditError(
                    "historical B+ traversal found a node without completed height metadata"
                )
            if expected_height is not None and expected_height != row[2]:
                raise HistoricalIndexAuditError(
                    "historical B+ node descriptor height disagrees with its audited immutable node"
                )
            # A node first visited as a retained root may legally have only
            # two children. If the same immutable node is later reused below
            # another root, validate its intrinsic child arity in that
            # non-root context before accepting the SQLite dedup hit.
            if row[3] == 1:
                if row[4] > tree.leaf_capacity:
                    raise HistoricalIndexAuditError(
                        "historical B+ leaf exceeds its retained-root capacity"
                    )
            elif row[3] == 0:
                minimum_children = 2 if is_root else (tree.fanout + 1) // 2
                if not minimum_children <= row[4] <= tree.fanout:
                    raise HistoricalIndexAuditError(
                        "historical B+ internal node occupancy is invalid in retained-root context"
                    )
            else:
                raise HistoricalIndexAuditError(
                    "historical B+ node occupancy metadata is malformed"
                )
            absolute_leaf_depth = depth + row[2]
            if absolute_leaf_depth > MAX_HISTORICAL_INDEX_TREE_HEIGHT:
                raise HistoricalIndexAuditError(
                    "historical B+ traversal exceeded its configured tree-height limit"
                )
            if expected_leaf_depth is None:
                expected_leaf_depth = absolute_leaf_depth
            elif absolute_leaf_depth != expected_leaf_depth:
                raise HistoricalIndexAuditError(
                    "historical B+ tree leaves are not at a uniform depth"
                )
            continue

        try:
            # Preserve the retained-root position. At fanout > 3 a valid root
            # may have two children, while a non-root internal node needs the
            # configured minimum occupancy.
            node = tree._load(ref, is_root=is_root)
        except CatalogueIndexError as exc:
            raise HistoricalIndexAuditError(
                f"historical B+ node failed structural or digest validation: {exc}"
            ) from None

        node_height = node.get("height")
        if expected_height is not None and node_height != expected_height:
            raise HistoricalIndexAuditError(
                "historical B+ child authenticated height disagrees with its immutable node"
            )
        effective_height = (
            node_height
            if type(node_height) is int
            else expected_height
        )

        node_is_leaf = 1 if node["leaf"] is True else 0
        node_arity = (
            len(node["entries"])
            if node["leaf"] is True
            else len(node["children"])
        )
        connection.execute(
            """
            INSERT INTO reachable_nodes(
                namespace, kind, digest, descriptor, state,
                subtree_height, node_is_leaf, node_arity
            )
            VALUES (?, ?, ?, ?, 1, NULL, ?, ?)
            """,
            (
                namespace,
                tree.kind,
                ref.sha256,
                descriptor,
                node_is_leaf,
                node_arity,
            ),
        )
        newly_reachable += 1
        if newly_reachable > max_reachable_nodes:
            raise HistoricalIndexAuditError(
                "historical B+ traversal exceeded its total reachable-node bound"
            )

        if node["leaf"] is False:
            child_descriptors = tuple(
                (item["sha256"], item.get("height"))
                for item in node["children"]
            )
            pending.append((
                ref,
                is_root,
                True,
                depth,
                child_descriptors,
                effective_height,
            ))
            for item in reversed(node["children"]):
                child = NodeRef(
                    item["sha256"],
                    item["min"],
                    item["max"],
                    item["count"],
                    item.get("height"),
                )
                pending.append((
                    child,
                    False,
                    False,
                    depth + 1,
                    None,
                    item.get("height"),
                ))
        else:
            if effective_height is not None and effective_height != 0:
                raise HistoricalIndexAuditError(
                    "historical B+ leaf authenticated height must be zero"
                )
            if expected_leaf_depth is None:
                expected_leaf_depth = depth
            elif depth != expected_leaf_depth:
                raise HistoricalIndexAuditError(
                    "historical B+ tree leaves are not at a uniform depth"
                )
            connection.execute(
                """
                UPDATE reachable_nodes
                SET state = 2, subtree_height = 0
                WHERE namespace = ? AND kind = ? AND digest = ?
                """,
                (namespace, tree.kind, ref.sha256),
            )
        tree.nodes.clear()
        tree.refs.clear()

    return newly_reachable

def _catalogue_trees(
    port: _SQLiteNodePort,
    commit_sha: str,
    root_bytes: bytes,
) -> tuple[list[PersistentBPlusTree], int]:
    reader = PersistentCatalogueIndexReader(port, commit_sha, root_bytes)
    common = {
        "leaf_capacity": reader.leaf_capacity,
        "fanout": reader.fanout,
        "port": port,
        "commit_sha": commit_sha,
        "node_path_prefix": INDEX_NODE_PATH_PREFIX,
        "read_path_streaming": True,
    }
    trees = [
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            reader.ordered_root,
            node_path_sharded=True,
            **common,
        ),
        PersistentBPlusTree.from_persisted_root(
            "membership",
            reader.membership_root,
            node_path_sharded=True,
            **common,
        ),
    ]
    return trees, reader.record_count


def _event_ledger_trees(
    port: _SQLiteNodePort,
    commit_sha: str,
    root_bytes: bytes,
) -> tuple[list[PersistentBPlusTree], int]:
    """Open the four retained EventLedger B+ roots under their declared version.

    v3 changes the semantic meaning of the fourth-root values but reuses the
    same SHA-256 mapping-leaf format, NodeRef envelope and immutable node
    namespace. Validate the explicit v3 marker first, then open the common
    four-root geometry through the strict v2 structural parser. The generic
    mapping tree accepts the v3 descriptor SHA-256 values without interpreting
    them as chunk digests.
    """
    from .event_ledger_payload_contract import (
        EVENT_LEDGER_V2_FORMAT,
        parse_payload_chunk_root_value_contract,
    )
    try:
        contract = parse_payload_chunk_root_value_contract(root_bytes)
        if contract.schema_version == 2:
            pair = EventLedgerIndexPair.from_root_descriptor(
                port,
                commit_sha,
                root_bytes,
            )
            return [
                pair.ordered,
                pair.event_ids,
                pair.event_digests,
                pair.payload_chunks,
            ], pair.event_count

        if contract.schema_version != 3:
            raise HistoricalIndexAuditError(
                "retained EventLedger root declares an unsupported schema version"
            )

        root = _strict_json_object(root_bytes, "EventLedger v3 root descriptor")

        # The v3 marker has already been checked by the payload value contract.
        # Its B+ node envelope and all four NodeRefs are unchanged; only the
        # fourth-root value semantics differ. Open the complete graph once via
        # the strict common v2 B+ descriptor parser. Mapping leaves accept
        # SHA-256 values, which is exactly the v3 location-descriptor reference
        # representation. This avoids resolving the fourth root twice.
        legacy_view = dict(root)
        legacy_view["format"] = EVENT_LEDGER_V2_FORMAT
        legacy_view["schema_version"] = 2
        legacy_view.pop("payload_chunk_value", None)
        pair = EventLedgerIndexPair.from_root_descriptor(
            port,
            commit_sha,
            canonical_json_bytes(legacy_view),
        )
        return [
            pair.ordered,
            pair.event_ids,
            pair.event_digests,
            pair.payload_chunks,
        ], pair.event_count
    except HistoricalIndexAuditError:
        raise
    except (
        CatalogueIndexError,
        EventLedgerIndexError,
        ValueError,
        TypeError,
    ) as exc:
        raise HistoricalIndexAuditError(
            f"retained EventLedger root is invalid or unsupported: {exc}"
        ) from None


def _lineage_trees(
    port: _SQLiteNodePort,
    commit_sha: str,
    root_bytes: bytes,
) -> tuple[list[PersistentBPlusTree], int]:
    index = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        commit_sha,
        root_bytes,
    )
    return [
        index.assignment_sequences,
        index.assignment_ids,
        index.reviewed_successors,
        index.cardinality_groups,
    ], index.assignment_event_count


def _read_exact(
    capabilities: _HistoricalIndexAuditAdapterCapabilities,
    commit_sha: str,
    path: str,
    *,
    tree_get_budget: GitTreeRequestBudget,
    request_budget: GitHubGetRequestBudget,
    network_backed: bool,
) -> bytes | None:
    budgeted_reader = capabilities.read_file_streaming_with_budget
    try:
        if budgeted_reader is not None:
            if network_backed:
                raw = budgeted_reader(
                    commit_sha,
                    path,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
            else:
                raw = budgeted_reader(
                    commit_sha,
                    path,
                    tree_get_budget=tree_get_budget,
                )
        else:
            if network_backed:
                raise HistoricalIndexAuditError(
                    "network-backed historical root-anchor reads require "
                    "read_file_streaming_with_budget()"
                )
            if "read_file_streaming" in capabilities.lookup_errors:
                raise HistoricalIndexAuditError(
                    "historical exact-commit root-anchor adapter capability lookup failed"
                ) from None
            reader = capabilities.read_file_streaming
            if reader is None:
                if "read_file" in capabilities.lookup_errors:
                    raise HistoricalIndexAuditError(
                        "historical exact-commit root-anchor adapter capability lookup failed"
                    ) from None
                reader = capabilities.read_file
            if reader is None:
                raise HistoricalIndexAuditError(
                    "historical exact-commit root-anchor adapter does not expose a callable reader"
                )
            raw = reader(commit_sha, path)

        if raw is not None and (type(raw) is not bytes or len(raw) > MAX_BLOB_BYTES):
            raise HistoricalIndexAuditError(
                "historical exact-commit root-anchor read is invalid or oversized"
            )
        return raw
    except HistoricalIndexAuditError:
        raise
    except Exception:
        raise HistoricalIndexAuditError(
            "historical exact-commit root-anchor read failed"
        ) from None


def _verify_current_root_anchors(
    capabilities: _HistoricalIndexAuditAdapterCapabilities,
    commit_sha: str,
    connection: sqlite3.Connection,
    *,
    tree_get_budget: GitTreeRequestBudget,
    request_budget: GitHubGetRequestBudget,
    network_backed: bool,
) -> None:
    catalogue_raw = _read_exact(
        capabilities,
        commit_sha,
        CATALOGUE_V2_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        network_backed=network_backed,
    )
    catalogue: dict[str, Any] | None = None
    if catalogue_raw is not None:
        catalogue = _strict_json_object(catalogue_raw, "current candidate catalogue")
        if (
            type(catalogue.get("format")) is not str
            or catalogue.get("format") != "sfra.memory.catalogue.v2"
            or type(catalogue.get("schema_version")) is not int
            or catalogue.get("schema_version") != 2
            or type(catalogue.get("generation")) is not int
            or catalogue.get("generation") < 0
            or catalogue.get("branch") != MEMORY_BRANCH
            or catalogue.get("root") != "memory/v1"
        ):
            raise HistoricalIndexAuditError(
                "current candidate catalogue format, version or identity is unsupported or malformed"
            )
        indexes = catalogue.get("catalogue_indexes")
        if not isinstance(indexes, Mapping) or set(indexes) != set(CATALOGUE_FAMILIES):
            raise HistoricalIndexAuditError(
                "current candidate catalogue does not reference all four family roots"
            )
        for family in CATALOGUE_FAMILIES:
            pointer = indexes.get(family)
            if not isinstance(pointer, Mapping) or set(pointer) != {
                "count",
                "path",
                "sha256",
            }:
                raise HistoricalIndexAuditError(
                    f"current catalogue pointer for {family} is malformed"
                )
            digest = pointer.get("sha256")
            path = pointer.get("path")
            count = pointer.get("count")
            if (
                not isinstance(digest, str)
                or not SHA256_REF_RE.fullmatch(digest)
                or type(count) is not int
                or count < 0
            ):
                raise HistoricalIndexAuditError(
                    f"current catalogue pointer for {family} has an invalid root digest"
                )
            expected_prefix = f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            if path != expected_prefix + digest.split(":", 1)[1] + ".json":
                raise HistoricalIndexAuditError(
                    f"current catalogue pointer for {family} has a non-canonical root path"
                )
            found = connection.execute(
                """
                SELECT item_count FROM root_files
                WHERE category = ? AND digest = ? AND path = ?
                """,
                (f"catalogue:{family}", digest, path),
            ).fetchone()
            if found is None:
                raise HistoricalIndexAuditError(
                    f"current catalogue {family} root is absent from the retained root inventory"
                )
            if found[0] != count:
                raise HistoricalIndexAuditError(
                    f"current catalogue {family} root count disagrees with its immutable descriptor"
                )

    event_head_raw = _read_exact(
        capabilities,
        commit_sha,
        EVENT_LEDGER_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        network_backed=network_backed,
    )
    if event_head_raw is None:
        event_head = None
    else:
        event_head = _strict_json_object(event_head_raw, "current EventLedger HEAD")
        root_sha = event_head.get("root_sha256")
        root_path = event_head.get("root_path")
        required_event_head_fields = {
            "event_count",
            "event_id_key",
            "event_sha256",
            "format",
            "previous_event_sha256",
            "root_path",
            "root_sha256",
            "schema_version",
            "sequence",
        }
        if (
            set(event_head) != required_event_head_fields
            or event_head.get("format") != "sfra.memory.event-ledger-head.v2"
            or type(event_head.get("schema_version")) is not int
            or event_head.get("schema_version") != 2
            or type(event_head.get("event_count")) is not int
            or event_head.get("event_count") < 0
            or type(event_head.get("sequence")) is not int
            or event_head.get("sequence") != event_head.get("event_count")
            or not isinstance(root_sha, str)
            or not SHA256_REF_RE.fullmatch(root_sha)
            or root_path != event_ledger_root_path(root_sha)
        ):
            raise HistoricalIndexAuditError("current EventLedger HEAD root identity is malformed")
        if event_head["event_count"] == 0:
            if any(
                event_head.get(field) is not None
                for field in ("event_id_key", "event_sha256", "previous_event_sha256")
            ):
                raise HistoricalIndexAuditError(
                    "empty current EventLedger HEAD has non-empty tail metadata"
                )
        else:
            previous_event_sha256 = event_head.get("previous_event_sha256")
            if event_head["event_count"] == 1 and previous_event_sha256 is not None:
                raise HistoricalIndexAuditError(
                    "first current EventLedger event must have a null previous-event digest"
                )
            if event_head["event_count"] > 1 and previous_event_sha256 is None:
                raise HistoricalIndexAuditError(
                    "non-first current EventLedger event must have a previous-event digest"
                )
            if (
                not isinstance(event_head.get("event_id_key"), str)
                or not SHA256_REF_RE.fullmatch(event_head["event_id_key"])
                or not isinstance(event_head.get("event_sha256"), str)
                or not SHA256_REF_RE.fullmatch(event_head["event_sha256"])
                or (
                    previous_event_sha256 is not None
                    and (
                        not isinstance(previous_event_sha256, str)
                        or not SHA256_REF_RE.fullmatch(previous_event_sha256)
                    )
                )
                or (
                    previous_event_sha256 is not None
                    and previous_event_sha256 == event_head["event_sha256"]
                )
            ):
                raise HistoricalIndexAuditError(
                    "non-empty current EventLedger HEAD has invalid tail metadata"
                )
        found = connection.execute(
            """
            SELECT item_count FROM root_files
            WHERE category = 'event_ledger' AND digest = ? AND path = ?
            """,
            (root_sha, root_path),
        ).fetchone()
        if found is None:
            raise HistoricalIndexAuditError(
                "current EventLedger root is absent from the retained root inventory"
            )
        if found[0] != event_head["event_count"]:
            raise HistoricalIndexAuditError(
                "current EventLedger event_count disagrees with its immutable root descriptor"
            )

        if event_head["event_count"] > 0:
            event_root_raw = _read_exact(
                capabilities,
                commit_sha,
                root_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                network_backed=network_backed,
            )
            if (
                event_root_raw is None
                or content_digest(event_root_raw) != root_sha
            ):
                raise HistoricalIndexAuditError(
                    "current EventLedger root descriptor cannot be read back by its exact digest"
                )
            node_port = _SQLiteNodePort(
                connection,
                commit_sha,
                "event_ledger",
                EVENT_NODE_PREFIXES,
            )
            try:
                event_trees, indexed_event_count = _event_ledger_trees(
                    node_port,
                    commit_sha,
                    event_root_raw,
                )
                ordered_tree, event_id_tree, event_digest_tree, _payload_chunk_tree = event_trees
                tail_sequence = event_head["event_count"]
                tail_digest = event_head["event_sha256"]
                sequence_reference = event_sequence_key(tail_sequence)
                if (
                    indexed_event_count != tail_sequence
                    or ordered_tree.get(tail_sequence - 1) != tail_digest
                    or event_id_tree.get(event_head["event_id_key"]) != tail_digest
                    or event_digest_tree.get(tail_digest) != sequence_reference
                    or (
                        tail_sequence > 1
                        and ordered_tree.get(tail_sequence - 2) != previous_event_sha256
                    )
                ):
                    raise HistoricalIndexAuditError(
                        "current EventLedger HEAD tail does not match its immutable index roots"
                    )
            except HistoricalIndexAuditError:
                raise
            except (CatalogueIndexError, EventLedgerIndexError, ValueError, TypeError):
                raise HistoricalIndexAuditError(
                    "current EventLedger HEAD cannot be reconciled with its immutable index roots"
                ) from None

    if catalogue is not None:
        catalogue_event_head = catalogue.get("event_head")
        event_count = 0 if event_head is None else event_head["event_count"]
        if catalogue["generation"] != event_count:
            raise HistoricalIndexAuditError(
                "current catalogue generation disagrees with the current EventLedger event_count"
            )
        if event_count == 0:
            if catalogue_event_head is not None:
                raise HistoricalIndexAuditError(
                    "current catalogue event_head must be null for an empty EventLedger"
                )
        else:
            if (
                not isinstance(catalogue_event_head, Mapping)
                or set(catalogue_event_head) != {"sequence", "event_id", "event_sha256"}
                or type(catalogue_event_head.get("sequence")) is not int
                or catalogue_event_head.get("sequence") != event_count
                or not isinstance(catalogue_event_head.get("event_id"), str)
                or not isinstance(catalogue_event_head.get("event_sha256"), str)
                or catalogue_event_head.get("event_sha256") != event_head["event_sha256"]
            ):
                raise HistoricalIndexAuditError(
                    "current catalogue event_head does not match the current EventLedger HEAD"
                )
            try:
                expected_event_id_key = event_id_key(catalogue_event_head["event_id"])
            except EventLedgerIndexError:
                raise HistoricalIndexAuditError(
                    "current catalogue event_head event_id is invalid"
                ) from None
            if expected_event_id_key != event_head["event_id_key"]:
                raise HistoricalIndexAuditError(
                    "current catalogue event_head does not match the current EventLedger HEAD"
                )

    lineage_head_raw = _read_exact(
        capabilities,
        commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        network_backed=network_backed,
    )
    if lineage_head_raw is not None:
        if event_head is None:
            raise HistoricalIndexAuditError(
                "facet-assignment lineage HEAD exists without an EventLedger v2 HEAD"
            )
        try:
            lineage_head = validate_facet_assignment_lineage_head(
                lineage_head_raw,
                expected_event_count=event_head["event_count"],
                expected_event_ledger_root_sha256=event_head["root_sha256"],
            )
        except FacetAssignmentLineageError:
            raise HistoricalIndexAuditError(
                "current facet-assignment lineage HEAD is not anchored to the exact EventLedger root"
            ) from None
        found = connection.execute(
            """
            SELECT item_count FROM root_files
            WHERE category = 'facet_lineage'
              AND digest = ?
              AND path = ?
            """,
            (
                lineage_head["lineage_root_sha256"],
                lineage_head["lineage_root_path"],
            ),
        ).fetchone()
        if found is None:
            raise HistoricalIndexAuditError(
                "current facet-assignment lineage root is absent from the retained root inventory"
            )
        if found[0] != lineage_head["assignment_event_count"]:
            raise HistoricalIndexAuditError(
                "current facet-assignment lineage assignment_event_count disagrees with its immutable root descriptor"
            )


def audit_historical_index_nodes(
    port: HistoricalIndexAuditPort,
    commit_sha: str,
    *,
    max_root_descriptors: int = 100_000,
    max_node_files: int = 1_000_000,
    max_node_total_bytes: int = 512 * 1024 * 1024,
    max_pending_nodes: int = MAX_PENDING_TREE_NODES,
    max_reachable_nodes: int = 4_000_000,
    max_tree_gets: int = MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS,
    max_api_gets: int = DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    shared_tree_get_budget: GitTreeRequestBudget | None = None,
    shared_api_get_budget: GitHubGetRequestBudget | None = None,
) -> HistoricalIndexAuditResult:
    """Validate retained roots and prove node reachability at one exact commit.

    Network-backed adapters must expose immutable Git blob entries and a
    budgeted exact-path reader. One request budget is shared across every node
    and root prefix plus the current-root anchor reads, so individually bounded
    directory walks cannot accumulate into an unbounded invocation.
    """
    if type(commit_sha) is not str or not GIT_SHA_RE.fullmatch(commit_sha):
        raise HistoricalIndexAuditError("audit commit must be an exact 40-character Git SHA")
    if (
        type(max_tree_gets) is not int
        or not 1 <= max_tree_gets <= MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS
    ):
        raise HistoricalIndexAuditError(
            "historical Tree GET limit is outside its configured bound"
        )
    if (
        type(max_api_gets) is not int
        or not 1 <= max_api_gets <= MAX_HISTORICAL_INDEX_AUDIT_API_GETS
    ):
        raise HistoricalIndexAuditError(
            "historical GitHub GET limit is outside its configured bound"
        )

    adapter_capabilities = _snapshot_historical_index_audit_capabilities(port)
    network_backed = adapter_capabilities.network_backed
    has_entry_iterator = adapter_capabilities.iter_file_entries is not None
    has_blob_reader = adapter_capabilities.read_blob_entry is not None
    has_budgeted_reader = adapter_capabilities.read_file_streaming_with_budget is not None
    if network_backed and not (
        has_entry_iterator and has_blob_reader and has_budgeted_reader
    ):
        raise HistoricalIndexAuditError(
            "network-backed historical index audit requires iter_file_entries(), "
            "read_blob_entry() and read_file_streaming_with_budget()"
        )
    if has_entry_iterator != has_blob_reader:
        raise HistoricalIndexAuditError(
            "historical index audit adapter exposes an incomplete exact Git blob-entry interface"
        )

    if (shared_tree_get_budget is None) != (shared_api_get_budget is None):
        raise HistoricalIndexAuditError(
            "shared historical audit budgets must be supplied together"
        )
    if shared_api_get_budget is None:
        api_get_budget = GitHubGetRequestBudget(
            max_api_gets,
            purpose="historical B+ reachability audit",
        )
        tree_get_budget = GitTreeRequestBudget(
            max_tree_gets,
            purpose="historical B+ reachability Tree GETs",
            parent=api_get_budget,
        )
    else:
        if (
            type(shared_api_get_budget) is not GitHubGetRequestBudget
            or type(shared_tree_get_budget) is not GitTreeRequestBudget
            or shared_tree_get_budget.parent is not shared_api_get_budget
        ):
            raise HistoricalIndexAuditError(
                "shared historical audit budgets are not an exact matching API/Tree pair"
            )
        if (
            max_api_gets > shared_api_get_budget.limit - shared_api_get_budget.used
            or max_tree_gets > shared_tree_get_budget.limit - shared_tree_get_budget.used
        ):
            raise HistoricalIndexAuditError(
                "shared historical audit budget exceeds the remaining invocation allowance"
            )
        api_get_budget = shared_api_get_budget
        tree_get_budget = shared_tree_get_budget
    initial_api_get_attempts = api_get_budget.used
    initial_tree_get_attempts = tree_get_budget.used

    for value, label, maximum in (
        (max_root_descriptors, "root descriptor limit", 1_000_000),
        (max_node_files, "node file limit", 5_000_000),
        (max_node_total_bytes, "total node byte limit", 16 * 1024 * 1024 * 1024),
        (max_pending_nodes, "pending node limit", MAX_PENDING_TREE_NODES),
        (max_reachable_nodes, "reachable node limit", 10_000_000),
    ):
        if type(value) is not int or not 1 <= value <= maximum:
            raise HistoricalIndexAuditError(f"{label} is outside its configured bound")

    node_scans = [
        ("catalogue", prefix, True, True, True)
        for prefix in CATALOGUE_NODE_PREFIXES
    ] + [
        ("event_ledger", prefix, False, True, False)
        for prefix in EVENT_NODE_PREFIXES
    ] + [
        ("facet_lineage", prefix, False, True, False)
        for prefix in LINEAGE_NODE_PREFIXES
    ]
    root_scans = [
        (f"catalogue:{family}", prefix, "catalogue", family, True, False, False)
        for prefix, family in CATALOGUE_ROOT_PREFIXES
    ] + [
        ("event_ledger", EVENT_LEDGER_ROOT_PATH_PREFIX, "event_ledger", None, False, True, False),
        ("facet_lineage", FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX, "facet_lineage", None, False, True, False),
    ]

    node_file_count = 0
    node_total_bytes = 0
    inventory_path_total_bytes = 0
    namespace_counts = {"catalogue": 0, "event_ledger": 0, "facet_lineage": 0}
    root_counts = {"catalogue": 0, "event_ledger": 0, "facet_lineage": 0}
    reachable_node_count = 0

    def preflight_inventory_path(path: str) -> None:
        nonlocal inventory_path_total_bytes
        try:
            path_bytes = len(path.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise HistoricalIndexAuditError(
                "historical B+ inventory contains a non-UTF-8 path"
            ) from None
        if path_bytes > MAX_HISTORICAL_INDEX_AUDIT_PATH_BYTES - inventory_path_total_bytes:
            raise HistoricalIndexAuditError(
                "historical B+ inventory exceeded its total path-byte budget"
            )
        inventory_path_total_bytes += path_bytes

    def preflight_node_blob(path: str, declared_size: int | None) -> None:
        # Account for the exact path while only Tree metadata is available.
        # This bounds the disk-backed SQLite inventory independently of blob
        # payload size and prevents the next GET when path storage is exhausted.
        preflight_inventory_path(path)
        # Apply aggregate limits while Tree metadata is available and before
        # fetching the next immutable blob. A rejected inventory must not spend
        # another REST GET or materialize an over-budget payload.
        if node_file_count >= max_node_files:
            raise HistoricalIndexAuditError(
                "historical B+ node inventory exceeded its file-count bound"
            )
        if node_total_bytes >= max_node_total_bytes:
            raise HistoricalIndexAuditError(
                "historical B+ node inventory exceeded its total byte budget"
            )
        if (
            declared_size is not None
            and node_total_bytes + declared_size > max_node_total_bytes
        ):
            raise HistoricalIndexAuditError(
                "historical B+ node inventory exceeded its total byte budget"
            )

    def preflight_root_blob(path: str, _declared_size: int | None) -> None:
        preflight_inventory_path(path)
        if sum(root_counts.values()) >= max_root_descriptors:
            raise HistoricalIndexAuditError(
                "historical B+ root inventory exceeded its descriptor-count bound"
            )

    try:
        with tempfile.TemporaryDirectory(prefix="sfra-historical-index-audit-") as directory:
            connection = sqlite3.connect(f"{directory}/historical-index.sqlite3")
            try:
                connection.execute("PRAGMA journal_mode=OFF")
                connection.execute("PRAGMA synchronous=OFF")
                connection.execute("PRAGMA temp_store=FILE")
                connection.execute("PRAGMA cache_size=-2048")
                connection.execute(
                    """
                    CREATE TABLE node_files (
                        namespace TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        path TEXT NOT NULL,
                        raw BLOB NOT NULL,
                        byte_size INTEGER NOT NULL,
                        PRIMARY KEY(namespace, digest),
                        UNIQUE(namespace, path)
                    ) WITHOUT ROWID
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE root_files (
                        category TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        path TEXT NOT NULL,
                        item_count INTEGER NOT NULL,
                        PRIMARY KEY(category, digest),
                        UNIQUE(category, path)
                    ) WITHOUT ROWID
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE reachable_nodes (
                        namespace TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        descriptor BLOB NOT NULL,
                        state INTEGER NOT NULL,
                        subtree_height INTEGER,
                        node_is_leaf INTEGER NOT NULL,
                        node_arity INTEGER NOT NULL,
                        PRIMARY KEY(namespace, kind, digest)
                    ) WITHOUT ROWID
                    """
                )

                # One-level catalogue paths create 256 direct shards. Bound each
                # before the temporary inventory can grow past the scale envelope.
                catalogue_shard_counts = [0] * 256

                # Inventory and verify every physical node blob once.
                for namespace, prefix, allow_flat, allow_sharded, allow_two_level_sharded in node_scans:
                    def preflight_node_entry(
                        path: str,
                        declared_size: int | None,
                    ) -> None:
                        # Validate the namespace-specific content-addressed
                        # filename before any immutable blob GET is attempted.
                        _digest_from_path(
                            path,
                            prefix,
                            allow_flat=allow_flat,
                            allow_sharded=allow_sharded,
                            allow_two_level_sharded=allow_two_level_sharded,
                            label=f"{namespace} node inventory",
                        )
                        preflight_node_blob(path, declared_size)

                    try:
                        for node_path, raw in _iter_exact_files(
                            adapter_capabilities,
                            commit_sha,
                            prefix,
                            label=f"{namespace} node inventory",
                            tree_get_budget=tree_get_budget,
                            request_budget=api_get_budget,
                            network_backed=network_backed,
                            before_read=preflight_node_entry,
                        ):
                            digest = _digest_from_path(
                                node_path,
                                prefix,
                                allow_flat=allow_flat,
                                allow_sharded=allow_sharded,
                                allow_two_level_sharded=allow_two_level_sharded,
                                label=f"{namespace} node inventory",
                            )
                            if content_digest(raw) != digest:
                                raise HistoricalIndexAuditError(
                                    f"{namespace} node content does not match its path digest"
                                )
                            if namespace == "catalogue" and prefix == INDEX_NODE_PATH_PREFIX:
                                relative = node_path[len(prefix):]
                                shard_match = re.fullmatch(
                                    r"([0-9a-f]{2})/[0-9a-f]{62}\.json",
                                    relative,
                                )
                                if shard_match is not None:
                                    shard = int(shard_match.group(1), 16)
                                    catalogue_shard_counts[shard] += 1
                                    if (
                                        catalogue_shard_counts[shard]
                                        > MAX_CATALOGUE_NODE_FILES_PER_SHARD
                                    ):
                                        raise HistoricalIndexAuditError(
                                            "catalogue node prefix shard exceeds its configured 20,000-file limit"
                                        )
                            if node_total_bytes + len(raw) > max_node_total_bytes:
                                raise HistoricalIndexAuditError(
                                    "historical B+ node inventory exceeded its total byte budget"
                                )
                            if node_file_count >= max_node_files:
                                raise HistoricalIndexAuditError(
                                    "historical B+ node inventory exceeded its file-count bound"
                                )
                            try:
                                connection.execute(
                                    """
                                    INSERT INTO node_files(namespace, digest, path, raw, byte_size)
                                    VALUES (?, ?, ?, ?, ?)
                                    """,
                                    (namespace, digest, node_path, raw, len(raw)),
                                )
                            except sqlite3.IntegrityError:
                                raise HistoricalIndexAuditError(
                                    f"{namespace} node digest appears at multiple physical paths"
                                ) from None
                            node_file_count += 1
                            node_total_bytes += len(raw)
                            namespace_counts[namespace] += 1
                            if node_file_count % MAX_PAGE_ENTRIES == 0:
                                connection.commit()
                    except HistoricalIndexAuditError:
                        raise
                    except Exception:
                        raise HistoricalIndexAuditError(
                            f"{namespace} node inventory failed"
                        ) from None
                connection.commit()

                # Each root descriptor is an immutable retained starting point.
                for category, prefix, root_type, family, allow_flat, allow_sharded, allow_two_level_sharded in root_scans:
                    def preflight_root_entry(
                        path: str,
                        declared_size: int | None,
                    ) -> None:
                        _digest_from_path(
                            path,
                            prefix,
                            allow_flat=allow_flat,
                            allow_sharded=allow_sharded,
                            allow_two_level_sharded=allow_two_level_sharded,
                            label=f"{category} root inventory",
                        )
                        preflight_root_blob(path, declared_size)

                    try:
                        for root_path, raw in _iter_exact_files(
                            adapter_capabilities,
                            commit_sha,
                            prefix,
                            label=f"{category} root inventory",
                            tree_get_budget=tree_get_budget,
                            request_budget=api_get_budget,
                            network_backed=network_backed,
                            before_read=preflight_root_entry,
                        ):
                            if sum(root_counts.values()) >= max_root_descriptors:
                                raise HistoricalIndexAuditError(
                                    "historical B+ root inventory exceeded its descriptor-count bound"
                                )
                            digest = _digest_from_path(
                                root_path,
                                prefix,
                                allow_flat=allow_flat,
                                allow_sharded=allow_sharded,
                                allow_two_level_sharded=allow_two_level_sharded,
                                label=f"{category} root inventory",
                            )
                            if content_digest(raw) != digest:
                                raise HistoricalIndexAuditError(
                                    f"{category} root descriptor content does not match its path digest"
                                )
                            namespace = root_type
                            prefixes = (
                                CATALOGUE_NODE_PREFIXES
                                if root_type == "catalogue"
                                else EVENT_NODE_PREFIXES
                                if root_type == "event_ledger"
                                else LINEAGE_NODE_PREFIXES
                            )
                            node_port = _SQLiteNodePort(
                                connection,
                                commit_sha,
                                namespace,
                                prefixes,
                            )
                            try:
                                if root_type == "catalogue":
                                    trees, item_count = _catalogue_trees(node_port, commit_sha, raw)
                                    tree_namespace = "catalogue"
                                elif root_type == "event_ledger":
                                    trees, item_count = _event_ledger_trees(node_port, commit_sha, raw)
                                    tree_namespace = "event_ledger"
                                else:
                                    trees, item_count = _lineage_trees(node_port, commit_sha, raw)
                                    tree_namespace = "facet_lineage"
                            except (
                                CatalogueIndexError,
                                EventLedgerIndexError,
                                FacetAssignmentLineageError,
                            ) as exc:
                                raise HistoricalIndexAuditError(
                                    f"{category} root descriptor or root nodes are invalid: {exc}"
                                ) from None

                            try:
                                connection.execute(
                                    """
                                    INSERT INTO root_files(category, digest, path, item_count)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (category, digest, root_path, item_count),
                                )
                            except sqlite3.IntegrityError:
                                raise HistoricalIndexAuditError(
                                    f"{category} root descriptor digest appears at multiple paths"
                                ) from None

                            for tree in trees:
                                reachable_node_count += _walk_tree(
                                    connection,
                                    tree_namespace,
                                    tree,
                                    max_pending_nodes=max_pending_nodes,
                                    max_reachable_nodes=max_reachable_nodes - reachable_node_count,
                                )
                                if reachable_node_count > max_reachable_nodes:
                                    raise HistoricalIndexAuditError(
                                        "historical B+ traversal exceeded its total reachable-node bound"
                                    )
                            root_counts[root_type] += 1
                            if sum(root_counts.values()) % 128 == 0:
                                connection.commit()
                    except HistoricalIndexAuditError:
                        raise
                    except Exception:
                        raise HistoricalIndexAuditError(
                            f"{category} root inventory failed"
                        ) from None
                connection.commit()

                _verify_current_root_anchors(
                    adapter_capabilities,
                    commit_sha,
                    connection,
                    tree_get_budget=tree_get_budget,
                    request_budget=api_get_budget,
                    network_backed=network_backed,
                )

                orphan_rows = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM node_files AS nodes
                    LEFT JOIN reachable_nodes AS reachable
                      ON reachable.namespace = nodes.namespace
                     AND reachable.digest = nodes.digest
                    WHERE reachable.digest IS NULL
                    """
                ).fetchone()
                orphan_node_count = int(orphan_rows[0]) if orphan_rows else 0
                if orphan_node_count:
                    orphan_by_namespace = connection.execute(
                        """
                        SELECT nodes.namespace, COUNT(*)
                        FROM node_files AS nodes
                        LEFT JOIN reachable_nodes AS reachable
                          ON reachable.namespace = nodes.namespace
                         AND reachable.digest = nodes.digest
                        WHERE reachable.digest IS NULL
                        GROUP BY nodes.namespace
                        ORDER BY nodes.namespace
                        """
                    ).fetchall()
                    summary = ", ".join(
                        f"{namespace}={count}"
                        for namespace, count in orphan_by_namespace
                    )
                    raise HistoricalIndexAuditError(
                        f"candidate B+ node inventory contains {orphan_node_count} orphan node file(s) ({summary})"
                    )
            finally:
                connection.close()
    except HistoricalIndexAuditError:
        raise
    except (OSError, sqlite3.Error):
        raise HistoricalIndexAuditError(
            "historical B+ reachability temporary index failed"
        ) from None

    return HistoricalIndexAuditResult(
        commit_sha=commit_sha,
        root_descriptor_count=sum(root_counts.values()),
        catalogue_root_descriptor_count=root_counts["catalogue"],
        event_ledger_root_descriptor_count=root_counts["event_ledger"],
        facet_lineage_root_descriptor_count=root_counts["facet_lineage"],
        node_file_count=node_file_count,
        reachable_node_count=reachable_node_count,
        orphan_node_count=0,
        node_total_bytes=node_total_bytes,
        namespace_node_counts=tuple(sorted(namespace_counts.items())),
        tree_get_attempts=tree_get_budget.used - initial_tree_get_attempts,
        api_get_attempts=api_get_budget.used - initial_api_get_attempts,
    )
