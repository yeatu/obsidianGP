"""Bounded exact-commit audit of candidate v2 catalogue object files.

This audit reconciles the four candidate catalogue membership roots with the
content-addressed object directory. It uses disk-backed digest bookkeeping so
the Python process does not retain a commit-wide object set.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
import tempfile
from importlib.resources import files
from typing import Any, Callable, Mapping, Protocol

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    GIT_SHA_RE,
    MAX_PAGE_ENTRIES,
    SHA256_REF_RE,
)
from .github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    MEMORY_BRANCH,
    MEMORY_ROOT,
    _validated_budget_parent_chain,
    capture_gitdata_capabilities,
)


CATALOGUE_V2_PATH = f"{MEMORY_ROOT}catalogue/current.json"
OBJECT_DIRECTORY_PREFIX = f"{MEMORY_ROOT}objects/sha256/"
CATALOGUE_FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
CATALOGUE_FAMILY_FORMATS = {
    "knowledge_records": "sfra.knowledge-record.v1",
    "interaction_records": "sfra.interaction-record.v1",
    "facet_assignments": "sfra.facet-assignment.v1",
    "computation_artifacts": "sfra.computation-artifact.v1",
}


class CatalogueObjectAuditError(RuntimeError):
    """The candidate catalogue and its exact-commit object directory disagree."""


class CatalogueObjectAuditPort(Protocol):
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...

    def iter_paths(self, commit_sha: str, prefix: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class CatalogueObjectAuditResult:
    """Content-free summary of one exact candidate catalogue object audit."""

    commit_sha: str
    family_counts: tuple[tuple[str, int], ...]
    object_file_count: int
    object_total_bytes: int
    complete: bool = True
    next_position: int | None = None


def _read_exact(
    port: CatalogueObjectAuditPort,
    commit_sha: str,
    path: str,
    *,
    network_backed: bool = False,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
    budgeted_reader: Any | None = None,
) -> bytes | None:
    if network_backed:
        if tree_get_budget is None:
            raise CatalogueObjectAuditError(
                "network-backed catalogue object reads require the invocation Tree GET budget"
            )
        reader = budgeted_reader
        if not callable(reader):
            raise CatalogueObjectAuditError(
                "network-backed catalogue object reads require read_file_streaming_with_budget()"
            )
        try:
            if request_budget is None:
                return reader(commit_sha, path, tree_get_budget=tree_get_budget)
            return reader(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        except CatalogueObjectAuditError:
            raise
        except Exception as exc:
            raise CatalogueObjectAuditError(
                "bounded exact-commit catalogue object read failed"
            ) from exc
    reader = getattr(port, "read_file_streaming", None)
    if not callable(reader):
        reader = port.read_file
    return reader(commit_sha, path)


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=reject_duplicates)
        if not isinstance(value, dict) or canonical_json_bytes(value) != raw:
            raise ValueError("JSON object is not canonical")
        return value
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise CatalogueObjectAuditError(f"{label} is not a canonical UTF-8 JSON object") from None


def _load_catalogue_v2_validator() -> Draft202012Validator:
    try:
        schema_bytes = files("sfra_memory").joinpath("schemas/catalogue-v2.schema.json").read_bytes()
        if not 0 < len(schema_bytes) <= MAX_BLOB_BYTES:
            raise ValueError("catalogue v2 schema size is invalid")
        schema = json.loads(schema_bytes.decode("utf-8", errors="strict"))
        if not isinstance(schema, dict):
            raise ValueError("catalogue v2 schema must be an object")
        if canonical_json_bytes(schema) != schema_bytes:
            raise ValueError("catalogue v2 schema bytes are not canonical JSON")
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema, format_checker=FormatChecker())
    except (OSError, SchemaError, TypeError, ValueError, CatalogueObjectAuditError):
        raise CatalogueObjectAuditError("packaged catalogue-v2 schema is unavailable or invalid") from None


def _clear_pair_caches(pairs: Mapping[str, CatalogueIndexPair]) -> None:
    for pair in pairs.values():
        for tree in (pair.ordered, pair.membership):
            tree.nodes.clear()
            tree.refs.clear()


def _validate_object_directory_path(object_path: object) -> str:
    if (
        not isinstance(object_path, str)
        or not object_path.startswith(OBJECT_DIRECTORY_PREFIX)
        or not re.fullmatch(
            r"[0-9a-f]{64}\.json",
            object_path[len(OBJECT_DIRECTORY_PREFIX):],
        )
    ):
        raise CatalogueObjectAuditError(
            "candidate object directory contains an out-of-scope or non-content-addressed path"
        )
    return object_path


def _iter_object_file_readers(
    port: CatalogueObjectAuditPort,
    commit_sha: str,
    *,
    network_backed: bool = False,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
):
    """Yield validated exact-commit object paths with deferred blob readers.

    Metadata is validated before yielding. The caller charges the inventory
    budget before invoking each reader, and can inspect one next path without
    hydrating its blob when deciding whether a batch cursor is necessary.
    """
    entry_iterator = getattr(port, "iter_file_entries", None)
    blob_reader = getattr(port, "read_blob_entry", None)
    has_iterator = callable(entry_iterator)
    has_reader = callable(blob_reader)
    if has_iterator != has_reader:
        raise CatalogueObjectAuditError(
            "object audit adapter exposes an incomplete blob-entry streaming interface"
        )

    if network_backed and not has_iterator:
        raise CatalogueObjectAuditError(
            "network-backed catalogue object inventory requires iter_file_entries() and read_blob_entry()"
        )

    if has_iterator:
        if network_backed:
            if tree_get_budget is None:
                raise CatalogueObjectAuditError(
                    "network-backed catalogue object inventory requires the invocation Tree GET budget"
                )
            if request_budget is None:
                entries = entry_iterator(
                    commit_sha,
                    OBJECT_DIRECTORY_PREFIX,
                    tree_get_budget=tree_get_budget,
                )
            else:
                entries = entry_iterator(
                    commit_sha,
                    OBJECT_DIRECTORY_PREFIX,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
        else:
            entries = entry_iterator(commit_sha, OBJECT_DIRECTORY_PREFIX)
        for entry in entries:
            entry_commit = getattr(entry, "commit_sha", None)
            object_path = getattr(entry, "path", None)
            blob_sha = getattr(entry, "blob_sha", None)
            size = getattr(entry, "size", None)
            _validate_object_directory_path(object_path)
            if (
                entry_commit != commit_sha
                or not isinstance(blob_sha, str)
                or not GIT_SHA_RE.fullmatch(blob_sha)
                or (
                    size is not None
                    and (type(size) is not int or size < 0 or size > MAX_BLOB_BYTES)
                )
            ):
                raise CatalogueObjectAuditError(
                    "object file iterator returned an invalid or differently pinned blob entry"
                )

            def read_blob(
                current_entry=entry,
                expected_size=size,
            ) -> bytes:
                if request_budget is None:
                    raw = blob_reader(current_entry)
                else:
                    raw = blob_reader(current_entry, request_budget=request_budget)
                if not isinstance(raw, bytes) or (
                    expected_size is not None and len(raw) != expected_size
                ):
                    raise CatalogueObjectAuditError(
                        "object blob read did not match its exact-commit tree entry"
                    )
                return raw

            yield object_path, read_blob
        return

    iter_paths = getattr(port, "iter_paths", None)
    if not callable(iter_paths):
        raise CatalogueObjectAuditError(
            "catalogue object audit requires exact-commit iter_paths() or file-entry streaming"
        )
    for object_path in iter_paths(commit_sha, OBJECT_DIRECTORY_PREFIX):
        _validate_object_directory_path(object_path)
        yield object_path, lambda current_path=object_path: _read_exact(
            port, commit_sha, current_path
        )


def audit_catalogue_object_files(
    port: CatalogueObjectAuditPort,
    commit_sha: str,
    *,
    page_size: int = MAX_PAGE_ENTRIES,
    consume_inventory_item: Callable[[str], None] | None = None,
    preflight_total_items: Callable[[int], None] | None = None,
    phase_position: int = 0,
    max_phase_items_per_invocation: int | None = None,
    reserve_next_batch: Callable[[int], None] | None = None,
    network_backed: bool = False,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> CatalogueObjectAuditResult:
    """Reconcile all v2 catalogue membership roots with exact object files.

    The audit proves a bijection between unique ordered catalogue references and
    regular content-addressed object files, with every digest represented in
    exactly one family membership root. It streams B+ entries and Git paths,
    and stores only SHA-256 metadata in a temporary SQLite database on disk.
    The optional consume_inventory_item callback is invoked once per physical
    object file before its blob bytes are hydrated. When item-budget accounting
    is enabled, preflight_total_items receives the exact aggregate count from the
    four pinned catalogue roots before the physical object directory is walked.
    This proves the full valid catalogue can fit in one replay invocation, not
    merely the next continuation batch. A phase_position is always replayed from
    the start; max_phase_items_per_invocation limits only the new suffix. A
    next-batch reservation is still required before returning a partial result.
    No repository writes or live-branch resolution occur.
    """
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise CatalogueObjectAuditError("catalogue object audit commit SHA is invalid")
    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_ENTRIES:
        raise CatalogueObjectAuditError("catalogue object audit page size is outside the bounded range")
    if type(network_backed) is not bool:
        raise CatalogueObjectAuditError("catalogue object audit network-backed flag must be boolean")
    try:
        inferred_network_backed, budgeted_reader, _budgeted_branch_head = (
            capture_gitdata_capabilities(port)
        )
    except GitDataError:
        raise CatalogueObjectAuditError(
            "catalogue object audit adapter capability snapshot is invalid"
        ) from None
    network_backed = network_backed or inferred_network_backed
    if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
        raise CatalogueObjectAuditError("catalogue object audit Tree GET budget is invalid")
    if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
        raise CatalogueObjectAuditError("catalogue object audit GitHub GET budget is invalid")

    budget_chain = []
    if tree_get_budget is not None:
        try:
            budget_chain = _validated_budget_parent_chain(
                tree_get_budget,
                allow_tree_budgets=True,
            )
        except GitDataError:
            raise CatalogueObjectAuditError(
                "catalogue object audit budget ancestry is invalid"
            ) from None
    api_ancestors = [
        budget for budget in budget_chain
        if type(budget) is GitHubGetRequestBudget
    ]
    if request_budget is not None:
        if not network_backed or tree_get_budget is None:
            raise CatalogueObjectAuditError(
                "GitHub GET request budget requires a network-backed audit and Tree GET budget"
            )
        if not any(budget is request_budget for budget in api_ancestors):
            raise CatalogueObjectAuditError(
                "Tree GET and GitHub GET budgets must share the same parent chain"
            )
    elif api_ancestors:
        raise CatalogueObjectAuditError(
            "request_budget is required when the Tree GET budget has a GitHub GET budget ancestor"
        )
    if type(phase_position) is not int or not 0 <= phase_position < (1 << 63):
        raise CatalogueObjectAuditError("catalogue object audit phase position is outside the bounded range")
    if max_phase_items_per_invocation is not None and (
        type(max_phase_items_per_invocation) is not int
        or max_phase_items_per_invocation < 1
    ):
        raise CatalogueObjectAuditError(
            "catalogue object audit phase item limit must be a positive integer"
        )
    if max_phase_items_per_invocation is None:
        if phase_position != 0 or reserve_next_batch is not None:
            raise CatalogueObjectAuditError(
                "catalogue object audit replay position requires a phase item limit"
            )
    elif not callable(reserve_next_batch):
        raise CatalogueObjectAuditError(
            "catalogue object audit continuation requires a next-batch reservation callback"
        )
    if preflight_total_items is not None and not callable(preflight_total_items):
        raise CatalogueObjectAuditError(
            "catalogue object audit total-item preflight must be callable"
        )
    if consume_inventory_item is not None and not callable(consume_inventory_item):
        raise CatalogueObjectAuditError(
            "catalogue object inventory item consumer must be callable"
        )
    if consume_inventory_item is not None and not callable(preflight_total_items):
        raise CatalogueObjectAuditError(
            "budgeted catalogue object audit requires a full-inventory capacity preflight"
        )
    entry_iterator = getattr(port, "iter_file_entries", None)
    blob_reader = getattr(port, "read_blob_entry", None)
    if callable(entry_iterator) != callable(blob_reader):
        raise CatalogueObjectAuditError(
            "object audit adapter exposes an incomplete blob-entry streaming interface"
        )
    if network_backed and not callable(entry_iterator):
        raise CatalogueObjectAuditError(
            "network-backed catalogue object audit requires iter_file_entries() and read_blob_entry()"
        )
    if network_backed and (
        tree_get_budget is None
        or not callable(budgeted_reader)
    ):
        raise CatalogueObjectAuditError(
            "network-backed catalogue object audit requires a shared Tree GET budget and read_file_streaming_with_budget()"
        )
    if not callable(entry_iterator) and not callable(getattr(port, "iter_paths", None)):
        raise CatalogueObjectAuditError(
            "catalogue object audit requires exact-commit iter_paths() or file-entry streaming"
        )

    catalogue_bytes = _read_exact(
        port,
        commit_sha,
        CATALOGUE_V2_PATH,
        network_backed=network_backed,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        budgeted_reader=budgeted_reader,
    )
    if catalogue_bytes is None or not 0 < len(catalogue_bytes) <= MAX_BLOB_BYTES:
        raise CatalogueObjectAuditError("candidate v2 catalogue is missing, empty or oversized")
    catalogue = _strict_json_object(catalogue_bytes, "candidate v2 catalogue")
    try:
        _load_catalogue_v2_validator().validate(catalogue)
    except ValidationError:
        raise CatalogueObjectAuditError("candidate v2 catalogue failed its packaged strict schema") from None
    if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
        raise CatalogueObjectAuditError("candidate v2 catalogue branch/root identity is invalid")

    indexes = catalogue.get("catalogue_indexes")
    if not isinstance(indexes, Mapping) or set(indexes) != set(CATALOGUE_FAMILIES):
        raise CatalogueObjectAuditError("candidate v2 catalogue family root map is incomplete")

    pairs: dict[str, CatalogueIndexPair] = {}
    family_counts: dict[str, int] = {}
    streaming_reads = callable(getattr(port, "read_file_streaming", None))
    for family in CATALOGUE_FAMILIES:
        pointer = indexes.get(family)
        if not isinstance(pointer, Mapping) or set(pointer) != {"count", "path", "sha256"}:
            raise CatalogueObjectAuditError(f"candidate v2 {family} root pointer is malformed")
        root_sha = pointer.get("sha256")
        root_count = pointer.get("count")
        expected_root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
            if isinstance(root_sha, str) and SHA256_REF_RE.fullmatch(root_sha)
            else None
        )
        if (
            expected_root_path is None
            or pointer.get("path") != expected_root_path
            or type(root_count) is not int
            or root_count < 0
        ):
            raise CatalogueObjectAuditError(f"candidate v2 {family} root pointer identity is invalid")
        root_bytes = _read_exact(
            port,
            commit_sha,
            expected_root_path,
            network_backed=network_backed,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=budgeted_reader,
        )
        if (
            root_bytes is None
            or not 0 < len(root_bytes) <= MAX_BLOB_BYTES
            or content_digest(root_bytes) != root_sha
        ):
            raise CatalogueObjectAuditError(f"candidate v2 {family} root is missing, oversized or corrupt")
        try:
            pair = CatalogueIndexPair.from_root_descriptor(
                port,
                commit_sha,
                root_bytes,
                read_path_streaming=streaming_reads,
                tree_get_budget=(tree_get_budget if network_backed else None),
                request_budget=(request_budget if network_backed else None),
                budgeted_reader=(budgeted_reader if network_backed else None),
                network_backed=network_backed,
            )
        except CatalogueIndexError as exc:
            raise CatalogueObjectAuditError(
                f"candidate v2 {family} root cannot be opened: {exc}"
            ) from None
        if (
            pair.ordered.root.count != root_count
            or pair.membership.root.count != root_count
        ):
            raise CatalogueObjectAuditError(f"candidate v2 {family} root count disagrees with its catalogue pointer")
        pairs[family] = pair
        family_counts[family] = root_count

    indexed_count = sum(family_counts.values())
    if preflight_total_items is not None:
        try:
            preflight_total_items(indexed_count)
        except CatalogueObjectAuditError:
            raise
        except Exception as exc:
            raise CatalogueObjectAuditError(
                "catalogue object full-inventory capacity preflight failed"
            ) from exc
    object_file_count = 0
    object_total_bytes = 0
    file_counts = {family: 0 for family in CATALOGUE_FAMILIES}

    try:
        with tempfile.TemporaryDirectory(prefix="sfra-catalogue-object-audit-") as temporary_directory:
            database_path = f"{temporary_directory}/indexed-objects.sqlite3"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("PRAGMA journal_mode=OFF")
                connection.execute("PRAGMA synchronous=OFF")
                connection.execute("PRAGMA temp_store=FILE")
                connection.execute("PRAGMA cache_size=-2048")
                connection.execute(
                    "CREATE TABLE indexed_objects (digest TEXT PRIMARY KEY, family TEXT NOT NULL) WITHOUT ROWID"
                )

                # Lazy B+ child reads can fail after root descriptors open.
                # Normalize those failures into the public catalogue-audit error.
                try:
                    for family in CATALOGUE_FAMILIES:
                        pair = pairs[family]
                        expected_sequence = 0
                        for sequence, digest in pair.ordered.iter_items(
                            clear_cache_after_node=True,
                            require_uniform_depth=True,
                        ):
                            if (
                                type(sequence) is not int
                                or sequence != expected_sequence
                                or not isinstance(digest, str)
                                or not SHA256_REF_RE.fullmatch(digest)
                            ):
                                raise CatalogueObjectAuditError(
                                    f"candidate v2 {family} ordered index is not a contiguous digest stream"
                                )
                            try:
                                connection.execute(
                                    "INSERT INTO indexed_objects(digest, family) VALUES (?, ?)",
                                    (digest, family),
                                )
                            except sqlite3.IntegrityError:
                                raise CatalogueObjectAuditError(
                                    "candidate v2 catalogue contains a duplicate object digest"
                                ) from None
                            expected_sequence += 1
                            if expected_sequence % page_size == 0:
                                connection.commit()
                                _clear_pair_caches(pairs)
                        if expected_sequence != family_counts[family]:
                            raise CatalogueObjectAuditError(
                                f"candidate v2 {family} ordered index count disagrees with its root"
                            )

                        # Stream the complete membership tree as well. Point lookups
                        # prove individual key presence but do not prove the B+ shape
                        # invariant across untouched siblings of a legacy v2 root.
                        # The temporary SQLite index keeps this reconciliation
                        # bounded without materializing either digest set in memory.
                        expected_membership_count = 0
                        for digest, member_value in pair.membership.iter_items(
                            clear_cache_after_node=True,
                            require_uniform_depth=True,
                        ):
                            if (
                                not isinstance(digest, str)
                                or not SHA256_REF_RE.fullmatch(digest)
                                or member_value != digest
                            ):
                                raise CatalogueObjectAuditError(
                                    f"candidate v2 {family} membership index contains a malformed digest"
                                )
                            indexed_row = connection.execute(
                                "SELECT family FROM indexed_objects WHERE digest = ?",
                                (digest,),
                            ).fetchone()
                            if indexed_row is None or indexed_row[0] != family:
                                raise CatalogueObjectAuditError(
                                    f"candidate v2 {family} membership entry is absent from its ordered root"
                                )
                            expected_membership_count += 1
                            if expected_membership_count % page_size == 0:
                                connection.commit()
                                _clear_pair_caches(pairs)
                        if expected_membership_count != family_counts[family]:
                            raise CatalogueObjectAuditError(
                                f"candidate v2 {family} membership count disagrees with its root"
                            )
                        _clear_pair_caches(pairs)

                except CatalogueIndexError as exc:
                    raise CatalogueObjectAuditError(
                        "candidate v2 catalogue B+ index traversal failed"
                    ) from exc
                connection.commit()

                # Every physical file must match exactly one catalogue family
                # and one streamed ordered reference.
                try:
                    object_files = _iter_object_file_readers(
                        port,
                        commit_sha,
                        network_backed=network_backed,
                        tree_get_budget=tree_get_budget,
                        request_budget=request_budget,
                    )
                    for object_path, read_object in object_files:
                        # The iterator yields validated metadata and a deferred
                        # reader. At the batch boundary, obtaining this next
                        # handle proves a suffix exists without charging or
                        # hydrating its blob.
                        if (
                            max_phase_items_per_invocation is not None
                            and object_file_count
                            >= phase_position + max_phase_items_per_invocation
                        ):
                            remaining_indexed_items = max(
                                0,
                                indexed_count - object_file_count,
                            )
                            next_batch_items = min(
                                max_phase_items_per_invocation,
                                max(1, remaining_indexed_items),
                            )
                            reserve_next_batch(next_batch_items)
                            return CatalogueObjectAuditResult(
                                commit_sha=commit_sha,
                                family_counts=tuple(
                                    (family, family_counts[family])
                                    for family in CATALOGUE_FAMILIES
                                ),
                                object_file_count=object_file_count,
                                object_total_bytes=object_total_bytes,
                                complete=False,
                                next_position=object_file_count,
                            )
                        if consume_inventory_item is not None:
                            consume_inventory_item("catalogue objects")
                        raw = read_object()
                        if not isinstance(object_path, str) or not object_path.startswith(OBJECT_DIRECTORY_PREFIX):
                            raise CatalogueObjectAuditError(
                                "object path iterator returned a path outside the candidate object directory"
                            )
                        filename = object_path[len(OBJECT_DIRECTORY_PREFIX):]
                        if not re.fullmatch(r"[0-9a-f]{64}\.json", filename):
                            raise CatalogueObjectAuditError(
                                "candidate object directory contains a non-content-addressed file path"
                            )
                        digest = "sha256:" + filename[:-5]
                        if (
                            not isinstance(raw, bytes)
                            or not 0 < len(raw) <= MAX_BLOB_BYTES
                            or content_digest(raw) != digest
                        ):
                            raise CatalogueObjectAuditError(
                                "candidate object file is missing, oversized or has a digest mismatch"
                            )
                        object_value = _strict_json_object(raw, "candidate content-addressed object")

                        # The complete ordered stream has already been checked
                        # against each family's B+ membership root and inserted
                        # into this digest-primary-key table. Re-querying all four
                        # B+ trees for every physical object adds four redundant
                        # index traversals per file. Use the validated SQLite
                        # mapping here; its primary key also makes cross-family
                        # duplicates impossible.
                        indexed_row = connection.execute(
                            "SELECT family FROM indexed_objects WHERE digest = ?",
                            (digest,),
                        ).fetchone()
                        if indexed_row is None:
                            raise CatalogueObjectAuditError(
                                "candidate object file is orphaned or belongs to multiple catalogue families"
                            )
                        family = indexed_row[0]
                        if (
                            object_value.get("format") != CATALOGUE_FAMILY_FORMATS[family]
                            or type(object_value.get("schema_version")) is not int
                            or object_value.get("schema_version") != 1
                        ):
                            raise CatalogueObjectAuditError(
                                f"candidate object type or schema version does not match its indexed {family} family"
                            )
                        deleted = connection.execute(
                            "DELETE FROM indexed_objects WHERE digest = ? AND family = ?",
                            (digest, family),
                        ).rowcount
                        if deleted != 1:
                            raise CatalogueObjectAuditError(
                                "candidate object file is not uniquely present in its ordered catalogue family"
                            )
                        object_file_count += 1
                        object_total_bytes += len(raw)
                        file_counts[family] += 1
                        if object_file_count % page_size == 0:
                            connection.commit()
                            _clear_pair_caches(pairs)
                except CatalogueObjectAuditError:
                    raise
                except Exception:
                    raise CatalogueObjectAuditError(
                        "candidate object directory streaming failed"
                    ) from None

                if object_file_count < phase_position:
                    raise CatalogueObjectAuditError(
                        "phase-aware audit cursor position exceeds the exact-commit catalogue object inventory"
                    )
                connection.commit()
                remaining = connection.execute(
                    "SELECT family, COUNT(*) FROM indexed_objects GROUP BY family"
                ).fetchall()
                if remaining:
                    missing_counts = dict(remaining)
                    missing_summary = ", ".join(
                        f"{family}={missing_counts.get(family, 0)}"
                        for family in CATALOGUE_FAMILIES
                        if missing_counts.get(family, 0)
                    )
                    raise CatalogueObjectAuditError(
                        f"candidate catalogue has missing object files ({missing_summary})"
                    )
            finally:
                connection.close()
    except CatalogueObjectAuditError:
        raise
    except (OSError, sqlite3.Error):
        raise CatalogueObjectAuditError("candidate catalogue object audit temporary index failed") from None

    if object_file_count != indexed_count:
        raise CatalogueObjectAuditError("candidate object file count does not match catalogue family counts")
    for family in CATALOGUE_FAMILIES:
        if file_counts[family] != family_counts[family]:
            raise CatalogueObjectAuditError(
                f"candidate {family} object file count does not match its membership root"
            )

    return CatalogueObjectAuditResult(
        commit_sha=commit_sha,
        family_counts=tuple((family, family_counts[family]) for family in CATALOGUE_FAMILIES),
        object_file_count=object_file_count,
        object_total_bytes=object_total_bytes,
    )
