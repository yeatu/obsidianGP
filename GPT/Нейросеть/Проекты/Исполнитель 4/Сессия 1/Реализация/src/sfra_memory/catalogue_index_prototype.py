"""Synthetic-only prototype of a bounded, immutable v2 catalogue index.

This module is deliberately not wired into MemoryReader, MemoryStore, or
MemoryAuditor. It is an RFC proof harness for two persistent B+ trees:

* an append-order tree keyed by monotonic sequence number; and
* a membership tree keyed by the object SHA-256 reference.

The exact root is intended to be pinned by a memory commit. Callers must keep
prior root descriptors reachable from the append-only event history so that
old immutable path-copy nodes are not misclassified as orphans.
"""

from __future__ import annotations

import base64
import bisect
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Sequence

from .canonical import canonical_json_bytes, content_digest
from .github_gitdata import MAX_BLOB_BYTES

SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FORMAT_NODE = "sfra.memory.catalogue-index-node.v2"
FORMAT_ROOT = "sfra.memory.catalogue-index-root.v2"
FORMAT_CURSOR = "sfra.memory.catalogue-cursor.v2"
MAX_PAGE_ENTRIES = 256


class CatalogueIndexError(ValueError):
    """An index identity, ordering, size, or cursor invariant failed."""


def _digest(data: bytes) -> str:
    return content_digest(data)


def _validate_ref(value: str) -> None:
    if not isinstance(value, str) or not SHA256_REF_RE.fullmatch(value):
        raise CatalogueIndexError("catalogue entry must be a full sha256:<64-hex> reference")


