"""Exact-commit reachability audit for retained candidate-v2 B+ roots.

The audit inventories every retained root descriptor, validates every referenced
immutable B+ node, then reconciles the graph against the physical node files.
Reachability state is disk-backed in SQLite; only one node and a bounded DFS
frontier are held in Python memory at a time.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import tempfile
from typing import Any, Iterator

from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    NodeRef,
    PersistentBPlusTree,
    SHA256_REF_RE,
)
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_LEDGER_ROOT_PATH_PREFIX,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    event_ledger_root_path,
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
from .github_gitdata import MEMORY_ROOT


CATALOGUE_FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
CATALOGUE_ROOT_PREFIX = f"{MEMORY_ROOT}catalogue/index-roots/"
CATALOGUE_CURRENT_PATH = f"{MEMORY_ROOT}catalogue/current.json"

_CATALOGUE_NODE_NAMESPACE = "catalogue"
_EVENT_NODE_NAMESPACE = "event_ledger"
_LINEAGE_NODE_NAMESPACE = "facet_assignment_lineage"
_ROOT_FILENAME_RE = re.compile(r"^([0-9a-f]{64})\.json$")
_SHARDED_FILENAME_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})\.json$")
_FLAT_NODE_FILENAME_RE = re.compile(r"^[0-9a-f]{64}\.json$")


class HistoricalBPlusReachabilityError(RuntimeError):
    """A retained B+ root or its immutable node graph failed integrity checks."""


@dataclass(frozen=True, slots=True)
class BPlusNamespaceReachability:
    namespace: str
    root_descriptor_count: int
    reachable_node_count: int
    physical_node_file_count: int
    orphan_node_file_count: int


@dataclass(frozen=True, slots=True)
class HistoricalBPlusReachabilityReport:
    commit_sha: str
    namespaces: tuple[BPlusNamespaceReachability, ...]
    node_read_count: int
    maximum_pending_nodes: int

    @property
    def root_descriptor_count(self) -> int:
        return sum(item.root_descriptor_count for item in self.namespaces)

    @property
    def reachable_node_count(self) -> int:
        return sum(item.reachable_node_count for item in self.namespaces)

    @property
    def physical_node_file_count(self) -> int:
        return sum(item.physical_node_file_count for item in self.namespaces)

    @property
    def orphan_node_file_count(self) -> int:
        return sum(item.orphan_node_file_count for item in self.namespaces)

    @property
    def integrity_ok(self) -> bool:
        return self.orphan_node_file_count == 0


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise HistoricalBPlusReachabilityError(f"{label} contains a duplicate JSON key")
            value[key] = item
        return value

    try:
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=reject_duplicates)
    except HistoricalBPlusReachabilityError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HistoricalBPlusReachabilityError(f"{label} is not valid UTF-8 JSON") from None
    if not isinstance(value, dict):
        raise HistoricalBPlusReachabilityError(f"{label} must be a JSON object")
    return value


def _read_exact(port: Any, commit_sha: str, path: str) -> bytes | None:
    reader = getattr(port, "read_file_streaming", None)
    if callable(reader):
        return reader(commit_sha, path)
    reader = getattr(port, "read_file", None)
    if not callable(reader):
        raise HistoricalBPlusReachabilityError("port has no exact-path file reader")
    return reader(commit_sha, path)


def _iter_file_data(port: Any, commit_sha: str, prefix: str) -> Iterator[tuple[str, bytes]]:
    entry_iterator = getattr(port, "iter_file_entries", None)
    blob_reader = getattr(port, "read_blob_entry", None)
    has_iterator = callable(entry_iterator)
    has_reader = callable(blob_reader)
    if has_iterator != has_reader:
        raise HistoricalBPlusReachabilityError(
            "port exposes an incomplete exact-commit blob-entry streaming interface"
        )

    if has_iterator:
        for entry in entry_iterator(commit_sha, prefix):
            path = getattr(entry, "path", None)
            entry_commit = getattr(entry, "commit_sha", None)
            blob_sha = getattr(entry, "blob_sha", None)
            size = getattr(entry, "size", None)
            if (
                entry_commit != commit_sha
                or not isinstance(path, str)
                or not path.startswith(prefix)
                or not isinstance(blob_sha, str)
                or not GIT_SHA_RE.fullmatch(blob_sha)
                or (
                    size is not None
                    and (type(size) is not int or size < 0 or size > MAX_BLOB_BYTES)
                )
            ):
                raise HistoricalBPlusReachabilityError(
                    "file iterator returned an invalid or differently pinned blob entry"
                )
            raw = blob_reader(entry)
            if (
                not isinstance(raw, bytes)
                or not raw
                or len(raw) > MAX_BLOB_BYTES
                or (size is not None and len(raw) != size)
            ):
                raise HistoricalBPlusReachabilityError("exact-commit blob read is missing or oversized")
            actual_git_sha = hashlib.sha1(
                f"blob {len(raw)}\x00".encode("ascii") + raw
            ).hexdigest()
            if actual_git_sha != blob_sha:
                raise HistoricalBPlusReachabilityError("blob bytes do not match their Git tree identity")
            yield path, raw
        return

    path_iterator = getattr(port, "iter_paths", None)
    if not callable(path_iterator):
        raise HistoricalBPlusReachabilityError(
            "port must expose exact-commit iter_file_entries() or iter_paths()"
        )
    for path in path_iterator(commit_sha, prefix):
        if not isinstance(path, str) or not path.startswith(prefix):
            raise HistoricalBPlusReachabilityError("path iterator escaped its requested namespace")
        raw = _read_exact(port, commit_sha, path)
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BLOB_BYTES:
            raise HistoricalBPlusReachabilityError("listed exact-commit file is missing or oversized")
        yield path, raw


def _content_digest_from_path(path: str, prefix: str, *, allow_sharded: bool) -> str:
    if not isinstance(path, str) or not path.startswith(prefix):
        raise HistoricalBPlusReachabilityError("content-addressed file escaped its fixed namespace")
    relative = path[len(prefix):]
    flat = _FLAT_NODE_FILENAME_RE.fullmatch(relative)
    if flat is not None:
        return "sha256:" + relative[:-5]
    if allow_sharded:
        sharded = _SHARDED_FILENAME_RE.fullmatch(relative)
        if sharded is not None:
            return "sha256:" + sharded.group(1) + sharded.group(2)
    raise HistoricalBPlusReachabilityError(
        "content-addressed file path has an invalid flat or sharded digest layout"
    )


def _insert_root(
    db: sqlite3.Connection,
    namespace: str,
    family: str,
    digest: str,
    path: str,
    item_count: int,
) -> None:
    try:
        db.execute(
            """
            INSERT INTO roots(namespace, family, digest, path, item_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (namespace, family, digest, path, item_count),
        )
    except sqlite3.IntegrityError:
        raise HistoricalBPlusReachabilityError(
            "duplicate historical root descriptor identity or path"
        ) from None


