"""Stable structural-node identities and conservative remapping."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import PurePosixPath
from typing import Any

from .models import ParsedDocument, StructuralNode


def content_hash(raw_text: str) -> str:
    """SHA-256 over the exact UTF-8 source slice."""
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


DETERMINISTIC_NODE_ID_STRATEGY = "source-address-v1"


def deterministic_node_id(source_identity: str, node: StructuralNode) -> str:
    """Return a stable SHA-256 Node ID for one exact source address.

    The namespace identifies the logical repository/ref/source root. The
    relative path, structural type/heading path, exact source span and content
    hash form the base address. The mutable Git commit and ancestor IDs are
    deliberately excluded here. source_address_node_ids() retains this base
    ID for unique addresses and adds a structural-path discriminator only
    when multiple nodes share the same base address.
    """
    if (
        not isinstance(source_identity, str)
        or not source_identity.strip()
        or source_identity.strip() != source_identity
        or len(source_identity) > 1024
        or any(ord(char) < 32 or ord(char) == 127 for char in source_identity)
        or chr(92) in source_identity
    ):
        raise ValueError("source_identity must be bounded canonical text")
    if not isinstance(node, StructuralNode):
        raise TypeError("node must be a StructuralNode")
    if (
        not isinstance(node.source_path, str)
        or not node.source_path
        or chr(92) in node.source_path
    ):
        raise ValueError("node.source_path must be a relative POSIX path")
    path = PurePosixPath(node.source_path)
    if (
        path.is_absolute()
        or path.as_posix() != node.source_path
        or any(part in {"", ".", ".."} for part in node.source_path.split("/"))
    ):
        raise ValueError("node.source_path must be a canonical relative POSIX path")
    if not isinstance(node.node_type, str) or not node.node_type:
        raise ValueError("node.node_type must be a non-empty string")
    if not isinstance(node.heading_path, (tuple, list)) or any(
        not isinstance(part, str) for part in node.heading_path
    ):
        raise ValueError("node.heading_path must contain only strings")

    address = {
        "strategy": DETERMINISTIC_NODE_ID_STRATEGY,
        "source_identity": source_identity,
        "source_path": node.source_path,
        "node_type": node.node_type,
        "heading_path": list(node.heading_path),
        "span": {
            "line_start": node.line_start,
            "line_end": node.line_end,
            "char_start": node.char_start,
            "char_end": node.char_end,
            "byte_start": node.byte_start,
            "byte_end": node.byte_end,
        },
        "content_hash": content_hash(node.raw_text),
    }
    canonical = json.dumps(
        address,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return "node_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

def source_address_collision_node_id(
    source_identity: str,
    base_node_id: str,
    structural_path: tuple[tuple[str, int], ...],
) -> str:
    """Disambiguate one repeated base address using its structural tree path."""
    if not isinstance(base_node_id, str) or not base_node_id.startswith("node_"):
        raise ValueError("base_node_id must be a source-address Node ID")
    if not isinstance(structural_path, tuple) or not structural_path:
        raise ValueError("structural_path must be a non-empty tuple")
    normalized_path: list[dict[str, Any]] = []
    for item in structural_path:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not item[0].startswith("node_")
            or isinstance(item[1], bool)
            or not isinstance(item[1], int)
            or item[1] < 0
        ):
            raise ValueError("structural_path entries must be (Node ID, non-negative ordinal)")
        normalized_path.append({
            "base_node_id": item[0],
            "same_address_sibling": item[1],
        })
    collision_address = {
        "strategy": "source-address-v1-collision-v1",
        "source_identity": source_identity,
        "base_node_id": base_node_id,
        "structural_path": normalized_path,
    }
    canonical = json.dumps(
        collision_address,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return "node_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_address_node_ids(
    source_identity: str,
    document: ParsedDocument,
) -> dict[str, str]:
    """Return deterministic Node IDs, disambiguating repeated structural addresses.

    Most nodes retain the original source-address-v1 hash unchanged. If two
    structural nodes have the same path/type/heading/span/content address,
    only those colliding nodes receive a second-level hash that includes their
    structural ancestry and their ordinal among siblings with the same base
    address. Ancestor ordinals are included so identical nested wrappers under
    distinct branches remain distinguishable. This avoids cascading identity
    changes to ordinary descendants when a non-colliding ancestor changes.
    """
    if not isinstance(document, ParsedDocument):
        raise TypeError("document must be a ParsedDocument")

    nodes = list(document.iter_nodes())
    base_ids: dict[str, str] = {}
    base_counts: dict[str, int] = defaultdict(int)
    for node in nodes:
        if node.local_key in base_ids:
            raise ValueError("ParsedDocument contains duplicate local structural keys")
        base_id = deterministic_node_id(source_identity, node)
        base_ids[node.local_key] = base_id
        base_counts[base_id] += 1

    # Keep a structural path for each node. The ordinal is scoped to siblings
    # with an identical base source address, not to all siblings, so unrelated
    # insertions do not renumber collision-free siblings.
    structural_paths: dict[str, tuple[tuple[str, int], ...]] = {}
    root = document.root
    if root.local_key not in base_ids:
        raise ValueError("ParsedDocument root is missing from its node traversal")
    structural_paths[root.local_key] = ((base_ids[root.local_key], 0),)

    stack: list[tuple[StructuralNode, tuple[tuple[str, int], ...]]] = [
        (root, structural_paths[root.local_key])
    ]
    visited = {root.local_key}
    while stack:
        parent, parent_path = stack.pop()
        occurrences: dict[str, int] = defaultdict(int)
        child_entries: list[tuple[StructuralNode, tuple[tuple[str, int], ...]]] = []
        for child in parent.children:
            if child.local_key in visited:
                raise ValueError("ParsedDocument structural tree contains a cycle or shared child")
            visited.add(child.local_key)
            base_id = base_ids.get(child.local_key)
            if base_id is None:
                raise ValueError("ParsedDocument child is missing from its node traversal")
            ordinal = occurrences[base_id]
            occurrences[base_id] += 1
            child_path = parent_path + ((base_id, ordinal),)
            structural_paths[child.local_key] = child_path
            child_entries.append((child, child_path))
        stack.extend(reversed(child_entries))

    if len(visited) != len(nodes):
        raise ValueError("ParsedDocument traversal contains detached structural nodes")

    result: dict[str, str] = {}
    for node in nodes:
        base_id = base_ids[node.local_key]
        if base_counts[base_id] == 1:
            result[node.local_key] = base_id
            continue
        result[node.local_key] = source_address_collision_node_id(
            source_identity,
            base_id,
            structural_paths[node.local_key],
        )

    if len(set(result.values())) != len(result):
        raise ValueError("source-address-v1 collision disambiguation was not unique")
    return result


def _heading_key(node_type: str, metadata: dict[str, Any]) -> tuple | None:
    if node_type != "heading":
        return None
    return ("heading", metadata.get("level"), metadata.get("title"))


def _old_metadata(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("metadata_json")
    if not value:
        return {}
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}


@dataclass(slots=True)
class MatchPlan:
    """Pure matching decision; persistence and UUID assignment happen elsewhere."""

    matches: dict[str, dict[str, Any]] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    ambiguous_candidates: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    new_local_keys: set[str] = field(default_factory=set)
    stale_old_pks: set[int] = field(default_factory=set)


def build_match_plan(old_nodes: list[dict[str, Any]],
                     document: ParsedDocument) -> MatchPlan:
    """Match new parse nodes to previous current nodes without guessing.

    Match order:
      1. the unique document root;
      2. unique (node_type, exact content_hash) pairs within the document;
      3. unique heading (level, exact title) pairs, independent of parent;
      4. a one-old / one-new sibling slot under an already matched parent.

    Remaining many-to-many groups are explicitly ambiguous. They never inherit
    an old node_id. Unmatched new nodes with no previous candidates are new.
    """
    plan = MatchPlan()
    new_nodes = list(document.iter_nodes())
    new_by_key = {node.local_key: node for node in new_nodes}
    old_by_pk = {int(row["node_pk"]): row for row in old_nodes}
    used_old: set[int] = set()

    def match(new_node: StructuralNode, old_row: dict[str, Any], reason: str) -> None:
        local_key = new_node.local_key
        old_pk = int(old_row["node_pk"])
        if local_key in plan.matches or old_pk in used_old:
            return
        plan.matches[local_key] = old_row
        plan.reasons[local_key] = reason
        used_old.add(old_pk)

    # The one document root is structurally fixed even when the file content
    # changes. It has its own Node ID and version stream.
    new_root = document.root
    old_roots = [row for row in old_nodes if row["node_type"] == "document"]
    if len(old_roots) == 1:
        match(new_root, old_roots[0], "document_root")

    # Unique exact content matches can survive a structural move. Repeated
    # identical fragments intentionally do not match here.
    old_hash_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    new_hash_groups: dict[tuple[str, str], list[StructuralNode]] = defaultdict(list)
    for row in old_nodes:
        if row["node_type"] == "document":
            continue
        hash_value = row.get("content_hash") or content_hash(row.get("raw_text") or "")
        old_hash_groups[(row["node_type"], hash_value)].append(row)
    for node in new_nodes:
        if node.node_type == "document":
            continue
        new_hash_groups[(node.node_type, content_hash(node.raw_text))].append(node)

    for key, new_group in new_hash_groups.items():
        old_group = old_hash_groups.get(key, [])
        if len(new_group) == 1 and len(old_group) == 1:
            match(new_group[0], old_group[0], "unique_content_hash")

    # A unique heading title and level form a useful anchor if the body changed
    # or the section moved to a different parent. Duplicate headings are unsafe.
    old_heading_groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    new_heading_groups: dict[tuple, list[StructuralNode]] = defaultdict(list)
    for row in old_nodes:
        key = _heading_key(row["node_type"], _old_metadata(row))
        if key and int(row["node_pk"]) not in used_old:
            old_heading_groups[key].append(row)
    for node in new_nodes:
        key = _heading_key(node.node_type, node.metadata)
        if key and node.local_key not in plan.matches:
            new_heading_groups[key].append(node)

    for key, new_group in new_heading_groups.items():
        old_group = old_heading_groups.get(key, [])
        if len(new_group) == 1 and len(old_group) == 1:
            match(new_group[0], old_group[0], "unique_heading_key")
        elif new_group and old_group:
            for node in new_group:
                plan.ambiguous_candidates[node.local_key] = list(old_group)

    # Walk from every already-matched parent. A unique sibling slot is safe
    # enough for a content edit; a many-to-many remainder is not.
    queue = deque(plan.matches.keys())
    processed_parents: set[str] = set()
    while queue:
        parent_key = queue.popleft()
        if parent_key in processed_parents or parent_key not in plan.matches:
            continue
        processed_parents.add(parent_key)
        old_parent = plan.matches[parent_key]
        old_parent_pk = int(old_parent["node_pk"])

        old_children: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in old_nodes:
            if row.get("parent_node_pk") == old_parent_pk and int(row["node_pk"]) not in used_old:
                old_children[row["node_type"]].append(row)

        new_children: dict[str, list[StructuralNode]] = defaultdict(list)
        for node in new_nodes:
            if node.parent_key == parent_key and node.local_key not in plan.matches:
                new_children[node.node_type].append(node)

        # Match unique same-title headings locally if their global title key
        # was duplicated elsewhere in the document but is unique in this parent.
        for node_type, new_group in list(new_children.items()):
            if node_type != "heading":
                continue
            old_group = old_children.get("heading", [])
            old_by_key: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
            new_by_key: dict[tuple, list[StructuralNode]] = defaultdict(list)
            for row in old_group:
                key = _heading_key("heading", _old_metadata(row))
                if key:
                    old_by_key[key].append(row)
            for child in new_group:
                key = _heading_key("heading", child.metadata)
                if key:
                    new_by_key[key].append(child)
            for key, nodes in new_by_key.items():
                candidates = old_by_key.get(key, [])
                if len(nodes) == 1 and len(candidates) == 1:
                    match(nodes[0], candidates[0], "unique_sibling_heading_key")
                    queue.append(nodes[0].local_key)
                elif nodes and candidates:
                    for child in nodes:
                        plan.ambiguous_candidates[child.local_key] = list(candidates)

        # Remaining non-heading node types: only a strict 1:1 slot match.
        all_types = set(old_children) | set(new_children)
        for node_type in sorted(all_types):
            if node_type == "heading":
                continue
            old_group = [row for row in old_children.get(node_type, [])
                         if int(row["node_pk"]) not in used_old]
            new_group = [node for node in new_children.get(node_type, [])
                         if node.local_key not in plan.matches]
            if len(old_group) == 1 and len(new_group) == 1:
                match(new_group[0], old_group[0], "unique_sibling_slot")
                queue.append(new_group[0].local_key)
            elif old_group and new_group:
                for node in new_group:
                    # If an earlier exact/heading decision already marked this
                    # node ambiguous, merge the candidate set without losing IDs.
                    existing = plan.ambiguous_candidates.get(node.local_key, [])
                    by_pk = {int(row["node_pk"]): row for row in [*existing, *old_group]}
                    plan.ambiguous_candidates[node.local_key] = list(by_pk.values())

        # A matched child that was identified globally may itself be the parent
        # of descendants, so enqueue all mapped direct children as well.
        for child in new_nodes:
            if child.parent_key == parent_key and child.local_key in plan.matches:
                queue.append(child.local_key)

    # A candidate may have been resolved by a stronger local-parent match
    # after an earlier global duplicate-heading warning. Remove any old IDs
    # already consumed by a different unambiguous new node before finalizing
    # the remaining ambiguous groups.
    for local_key, candidates in list(plan.ambiguous_candidates.items()):
        remaining = [
            candidate for candidate in candidates
            if int(candidate["node_pk"]) not in used_old
        ]
        if remaining:
            plan.ambiguous_candidates[local_key] = remaining
        else:
            plan.ambiguous_candidates.pop(local_key, None)

    # Final states. A candidate list is an explicit warning, not permission to
    # reuse any of those previous IDs.
    for node in new_nodes:
        if node.local_key in plan.matches:
            continue
        candidates = plan.ambiguous_candidates.get(node.local_key, [])
        if candidates:
            plan.ambiguous_candidates[node.local_key] = candidates
        else:
            plan.new_local_keys.add(node.local_key)

    all_old_pks = set(old_by_pk)
    plan.stale_old_pks = all_old_pks - used_old
    return plan


__all__ = ["DETERMINISTIC_NODE_ID_STRATEGY", "MatchPlan", "build_match_plan", "content_hash", "deterministic_node_id", "source_address_node_ids", "source_address_collision_node_id"]