@dataclass(frozen=True)
class NodeRef:
    sha256: str
    minimum: int | str
    maximum: int | str
    count: int

    def as_json(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "max": self.maximum,
            "min": self.minimum,
            "sha256": self.sha256,
        }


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
    ) -> None:
        if kind not in {"ordered", "membership"}:
            raise ValueError("kind must be 'ordered' or 'membership'")
        if type(leaf_capacity) is not int or leaf_capacity < 2:
            raise ValueError("leaf_capacity must be an integer >= 2")
        if type(fanout) is not int or fanout < 2:
            raise ValueError("fanout must be an integer >= 2")
        self.kind = kind
        self.leaf_capacity = leaf_capacity
        self.fanout = fanout
        self.nodes: dict[str, bytes] = {}
        self.refs: dict[str, NodeRef] = {}
        self._transaction_created: list[str] | None = None
        self.root = self._store_leaf([])

    def _store(self, payload: dict[str, Any], minimum: int | str, maximum: int | str, count: int) -> NodeRef:
        raw = canonical_json_bytes(payload)
        if len(raw) > MAX_BLOB_BYTES:
            raise CatalogueIndexError("serialized index node exceeds the Git blob size limit")
        sha = _digest(raw)
        if sha not in self.nodes:
            self.nodes[sha] = raw
            if self._transaction_created is not None:
                self._transaction_created.append(sha)
        ref = NodeRef(sha, minimum, maximum, count)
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

    def _finish_transaction(self) -> None:
        self._transaction_created = None

    def _store_leaf(self, entries: Sequence[Any]) -> NodeRef:
        if self.kind == "membership":
            normalized = [entry if isinstance(entry, str) else entry[0] for entry in entries]
        else:
            normalized = [[entry[0], entry[1]] for entry in entries]
        if normalized:
            minimum = normalized[0] if self.kind == "membership" else normalized[0][0]
            maximum = normalized[-1] if self.kind == "membership" else normalized[-1][0]
        else:
            minimum = maximum = 0 if self.kind == "ordered" else ""
        return self._store(
            {
                "entries": normalized,
                "format": FORMAT_NODE,
                "kind": self.kind,
                "leaf": True,
                "schema_version": 2,
            },
            minimum,
            maximum,
            len(normalized),
        )

    def _store_internal(self, children: Sequence[NodeRef]) -> NodeRef:
        if not children or len(children) > self.fanout:
            raise CatalogueIndexError("internal node fanout is outside the configured bounds")
        for previous, current in zip(children, children[1:]):
            if previous.maximum >= current.minimum:
                raise CatalogueIndexError("child key ranges overlap or are not strictly ordered")
        return self._store(
            {
                "children": [child.as_json() for child in children],
                "format": FORMAT_NODE,
                "kind": self.kind,
                "leaf": False,
                "schema_version": 2,
            },
            children[0].minimum,
            children[-1].maximum,
            sum(child.count for child in children),
        )

    def _load(self, ref: NodeRef) -> dict[str, Any]:
        raw = self.nodes.get(ref.sha256)
        if raw is None or _digest(raw) != ref.sha256:
            raise CatalogueIndexError("referenced immutable index node is missing or corrupt")
        try:
            value = json.loads(raw.decode("utf-8"))
            canonical = canonical_json_bytes(value)
        except (ValueError, TypeError):
            raise CatalogueIndexError("index node is not valid canonical UTF-8 JSON") from None
        if canonical != raw:
            raise CatalogueIndexError("index node is not canonical JSON")
        if not isinstance(value, dict):
            raise CatalogueIndexError("index node envelope is malformed")
        is_leaf = value.get("leaf")
        expected_fields = {
            "entries" if is_leaf is True else "children",
            "format",
            "kind",
            "leaf",
            "schema_version",
        }
        if (
            set(value) != expected_fields
            or value.get("format") != FORMAT_NODE
            or type(value.get("schema_version")) is not int
            or value.get("schema_version") != 2
            or value.get("kind") != self.kind
            or type(is_leaf) is not bool
        ):
            raise CatalogueIndexError("index node envelope is malformed")
        return value

    def _insert(self, ref: NodeRef, key: int | str, value: str) -> list[NodeRef]:
        node = self._load(ref)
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
            NodeRef(item["sha256"], item["min"], item["max"], item["count"])
            for item in node["children"]
        ]
        maxima = [child.maximum for child in children]
        at = bisect.bisect_left(maxima, key)
        if at == len(children):
            at -= 1
        replacement = self._insert(children[at], key, value)
        updated_children = children[:at] + replacement + children[at + 1:]
        if len(updated_children) <= self.fanout:
            return [self._store_internal(updated_children)]
        middle = len(updated_children) // 2
        return [
            self._store_internal(updated_children[:middle]),
            self._store_internal(updated_children[middle:]),
        ]

    def append(self, value: str) -> bool:
        """Append a new digest at the next sequence; exact earlier replay is idempotent."""
        if self.kind != "ordered":
            raise CatalogueIndexError("append is supported only by the ordered index")
        _validate_ref(value)
        return self.insert(self.root.count, value)

    def _planned_root(self, key: int | str, value: str) -> NodeRef:
        result = self._insert(self.root, key, value)
        return result[0] if len(result) == 1 else self._store_internal(result)

    def insert(self, key: int | str, value: str) -> bool:
        """Insert one key/value pair; return False for an exact replay."""
        if self.kind == "ordered":
            if type(key) is not int or key < 0:
                raise CatalogueIndexError("ordered index keys must be non-negative integer sequences")
            if key > self.root.count:
                raise CatalogueIndexError("ordered index append would create a sequence gap")
            _validate_ref(value)
        else:
            if not isinstance(key, str):
                raise CatalogueIndexError("membership index keys must be strings")
            _validate_ref(key)
            _validate_ref(value)
            if key != value:
                raise CatalogueIndexError("membership index key and value must be the same digest")
        before = self.root.sha256
        self.root = self._planned_root(key, value)
        return self.root.sha256 != before

    def get(self, key: int | str) -> str | None:
        ref = self.root
        while True:
            node = self._load(ref)
            if node["leaf"]:
                entries = node["entries"]
                keys = entries if self.kind == "membership" else [item[0] for item in entries]
                at = bisect.bisect_left(keys, key)
                if at < len(keys) and keys[at] == key:
                    return entries[at] if self.kind == "membership" else entries[at][1]
                return None
            children = [
                NodeRef(item["sha256"], item["min"], item["max"], item["count"])
                for item in node["children"]
            ]
            maxima = [child.maximum for child in children]
            at = bisect.bisect_left(maxima, key)
            if at == len(children) or key < children[at].minimum:
                return None
            ref = children[at]

    def iter_items(self) -> Iterator[tuple[int | str, str]]:
        """Stream all leaf entries in key order without repeated root lookups."""
        pending = [self.root]
        while pending:
            ref = pending.pop()
            node = self._load(ref)
            if node["leaf"]:
                if self.kind == "membership":
                    for digest in node["entries"]:
                        yield digest, digest
                else:
                    for key, value in node["entries"]:
                        yield key, value
            else:
                children = [
                    NodeRef(item["sha256"], item["min"], item["max"], item["count"])
                    for item in node["children"]
                ]
                pending.extend(reversed(children))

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

    def _collect(self, ref: NodeRef, skip: int, remaining: int, out: list[tuple[int | str, str]]) -> None:
        if remaining <= 0 or skip >= ref.count:
            return
        node = self._load(ref)
        if node["leaf"]:
            for key, value in node["entries"][skip:skip + remaining]:
                out.append((key, value))
            return
        for child_data in node["children"]:
            child = NodeRef(child_data["sha256"], child_data["min"], child_data["max"], child_data["count"])
            if skip >= child.count:
                skip -= child.count
                continue
            take_before = len(out)
            self._collect(child, skip, remaining, out)
            added = len(out) - take_before
            remaining -= added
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
    ) -> "PersistentBPlusTree":
        """Build a balanced tree from strictly increasing keys in linear time."""
        tree = cls(kind, leaf_capacity=leaf_capacity, fanout=fanout)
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
                _validate_ref(value)
            else:
                if not isinstance(key, str):
                    raise CatalogueIndexError("membership index keys must be strings")
                _validate_ref(key)
                _validate_ref(value)
                if key != value:
                    raise CatalogueIndexError("membership index key and value must be the same digest")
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
        while len(level) > 1:
            next_level: list[NodeRef] = []
            group_count = (len(level) + fanout - 1) // fanout
            base_size, remainder = divmod(len(level), group_count)
            offset = 0
            for group_index in range(group_count):
                group_size = base_size + (1 if group_index < remainder else 0)
                next_level.append(tree._store_internal(level[offset:offset + group_size]))
                offset += group_size
            level = next_level
        tree.root = level[0]
        return tree

    @property
    def height(self) -> int:
        height = 0
        ref = self.root
        while True:
            node = self._load(ref)
            if node["leaf"]:
                return height
            first = node["children"][0]
            ref = NodeRef(first["sha256"], first["min"], first["max"], first["count"])
            height += 1

    def validate(self, root_sha: str | None = None) -> NodeRef:
        """Verify hashes, node envelopes, ordering, ranges, fanout, and counts."""
        root_hash = self.root.sha256 if root_sha is None else root_sha
        root_ref = self.refs.get(root_hash)
        if root_ref is None:
            raise CatalogueIndexError("requested index root is missing")

        def visit(ref: NodeRef, *, is_root: bool) -> NodeRef:
            node = self._load(ref)
            if node["leaf"]:
                entries = node.get("entries")
                if not isinstance(entries, list) or len(entries) > self.leaf_capacity:
                    raise CatalogueIndexError("index leaf entry count is invalid")
                previous: int | str | None = None
                for item in entries:
                    if self.kind == "ordered":
                        if not isinstance(item, list) or len(item) != 2:
                            raise CatalogueIndexError("ordered index leaf entry is malformed")
                        key, value = item
                        if type(key) is not int or key < 0:
                            raise CatalogueIndexError("ordered leaf key is invalid")
                        _validate_ref(value)
                    else:
                        key = item
                        _validate_ref(key)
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
                actual = NodeRef(ref.sha256, minimum, maximum, len(entries))
            else:
                children_json = node.get("children")
                if not isinstance(children_json, list) or len(children_json) > self.fanout:
                    raise CatalogueIndexError("index internal fanout is invalid")
                if is_root and len(children_json) < 2:
                    raise CatalogueIndexError("index root must have at least two children")
                children: list[NodeRef] = []
                total = 0
                for item in children_json:
                    if not isinstance(item, dict) or set(item) != {"count", "max", "min", "sha256"}:
                        raise CatalogueIndexError("index child descriptor is malformed")
                    child = NodeRef(item.get("sha256"), item.get("min"), item.get("max"), item.get("count"))
                    if (
                        not isinstance(child.sha256, str)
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
                        not isinstance(child.minimum, str)
                        or not isinstance(child.maximum, str)
                        or not SHA256_REF_RE.fullmatch(child.minimum)
                        or not SHA256_REF_RE.fullmatch(child.maximum)
                        or child.minimum > child.maximum
                    ):
                        raise CatalogueIndexError("membership child range is invalid")
                    actual_child = visit(child, is_root=False)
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
                actual = NodeRef(ref.sha256, children[0].minimum, children[-1].maximum, total)
            if actual != ref:
                raise CatalogueIndexError("index node descriptor count/range mismatch")
            return actual

        return visit(root_ref, is_root=True)

    def reachable_node_hashes(self, roots: Sequence[str] | None = None) -> set[str]:
        """Return hashes reachable from current or explicitly retained historical roots."""
        pending = [self.root.sha256] if roots is None else list(roots)
        reachable: set[str] = set()
        while pending:
            sha = pending.pop()
            if sha in reachable:
                continue
            raw = self.nodes.get(sha)
            if raw is None or _digest(raw) != sha:
                raise CatalogueIndexError("historical root references a missing or corrupt node")
            reachable.add(sha)
            node = json.loads(raw.decode("utf-8"))
            if node.get("leaf") is False:
                pending.extend(item["sha256"] for item in node.get("children", []))
        return reachable