def _walk_tree(
    db: sqlite3.Connection,
    tree: PersistentBPlusTree,
    namespace: str,
    *,
    max_nodes: int,
    max_node_reads: int,
    max_pending_nodes: int,
    max_depth: int,
    counters: dict[str, int],
) -> None:
    """Validate one root graph without retaining all nodes or visited hashes in RAM."""
    tree.nodes.clear()
    tree.refs.clear()
    pending: list[tuple[NodeRef, int]] = [(tree.root, 0)]
    while pending:
        if len(pending) > max_pending_nodes:
            raise HistoricalBPlusReachabilityError(
                "B+ traversal exceeded the configured pending-node frontier"
            )
        counters["maximum_pending_nodes"] = max(counters["maximum_pending_nodes"], len(pending))
        ref, depth = pending.pop()
        if depth > max_depth:
            raise HistoricalBPlusReachabilityError("B+ traversal exceeded the configured tree-depth bound")
        if not isinstance(ref.sha256, str) or not SHA256_REF_RE.fullmatch(ref.sha256):
            raise HistoricalBPlusReachabilityError("B+ child node digest is malformed")

        inserted_reachable = db.execute(
            "INSERT OR IGNORE INTO reachable_nodes(namespace, digest) VALUES (?, ?)",
            (namespace, ref.sha256),
        ).rowcount
        if inserted_reachable:
            counters["reachable_nodes"] += 1
            if counters["reachable_nodes"] > max_nodes:
                raise HistoricalBPlusReachabilityError(
                    "reachable B+ graph exceeded the configured node budget"
                )
        expected_ref_json = canonical_json_bytes(ref.as_json()).decode("utf-8")
        existing = db.execute(
            """
            SELECT ref_json FROM validated_nodes
            WHERE namespace=? AND digest=? AND kind=? AND leaf_capacity=?
              AND fanout=? AND path_prefix=? AND sharded=?
            """,
            (
                namespace,
                ref.sha256,
                tree.kind,
                tree.leaf_capacity,
                tree.fanout,
                tree._read_node_path_prefix,
                int(bool(tree._read_node_path_sharded)),
            ),
        ).fetchone()
        if existing is not None:
            if existing[0] != expected_ref_json:
                raise HistoricalBPlusReachabilityError(
                    "historical B+ roots disagree about a shared node's min/max/count descriptor"
                )
            continue

        if counters["node_reads"] >= max_node_reads:
            raise HistoricalBPlusReachabilityError("B+ audit exceeded the configured node-read budget")
        try:
            node = tree._load(ref)
        except CatalogueIndexError as exc:
            raise HistoricalBPlusReachabilityError(f"referenced B+ node is invalid: {exc}") from None
        counters["node_reads"] += 1

        children: list[NodeRef] = []
        if node.get("leaf") is False:
            raw_children = node.get("children")
            if not isinstance(raw_children, list):
                raise HistoricalBPlusReachabilityError("B+ internal node has no child list")
            for child in raw_children:
                if not isinstance(child, dict):
                    raise HistoricalBPlusReachabilityError("B+ child descriptor is malformed")
                children.append(
                    NodeRef(
                        child.get("sha256"),
                        child.get("min"),
                        child.get("max"),
                        child.get("count"),
                    )
                )

        db.execute(
            """
            INSERT INTO validated_nodes(
                namespace, digest, kind, leaf_capacity, fanout, path_prefix, sharded, ref_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                namespace,
                ref.sha256,
                tree.kind,
                tree.leaf_capacity,
                tree.fanout,
                tree._read_node_path_prefix,
                int(bool(tree._read_node_path_sharded)),
                expected_ref_json,
            ),
        )
        tree.nodes.clear()
        tree.refs.clear()

        for child in reversed(children):
            pending.append((child, depth + 1))
        if len(pending) > max_pending_nodes:
            raise HistoricalBPlusReachabilityError(
                "B+ traversal exceeded the configured pending-node frontier"
            )
        if counters["node_reads"] % 512 == 0:
            db.commit()

    tree.nodes.clear()
    tree.refs.clear()


def _root_prefixes() -> Iterator[tuple[str, str, str]]:
    for family in CATALOGUE_FAMILIES:
        yield (
            _CATALOGUE_NODE_NAMESPACE,
            family,
            f"{CATALOGUE_ROOT_PREFIX}{family}/sha256/",
        )
    yield (
        _EVENT_NODE_NAMESPACE,
        "event-ledger",
        EVENT_LEDGER_ROOT_PATH_PREFIX,
    )
    yield (
        _LINEAGE_NODE_NAMESPACE,
        "facet-assignment-lineage",
        FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
    )


def _verify_current_pointers(port: Any, commit_sha: str, db: sqlite3.Connection) -> None:
    catalogue_raw = _read_exact(port, commit_sha, CATALOGUE_CURRENT_PATH)
    if catalogue_raw is not None:
        catalogue = _strict_json_object(catalogue_raw, "current catalogue")
        indexes = catalogue.get("catalogue_indexes")
        if indexes is not None:
            if not isinstance(indexes, dict) or set(indexes) != set(CATALOGUE_FAMILIES):
                raise HistoricalBPlusReachabilityError("current catalogue root map is malformed")
            for family in CATALOGUE_FAMILIES:
                pointer = indexes.get(family)
                if not isinstance(pointer, dict) or set(pointer) != {"count", "path", "sha256"}:
                    raise HistoricalBPlusReachabilityError(
                        f"current catalogue pointer for {family} is malformed"
                    )
                digest = pointer.get("sha256")
                count = pointer.get("count")
                expected_path = (
                    f"{CATALOGUE_ROOT_PREFIX}{family}/sha256/"
                    f"{digest.split(':', 1)[1]}.json"
                    if isinstance(digest, str) and SHA256_REF_RE.fullmatch(digest)
                    else None
                )
                if (
                    expected_path is None
                    or pointer.get("path") != expected_path
                    or type(count) is not int
                    or count < 0
                ):
                    raise HistoricalBPlusReachabilityError(
                        f"current catalogue pointer for {family} has an invalid identity/path/count"
                    )
                row = db.execute(
                    """
                    SELECT item_count FROM roots
                    WHERE namespace=? AND family=? AND digest=?
                    """,
                    (_CATALOGUE_NODE_NAMESPACE, family, digest),
                ).fetchone()
                if row is None or row[0] != count:
                    raise HistoricalBPlusReachabilityError(
                        f"current catalogue root for {family} is absent or has a count mismatch"
                    )

    event_head_raw = _read_exact(port, commit_sha, EVENT_LEDGER_HEAD_PATH)
    event_head: dict[str, Any] | None = None
    if event_head_raw is not None:
        event_head = _strict_json_object(event_head_raw, "EventLedger HEAD")
        event_digest = event_head.get("root_sha256")
        event_count = event_head.get("event_count")
        if (
            event_head.get("format") != "sfra.memory.event-ledger-head.v2"
            or type(event_count) is not int
            or event_count < 0
            or not isinstance(event_digest, str)
            or not SHA256_REF_RE.fullmatch(event_digest)
            or event_head.get("root_path") != event_ledger_root_path(event_digest)
        ):
            raise HistoricalBPlusReachabilityError("EventLedger HEAD root pointer is malformed")
        row = db.execute(
            """
            SELECT item_count FROM roots
            WHERE namespace=? AND family=? AND digest=?
            """,
            (_EVENT_NODE_NAMESPACE, "event-ledger", event_digest),
        ).fetchone()
        if row is None or row[0] != event_count:
            raise HistoricalBPlusReachabilityError(
                "current EventLedger root is absent or disagrees with its HEAD count"
            )

    lineage_head_raw = _read_exact(port, commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    if lineage_head_raw is not None:
        if event_head is None:
            raise HistoricalBPlusReachabilityError(
                "facet-assignment lineage HEAD exists without an EventLedger v2 HEAD"
            )
        try:
            lineage_head = validate_facet_assignment_lineage_head(
                lineage_head_raw,
                expected_event_count=event_head["event_count"],
                expected_event_ledger_root_sha256=event_head["root_sha256"],
            )
        except FacetAssignmentLineageError as exc:
            raise HistoricalBPlusReachabilityError(f"facet-assignment lineage HEAD is invalid: {exc}") from None
        digest = lineage_head["lineage_root_sha256"]
        row = db.execute(
            """
            SELECT item_count FROM roots
            WHERE namespace=? AND family=? AND digest=?
            """,
            (_LINEAGE_NODE_NAMESPACE, "facet-assignment-lineage", digest),
        ).fetchone()
        if row is None or row[0] != lineage_head["assignment_event_count"]:
            raise HistoricalBPlusReachabilityError(
                "current facet-assignment lineage root is absent or disagrees with its HEAD"
            )


def audit_historical_bplus_reachability(
    port: Any,
    commit_sha: str,
    *,
    max_root_descriptors: int = 100_000,
    max_directory_entries: int = 1_000_000,
    max_nodes: int = 5_000_000,
    max_node_reads: int = 10_000_000,
    max_pending_nodes: int = 8_192,
    max_depth: int = 128,
) -> HistoricalBPlusReachabilityReport:
    """Audit every retained catalogue, EventLedger and lineage root at one commit.

    Root descriptors are discovered from their immutable namespaces, not just
    from the current HEAD pointers. All reachable B+ nodes are checked against
    their parent descriptors and content digests. A disk-backed SQLite set
    deduplicates historical sharing and reconciles the resulting graph against
    physical node files without materializing a repository-wide path/hash set.

    The function is read-only and candidate-v2-only. Orphan node files are
    reported in the result; missing/corrupt reachable nodes and malformed
    descriptors fail closed.
    """
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise HistoricalBPlusReachabilityError("audit commit SHA is invalid")
    for name, value, minimum in (
        ("max_root_descriptors", max_root_descriptors, 1),
        ("max_directory_entries", max_directory_entries, 1),
        ("max_nodes", max_nodes, 1),
        ("max_node_reads", max_node_reads, 1),
        ("max_pending_nodes", max_pending_nodes, 1),
        ("max_depth", max_depth, 0),
    ):
        if type(value) is not int or value < minimum:
            raise HistoricalBPlusReachabilityError(f"{name} is outside its positive bounded range")

    counters = {
        "root_descriptors": 0,
        "node_reads": 0,
        "reachable_nodes": 0,
        "maximum_pending_nodes": 0,
    }
    with tempfile.TemporaryDirectory(prefix="sfra-bplus-reachability-") as directory:
        db_path = f"{directory}/reachability.sqlite3"
        db = sqlite3.connect(db_path)
        try:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA temp_store=FILE")
            db.execute("PRAGMA cache_size=-2048")
            db.execute(
                """
                CREATE TABLE roots(
                    namespace TEXT NOT NULL,
                    family TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    item_count INTEGER NOT NULL,
                    PRIMARY KEY(namespace, family, digest)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE reachable_nodes(
                    namespace TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    PRIMARY KEY(namespace, digest)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE validated_nodes(
                    namespace TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    leaf_capacity INTEGER NOT NULL,
                    fanout INTEGER NOT NULL,
                    path_prefix TEXT NOT NULL,
                    sharded INTEGER NOT NULL,
                    ref_json TEXT NOT NULL,
                    PRIMARY KEY(namespace, digest, kind, leaf_capacity, fanout, path_prefix, sharded)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE physical_nodes(
                    namespace TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    path TEXT NOT NULL,
                    PRIMARY KEY(namespace, digest),
                    UNIQUE(namespace, path)
                )
                """
            )

            for namespace, family, root_prefix in _root_prefixes():
                entry_count = 0
                for path, raw in _iter_file_data(port, commit_sha, root_prefix):
                    entry_count += 1
                    if entry_count > max_directory_entries:
                        raise HistoricalBPlusReachabilityError(
                            f"{namespace}/{family} root directory exceeded its entry budget"
                        )
                    if namespace == _CATALOGUE_NODE_NAMESPACE:
                        expected_digest = _content_digest_from_path(
                            path, root_prefix, allow_sharded=False
                        )
                    elif namespace == _EVENT_NODE_NAMESPACE:
                        expected_digest = _content_digest_from_path(
                            path, root_prefix, allow_sharded=True
                        )
                        if path != event_ledger_root_path(expected_digest):
                            raise HistoricalBPlusReachabilityError(
                                "EventLedger root descriptor path is not canonical"
                            )
                    else:
                        expected_digest = _content_digest_from_path(
                            path, root_prefix, allow_sharded=True
                        )
                        if path != facet_assignment_lineage_root_path(expected_digest):
                            raise HistoricalBPlusReachabilityError(
                                "facet-assignment lineage root descriptor path is not canonical"
                            )
                    if content_digest(raw) != expected_digest:
                        raise HistoricalBPlusReachabilityError(
                            f"{namespace}/{family} root descriptor digest does not match its path"
                        )
                    counters["root_descriptors"] += 1
                    if counters["root_descriptors"] > max_root_descriptors:
                        raise HistoricalBPlusReachabilityError(
                            "historical root inventory exceeded the configured descriptor budget"
                        )

                    try:
                        if namespace == _CATALOGUE_NODE_NAMESPACE:
                            pair = CatalogueIndexPair.from_root_descriptor(
                                port,
                                commit_sha,
                                raw,
                                read_path_streaming=True,
                            )
                            item_count = pair.ordered.root.count
                            trees = (pair.ordered, pair.membership)
                        elif namespace == _EVENT_NODE_NAMESPACE:
                            pair = EventLedgerIndexPair.from_root_descriptor(port, commit_sha, raw)
                            item_count = pair.event_count
                            trees = (
                                pair.ordered,
                                pair.event_ids,
                                pair.event_digests,
                                pair.payload_chunks,
                            )
                        else:
                            pair = FacetAssignmentLineageIndex.from_root_descriptor(
                                port,
                                commit_sha,
                                raw,
                            )
                            item_count = pair.assignment_event_count
                            trees = (
                                pair.assignment_sequences,
                                pair.assignment_ids,
                                pair.reviewed_successors,
                                pair.cardinality_groups,
                            )
                    except (CatalogueIndexError, EventLedgerIndexError, FacetAssignmentLineageError) as exc:
                        raise HistoricalBPlusReachabilityError(
                            f"retained {namespace}/{family} root descriptor is invalid: {exc}"
                        ) from None

                    _insert_root(
                        db,
                        namespace,
                        family,
                        expected_digest,
                        path,
                        item_count,
                    )
                    for tree in trees:
                        _walk_tree(
                            db,
                            tree,
                            namespace,
                            max_nodes=max_nodes,
                            max_node_reads=max_node_reads,
                            max_pending_nodes=max_pending_nodes,
                            max_depth=max_depth,
                            counters=counters,
                        )
                    if counters["root_descriptors"] % 128 == 0:
                        db.commit()

            _verify_current_pointers(port, commit_sha, db)

            node_namespaces = (
                (_CATALOGUE_NODE_NAMESPACE, INDEX_NODE_PATH_PREFIX, True),
                (_EVENT_NODE_NAMESPACE, EVENT_LEDGER_NODE_PATH_PREFIX, True),
                (_LINEAGE_NODE_NAMESPACE, FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX, True),
            )
            total_physical_files = 0
            for namespace, node_prefix, allow_sharded in node_namespaces:
                namespace_files = 0
                for path, raw in _iter_file_data(port, commit_sha, node_prefix):
                    namespace_files += 1
                    total_physical_files += 1
                    if total_physical_files > max_nodes:
                        raise HistoricalBPlusReachabilityError(
                            "physical B+ node inventory exceeded the configured node budget"
                        )
                    digest = _content_digest_from_path(
                        path,
                        node_prefix,
                        allow_sharded=allow_sharded,
                    )
                    if content_digest(raw) != digest:
                        raise HistoricalBPlusReachabilityError(
                            "physical B+ node bytes do not match their content-addressed path"
                        )
                    try:
                        db.execute(
                            """
                            INSERT INTO physical_nodes(namespace, digest, path)
                            VALUES (?, ?, ?)
                            """,
                            (namespace, digest, path),
                        )
                    except sqlite3.IntegrityError:
                        raise HistoricalBPlusReachabilityError(
                            "duplicate physical path or duplicate content digest in a B+ node namespace"
                        ) from None
                    if namespace_files > max_directory_entries:
                        raise HistoricalBPlusReachabilityError(
                            f"{namespace} physical node directory exceeded its entry budget"
                        )
                    if namespace_files % 512 == 0:
                        db.commit()

            missing = db.execute(
                """
                SELECT r.namespace, r.digest
                FROM reachable_nodes AS r
                LEFT JOIN physical_nodes AS p
                  ON p.namespace=r.namespace AND p.digest=r.digest
                WHERE p.digest IS NULL
                LIMIT 1
                """
            ).fetchone()
            if missing is not None:
                raise HistoricalBPlusReachabilityError(
                    f"reachable B+ node is absent from the physical inventory: {missing[0]} {missing[1]}"
                )

            namespace_reports: list[BPlusNamespaceReachability] = []
            for namespace in (
                _CATALOGUE_NODE_NAMESPACE,
                _EVENT_NODE_NAMESPACE,
                _LINEAGE_NODE_NAMESPACE,
            ):
                root_count = db.execute(
                    "SELECT COUNT(*) FROM roots WHERE namespace=?",
                    (namespace,),
                ).fetchone()[0]
                reachable_count = db.execute(
                    "SELECT COUNT(*) FROM reachable_nodes WHERE namespace=?",
                    (namespace,),
                ).fetchone()[0]
                physical_count = db.execute(
                    "SELECT COUNT(*) FROM physical_nodes WHERE namespace=?",
                    (namespace,),
                ).fetchone()[0]
                orphan_count = db.execute(
                    """
                    SELECT COUNT(*)
                    FROM physical_nodes AS p
                    LEFT JOIN reachable_nodes AS r
                      ON r.namespace=p.namespace AND r.digest=p.digest
                    WHERE p.namespace=? AND r.digest IS NULL
                    """,
                    (namespace,),
                ).fetchone()[0]
                namespace_reports.append(
                    BPlusNamespaceReachability(
                        namespace=namespace,
                        root_descriptor_count=root_count,
                        reachable_node_count=reachable_count,
                        physical_node_file_count=physical_count,
                        orphan_node_file_count=orphan_count,
                    )
                )

            db.commit()
            return HistoricalBPlusReachabilityReport(
                commit_sha=commit_sha,
                namespaces=tuple(namespace_reports),
                node_read_count=counters["node_reads"],
                maximum_pending_nodes=counters["maximum_pending_nodes"],
            )
        finally:
            db.close()
