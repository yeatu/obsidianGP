"""Read-only integrity auditor for one exact SFRA memory snapshot."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Mapping
from typing import Any, Protocol

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .facet_engine import (
    FacetValidationError,
    validate_assignment_review_transition,
    validate_facet_assignment,
    validate_taxonomy,
)
from .github_gitdata import (
    MEMORY_BRANCH,
    MEMORY_ROOT,
    MAX_BLOB_BYTES,
    MAX_MEMORY_PATH_LENGTH,
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)
from .entity_registry_stream import EntityRegistryStreamAudit, EntityRegistryStreamAuditError

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_OBJECT_PATH_RE = re.compile(r"^memory/v1/objects/sha256/([0-9a-f]{64})\.json$")
_TAXONOMY_SNAPSHOT_RE = re.compile(
    r"^memory/v1/taxonomy/([a-z0-9][a-z0-9._-]*)-v([1-9][0-9]*)-(review|active)-([0-9a-f]{64})\.json$"
)
_RECORD_SPECS: dict[str, tuple[str, str, str]] = {
    "knowledge_record": (
        "knowledge_records",
        "knowledge-record.schema.json",
        "record_id",
    ),
    "interaction_record": (
        "interaction_records",
        "interaction-record.schema.json",
        "interaction_id",
    ),
    "computation_artifact": (
        "computation_artifacts",
        "computation-artifact.schema.json",
        "artifact_id",
    ),
    "facet_assignment": (
        "facet_assignments",
        "facet-assignment.schema.json",
        "assignment_id",
    ),
}
_EVENT_TYPES_BY_KIND = {
    "knowledge_record": {"knowledge_record_added"},
    "interaction_record": {"interaction_record_added", "decision_recorded"},
    "computation_artifact": {"computation_artifact_added"},
    "facet_assignment": {"facet_assignment_proposed", "facet_assignment_reviewed"},
}
_MEMORY_SCHEMA_NAMES = frozenset(
    {
        "catalogue.schema.json",
        "event.schema.json",
        "facet-taxonomy.schema.json",
    }
    | {spec[1] for spec in _RECORD_SPECS.values()}
)
_MAX_EVENTS = 20_000
_MAX_OBJECTS = 50_000
_MAX_CHUNKS = 50_000
# Match MemoryStore._MAX_WRITE_JSON_ITEMS for the full interaction JSON graph.
_MAX_INTERACTION_ENTRIES = 50_000
_MAX_INTERACTION_JSON_ITEMS = 50_000
_MAX_INTERACTION_JSON_DEPTH = 64
# Every persisted V1 JSON object must obey the same graph bounds as the Writer.
_MAX_AUDITOR_JSON_ITEMS = _MAX_INTERACTION_JSON_ITEMS
_MAX_AUDITOR_JSON_DEPTH = _MAX_INTERACTION_JSON_DEPTH
_MAX_AUDITOR_INTEGER_TOKEN_DIGITS = 4300
_MAX_TOTAL_PAYLOAD_BYTES = 20 * 1024 * 1024
# A valid V1 snapshot has at most one taxonomy snapshot per event, plus core-v1,
# two root files, and the complete fixed schema bundle.
_MAX_MEMORY_AUDIT_PATH_BYTES = 32 * 1024 * 1024
_MAX_MEMORY_AUDIT_PATHS = (
    _MAX_EVENTS
    + _MAX_OBJECTS
    + (2 * _MAX_CHUNKS)
    + (_MAX_EVENTS + 1)
    + 2
    + len(_MEMORY_SCHEMA_NAMES)
)
DEFAULT_MEMORY_AUDIT_API_GETS = 800
MAX_MEMORY_AUDIT_API_GETS = 4_096


class MemoryAuditPort(Protocol):
    def branch_head(self, branch: str = MEMORY_BRANCH) -> str: ...
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...
    def list_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> tuple[str, ...]: ...


def _preflight_auditor_json_bounds(text: str) -> None:
    """Bound JSON container depth and value edges before materializing the object graph."""
    stack: list[tuple[str, bool]] = []
    depth = 0
    item_count = 0
    in_string = False
    escaped = False

    def add_items(count: int = 1) -> None:
        nonlocal item_count
        if count > _MAX_AUDITOR_JSON_ITEMS - item_count:
            raise ValueError("stored JSON exceeds the configured item-count limit")
        item_count += count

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
            if stack and stack[-1][0] == "array" and stack[-1][1]:
                add_items()
                stack[-1] = ("array", False)
            in_string = True
        elif character == "[" or character == "{":
            if stack and stack[-1][0] == "array" and stack[-1][1]:
                add_items()
                stack[-1] = ("array", False)
            depth += 1
            if depth > _MAX_AUDITOR_JSON_DEPTH:
                raise ValueError("stored JSON exceeds the configured nesting limit")
            stack.append(("array", True) if character == "[" else ("object", False))
        elif character == ":":
            add_items()
        elif character == ",":
            if stack and stack[-1][0] == "array":
                add_items()
        elif character == "]" or character == "}":
            if stack:
                stack.pop()
            if depth:
                depth -= 1
        elif not character.isspace():
            if stack and stack[-1][0] == "array" and stack[-1][1]:
                add_items()
                stack[-1] = ("array", False)


def _parse_auditor_integer_token(token: str) -> int:
    """Parse a bounded integer independently of CPython's process-wide digit limit."""
    digits = token[1:] if token.startswith("-") else token
    if len(digits) > _MAX_AUDITOR_INTEGER_TOKEN_DIGITS:
        raise ValueError("stored JSON integer token exceeds the configured digit limit")
    value = 0
    for offset in range(0, len(digits), 9):
        chunk = digits[offset:offset + 9]
        value = value * (10 ** len(chunk)) + int(chunk)
    return -value if token.startswith("-") else value


class MemoryAuditError(RuntimeError):
    """A memory snapshot failed one or more integrity invariants."""


_AUDIT_CAPABILITY_LOOKUP_FAILED = object()


def _capture_memory_audit_capability(port: object, name: str) -> Any:
    """Capture one-shot budgeted readers without running arbitrary descriptors."""
    missing = object()
    try:
        static_candidate = inspect.getattr_static(port, name, missing)
    except Exception:
        return _AUDIT_CAPABILITY_LOOKUP_FAILED

    if static_candidate is missing:
        # Dynamic hooks are supported only after the adapter has already been
        # classified as network-backed; their returned reader still receives
        # the invocation's explicit request budgets.
        try:
            candidate = getattr(port, name, None)
        except Exception:
            return _AUDIT_CAPABILITY_LOOKUP_FAILED
    else:
        try:
            descriptor_getter = inspect.getattr_static(
                type(static_candidate),
                "__get__",
                missing,
            )
        except Exception:
            return _AUDIT_CAPABILITY_LOOKUP_FAILED
        if descriptor_getter is not missing and not inspect.isroutine(static_candidate):
            # Properties and custom descriptors can execute arbitrary code
            # before a budget is supplied. Presence is handled as an
            # advertised-but-unavailable capability by the caller.
            return _AUDIT_CAPABILITY_LOOKUP_FAILED
        try:
            candidate = getattr(port, name, None)
        except Exception:
            return _AUDIT_CAPABILITY_LOOKUP_FAILED

    if candidate is not None and not callable(candidate):
        return _AUDIT_CAPABILITY_LOOKUP_FAILED
    return candidate