class CatalogueIndexPrototype:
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

    def append(self, digest: str) -> bool:
        _validate_ref(digest)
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
            ordered_root = self.ordered._planned_root(sequence, digest)
            membership_root = self.membership._planned_root(digest, digest)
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

        self.ordered.root = ordered_root
        self.membership.root = membership_root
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
        root = canonical_json_bytes(
            {
                "format": FORMAT_ROOT,
                "fanout": self.ordered.fanout,
                "leaf_capacity": self.ordered.leaf_capacity,
                "membership_key": "object-sha256-ascending-v1",
                "membership_root": self.membership.root.as_json(),
                "max_page_entries": MAX_PAGE_ENTRIES,
                "ordering": "append-sequence-ascending-v1",
                "ordered_root": self.ordered.root.as_json(),
                "record_count": self.ordered.root.count,
                "schema_version": 2,
            }
        )
        if len(root) > MAX_BLOB_BYTES:
            raise CatalogueIndexError("catalogue root descriptor exceeds the Git blob size limit")
        return root


def build_prototype_indexes(
    digests: Sequence[str],
    *,
    leaf_capacity: int = 256,
    fanout: int = 128,
) -> tuple[PersistentBPlusTree, PersistentBPlusTree, bytes]:
    """Build the append-order and uniqueness indexes for synthetic SHA refs."""
    if not isinstance(digests, Sequence):
        raise CatalogueIndexError("digests must be a finite sequence")
    if any(not isinstance(item, str) or not SHA256_REF_RE.fullmatch(item) for item in digests):
        raise CatalogueIndexError("catalogue contains an invalid object SHA-256 reference")
    if len(set(digests)) != len(digests):
        raise CatalogueIndexError("catalogue contains duplicate object SHA-256 references")

    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, digest) for sequence, digest in enumerate(digests)),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        ((digest, digest) for digest in sorted(digests)),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    index = CatalogueIndexPrototype(ordered, membership)
    return ordered, membership, index.root_descriptor()