def _capture_memory_audit_inventory_capability(
    port: object,
    name: str,
    *,
    allow_dynamic_getters: bool,
) -> tuple[Any, bool]:
    """Capture blob-entry inventory APIs without executing arbitrary descriptors."""
    missing = object()
    try:
        static_candidate = inspect.getattr_static(port, name, missing)
    except Exception:
        return _AUDIT_CAPABILITY_LOOKUP_FAILED, True

    if static_candidate is missing:
        if not allow_dynamic_getters:
            return None, False
        candidate = _capture_memory_audit_capability(port, name)
        if candidate is _AUDIT_CAPABILITY_LOOKUP_FAILED:
            return candidate, True
        if candidate is not None and not callable(candidate):
            return _AUDIT_CAPABILITY_LOOKUP_FAILED, True
        # A dynamic hook advertises a possible network capability even when
        # the one-shot getter reports it as unavailable.
        return candidate, True

    try:
        descriptor_getter = inspect.getattr_static(
            type(static_candidate),
            "__get__",
            missing,
        )
    except Exception:
        return _AUDIT_CAPABILITY_LOOKUP_FAILED, True

    is_descriptor = descriptor_getter is not missing
    if is_descriptor and not inspect.isroutine(static_candidate):
        # Properties, cached properties and custom descriptors can execute
        # arbitrary code. Their presence signals network capability, but
        # their getter must never run during the budget preflight.
        return _AUDIT_CAPABILITY_LOOKUP_FAILED, True

    candidate = _capture_memory_audit_capability(port, name)
    if candidate is _AUDIT_CAPABILITY_LOOKUP_FAILED:
        return candidate, True
    if candidate is not None and not callable(candidate):
        return _AUDIT_CAPABILITY_LOOKUP_FAILED, True
    return candidate, is_descriptor or callable(candidate)


def _snapshot_memory_audit_capabilities(port: object) -> tuple[bool, dict[str, Any]]:
    """Validate marker identity statically, then capture one read snapshot.

    Dynamic attribute hooks cannot manufacture an exact-False local opt-out.
    Once an adapter is known to be network-backed, its supported one-shot
    capability getters are still captured exactly once for this audit.
    """
    try:
        dynamic_attribute_hooks = (
            inspect.getattr_static(type(port), "__getattr__", None) is not None
            or inspect.getattr_static(
                type(port),
                "__getattribute__",
                object.__getattribute__,
            )
            is not object.__getattribute__
        )
        marker_values: list[object] = []
        marker_malformed = False
        missing = object()
        for marker in ("network_backed", "is_network_backed"):
            value = inspect.getattr_static(port, marker, missing)
            if value is missing:
                value = None
            elif value is not None and type(value) is not bool:
                # A property or other descriptor is not a trusted marker.
                # inspect.getattr_static() observes it without running __get__.
                marker_malformed = True
            marker_values.append(value)
    except Exception:
        raise MemoryAuditError(
            "network-backed memory audit requires a valid static network marker"
        ) from None

    if marker_malformed:
        raise MemoryAuditError(
            "network-backed memory audit requires a valid static network marker"
        )

    known_network_backed = (
        issubclass(type(port), GitHubGitDataPort)
        or dynamic_attribute_hooks
        or any(value is True for value in marker_values)
    )
    explicitly_local = (
        not known_network_backed
        and any(value is False for value in marker_values)
    )
    names = (
        "branch_head_with_budget",
        "read_file_streaming_with_budget",
        "iter_file_entries",
        "read_blob_entry",
    )
    capabilities: dict[str, Any] = {}
    if explicitly_local:
        # Trusted local adapters do not need any REST/Tree-only descriptors.
        capabilities.update({name: None for name in names})
        return False, capabilities

    lookup_failed = False
    for name in ("branch_head_with_budget", "read_file_streaming_with_budget"):
        value = _capture_memory_audit_capability(port, name)
        capabilities[name] = value
        if value is _AUDIT_CAPABILITY_LOOKUP_FAILED:
            lookup_failed = True

    inventory_advertised = False
    for name in ("iter_file_entries", "read_blob_entry"):
        value, advertised = _capture_memory_audit_inventory_capability(
            port,
            name,
            allow_dynamic_getters=dynamic_attribute_hooks,
        )
        capabilities[name] = value
        inventory_advertised = inventory_advertised or advertised
        if value is _AUDIT_CAPABILITY_LOOKUP_FAILED:
            lookup_failed = True

    network_backed = (
        known_network_backed
        or lookup_failed
        or inventory_advertised
        or any(callable(value) for value in capabilities.values())
    )
    return network_backed, capabilities


class _SnapshotLocalMemoryAuditPort:
    """Pin the exact local readers to one immutable Memory audit invocation."""

    network_backed = False

    def __init__(self, source: object, *, capture_branch_head: bool) -> None:
        self._source = source
        self._branch_head_reader = None
        if capture_branch_head:
            self._branch_head_reader = self._required_reader("branch_head")
        self._list_paths_reader = self._required_reader("list_paths")
        self._read_file_reader = self._required_reader("read_file")

    def _required_reader(self, name: str) -> Any:
        try:
            reader = getattr(self._source, name, None)
        except Exception:
            raise MemoryAuditError(
                f"local memory audit adapter capability lookup failed: {name}"
            ) from None
        if not callable(reader):
            raise MemoryAuditError(
                f"local memory audit adapter does not expose a callable {name}()"
            )
        return reader

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        if not callable(self._branch_head_reader):
            raise MemoryAuditError("local memory audit branch-head reader was not captured")
        try:
            head = self._branch_head_reader(branch)
        except Exception:
            raise MemoryAuditError("local memory audit branch-head read failed") from None
        if type(head) is not str or not _GIT_SHA_RE.fullmatch(head):
            raise MemoryAuditError("memory commit SHA is invalid")
        return head

    def list_paths(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
    ) -> Any:
        try:
            return self._list_paths_reader(commit_sha, prefix)
        except Exception:
            raise MemoryAuditError(
                "Git-data port cannot enumerate the exact memory snapshot"
            ) from None

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        try:
            raw = self._read_file_reader(commit_sha, path)
        except Exception:
            raise MemoryAuditError("local memory audit exact-path read failed") from None
        if raw is not None and type(raw) is not bytes:
            raise MemoryAuditError("GitData adapter read did not return exact built-in bytes")
        return raw