def encode_cursor(commit_sha: str, root_sha: str, next_sequence: int) -> str:
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise CatalogueIndexError("cursor commit SHA is invalid")
    if not isinstance(root_sha, str) or not SHA256_REF_RE.fullmatch(root_sha):
        raise CatalogueIndexError("cursor root SHA is invalid")
    if type(next_sequence) is not int or next_sequence < 0:
        raise CatalogueIndexError("cursor sequence is invalid")
    payload = canonical_json_bytes(
        {
            "format": FORMAT_CURSOR,
            "memory_commit_sha": commit_sha,
            "next_sequence": next_sequence,
            "root_sha256": root_sha,
            "schema_version": 2,
        }
    )
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(token: str, *, expected_commit_sha: str, expected_root_sha: str) -> int:
    if not isinstance(expected_commit_sha, str) or not GIT_SHA_RE.fullmatch(expected_commit_sha):
        raise CatalogueIndexError("expected cursor commit SHA is invalid")
    if not isinstance(expected_root_sha, str) or not SHA256_REF_RE.fullmatch(expected_root_sha):
        raise CatalogueIndexError("expected cursor root SHA is invalid")
    if not isinstance(token, str) or not token:
        raise CatalogueIndexError("cursor token is empty")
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

    # Require one canonical base64url representation and canonical UTF-8 JSON.
    # This prevents alternate encodings and hidden extension fields in cursors.
    if (
        base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token
        or not isinstance(value, dict)
        or canonical_json_bytes(value) != raw
        or set(value) != {
            "format",
            "memory_commit_sha",
            "next_sequence",
            "root_sha256",
            "schema_version",
        }
        or value.get("format") != FORMAT_CURSOR
        or value.get("schema_version") != 2
        or value.get("memory_commit_sha") != expected_commit_sha
        or value.get("root_sha256") != expected_root_sha
        or type(value.get("next_sequence")) is not int
        or value["next_sequence"] < 0
    ):
        raise CatalogueIndexError("cursor does not belong to the exact memory commit and index root")
    return value["next_sequence"]