class _BudgetedMemoryAuditPort:
    """Expose one network snapshot through exact, shared-budget Git blob entries.

    The legacy MemoryAuditor expects list_paths()/read_file(). This adapter
    preserves that contract while replacing recursive tree indexing and
    unmetered per-path reads with one bounded exact-commit inventory and signed
    GitBlobEntry reads under a single invocation-wide API/Tree budget pair.
    """

    network_backed = False

    def __init__(
        self,
        source: Any,
        *,
        max_api_gets: int,
        capabilities: dict[str, Any],
        require_branch_head: bool,
    ) -> None:
        self._source = source
        self.request_budget = GitHubGetRequestBudget(
            max_api_gets,
            purpose="Memory snapshot audit",
        )
        self.tree_get_budget = GitTreeRequestBudget(
            max_api_gets,
            purpose="Memory snapshot audit Tree traversal",
            parent=self.request_budget,
        )
        self._branch_head_reader = capabilities.get("branch_head_with_budget")
        self._entry_iterator = capabilities.get("iter_file_entries")
        self._blob_reader = capabilities.get("read_blob_entry")
        if any(
            value is _AUDIT_CAPABILITY_LOOKUP_FAILED
            for value in capabilities.values()
        ):
            raise MemoryAuditError(
                "network-backed memory audit capability lookup failed"
            )
        if require_branch_head and not callable(self._branch_head_reader):
            raise MemoryAuditError(
                "network-backed memory audit requires budgeted branch-head resolution"
            )
        if not callable(self._entry_iterator) or not callable(self._blob_reader):
            raise MemoryAuditError(
                "network-backed memory audit requires exact Git blob-entry streaming"
            )
        self._commit_sha: str | None = None
        self._entries: dict[str, GitBlobEntry] | None = None

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        if not callable(self._branch_head_reader):
            raise MemoryAuditError(
                "network-backed memory audit has no captured branch-head resolver"
            )
        try:
            head = self._branch_head_reader(
                branch,
                request_budget=self.request_budget,
            )
        except Exception:
            raise MemoryAuditError(
                "memory audit branch-head lookup exceeded its shared API GET budget or failed"
            ) from None
        if type(head) is not str or not _GIT_SHA_RE.fullmatch(head):
            raise MemoryAuditError("memory commit SHA is invalid")
        return head

    def list_paths(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
    ) -> tuple[str, ...]:
        if type(commit_sha) is not str or not _GIT_SHA_RE.fullmatch(commit_sha):
            raise MemoryAuditError("memory audit commit SHA is invalid")
        if prefix != MEMORY_ROOT:
            raise MemoryAuditError("network-backed memory audit is restricted to memory/v1")
        if self._entries is not None:
            if commit_sha != self._commit_sha:
                raise MemoryAuditError("memory audit attempted to change its pinned commit")
            return tuple(sorted(self._entries))

        entries: dict[str, GitBlobEntry] = {}
        total_path_bytes = 0
        try:
            for entry in self._entry_iterator(
                commit_sha,
                prefix,
                tree_get_budget=self.tree_get_budget,
                request_budget=self.request_budget,
            ):
                if type(entry) is not GitBlobEntry:
                    raise MemoryAuditError(
                        "memory audit inventory returned a non-canonical Git blob entry"
                    )
                path = entry.path
                if type(path) is not str:
                    raise MemoryAuditError(
                        "memory audit inventory contains an invalid or duplicate exact-commit entry"
                    )
                # Enforce the per-path ceiling before hashing, splitting, or
                # otherwise allocating work proportional to an adapter path.
                if len(path) > MAX_MEMORY_PATH_LENGTH:
                    raise MemoryAuditError(
                        "network-backed memory audit path exceeds the configured path length limit"
                    )
                if (
                    type(entry.commit_sha) is not str
                    or entry.commit_sha != commit_sha
                    or not path.startswith(MEMORY_ROOT)
                    or "\\" in path
                    or "\x00" in path
                    or any(part in {"", ".", ".."} for part in path.split("/"))
                    or path in entries
                    or type(entry.blob_sha) is not str
                    or not re.fullmatch(r"[0-9a-f]{40}", entry.blob_sha)
                    or (
                        entry.size is not None
                        and (
                            type(entry.size) is not int
                            or not 0 <= entry.size <= MAX_BLOB_BYTES
                        )
                    )
                ):
                    raise MemoryAuditError(
                        "memory audit inventory contains an invalid or duplicate exact-commit entry"
                    )
                try:
                    path_size = len(path.encode("utf-8", errors="strict"))
                except UnicodeEncodeError:
                    raise MemoryAuditError(
                        "memory audit inventory contains a non-UTF-8 path"
                    ) from None
                if path_size > _MAX_MEMORY_AUDIT_PATH_BYTES - total_path_bytes:
                    raise MemoryAuditError(
                        "network-backed memory audit exceeded the configured path-byte inventory limit"
                    )
                if len(entries) >= _MAX_MEMORY_AUDIT_PATHS:
                    raise MemoryAuditError(
                        "network-backed memory audit exceeded the configured path inventory limit"
                    )
                total_path_bytes += path_size
                entries[path] = entry
        except MemoryAuditError:
            raise
        except Exception:
            raise MemoryAuditError(
                "bounded memory audit inventory exceeded the shared API/Tree GET budget or failed"
            ) from None

        self._commit_sha = commit_sha
        self._entries = entries
        return tuple(sorted(entries))

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if type(commit_sha) is not str or commit_sha != self._commit_sha:
            raise MemoryAuditError("memory audit read is outside its pinned inventory")
        if type(path) is not str:
            raise MemoryAuditError("memory audit read is outside its pinned inventory")
        if len(path) > MAX_MEMORY_PATH_LENGTH:
            raise MemoryAuditError(
                "memory audit read path exceeds the configured path length limit"
            )
        if (
            "\\" in path
            or "\x00" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise MemoryAuditError("memory audit read is outside its pinned inventory")
        if self._entries is None:
            raise MemoryAuditError("memory audit read is outside its pinned inventory")
        entry = self._entries.get(path)
        if entry is None:
            return None
        try:
            raw = self._blob_reader(
                entry,
                request_budget=self.request_budget,
            )
        except Exception:
            raise MemoryAuditError(
                "memory audit blob read exceeded the shared API GET budget or failed"
            ) from None
        if type(raw) is not bytes or len(raw) > MAX_BLOB_BYTES:
            raise MemoryAuditError("memory audit blob read returned invalid or oversized bytes")
        return raw




class MemoryAuditor:
    """Verify catalogue, ledger, events, immutable objects, taxonomy and payload chunks."""

    def __init__(
        self,
        port: MemoryAuditPort,
        *,
        max_api_gets: int = DEFAULT_MEMORY_AUDIT_API_GETS,
    ) -> None:
        if type(max_api_gets) is not int or not 1 <= max_api_gets <= MAX_MEMORY_AUDIT_API_GETS:
            raise ValueError(
                f"max_api_gets must be between 1 and {MAX_MEMORY_AUDIT_API_GETS}"
            )
        self.port = port
        self.max_api_gets = max_api_gets

    @staticmethod
    def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise MemoryAuditError("stored JSON contains duplicate object keys")
            result[key] = value
        return result

    @classmethod
    def _json_object(
        cls,
        raw: bytes,
        label: str,
        *,
        require_canonical: bool = False,
    ) -> dict[str, Any]:
        if type(raw) is not bytes:
            raise MemoryAuditError(f"{label} is not exact built-in bytes")
        try:
            text = raw.decode("utf-8", errors="strict")
            _preflight_auditor_json_bounds(text)
            value = json.loads(
                text,
                object_pairs_hook=cls._reject_duplicate_pairs,
                parse_int=_parse_auditor_integer_token,
            )
        except MemoryAuditError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise MemoryAuditError(
                f"{label} is not valid UTF-8 JSON or exceeds parser bounds"
            ) from None
        if not isinstance(value, dict):
            raise MemoryAuditError(f"{label} must be a JSON object")
        if require_canonical:
            try:
                if canonical_json_bytes(value) != raw:
                    raise MemoryAuditError(f"{label} is not stored in canonical JSON form")
            except (TypeError, ValueError, RecursionError):
                raise MemoryAuditError(f"{label} cannot be represented as canonical JSON") from None
        return value

    def _read(self, head: str, path: str, label: str) -> bytes:
        raw = self.port.read_file(head, path)
        if raw is None:
            raise MemoryAuditError(f"required {label} is missing")
        if type(raw) is not bytes or len(raw) == 0 or len(raw) > MAX_BLOB_BYTES:
            raise MemoryAuditError(f"{label} is empty or exceeds the configured size limit")
        return raw

    def _read_object(self, head: str, digest: str) -> tuple[dict[str, Any], bytes]:
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise MemoryAuditError("catalogue or event contains an invalid object digest")
        path = f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
        raw = self._read(head, path, "immutable memory object")
        if content_digest(raw) != digest:
            raise MemoryAuditError("immutable memory object digest verification failed")
        return self._json_object(raw, "immutable memory object", require_canonical=True), raw

    def _load_schema(self, head: str, schema_name: str) -> Draft202012Validator:
        raw = self._read(head, f"{MEMORY_ROOT}schemas/{schema_name}", "memory schema")
        schema = self._json_object(raw, f"{schema_name} schema", require_canonical=True)
        try:
            Draft202012Validator.check_schema(schema)
            return Draft202012Validator(schema, format_checker=FormatChecker())
        except (SchemaError, TypeError, ValueError, RecursionError):
            raise MemoryAuditError(f"{schema_name} is not a valid JSON Schema") from None

    @staticmethod
    def _validate(validator: Draft202012Validator, value: Mapping[str, Any], label: str) -> None:
        try:
            validator.validate(value)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise MemoryAuditError(f"{label} failed its versioned schema") from None

    @staticmethod
    def _taxonomy_path_is_safe(path: Any) -> bool:
        return (
            type(path) is str
            and len(path) <= MAX_MEMORY_PATH_LENGTH
            and path.startswith(f"{MEMORY_ROOT}taxonomy/")
            and not path.startswith("/")
            and "\\" not in path
            and "\x00" not in path
            and all(part not in {"", ".", ".."} for part in path.split("/"))
        )

    def _load_taxonomy(
        self,
        head: str,
        path: str,
        expected_digest: str | None,
        expected_identity: Mapping[str, Any] | None,
        taxonomy_validator: Draft202012Validator,
    ) -> tuple[dict[str, Any], str]:
        if not self._taxonomy_path_is_safe(path):
            raise MemoryAuditError("taxonomy path escapes the fixed taxonomy root")
        raw = self._read(head, path, "taxonomy snapshot")
        digest = content_digest(raw)
        if expected_digest is not None and digest != expected_digest:
            raise MemoryAuditError("taxonomy snapshot digest differs from its reference")
        taxonomy = self._json_object(raw, "taxonomy snapshot", require_canonical=True)
        self._validate(taxonomy_validator, taxonomy, "taxonomy snapshot")
        try:
            validate_taxonomy(taxonomy)
        except FacetValidationError:
            raise MemoryAuditError("taxonomy snapshot failed hierarchy validation") from None
        if expected_identity is not None and (
            taxonomy.get("taxonomy_id") != expected_identity.get("taxonomy_id")
            or taxonomy.get("version") != expected_identity.get("version")
            or taxonomy.get("status") != expected_identity.get("status")
        ):
            raise MemoryAuditError("taxonomy snapshot identity differs from its reference")
        return taxonomy, digest

    @staticmethod
    def _preflight_chunked_interaction_json(
        text: str,
        *,
        initial_item_count: int,
    ) -> None:
        """Count JSON value edges and bound nesting before object materialization."""
        if type(text) is not str or not text.startswith("["):
            raise MemoryAuditError(
                "chunked interaction transcript is not a canonical array of entry objects"
            )
        if (
            type(initial_item_count) is not int
            or not 0 <= initial_item_count <= _MAX_INTERACTION_JSON_ITEMS
        ):
            raise MemoryAuditError(
                "interaction transcript exceeds the configured JSON item-count limit"
            )

        text_length = len(text)
        position = 1
        item_count = initial_item_count
        # The outer entries array is already counted as the record's `entries` value.
        frames: list[tuple[str, str, int]] = [("array", "value_or_end", 1)]

        def skip_whitespace(index: int) -> int:
            while index < text_length and text[index] in " \t\r\n":
                index += 1
            return index

        def skip_string(index: int) -> int:
            if index >= text_length or text[index] != chr(34):
                raise MemoryAuditError(
                    "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                )
            index += 1
            while index < text_length:
                character = text[index]
                if character == chr(92):
                    index += 2
                elif character == chr(34):
                    return index + 1
                else:
                    index += 1
            raise MemoryAuditError(
                "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
            )

        def consume_value(index: int, value_depth: int) -> int:
            if index >= text_length:
                raise MemoryAuditError(
                    "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                )
            if value_depth > _MAX_INTERACTION_JSON_DEPTH:
                raise MemoryAuditError(
                    "chunked interaction transcript exceeds the configured JSON nesting limit"
                )
            character = text[index]
            if character in ("{", "["):
                # Match Writer.copy_item(): scalar values are allowed at depth
                # 64, but a Mapping/list/tuple container at that depth is not.
                if value_depth >= _MAX_INTERACTION_JSON_DEPTH:
                    raise MemoryAuditError(
                        "chunked interaction transcript exceeds the configured JSON nesting limit"
                    )
                if character == "{":
                    frames.append(("object", "key_or_end", value_depth))
                else:
                    frames.append(("array", "value_or_end", value_depth))
                return index + 1
            if character == chr(34):
                return skip_string(index)
            start = index
            while index < text_length and text[index] not in ",]} \t\r\n":
                index += 1
            if index == start:
                raise MemoryAuditError(
                    "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                )
            return index

        while frames:
            position = skip_whitespace(position)
            if position >= text_length:
                raise MemoryAuditError(
                    "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                )
            kind, state, depth = frames[-1]
            character = text[position]

            if kind == "array":
                if state == "value_or_end":
                    if character == "]":
                        frames.pop()
                        position += 1
                        continue
                    if item_count >= _MAX_INTERACTION_JSON_ITEMS:
                        raise MemoryAuditError(
                            "chunked interaction transcript exceeds the configured JSON item-count limit"
                        )
                    item_count += 1
                    frames[-1] = ("array", "comma_or_end", depth)
                    position = consume_value(position, depth + 1)
                    continue
                if state == "comma_or_end":
                    if character == ",":
                        frames[-1] = ("array", "value_or_end", depth)
                        position += 1
                        continue
                    if character == "]":
                        frames.pop()
                        position += 1
                        continue
                    raise MemoryAuditError(
                        "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                    )

            if kind == "object":
                if state == "key_or_end":
                    if character == "}":
                        frames.pop()
                        position += 1
                        continue
                    if character != chr(34):
                        raise MemoryAuditError(
                            "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                        )
                    position = skip_string(position)
                    frames[-1] = ("object", "colon", depth)
                    continue
                if state == "colon":
                    if character != ":":
                        raise MemoryAuditError(
                            "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                        )
                    frames[-1] = ("object", "value", depth)
                    position += 1
                    continue
                if state == "value":
                    if item_count >= _MAX_INTERACTION_JSON_ITEMS:
                        raise MemoryAuditError(
                            "chunked interaction transcript exceeds the configured JSON item-count limit"
                        )
                    item_count += 1
                    frames[-1] = ("object", "comma_or_end", depth)
                    position = consume_value(position, depth + 1)
                    continue
                if state == "comma_or_end":
                    if character == ",":
                        frames[-1] = ("object", "key_or_end", depth)
                        position += 1
                        continue
                    if character == "}":
                        frames.pop()
                        position += 1
                        continue
                    raise MemoryAuditError(
                        "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                    )

        if skip_whitespace(position) != text_length:
            raise MemoryAuditError(
                "chunked interaction transcript is not a canonical array of entry objects"
            )

    @staticmethod
    def _validate_chunked_interaction_entries(
        raw: bytes,
        entry_validator: Any,
        *,
        initial_item_count: int = 0,
    ) -> None:
        """Validate a canonical transcript array one bounded entry at a time."""
        if type(raw) is not bytes:
            raise MemoryAuditError("chunked interaction transcript is not exact built-in bytes")
        if not callable(getattr(entry_validator, "validate", None)):
            raise MemoryAuditError(
                "chunked interaction transcript has no exact-commit entry validator"
            )
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise MemoryAuditError(
                "chunked interaction transcript is not valid UTF-8 JSON"
            ) from None
        if not text.startswith("["):
            raise MemoryAuditError(
                "chunked interaction transcript is not a canonical array of entry objects"
            )
        MemoryAuditor._preflight_chunked_interaction_json(
            text,
            initial_item_count=initial_item_count,
        )

        if (
            type(initial_item_count) is not int
            or not 0 <= initial_item_count <= _MAX_INTERACTION_JSON_ITEMS
        ):
            raise MemoryAuditError(
                "interaction transcript exceeds the configured JSON item-count limit"
            )
        decoder = json.JSONDecoder(
            object_pairs_hook=MemoryAuditor._reject_duplicate_pairs,
            parse_int=_parse_auditor_integer_token,
        )
        position = 1
        text_length = len(text)
        entry_count = 0
        item_count = initial_item_count
        if position < text_length and text[position] == "]":
            if position + 1 != text_length:
                raise MemoryAuditError(
                    "chunked interaction transcript is not a canonical array of entry objects"
                )
            return

        while True:
            if entry_count >= _MAX_INTERACTION_ENTRIES:
                raise MemoryAuditError(
                    "chunked interaction transcript exceeds the configured entry-count limit"
                )
            entry_start = position
            try:
                entry, entry_end = decoder.raw_decode(text, position)
            except MemoryAuditError:
                raise
            except (json.JSONDecodeError, RecursionError, ValueError):
                raise MemoryAuditError(
                    "chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds"
                ) from None
            if type(entry) is not dict:
                raise MemoryAuditError(
                    "chunked interaction transcript is not a canonical array of entry objects"
                )
            try:
                canonical_entry = canonical_json_bytes(entry)
                original_entry = text[entry_start:entry_end].encode(
                    "utf-8",
                    errors="strict",
                )
            except (TypeError, ValueError, RecursionError):
                raise MemoryAuditError(
                    "chunked interaction transcript entry cannot be represented as canonical JSON"
                ) from None
            if canonical_entry != original_entry:
                raise MemoryAuditError(
                    "chunked interaction transcript is not a canonical array of entry objects"
                )
            entry_count += 1
            if item_count >= _MAX_INTERACTION_JSON_ITEMS:
                raise MemoryAuditError(
                    "chunked interaction transcript exceeds the configured JSON item-count limit"
                )
            item_count += 1  # The entry itself is an item in the outer entries array.
            pending_items = [entry]
            while pending_items:
                current = pending_items.pop()
                if type(current) is dict:
                    child_count = dict.__len__(current)
                    if child_count > _MAX_INTERACTION_JSON_ITEMS - item_count:
                        raise MemoryAuditError(
                            "chunked interaction transcript exceeds the configured JSON item-count limit"
                        )
                    item_count += child_count
                    pending_items.extend(value for _key, value in dict.items(current))
                elif type(current) is list:
                    child_count = list.__len__(current)
                    if child_count > _MAX_INTERACTION_JSON_ITEMS - item_count:
                        raise MemoryAuditError(
                            "chunked interaction transcript exceeds the configured JSON item-count limit"
                        )
                    item_count += child_count
                    pending_items.extend(
                        list.__getitem__(current, index) for index in range(child_count)
                    )
            try:
                entry_validator.validate(entry)
            except (ValidationError, TypeError, ValueError, RecursionError):
                raise MemoryAuditError(
                    "chunked interaction transcript entry failed its exact-commit schema"
                ) from None
            position = entry_end
            if position >= text_length:
                raise MemoryAuditError(
                    "chunked interaction transcript is not a canonical array of entry objects"
                )
            separator = text[position]
            if separator == "]":
                position += 1
                break
            if separator != ",":
                raise MemoryAuditError(
                    "chunked interaction transcript is not a canonical array of entry objects"
                )
            position += 1

        if position != text_length:
            raise MemoryAuditError(
                "chunked interaction transcript is not a canonical array of entry objects"
            )

    @staticmethod
    def _check_payload_manifest(
        record: Mapping[str, Any],
        *,
        head: str,
        port: MemoryAuditPort,
        namespace: str,
        expected_media_type: str | None = None,
        interaction_entry_validator: Any | None = None,
    ) -> set[str]:
        manifest_key = "transcript_payload" if namespace == "interactions" else "payload"
        manifest = record.get(manifest_key)
        if not isinstance(manifest, Mapping):
            if namespace == "interactions":
                entries = record.get("entries")
                if not isinstance(entries, list):
                    raise MemoryAuditError("inline interaction entries are invalid")
                return set()
            raise MemoryAuditError("computation artifact payload manifest is missing")

        interaction_item_count = 0
        if namespace == "interactions":
            inline_entries = record.get("entries")
            if type(inline_entries) is not list or inline_entries:
                raise MemoryAuditError(
                    "chunked interaction record must have an empty inline entries list"
                )
            if type(record) is not dict:
                raise MemoryAuditError("chunked interaction record is not an exact JSON object")
            # The writer counts every child edge in the full interaction record.
            # The persisted chunk manifest is added only after the writer's
            # preflight, so exclude it and count the remaining record metadata
            # (including the empty entries array) as the initial budget.
            pending_metadata: list[Any] = []
            for key, value in dict.items(record):
                if key == "transcript_payload":
                    continue
                if interaction_item_count >= _MAX_INTERACTION_JSON_ITEMS:
                    raise MemoryAuditError(
                        "interaction transcript exceeds the configured JSON item-count limit"
                    )
                interaction_item_count += 1
                pending_metadata.append(value)
            while pending_metadata:
                current = pending_metadata.pop()
                if type(current) is dict:
                    child_count = dict.__len__(current)
                    if child_count > _MAX_INTERACTION_JSON_ITEMS - interaction_item_count:
                        raise MemoryAuditError(
                            "interaction transcript exceeds the configured JSON item-count limit"
                        )
                    interaction_item_count += child_count
                    pending_metadata.extend(value for _key, value in dict.items(current))
                elif type(current) is list:
                    child_count = list.__len__(current)
                    if child_count > _MAX_INTERACTION_JSON_ITEMS - interaction_item_count:
                        raise MemoryAuditError(
                            "interaction transcript exceeds the configured JSON item-count limit"
                        )
                    interaction_item_count += child_count
                    pending_metadata.extend(
                        list.__getitem__(current, index) for index in range(child_count)
                    )

        media_type = manifest.get("media_type")
        if not isinstance(media_type, str) or not media_type:
            raise MemoryAuditError("payload media type is invalid")
        if expected_media_type is not None and media_type != expected_media_type:
            raise MemoryAuditError("payload media type does not match its record kind")
        parts = manifest.get("parts")
        total_size = manifest.get("byte_size")
        expected_total_digest = manifest.get("sha256")
        if (
            not isinstance(parts, list)
            or not parts
            or type(total_size) is not int
            or not 1 <= total_size <= _MAX_TOTAL_PAYLOAD_BYTES
            or not isinstance(expected_total_digest, str)
            or not _SHA256_RE.fullmatch(expected_total_digest)
        ):
            raise MemoryAuditError("payload manifest is invalid or outside configured bounds")

        expected_prefix = f"{MEMORY_ROOT}{namespace}/chunks/"
        descriptors: list[tuple[str, str, int]] = []
        declared_size = 0

        # Validate the complete manifest before hydrating any physical blob.
        # The object itself is blob-bounded, but a small manifest can still
        # describe many large chunks whose combined size exceeds its declared
        # payload ceiling. Reject that mismatch before the first chunk GET.
        if len(parts) > _MAX_CHUNKS:
            raise MemoryAuditError("payload manifest exceeds the configured chunk reference limit")
        for part in parts:
            if not isinstance(part, Mapping):
                raise MemoryAuditError("payload chunk descriptor is invalid")
            digest = part.get("sha256")
            path = part.get("path")
            byte_size = part.get("byte_size")
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise MemoryAuditError("payload chunk digest is invalid")
            expected_path = f"{expected_prefix}{digest.split(':', 1)[1]}.bin"
            if path != expected_path or type(byte_size) is not int or not 1 <= byte_size <= MAX_BLOB_BYTES:
                raise MemoryAuditError("payload chunk path or size is invalid")
            if byte_size > total_size - declared_size:
                raise MemoryAuditError("payload manifest chunk sizes exceed its declared total size")
            declared_size += byte_size
            descriptors.append((expected_path, digest, byte_size))
        if declared_size != total_size:
            raise MemoryAuditError("payload manifest chunk sizes do not equal its declared total size")

        retain_chunks = namespace == "interactions"
        chunks: list[bytes] | None = [] if retain_chunks else None
        payload_hasher = hashlib.sha256()
        paths: set[str] = set()
        combined_size = 0
        for expected_path, digest, byte_size in descriptors:
            chunk = port.read_file(head, expected_path)
            if type(chunk) is not bytes or len(chunk) != byte_size or content_digest(chunk) != digest:
                raise MemoryAuditError("payload chunk integrity verification failed")
            payload_hasher.update(chunk)
            if chunks is not None:
                chunks.append(chunk)
            paths.add(expected_path)
            combined_size += len(chunk)
        observed_total_digest = "sha256:" + payload_hasher.hexdigest()
        if combined_size != total_size or observed_total_digest != expected_total_digest:
            raise MemoryAuditError("complete payload digest or size verification failed")
        if namespace == "interactions":
            assert chunks is not None
            combined = b"".join(chunks)
            if len(combined) != total_size:
                raise MemoryAuditError("complete payload digest or size verification failed")
            if interaction_entry_validator is None:
                raise MemoryAuditError(
                    "chunked interaction transcript has no exact-commit entry validator"
                )
            MemoryAuditor._validate_chunked_interaction_entries(
                combined,
                interaction_entry_validator,
                initial_item_count=interaction_item_count,
            )
        return paths

    @staticmethod
    def _validate_snapshot_path_inventory(paths: tuple[str, ...]) -> None:
        """Reject files outside the complete, supported v1 memory namespace."""
        fixed_paths = {
            f"{MEMORY_ROOT}catalogue/current.json",
            f"{MEMORY_ROOT}ledger/HEAD.json",
        } | {
            f"{MEMORY_ROOT}schemas/{name}"
            for name in _MEMORY_SCHEMA_NAMES
        }
        dynamic_prefixes = (
            f"{MEMORY_ROOT}events/",
            f"{MEMORY_ROOT}objects/sha256/",
            f"{MEMORY_ROOT}taxonomy/",
            f"{MEMORY_ROOT}interactions/chunks/",
            f"{MEMORY_ROOT}artifacts/chunks/",
        )
        for path in paths:
            if path in fixed_paths or path.startswith(dynamic_prefixes):
                continue
            raise MemoryAuditError(
                "memory tree contains an unexpected path outside supported v1 namespaces"
            )

    def audit(self, commit_sha: str | None = None) -> dict[str, Any]:
        """Audit one immutable memory commit and return a deterministic summary."""

        # Validate a caller-supplied commit before resolving any dynamic
        # adapter descriptor. Invalid identities must not trigger callbacks.
        if commit_sha is not None and (
            type(commit_sha) is not str or not _GIT_SHA_RE.fullmatch(commit_sha)
        ):
            raise MemoryAuditError("memory commit SHA is invalid")

        # Pin every adapter callable once for this immutable audit. The
        # wrapper types are module-owned and intentionally bypass re-snapshotting
        # when the call re-enters MemoryAuditor below.
        snapshot_port_types = (_BudgetedMemoryAuditPort, _SnapshotLocalMemoryAuditPort)
        if type(self.port) not in snapshot_port_types:
            network_backed, capabilities = _snapshot_memory_audit_capabilities(self.port)
            if network_backed:
                budgeted_port = _BudgetedMemoryAuditPort(
                    self.port,
                    max_api_gets=self.max_api_gets,
                    capabilities=capabilities,
                    require_branch_head=commit_sha is None,
                )
                report = MemoryAuditor(
                    budgeted_port,
                    max_api_gets=self.max_api_gets,
                ).audit(commit_sha)
                report["api_gets_used"] = budgeted_port.request_budget.used
                report["api_gets_limit"] = self.max_api_gets
                return report
            local_port = _SnapshotLocalMemoryAuditPort(
                self.port,
                capture_branch_head=commit_sha is None,
            )
            return MemoryAuditor(
                local_port,
                max_api_gets=self.max_api_gets,
            ).audit(commit_sha)

        if commit_sha is None:
            head = self.port.branch_head(MEMORY_BRANCH)
        else:
            if type(commit_sha) is not str or not _GIT_SHA_RE.fullmatch(commit_sha):
                raise MemoryAuditError("memory commit SHA is invalid")
            head = commit_sha
        if type(head) is not str or not _GIT_SHA_RE.fullmatch(head):
            raise MemoryAuditError("memory commit SHA is invalid")

        try:
            path_iterator = iter(self.port.list_paths(head, MEMORY_ROOT))
        except MemoryAuditError:
            raise
        except Exception:
            raise MemoryAuditError(
                "Git-data port cannot enumerate the exact memory snapshot"
            ) from None
        observed_paths: list[str] = []
        observed_path_set: set[str] = set()
        total_path_bytes = 0
        while True:
            try:
                path = next(path_iterator)
            except StopIteration:
                break
            except MemoryAuditError:
                raise
            except Exception:
                raise MemoryAuditError(
                    "Git-data port cannot enumerate the exact memory snapshot"
                ) from None
            if len(observed_paths) >= _MAX_MEMORY_AUDIT_PATHS:
                raise MemoryAuditError(
                    "memory snapshot exceeded the configured path inventory limit"
                )
            if type(path) is not str:
                raise MemoryAuditError("memory tree returned an invalid non-string path")
            # Bound exact built-in strings before split/encoding can allocate
            # memory proportional to an attacker-controlled local path.
            if len(path) > MAX_MEMORY_PATH_LENGTH:
                raise MemoryAuditError(
                    "memory tree path exceeds the configured path length limit"
                )
            if not path.startswith(MEMORY_ROOT):
                raise MemoryAuditError("memory tree returned a path outside memory/v1")
            if (
                "\\" in path
                or "\x00" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
            ):
                raise MemoryAuditError("memory tree returned an invalid path")
            # Keep local adapters under the same per-path and aggregate inventory
            # budgets as network adapters. The character ceiling above is checked
            # before path splitting or UTF-8 encoding.
            try:
                path_size = len(path.encode("utf-8", errors="strict"))
            except UnicodeEncodeError:
                raise MemoryAuditError(
                    "memory tree contains a non-UTF-8 path"
                ) from None
            if path_size > _MAX_MEMORY_AUDIT_PATH_BYTES - total_path_bytes:
                raise MemoryAuditError(
                    "memory snapshot exceeded the configured path-byte inventory limit"
                )
            if path in observed_path_set:
                raise MemoryAuditError("memory tree contains duplicate paths")
            observed_paths.append(path)
            observed_path_set.add(path)
            total_path_bytes += path_size
        paths = tuple(observed_paths)
        self._validate_snapshot_path_inventory(paths)
        path_set = set(paths)

        catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
        ledger_path = f"{MEMORY_ROOT}ledger/HEAD.json"
        catalogue_raw = self._read(head, catalogue_path, "memory catalogue")
        ledger_raw = self._read(head, ledger_path, "event ledger head")
        catalogue = self._json_object(catalogue_raw, "memory catalogue", require_canonical=True)
        ledger = self._json_object(ledger_raw, "event ledger head", require_canonical=True)

        catalogue_validator = self._load_schema(head, "catalogue.schema.json")
        event_validator = self._load_schema(head, "event.schema.json")
        taxonomy_validator = self._load_schema(head, "facet-taxonomy.schema.json")
        record_validators = {
            kind: self._load_schema(head, spec[1])
            for kind, spec in _RECORD_SPECS.items()
        }
        try:
            interaction_schema = record_validators["interaction_record"].schema
            interaction_entry_schema = (
                interaction_schema.get("properties", {})
                .get("entries", {})
                .get("items")
                if isinstance(interaction_schema, Mapping)
                else None
            )
            if not isinstance(interaction_entry_schema, Mapping):
                raise ValueError("exact entries.items schema is missing")
            interaction_entry_validator = record_validators["interaction_record"].evolve(
                schema=interaction_entry_schema
            )
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise MemoryAuditError(
                "interaction record schema has no exact entries.items contract"
            ) from None
        self._validate(catalogue_validator, catalogue, "memory catalogue")

        if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
            raise MemoryAuditError("catalogue branch/root identity mismatch")
        if ledger.get("format") != "sfra.memory.event-head.v1" or ledger.get("schema_version") != 1:
            raise MemoryAuditError("event ledger head format/version is invalid")
        source_snapshots = catalogue.get("source_snapshots")
        if not isinstance(source_snapshots, list):
            raise MemoryAuditError("catalogue source_snapshots must be an array")
        for source in source_snapshots:
            if not isinstance(source, Mapping) or (
                source.get("repository") != "yeatu/obsidianGP"
                or source.get("branch") != "main"
                or source.get("scope") != "ГП/"
                or not isinstance(source.get("commit_sha"), str)
                or not _GIT_SHA_RE.fullmatch(source["commit_sha"])
            ):
                raise MemoryAuditError("catalogue source snapshot is outside the approved main:ГП scope")
        generation = catalogue.get("generation")
        sequence = ledger.get("sequence")
        if type(generation) is not int or type(sequence) is not int or generation != sequence or sequence < 0:
            raise MemoryAuditError("catalogue generation and event sequence diverged")

        taxonomy_ref = catalogue.get("taxonomy")
        if not isinstance(taxonomy_ref, Mapping):
            raise MemoryAuditError("catalogue taxonomy pointer is invalid")
        taxonomy_path = taxonomy_ref.get("path")
        if not self._taxonomy_path_is_safe(taxonomy_path):
            raise MemoryAuditError("catalogue taxonomy pointer leaves the taxonomy root")
        current_taxonomy, current_taxonomy_digest = self._load_taxonomy(
            head,
            taxonomy_path,
            taxonomy_ref.get("sha256"),
            taxonomy_ref,
            taxonomy_validator,
        )
        initial_taxonomy_path = f"{MEMORY_ROOT}taxonomy/core-v1.json"
        initial_taxonomy, initial_taxonomy_digest = self._load_taxonomy(
            head,
            initial_taxonomy_path,
            None,
            {"taxonomy_id": "sfra.core", "version": 1, "status": "draft"},
            taxonomy_validator,
        )
        timeline_taxonomy = initial_taxonomy
        timeline_taxonomy_digest = initial_taxonomy_digest
        timeline_taxonomy_path = initial_taxonomy_path
        prior_facet_assignments: list[Mapping[str, Any]] = []

        event_prefix = f"{MEMORY_ROOT}events/"
        event_paths = sorted(path for path in paths if path.startswith(event_prefix))
        if len(event_paths) > _MAX_EVENTS:
            raise MemoryAuditError("event ledger exceeds the bounded audit limit")
        object_prefix = f"{MEMORY_ROOT}objects/sha256/"
        object_paths = sorted(path for path in paths if path.startswith(object_prefix))
        if len(object_paths) > _MAX_OBJECTS:
            raise MemoryAuditError("immutable object catalogue exceeds the bounded audit limit")

        events: list[tuple[int, str, dict[str, Any], bytes]] = []
        event_ids: set[str] = set()
        event_digests: dict[str, dict[str, Any]] = {}
        for path in event_paths:
            relative_name = path[len(event_prefix):]
            if "/" in relative_name or not relative_name.endswith(".json"):
                raise MemoryAuditError("event path is outside the fixed event namespace")
            event_id = relative_name[:-5]
            if not _EVENT_ID_RE.fullmatch(event_id):
                raise MemoryAuditError("event filename contains an invalid event ID")
            if event_id in event_ids:
                raise MemoryAuditError("event IDs are not unique")
            event_ids.add(event_id)
            raw = self._read(head, path, "memory event")
            event = self._json_object(raw, "memory event", require_canonical=True)
            self._validate(event_validator, event, "memory event")
            if event.get("event_id") != event_id:
                raise MemoryAuditError("event ID differs from its immutable filename")
            event_sha = content_digest(raw)
            event_sequence = event.get("sequence")
            if type(event_sequence) is not int or event_sequence < 1:
                raise MemoryAuditError("event sequence number is invalid")
            if event_sha in event_digests:
                raise MemoryAuditError("two event files have the same physical digest")
            event_digests[event_sha] = event
            events.append((event_sequence, event_id, event, raw))

        events.sort(key=lambda item: item[0])
        if len(events) != sequence:
            raise MemoryAuditError("event file count does not equal the committed ledger sequence")
        if sequence == 0:
            if event_paths:
                raise MemoryAuditError("empty ledger contains uncommitted event files")
            if any(ledger.get(key) is not None for key in ("event_id", "event_sha256", "previous_event_sha256")):
                raise MemoryAuditError("empty event ledger has non-empty head fields")
            if catalogue.get("event_head") is not None or catalogue.get("updated_at") is not None:
                raise MemoryAuditError("empty catalogue has a non-empty event head or timestamp")
        else:
            previous_digest: str | None = None
            for expected_sequence, (observed_sequence, event_id, event, _raw) in enumerate(events, start=1):
                if observed_sequence != expected_sequence:
                    raise MemoryAuditError("event sequence contains a gap or duplicate")
                if event.get("previous_event_sha256") != previous_digest:
                    raise MemoryAuditError("event hash chain has a broken previous-event reference")
                previous_digest = content_digest(_raw)
            last_sequence, last_event_id, last_event, last_raw = events[-1]
            last_digest = content_digest(last_raw)
            if (
                ledger.get("event_id") != last_event_id
                or ledger.get("event_sha256") != last_digest
                or ledger.get("previous_event_sha256") != last_event.get("previous_event_sha256")
            ):
                raise MemoryAuditError("ledger HEAD does not match the final event")
            catalogue_head = catalogue.get("event_head")
            expected_head = {
                "sequence": last_sequence,
                "event_id": last_event_id,
                "event_sha256": last_digest,
            }
            if catalogue_head != expected_head:
                raise MemoryAuditError("catalogue event head does not match ledger HEAD")
            if catalogue.get("updated_at") != last_event.get("created_at"):
                raise MemoryAuditError("catalogue updated_at does not match the final event timestamp")

        taxonomy_snapshot_paths = {initial_taxonomy_path}
        taxonomy_history_count = 1
        expected_by_kind: dict[str, set[str]] = {kind: set() for kind in _RECORD_SPECS}
        expected_object_paths: set[str] = set()
        expected_chunk_paths: dict[str, set[str]] = {
            "interactions": set(),
            "artifacts": set(),
        }
        verified_objects = 0
        verified_chunks = 0
        entity_registry_audit = EntityRegistryStreamAudit()

        for _event_sequence, _event_id, event, _event_raw in events:
            # Taxonomy events do not load a Knowledge payload. Initialise both
            # locals per iteration so the common end-of-event release is safe
            # even when the first event is a taxonomy proposal/activation.
            record = None
            raw_record = None
            event_type = event["event_type"]
            payload_digest = event["payload_sha256"]
            target = event.get("target")
            metadata = event.get("metadata", {})
            if not isinstance(target, Mapping) or not isinstance(metadata, Mapping):
                raise MemoryAuditError("event target or metadata is invalid")

            if event_type in {"facet_taxonomy_proposed", "facet_taxonomy_activated"}:
                taxonomy_id = metadata.get("taxonomy_id")
                version = metadata.get("version")
                status = "review" if event_type == "facet_taxonomy_proposed" else "active"
                snapshot_path = metadata.get("taxonomy_path")
                match = _TAXONOMY_SNAPSHOT_RE.fullmatch(snapshot_path) if isinstance(snapshot_path, str) else None
                if (
                    not isinstance(taxonomy_id, str)
                    or type(version) is not int
                    or version < 1
                    or match is None
                    or match.group(1) != taxonomy_id
                    or int(match.group(2)) != version
                    or match.group(3) != status
                    or match.group(4) != payload_digest.split(":", 1)[1]
                ):
                    raise MemoryAuditError("taxonomy event metadata does not bind its canonical snapshot path")
                snapshot, snapshot_digest = self._load_taxonomy(
                    head,
                    snapshot_path,
                    payload_digest,
                    {"taxonomy_id": taxonomy_id, "version": version, "status": status},
                    taxonomy_validator,
                )
                if snapshot_digest != payload_digest:
                    raise MemoryAuditError("taxonomy event payload digest mismatch")
                if target.get("target_type") != "facet_taxonomy" or target.get("target_id") != f"{taxonomy_id}@v{version}":
                    raise MemoryAuditError("taxonomy event target does not match its version")
                if event_type == "facet_taxonomy_proposed":
                    parent = snapshot.get("parent_taxonomy")
                    actor = event.get("actor")
                    if (
                        not isinstance(actor, Mapping)
                        or actor.get("actor_type") != "user"
                        or not isinstance(actor.get("actor_id"), str)
                        or not actor.get("actor_id")
                        or snapshot.get("created_at") != event.get("created_at")
                        or snapshot.get("review") is not None
                        or not isinstance(parent, Mapping)
                        or timeline_taxonomy.get("status") not in {"draft", "active"}
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version") + 1
                        or parent.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
                        or parent.get("version") != timeline_taxonomy.get("version")
                        or parent.get("sha256") != timeline_taxonomy_digest
                    ):
                        raise MemoryAuditError("taxonomy proposal does not extend the exact preceding taxonomy snapshot")
                else:
                    prior_parent = timeline_taxonomy.get("parent_taxonomy")
                    new_parent = snapshot.get("parent_taxonomy")
                    review = snapshot.get("review")
                    actor = event.get("actor")
                    if (
                        not isinstance(actor, Mapping)
                        or actor.get("actor_type") != "user"
                        or actor.get("actor_id") != metadata.get("reviewer")
                        or review.get("reviewed_at") != event.get("created_at")
                        or timeline_taxonomy.get("status") != "review"
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version")
                        or not isinstance(review, Mapping)
                        or not isinstance(prior_parent, Mapping)
                        or not isinstance(new_parent, Mapping)
                        or dict(prior_parent) != dict(new_parent)
                        or review.get("reviewer") != metadata.get("reviewer")
                        or review.get("reviewed_at") != metadata.get("reviewed_at")
                        or review.get("outcome") != "approved"
                    ):
                        raise MemoryAuditError("taxonomy activation does not review the exact preceding review snapshot")
                timeline_taxonomy = snapshot
                timeline_taxonomy_digest = snapshot_digest
                timeline_taxonomy_path = snapshot_path
                taxonomy_snapshot_paths.add(snapshot_path)
                taxonomy_history_count += 1
                continue

            record_kind = metadata.get("record_kind")
            if record_kind not in _RECORD_SPECS:
                raise MemoryAuditError("event record_kind is missing or unsupported")
            if event_type not in _EVENT_TYPES_BY_KIND[record_kind]:
                raise MemoryAuditError("event type is inconsistent with its record kind")
            catalogue_key, _schema_name, id_field = _RECORD_SPECS[record_kind]
            record, raw_record = self._read_object(head, payload_digest)
            self._validate(record_validators[record_kind], record, record_kind)
            if record.get("format") != {
                "knowledge_record": "sfra.knowledge-record.v1",
                "interaction_record": "sfra.interaction-record.v1",
                "computation_artifact": "sfra.computation-artifact.v1",
                "facet_assignment": "sfra.facet-assignment.v1",
            }[record_kind]:
                raise MemoryAuditError("event payload record format differs from its record kind")
            logical_id = logical_record_id(record, id_field)
            if record.get(id_field) != logical_id or target.get("target_id") != logical_id:
                raise MemoryAuditError("record logical identity does not match its event target")
            expected_by_kind[record_kind].add(payload_digest)
            expected_object_paths.add(
                f"{object_prefix}{payload_digest.split(':', 1)[1]}.json"
            )
            verified_objects += 1

            if (
                record_kind == "knowledge_record"
                and record.get("record_kind") in {"entity", "relation"}
            ):
                try:
                    entity_registry_audit.add_knowledge_record(record)
                except EntityRegistryStreamAuditError:
                    raise MemoryAuditError(
                        "knowledge entity identities, revision chains or relation endpoints are invalid"
                    ) from None

            if record_kind == "facet_assignment":
                taxonomy_ref_for_assignment = record.get("taxonomy")
                if (
                    not isinstance(taxonomy_ref_for_assignment, Mapping)
                    or taxonomy_ref_for_assignment.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
                    or taxonomy_ref_for_assignment.get("version") != timeline_taxonomy.get("version")
                    or (
                        taxonomy_ref_for_assignment.get("taxonomy_sha256") is not None
                        and taxonomy_ref_for_assignment.get("taxonomy_sha256") != timeline_taxonomy_digest
                    )
                ):
                    raise MemoryAuditError("facet assignment does not reference the taxonomy current at its event sequence")
                try:
                    validate_facet_assignment(
                        record,
                        timeline_taxonomy,
                        existing_assignments=prior_facet_assignments,
                    )
                    actor = event.get("actor")
                    if not isinstance(actor, Mapping):
                        raise FacetValidationError("facet assignment event actor is invalid")
                    validate_assignment_review_transition(
                        record,
                        prior_facet_assignments,
                        actor_type=actor.get("actor_type"),
                        actor_id=actor.get("actor_id"),
                        event_created_at=event.get("created_at"),
                    )
                except FacetValidationError:
                    raise MemoryAuditError("facet assignment failed exact-version taxonomy/review validation") from None
                prior_facet_assignments.append(record)

            if record_kind == "interaction_record":
                chunk_paths = self._check_payload_manifest(
                    record,
                    head=head,
                    port=self.port,
                    namespace="interactions",
                    expected_media_type="application/vnd.sfra.interaction-entries+json",
                    interaction_entry_validator=interaction_entry_validator,
                )
                expected_chunk_paths["interactions"].update(chunk_paths)
            elif record_kind == "computation_artifact":
                source_binding = record.get("source_binding")
                if not isinstance(source_binding, Mapping) or (
                    source_binding.get("repository") != "yeatu/obsidianGP"
                    or source_binding.get("branch") != "main"
                    or source_binding.get("scope") != "ГП/"
                    or not isinstance(source_binding.get("commit_sha"), str)
                    or not _GIT_SHA_RE.fullmatch(source_binding["commit_sha"])
                ):
                    raise MemoryAuditError("computation artifact source binding is outside the approved main:ГП scope")
                chunk_paths = self._check_payload_manifest(
                    record,
                    head=head,
                    port=self.port,
                    namespace="artifacts",
                )
                expected_chunk_paths["artifacts"].update(chunk_paths)

            # The Registry accumulator keeps only revision/link metadata. Release
            # the just-audited payload and its raw bytes before the next event and
            # before final registry validation; otherwise the last full record
            # remains live in this frame throughout the rest of the audit.
            del record, raw_record

        try:
            entity_registry_audit.validate()
        except EntityRegistryStreamAuditError:
            raise MemoryAuditError(
                "knowledge entity identities, revision chains or relation endpoints are invalid"
            ) from None

        taxonomy_directory_paths = {
            path for path in paths if path.startswith(f"{MEMORY_ROOT}taxonomy/")
        }
        if taxonomy_directory_paths != taxonomy_snapshot_paths:
            raise MemoryAuditError("taxonomy directory contains an orphan or unreferenced snapshot")
        expected_object_paths_from_catalogue: set[str] = set()
        for kind, (catalogue_key, _schema_name, _id_field) in _RECORD_SPECS.items():
            refs = catalogue.get(catalogue_key)
            if not isinstance(refs, list) or len(refs) != len(set(refs)):
                raise MemoryAuditError(f"catalogue {catalogue_key} is invalid or contains duplicates")
            if set(refs) != expected_by_kind[kind]:
                raise MemoryAuditError(f"catalogue {catalogue_key} differs from the append-only event ledger")
            for digest in refs:
                if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                    raise MemoryAuditError(f"catalogue {catalogue_key} contains an invalid digest")
                expected_object_paths_from_catalogue.add(
                    f"{object_prefix}{digest.split(':', 1)[1]}.json"
                )
        if expected_object_paths_from_catalogue != set(object_paths):
            raise MemoryAuditError("object directory contains an orphan or unreferenced immutable object")
        if expected_object_paths != expected_object_paths_from_catalogue:
            raise MemoryAuditError("event payload references and catalogue object references differ")

        for namespace, expected_paths in expected_chunk_paths.items():
            prefix = f"{MEMORY_ROOT}{namespace}/chunks/"
            actual_paths = {path for path in paths if path.startswith(prefix)}
            if actual_paths != expected_paths:
                raise MemoryAuditError(f"{namespace} chunk directory contains orphan or missing chunks")
            if len(actual_paths) > _MAX_CHUNKS:
                raise MemoryAuditError("memory payload chunk count exceeds the bounded audit limit")
            verified_chunks += len(actual_paths)

        taxonomy_pointer = catalogue["taxonomy"]
        if (
            taxonomy_pointer.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
            or taxonomy_pointer.get("version") != timeline_taxonomy.get("version")
            or taxonomy_pointer.get("status") != timeline_taxonomy.get("status")
            or taxonomy_pointer.get("path") != timeline_taxonomy_path
            or (
                taxonomy_pointer.get("sha256") is not None
                and taxonomy_pointer.get("sha256") != timeline_taxonomy_digest
            )
            or current_taxonomy_digest != timeline_taxonomy_digest
        ):
            raise MemoryAuditError("catalogue taxonomy pointer does not match the final taxonomy event state")

        return {
            "format": "sfra.memory.audit-report.v1",
            "branch": MEMORY_BRANCH,
            "commit_sha": head,
            "generation": generation,
            "events_verified": len(events),
            "objects_verified": len(expected_object_paths_from_catalogue),
            "payload_chunks_verified": verified_chunks,
            "taxonomy_snapshots_verified": taxonomy_history_count,
            "current_taxonomy": {
                "taxonomy_id": current_taxonomy["taxonomy_id"],
                "version": current_taxonomy["version"],
                "status": current_taxonomy["status"],
                "sha256": current_taxonomy_digest,
            },
            "empty_bootstrap": generation == 0 and not expected_object_paths_from_catalogue,
        }
