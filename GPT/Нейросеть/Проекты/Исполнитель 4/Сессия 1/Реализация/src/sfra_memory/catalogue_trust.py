"""Exact-root attestation verification and bounded Catalogue V3 path-copy proof.

The GitData adapter and CLI can perform online verification when a complete,
repository-specific signer policy is explicitly supplied. With no policy, the
adapter returns no attestation and Store remains fail-closed. The current
writer workflow deliberately supplies no policy and has no OIDC or attestation
write permission; this module does not enable signing or production trust by
itself. A caller-supplied JSON predicate is never accepted as proof.

The trust model is:
1. A bootstrap Auditor attestation binds a complete exact-commit audit to
   catalogue/current.json and all four immutable family roots.
2. A successor attestation links to the verified parent bundle and a bounded
   path-copy proof. The proof reads only changed paths and confirms every
   untouched sibling reference is byte-for-byte identical.
3. Store admission verifies the attestation for the exact current root.
   Missing, stale, wrong-root or unverifiable attestations fail closed.

A dedicated trusted signer workflow and orchestration of the complete
exact-child audit remain separate, not-yet-enabled integration work.
"""

from __future__ import annotations

import inspect
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from .audit_contract import SUPPORTED_AUDIT_PHASES
from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .catalogue_index import (
    CatalogueIndexError,
    NodeRef,
    PersistentBPlusTree,
    PersistentCatalogueIndexReader,
    INDEX_NODE_PATH_PREFIX,
    MAX_INDEX_TREE_HEIGHT,
    catalogue_index_node_path,
)
from .event_ledger import (
    EVENT_LEDGER_FORMAT,
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexError,
    _validated_event_record,
    event_id_key,
    event_ledger_root_path,
    event_record_path,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_LEDGER_ROOT_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    EVENT_OBJECT_PATH_PREFIX,
    EventLedgerIndexPair,
    event_sequence_key,
    event_payload_object_path,
    event_ledger_node_path,
    payload_chunk_key,
    MAX_EVENT_PAYLOAD_BYTES,
)
from .event_ledger_payload_contract import (
    parse_payload_chunk_root_value_contract,
)
from .payload_chunk_location_objects import (
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
    PayloadChunkLocationObjectError,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .payload_chunks import SHA256_PREFIX_2_V1
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_FORMAT,
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
    FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    FacetAssignmentLineageReference,
    cardinality_group_key_for_assignment,
    facet_assignment_id_key,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_reference_path,
    facet_assignment_lineage_root_path,
    facet_assignment_predecessor_key,
    facet_assignment_sequence_key,
    validate_cardinality_one_assignment,
    validate_facet_assignment_lineage_head,
)
from .facet_engine import (
    FacetValidationError,
    validate_assignment_review_transition,
    validate_facet_assignment,
    validate_taxonomy,
)

MEMORY_CATALOGUE_PATH = "memory/v1/catalogue/current.json"
CATALOGUE_FAMILIES = (
    "computation_artifacts",
    "facet_assignments",
    "interaction_records",
    "knowledge_records",
)
CATALOGUE_ROOT_PATH_PREFIX = "memory/v1/catalogue/index-roots/"
PREDICATE_TYPE = "https://yeatu.github.io/sfra/attestations/catalogue-root/v1"
PREDICATE_FORMAT = "sfra.catalogue-root-trust.v1"
AUDITOR_PROTOCOL_VERSION = "sfra-historical-index-auditor.v3"
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_ATTESTATION_BYTES = 2 * 1024 * 1024
MAX_VERIFICATION_OUTPUT_BYTES = 1 * 1024 * 1024
MAX_VERIFICATION_RESULTS = 30
MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS = 8
ATTESTATION_VERIFY_TIMEOUT_SECONDS = 120
_MAPPING_PROXY_TYPE = type(MappingProxyType({}))
_VERIFIED_ROOT_ATTESTATION_SEAL = object()
MAX_CHANGED_NODE_PATHS = 1024
MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS = 768

_TRUST_READ_CAPABILITIES: ContextVar[tuple[Any, ...] | None] = ContextVar(
    "sfra_catalogue_trust_read_capabilities",
    default=None,
)

MAX_SUCCESSOR_PAYLOAD_CHUNK_REFERENCES = 64

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# The successor transition helpers use the historical name for the same
# canonical sha256:<hex> digest format.
_SHA256_RE = _SHA256_REF_RE
TRUST_REQUIRED_AUDIT_PHASES = (
    "events",
    "index_reconciliation",
    "catalogue_taxonomy_reconciliation",
    "orphan_event_records",
    "orphan_payload_chunks",
    "orphan_taxonomy_snapshots",
    "orphan_assignment_references",
    "catalogue_objects",
    "historical_node_reachability",
)


class CatalogueTrustError(RuntimeError):
    """An exact-root attestation or bounded transition proof is invalid."""


def _capture_optional_catalogue_trust_capability(port: Any, name: str) -> Any | None:
    """Capture an optional Trust method without invoking property/custom descriptors.

    Plain methods and supported one-shot dynamic hooks are captured once.
    Descriptor-backed capabilities are advertised as unavailable and are
    handled by the caller's fail-closed requirement check.
    """
    missing = object()
    try:
        static_candidate = inspect.getattr_static(port, name, missing)
    except Exception:
        raise CatalogueTrustError(
            "Catalogue Trust adapter capability lookup failed"
        ) from None

    if static_candidate is missing:
        try:
            dynamic_getter = inspect.getattr_static(type(port), "__getattr__", missing)
            dynamic_attribute = inspect.getattr_static(
                type(port),
                "__getattribute__",
                object.__getattribute__,
            )
        except Exception:
            raise CatalogueTrustError(
                "Catalogue Trust adapter capability lookup failed"
            ) from None
        if dynamic_getter is missing and dynamic_attribute is object.__getattribute__:
            return None
    else:
        try:
            descriptor_getter = inspect.getattr_static(
                type(static_candidate),
                "__get__",
                missing,
            )
        except Exception:
            raise CatalogueTrustError(
                "Catalogue Trust adapter capability lookup failed"
            ) from None
        if descriptor_getter is not missing and not inspect.isroutine(static_candidate):
            # Do not execute a property/custom descriptor while a proof is
            # assembling the capability snapshot; the getter has no budget.
            return None

    try:
        candidate = getattr(port, name, None)
    except Exception:
        raise CatalogueTrustError(
            "Catalogue Trust adapter capability lookup failed"
        ) from None
    if candidate is not None and not callable(candidate):
        raise CatalogueTrustError(
            f"Catalogue Trust adapter capability {name} is invalid"
        )
    return candidate


def _capture_catalogue_trust_capabilities(port: Any) -> tuple[Any, ...]:
    """Capture adapter-owned descriptors once, only when a proof begins reading."""
    from .github_gitdata import (
        GitDataError,
        capture_gitdata_capabilities,
        capture_gitdata_local_readers,
    )

    try:
        network_backed, budgeted_reader, branch_head_reader = (
            capture_gitdata_capabilities(port)
        )
        # Local readers are compatibility fallbacks only. Do not resolve
        # their descriptors for a network-backed adapter: all network reads
        # must flow through the captured, invocation-budgeted reader.
        streaming_reader, exact_reader = capture_gitdata_local_readers(
            port,
            network_backed=network_backed,
            read_path_streaming=True,
        )
        tree_comparer = _capture_optional_catalogue_trust_capability(
            port,
            "compare_commit_tree_paths",
        )
        trusted_commit_verifier = _capture_optional_catalogue_trust_capability(
            port,
            "verify_trusted_memory_commit",
        )
    except GitDataError:
        raise CatalogueTrustError(
            "Catalogue trust adapter capabilities could not be captured safely"
        ) from None
    except Exception:
        raise CatalogueTrustError(
            "Catalogue trust adapter capabilities could not be captured safely"
        ) from None

    for name, value in (
        ("budgeted exact reader", budgeted_reader),
        ("budgeted branch-head reader", branch_head_reader),
        ("streaming reader", streaming_reader),
        ("exact reader", exact_reader),
        ("tree-delta reader", tree_comparer),
        ("trusted-commit verifier", trusted_commit_verifier),
    ):
        if value is not None and not callable(value):
            raise CatalogueTrustError(
                f"Catalogue trust {name} capability is invalid"
            )
    if network_backed and not callable(budgeted_reader):
        raise CatalogueTrustError(
            "network-backed Catalogue trust proofs require a captured budgeted exact reader"
        )

    return (
        port,
        network_backed,
        budgeted_reader,
        branch_head_reader,
        streaming_reader,
        exact_reader,
        tree_comparer,
        trusted_commit_verifier,
    )


@contextmanager
def _catalogue_trust_read_context(port: Any):
    """Lazily pin one adapter capability snapshot for a complete Catalogue proof."""
    current = _TRUST_READ_CAPABILITIES.get()
    if current is not None and current[0] is port:
        yield current
        return

    # Install only the port identity before entering the proof. Public proof
    # functions can validate commit/profile/subject arguments before their
    # first read. The first _current_catalogue_trust_capabilities() call then
    # opens and holds the shared GitData context through the end of the proof.
    state: dict[str, Any] = {
        "trust_snapshot": None,
        "gitdata_context": None,
    }
    token = _TRUST_READ_CAPABILITIES.set((port, state))
    try:
        yield None
    finally:
        try:
            gitdata_context = state["gitdata_context"]
            if gitdata_context is not None:
                gitdata_context.__exit__(*sys.exc_info())
        finally:
            _TRUST_READ_CAPABILITIES.reset(token)


def _current_catalogue_trust_capabilities(port: Any) -> tuple[Any, ...]:
    """Capture once at the first actual read and reuse through nested components."""
    current = _TRUST_READ_CAPABILITIES.get()
    if current is not None and current[0] is port:
        state = current[1] if len(current) > 1 else None
        if isinstance(state, dict) and "trust_snapshot" in state:
            snapshot = state["trust_snapshot"]
            if snapshot is not None:
                return snapshot

            from .github_gitdata import GitDataError, gitdata_capability_context

            gitdata_context = gitdata_capability_context(port)
            entered = False
            try:
                gitdata_context.__enter__()
                entered = True
                snapshot = _capture_catalogue_trust_capabilities(port)
            except Exception as exc:
                if entered:
                    gitdata_context.__exit__(type(exc), exc, exc.__traceback__)
                if isinstance(exc, CatalogueTrustError):
                    raise
                if isinstance(exc, GitDataError):
                    raise CatalogueTrustError(
                        "Catalogue trust adapter capabilities could not be captured safely"
                    ) from None
                raise CatalogueTrustError(
                    "Catalogue trust adapter capabilities could not be captured safely"
                ) from None
            state["gitdata_context"] = gitdata_context
            state["trust_snapshot"] = snapshot
            return snapshot

        # A legacy/direct snapshot tuple is retained as-is for compatibility.
        if len(current) > 1:
            return current

    with _catalogue_trust_read_context(port):
        return _current_catalogue_trust_capabilities(port)


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or not _SHA256_REF_RE.fullmatch(value):
        raise CatalogueTrustError(f"{label} must be a canonical sha256:<hex> digest")
    return value


def _require_git_sha(value: object, label: str) -> str:
    if type(value) is not str or not _GIT_SHA_RE.fullmatch(value):
        raise CatalogueTrustError(f"{label} must be a full lowercase Git SHA")
    return value


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _strict_json_value(raw: str, label: str) -> Any:
    if type(raw) is not str:
        raise CatalogueTrustError(f"{label} is not textual JSON")
    try:
        return json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        raise CatalogueTrustError(
            f"{label} is malformed or contains duplicate keys/non-finite values"
        ) from None


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if type(raw) is not bytes or not raw or len(raw) > MAX_ATTESTATION_BYTES:
        raise CatalogueTrustError(f"{label} is empty or outside its byte limit")
    try:
        decoded = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise CatalogueTrustError(
            f"{label} is not canonical, unique-key UTF-8 JSON"
        ) from None
    value = _strict_json_value(decoded, label)
    try:
        if type(value) is not dict or canonical_json_bytes(value) != raw:
            raise ValueError("non-canonical object")
    except (TypeError, ValueError, RecursionError):
        raise CatalogueTrustError(
            f"{label} is not canonical, unique-key UTF-8 JSON"
        ) from None
    return value


@dataclass(frozen=True, slots=True)
class ExactCatalogueSubject:
    """Identity of the exact current catalogue descriptor at one commit."""

    memory_commit_sha: str
    catalogue_current_sha256: str
    family_root_sha256: Mapping[str, str]
    current_bytes: bytes

    @classmethod
    def capture(cls, memory_commit_sha: str, current_bytes: bytes) -> "ExactCatalogueSubject":
        commit_sha = _require_git_sha(memory_commit_sha, "memory_commit_sha")
        current = _strict_json_object(current_bytes, "catalogue/current.json")
        indexes = current.get("catalogue_indexes")
        if type(indexes) is not dict or set(indexes) != set(CATALOGUE_FAMILIES):
            raise CatalogueTrustError("catalogue/current.json has an incomplete family-root set")

        roots: dict[str, str] = {}
        for family in CATALOGUE_FAMILIES:
            pointer = indexes.get(family)
            if type(pointer) is not dict or set(pointer) != {"count", "path", "sha256"}:
                raise CatalogueTrustError(f"catalogue pointer for {family} is malformed")
            digest = _require_sha256(pointer.get("sha256"), f"{family} root")
            count = pointer.get("count")
            if type(count) is not int or count < 0:
                raise CatalogueTrustError(f"catalogue pointer count for {family} is invalid")
            expected_path = (
                f"{CATALOGUE_ROOT_PATH_PREFIX}{family}/sha256/"
                f"{digest.split(':', 1)[1]}.json"
            )
            if pointer.get("path") != expected_path:
                raise CatalogueTrustError(f"catalogue pointer path for {family} is not canonical")
            roots[family] = digest

        return cls(
            memory_commit_sha=commit_sha,
            catalogue_current_sha256=content_digest(current_bytes),
            family_root_sha256=MappingProxyType(roots),
            current_bytes=bytes(current_bytes),
        )

    @property
    def subject_name(self) -> str:
        # The attestation workflow writes the exact bytes to this stable name.
        return "current.json"

    @property
    def subject_sha256(self) -> str:
        return self.catalogue_current_sha256.split(":", 1)[1]


def _validated_catalogue_subject(value: object) -> ExactCatalogueSubject:
    """Re-derive subject identity; frozen dataclasses are still caller-constructible."""
    if type(value) is not ExactCatalogueSubject:
        raise CatalogueTrustError("catalogue subject must be an exact captured subject")
    if type(value.current_bytes) is not bytes:
        raise CatalogueTrustError("catalogue subject bytes are not an immutable byte snapshot")
    if type(value.family_root_sha256) is not _MAPPING_PROXY_TYPE:
        raise CatalogueTrustError("catalogue subject roots are not an immutable captured mapping")
    try:
        supplied_roots: dict[str, str] = {}
        for key, digest in value.family_root_sha256.items():
            if type(key) is not str or type(digest) is not str:
                raise TypeError("catalogue subject root mapping contains non-plain values")
            supplied_roots[key] = digest
        captured = ExactCatalogueSubject.capture(
            value.memory_commit_sha,
            value.current_bytes,
        )
    except Exception:
        raise CatalogueTrustError("catalogue subject identity could not be re-derived") from None
    if (
        type(value.catalogue_current_sha256) is not str
        or value.catalogue_current_sha256 != captured.catalogue_current_sha256
        or supplied_roots != dict(captured.family_root_sha256)
    ):
        raise CatalogueTrustError("catalogue subject fields are not derived from its exact bytes")
    return captured


@dataclass(frozen=True, slots=True)
class TrustedSignerPolicy:
    """Pinned identity of the reusable workflow allowed to sign trust receipts."""

    repository: str
    repository_id: str
    repository_owner_id: str
    signer_workflow: str
    signer_digest: str
    predicate_type: str
    audit_profile_sha256: str

    def __post_init__(self) -> None:
        if type(self.repository) is not str or not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository
        ):
            raise CatalogueTrustError("trusted signer repository is invalid")
        if (
            type(self.repository_id) is not str
            or not re.fullmatch(r"[1-9][0-9]{0,19}", self.repository_id)
        ):
            raise CatalogueTrustError("trusted signer repository ID must be a positive decimal identifier")
        if (
            type(self.repository_owner_id) is not str
            or not re.fullmatch(r"[1-9][0-9]{0,19}", self.repository_owner_id)
        ):
            raise CatalogueTrustError("trusted signer repository-owner ID must be a positive decimal identifier")
        workflow_path, separator, workflow_ref = (
            self.signer_workflow.partition("@")
            if type(self.signer_workflow) is str
            else ("", "", "")
        )
        workflow_parts = workflow_path.split("/")
        if (
            not separator
            or workflow_ref != "refs/heads/main"
            or not workflow_path.startswith(self.repository + "/.github/workflows/")
            or any(part in {"", ".", ".."} for part in workflow_parts)
            or "@" in workflow_path
            or chr(92) in workflow_path
            or any(character.isspace() for character in workflow_path)
            or any(ord(character) < 33 or ord(character) == 127 for character in workflow_path)
            or not workflow_path.endswith((".yml", ".yaml"))
        ):
            raise CatalogueTrustError(
                "trusted signer workflow must pin an exact repository workflow path and refs/heads/main"
            )
        if type(self.signer_digest) is not str or not _GIT_SHA_RE.fullmatch(
            self.signer_digest
        ):
            raise CatalogueTrustError("trusted signer workflow digest must be a full Git SHA")
        if type(self.predicate_type) is not str or not self.predicate_type.startswith("https://"):
            raise CatalogueTrustError("trusted predicate type must use HTTPS")
        _require_sha256(self.audit_profile_sha256, "trusted audit profile digest")


@dataclass(frozen=True, slots=True)
class VerifiedArtifactAttestation:
    """Normalized output from a cryptographic artifact-attestation verifier.

    Instances must be produced by an AttestationVerifier implementation.
    The Python fields are not themselves a signature; production verification
    must use GitHub's attestation verifier and pin the reusable signer.
    """

    bundle_sha256: str
    subject_name: str
    subject_sha256: str
    predicate_type: str
    predicate: Mapping[str, Any]
    signer_repository: str
    signer_repository_id: str
    signer_repository_owner_id: str
    signer_workflow: str
    signer_digest: str
    signature_verified: bool
    transparency_verified: bool


class ArtifactAttestationVerifier(Protocol):
    def verify(
        self,
        bundle: bytes | None,
        *,
        subject_bytes: bytes,
        policy: TrustedSignerPolicy,
    ) -> VerifiedArtifactAttestation:
        """Verify signature, transparency, subject and signer identity."""
        ...


def _run_bounded_attestation_verifier(
    command: list[str],
    *,
    popen_factory: Any,
    environment: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run gh while retaining at most the configured stdout bytes in memory."""
    try:
        process_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "bufsize": 0,
        }
        if environment is not None:
            process_kwargs["env"] = dict(environment)
        process = popen_factory(command, **process_kwargs)
    except OSError:
        raise CatalogueTrustError("GitHub attestation verifier is unavailable") from None

    stream = getattr(process, "stdout", None)
    if stream is None:
        try:
            process.kill()
            process.wait()
        except Exception:
            pass
        raise CatalogueTrustError("GitHub attestation verifier stdout pipe is unavailable")

    output = bytearray()
    output_exceeded = threading.Event()
    read_errors: list[BaseException] = []

    def drain_stdout() -> None:
        try:
            while True:
                remaining_with_probe = MAX_VERIFICATION_OUTPUT_BYTES + 1 - len(output)
                if remaining_with_probe <= 0:
                    output_exceeded.set()
                    process.kill()
                    return
                chunk = stream.read(min(64 * 1024, remaining_with_probe))
                if not chunk:
                    return
                if type(chunk) is not bytes:
                    raise TypeError("verifier stdout pipe did not return bytes")
                if len(chunk) > MAX_VERIFICATION_OUTPUT_BYTES - len(output):
                    output_exceeded.set()
                    process.kill()
                    return
                output.extend(chunk)
        except Exception as exc:
            read_errors.append(exc)
            try:
                process.kill()
            except Exception:
                pass

    reader = threading.Thread(
        target=drain_stdout,
        name="sfra-attestation-stdout",
        daemon=True,
    )
    reader.start()

    def finish_reader() -> bool:
        reader.join(timeout=5)
        if reader.is_alive():
            try:
                stream.close()
            except Exception:
                pass
            reader.join(timeout=1)
        return reader.is_alive()

    try:
        returncode = process.wait(timeout=ATTESTATION_VERIFY_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait()
        except Exception:
            pass
        finish_reader()
        raise CatalogueTrustError("GitHub attestation verifier timed out") from None
    except OSError:
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait()
        except Exception:
            pass
        finish_reader()
        raise CatalogueTrustError("GitHub attestation verifier execution failed") from None

    if finish_reader():
        raise CatalogueTrustError(
            "GitHub attestation verifier stdout pipe did not close after process exit"
        )
    try:
        stream.close()
    except Exception:
        pass
    if output_exceeded.is_set():
        raise CatalogueTrustError(
            "GitHub attestation verifier output exceeds its streaming byte limit"
        )
    if read_errors:
        raise CatalogueTrustError("GitHub attestation verifier stdout could not be read safely")
    try:
        stdout = bytes(output).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise CatalogueTrustError("GitHub attestation verifier output is not valid UTF-8") from None
    return returncode, stdout


class GhAttestationVerifier:
    """Verify an exact subject using either an offline bundle or GitHub's API.

    Online mode omits the bundle flag so GitHub CLI resolves the attestation
    against the repository's current identity. Offline verification remains
    available for reproducible review, but cannot detect repository renames.
    Both paths pin repository, predicate type, signer workflow and digest;
    this module additionally checks numeric repository IDs and the predicate.
    """

    def __init__(
        self,
        *,
        popen_factory=subprocess.Popen,
        token: str | None = None,
    ) -> None:
        if token is not None and (type(token) is not str or not token.strip()):
            raise ValueError("attestation verifier token must be a non-empty string")
        self._popen_factory = popen_factory
        self._token = token

    def verify(
        self,
        bundle: bytes | None,
        *,
        subject_bytes: bytes,
        policy: TrustedSignerPolicy,
    ) -> VerifiedArtifactAttestation:
        if bundle is None and self._token is None:
            raise CatalogueTrustError(
                "online attestation verification requires an explicit GitHub token"
            )
        if bundle is not None and (
            type(bundle) is not bytes or not bundle or len(bundle) > MAX_ATTESTATION_BYTES
        ):
            raise CatalogueTrustError("attestation bundle is empty or exceeds its byte limit")
        if (
            type(subject_bytes) is not bytes
            or not subject_bytes
            or len(subject_bytes) > MAX_ATTESTATION_BYTES
        ):
            raise CatalogueTrustError(
                "attestation subject is empty or exceeds its byte limit"
            )
        _strict_json_object(subject_bytes, "attestation subject")

        with TemporaryDirectory(prefix="sfra-catalogue-attestation-") as directory:
            subject_path = Path(directory) / "current.json"
            subject_path.write_bytes(subject_bytes)
            command = [
                "gh",
                "attestation",
                "verify",
                str(subject_path),
                "--repo",
                policy.repository,
                "--predicate-type",
                policy.predicate_type,
                "--signer-workflow",
                policy.signer_workflow,
                "--signer-digest",
                policy.signer_digest,
                "--deny-self-hosted-runners",
            ]
            if bundle is None:
                # Online lookup binds the attestation to the repository's
                # current numeric identity, not only the name in an offline
                # certificate. Keep API and bundle fetch work tightly bounded.
                command.extend(["--limit", str(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS)])
            else:
                bundle_path = Path(directory) / "attestation.jsonl"
                bundle_path.write_bytes(bundle)
                command.extend(["--bundle", str(bundle_path)])
            command.extend(["--format", "json"])
            environment = None
            if bundle is None:
                environment = os.environ.copy()
                environment["GH_TOKEN"] = self._token
            returncode, stdout = _run_bounded_attestation_verifier(
                command,
                popen_factory=self._popen_factory,
                environment=environment,
            )
            if returncode != 0:
                raise CatalogueTrustError(
                    "GitHub attestation signature or signer verification failed"
                )
            results = _strict_json_value(
                stdout,
                "GitHub attestation verifier output",
            )
            if type(results) is not list or len(results) > MAX_VERIFICATION_RESULTS:
                raise CatalogueTrustError(
                    "GitHub attestation verifier returned an unexpected or oversized result list"
                )
            if (
                bundle is None
                and len(results) >= MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS
            ):
                raise CatalogueTrustError(
                    "GitHub attestation lookup reached its bounded result ceiling; exact uniqueness cannot be established"
                )

            matches: list[VerifiedArtifactAttestation] = []
            for item in results:
                if type(item) is not dict:
                    continue
                verification = item.get("verificationResult")
                if type(verification) is not dict:
                    continue
                statement = verification.get("statement")
                signature = verification.get("signature")
                if type(statement) is not dict or type(signature) is not dict:
                    continue
                subjects = statement.get("subject")
                if type(subjects) is not list or len(subjects) != 1:
                    continue
                subject = subjects[0]
                if type(subject) is not dict:
                    continue
                digest = subject.get("digest")
                if type(digest) is not dict or type(digest.get("sha256")) is not str:
                    continue
                certificate = signature.get("certificate")
                timestamps = verification.get("verifiedTimestamps")
                if type(certificate) is not dict or type(timestamps) is not list or not timestamps:
                    continue
                if any(type(timestamp) is not dict for timestamp in timestamps):
                    continue
                repository_id = certificate.get("sourceRepositoryIdentifier")
                repository_owner_id = certificate.get("sourceRepositoryOwnerIdentifier")
                signer_san = certificate.get("subjectAlternativeName")
                expected_signer_san = f"https://github.com/{policy.signer_workflow}"
                if type(signer_san) is not str or signer_san != expected_signer_san:
                    continue
                if (
                    type(repository_id) is not str
                    or repository_id != policy.repository_id
                    or type(repository_owner_id) is not str
                    or repository_owner_id != policy.repository_owner_id
                ):
                    continue
                predicate = statement.get("predicate")
                if type(predicate) is not dict:
                    continue
                if bundle is None:
                    attestation_bundle = item.get("attestation")
                    if type(attestation_bundle) is not dict:
                        continue
                    try:
                        verified_bundle_sha256 = content_digest(
                            canonical_json_bytes(attestation_bundle)
                        )
                    except (TypeError, ValueError, RecursionError):
                        continue
                else:
                    verified_bundle_sha256 = content_digest(bundle)
                matches.append(
                    VerifiedArtifactAttestation(
                        bundle_sha256=verified_bundle_sha256,
                        subject_name=subject.get("name"),
                        subject_sha256=digest["sha256"],
                        predicate_type=statement.get("predicateType"),
                        predicate=predicate,
                        signer_repository=policy.repository,
                        signer_repository_id=repository_id,
                        signer_repository_owner_id=repository_owner_id,
                        signer_workflow=policy.signer_workflow,
                        signer_digest=policy.signer_digest,
                        signature_verified=True,
                        transparency_verified=True,
                    )
                )

            if len(matches) != 1:
                raise CatalogueTrustError(
                    "GitHub attestation verifier did not return one unambiguous exact subject"
                )
            return matches[0]


def _thaw_verified_json_value(value: Any) -> Any:
    """Detach immutable verified JSON into fresh builtin dictionaries/lists."""
    if type(value) in (dict, _MAPPING_PROXY_TYPE):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise CatalogueTrustError("verified predicate contains a non-string key")
            result[key] = _thaw_verified_json_value(item)
        return result
    if type(value) in (list, tuple):
        return [_thaw_verified_json_value(item) for item in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise CatalogueTrustError("verified predicate contains a non-JSON value")


def _freeze_verified_json_value(value: Any) -> Any:
    """Recursively freeze one detached JSON tree before exposing it as trusted."""
    if type(value) is dict:
        return MappingProxyType({
            key: _freeze_verified_json_value(item)
            for key, item in value.items()
        })
    if type(value) is list:
        return tuple(_freeze_verified_json_value(item) for item in value)
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise CatalogueTrustError("verified predicate snapshot contains a non-JSON value")


@dataclass(frozen=True, slots=True)
class VerifiedCatalogueRootAttestation:
    subject: ExactCatalogueSubject
    predicate: Mapping[str, Any]
    bundle_sha256: str
    bootstrap_bundle_sha256: str
    _verification_seal: object | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        # A MappingProxyType only freezes its outer mapping. Detach first, then
        # freeze every nested object so verifier-owned aliases cannot mutate a
        # predicate after signature validation and before Store admission.
        try:
            detached = _thaw_verified_json_value(self.predicate)
            if type(detached) is not dict:
                raise CatalogueTrustError("verified predicate must be a JSON object")
            encoded = canonical_json_bytes(detached)
            normalized = _strict_json_value(
                encoded.decode("utf-8", errors="strict"),
                "verified Catalogue predicate snapshot",
            )
            if type(normalized) is not dict:
                raise CatalogueTrustError("verified predicate snapshot must be a JSON object")
            frozen = _freeze_verified_json_value(normalized)
        except CatalogueTrustError:
            raise
        except Exception:
            raise CatalogueTrustError(
                "verified Catalogue predicate could not be detached and frozen"
            ) from None
        object.__setattr__(self, "predicate", frozen)


def validate_verified_catalogue_root_attestation(
    value: object,
    expected_subject: ExactCatalogueSubject,
) -> bool:
    """Rebind a verifier result to the Store's exact commit/current-root bytes.

    Cryptographic verification and signer-policy validation happen in
    `verify_catalogue_root_attestation()`. This boundary check prevents a
    caller from returning a well-typed result for a different commit/root or
    constructing a mutable/custom predicate that changes after verification.
    """
    if (
        type(value) is not VerifiedCatalogueRootAttestation
        or value._verification_seal is not _VERIFIED_ROOT_ATTESTATION_SEAL
    ):
        return False
    try:
        expected = _validated_catalogue_subject(expected_subject)
        observed = _validated_catalogue_subject(value.subject)
    except CatalogueTrustError:
        return False
    if (
        observed.memory_commit_sha != expected.memory_commit_sha
        or observed.catalogue_current_sha256 != expected.catalogue_current_sha256
        or observed.current_bytes != expected.current_bytes
        or dict(observed.family_root_sha256) != dict(expected.family_root_sha256)
    ):
        return False
    if type(value.predicate) is not _MAPPING_PROXY_TYPE:
        return False
    if (
        type(value.bundle_sha256) is not str
        or not _SHA256_REF_RE.fullmatch(value.bundle_sha256)
        or type(value.bootstrap_bundle_sha256) is not str
        or not _SHA256_REF_RE.fullmatch(value.bootstrap_bundle_sha256)
    ):
        return False
    try:
        predicate = _thaw_verified_json_value(value.predicate)
    except CatalogueTrustError:
        return False
    if type(predicate) is not dict or any(type(key) is not str for key in predicate):
        return False
    family_roots = predicate.get("catalogue_family_root_sha256")
    if type(family_roots) is not dict:
        return False
    if any(type(key) is not str or type(digest) is not str for key, digest in family_roots.items()):
        return False
    attestation_kind = predicate.get("attestation_kind")
    memory_commit_sha = predicate.get("memory_commit_sha")
    catalogue_current_sha256 = predicate.get("catalogue_current_sha256")
    if (
        type(predicate.get("format")) is not str
        or predicate.get("format") != PREDICATE_FORMAT
        or type(predicate.get("schema_version")) is not int
        or predicate.get("schema_version") != 1
        or type(predicate.get("auditor_protocol_version")) is not str
        or predicate.get("auditor_protocol_version") != AUDITOR_PROTOCOL_VERSION
        or type(attestation_kind) is not str
        or attestation_kind not in {"bootstrap", "path_copy"}
        or type(memory_commit_sha) is not str
        or memory_commit_sha != expected.memory_commit_sha
        or type(catalogue_current_sha256) is not str
        or catalogue_current_sha256 != expected.catalogue_current_sha256
        or family_roots != dict(expected.family_root_sha256)
    ):
        return False

    # The outer MappingProxyType is not enough on its own: the signed
    # predicate contains nested dictionaries. Require the exact key schema and
    # rebind the bootstrap receipt field to the verifier result so a port
    # cannot return two individually well-formed but mutually inconsistent
    # bundle digests.
    expected_keys = _BOOTSTRAP_KEYS if attestation_kind == "bootstrap" else _SUCCESSOR_KEYS
    if set(predicate) != expected_keys:
        return False
    for field in (
        "audit_profile_sha256",
        "audit_report_sha256",
        "audit_snapshot_sha256",
        "historical_index_audit_sha256",
    ):
        if type(predicate.get(field)) is not str or not _SHA256_REF_RE.fullmatch(predicate[field]):
            return False

    if attestation_kind == "bootstrap":
        if value.bootstrap_bundle_sha256 != value.bundle_sha256:
            return False
    else:
        parent_commit = predicate.get("parent_memory_commit_sha")
        parent_bundle = predicate.get("parent_attestation_bundle_sha256")
        bootstrap_bundle = predicate.get("bootstrap_attestation_bundle_sha256")
        proof_digest = predicate.get("path_copy_proof_sha256")
        path_copy_family = predicate.get("path_copy_family")
        inserted_digest = predicate.get("path_copy_inserted_digest")
        if (
            type(parent_commit) is not str
            or _GIT_SHA_RE.fullmatch(parent_commit) is None
            or parent_commit == expected.memory_commit_sha
            or type(parent_bundle) is not str
            or _SHA256_REF_RE.fullmatch(parent_bundle) is None
            or type(bootstrap_bundle) is not str
            or _SHA256_REF_RE.fullmatch(bootstrap_bundle) is None
            or bootstrap_bundle != value.bootstrap_bundle_sha256
            or type(proof_digest) is not str
            or _SHA256_REF_RE.fullmatch(proof_digest) is None
            or type(path_copy_family) is not str
            or path_copy_family not in CATALOGUE_FAMILIES
            or type(inserted_digest) is not str
            or _SHA256_REF_RE.fullmatch(inserted_digest) is None
        ):
            return False
    return True


def _historical_audit_payload(result: Any) -> dict[str, Any]:
    """Accept only the immutable result type emitted by the Historical Auditor."""
    from .historical_index_audit import (
        HistoricalIndexAuditResult,
        MAX_HISTORICAL_INDEX_AUDIT_API_GETS,
        MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS,
    )

    if type(result) is not HistoricalIndexAuditResult:
        raise CatalogueTrustError(
            "historical index audit result must be the exact Auditor result type"
        )

    integer_fields = (
        "root_descriptor_count",
        "catalogue_root_descriptor_count",
        "event_ledger_root_descriptor_count",
        "facet_lineage_root_descriptor_count",
        "node_file_count",
        "reachable_node_count",
        "orphan_node_count",
        "node_total_bytes",
        "tree_get_attempts",
        "api_get_attempts",
    )
    values: dict[str, Any] = {"commit_sha": result.commit_sha}
    for field in integer_fields:
        value = getattr(result, field)
        if type(value) is not int or value < 0:
            raise CatalogueTrustError(f"historical index audit result has an invalid {field}")
        values[field] = value

    if type(result.commit_sha) is not str or _GIT_SHA_RE.fullmatch(result.commit_sha) is None:
        raise CatalogueTrustError("historical index audit result commit SHA is invalid")
    if (
        values["root_descriptor_count"]
        != values["catalogue_root_descriptor_count"]
        + values["event_ledger_root_descriptor_count"]
        + values["facet_lineage_root_descriptor_count"]
        or values["catalogue_root_descriptor_count"] < len(CATALOGUE_FAMILIES)
        or values["root_descriptor_count"] > 1_000_000
        or values["node_total_bytes"] > 16 * 1024 * 1024 * 1024
        or values["node_file_count"] > 5_000_000
        or values["reachable_node_count"] > 10_000_000
        or values["tree_get_attempts"] > MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS
        or values["api_get_attempts"] > MAX_HISTORICAL_INDEX_AUDIT_API_GETS
        or values["api_get_attempts"] < values["tree_get_attempts"]
        or values["node_file_count"] != values["reachable_node_count"]
        or values["orphan_node_count"] != 0
    ):
        raise CatalogueTrustError(
            "historical index audit result counters exceed their consistency or resource bounds"
        )

    namespace_counts = result.namespace_node_counts
    expected_namespaces = ("catalogue", "event_ledger", "facet_lineage")
    if type(namespace_counts) is not tuple or len(namespace_counts) != len(expected_namespaces):
        raise CatalogueTrustError("historical index audit namespace counts are malformed")
    normalized_namespace_counts: list[list[Any]] = []
    observed_names: list[str] = []
    for entry in namespace_counts:
        if (
            type(entry) is not tuple
            or len(entry) != 2
            or type(entry[0]) is not str
            or type(entry[1]) is not int
            or entry[1] < 0
        ):
            raise CatalogueTrustError("historical index audit namespace counts are malformed")
        observed_names.append(entry[0])
        normalized_namespace_counts.append([entry[0], entry[1]])
    if tuple(observed_names) != expected_namespaces or sum(entry[1] for entry in namespace_counts) != values["node_file_count"]:
        raise CatalogueTrustError(
            "historical index audit namespace totals do not reconcile with the node inventory"
        )
    values["namespace_node_counts"] = normalized_namespace_counts
    return values


def build_bootstrap_predicate(
    subject: ExactCatalogueSubject,
    *,
    expected_repository: str,
    audit_profile: Any,
    audit_report: Mapping[str, Any],
    historical_index_result: Any,
) -> dict[str, Any]:
    """Build a bootstrap predicate only after complete exact-commit audits.

    This builder accepts the report and Historical Index Auditor result, not a
    caller-provided success flag. A partial report, wrong commit/root binding,
    audit exception, missing phase or orphan node prevents predicate creation.
    """
    from .audit_contract import (
        AuditProfile,
        serialize_audit_report,
    )

    subject = _validated_catalogue_subject(subject)
    if type(expected_repository) is not str or _REPOSITORY_RE.fullmatch(expected_repository) is None:
        raise CatalogueTrustError("bootstrap expected repository must be an owner/name pair")
    if type(audit_profile) is not AuditProfile:
        raise CatalogueTrustError(
            "bootstrap audit profile must be the exact AuditProfile type"
        )
    try:
        # Serialize once through Audit Contract's bounded detached snapshot,
        # then make every authorization decision from that exact byte string.
        # Reading the original caller Mapping again (especially its .get())
        # could return a different phase envelope than the report digest below.
        report_bytes = serialize_audit_report(audit_report)
        report_snapshot = json.loads(report_bytes.decode("utf-8", errors="strict"))
        if type(report_snapshot) is not dict:
            raise ValueError("audit report snapshot is not an object")
    except Exception:
        raise CatalogueTrustError("bootstrap audit report is invalid or incomplete") from None

    if audit_profile.sha256 != report_snapshot.get("audit_profile_sha256"):
        raise CatalogueTrustError("bootstrap audit profile digest does not match the report")
    if type(audit_profile.required_phases) is not tuple:
        raise CatalogueTrustError("bootstrap audit profile has an invalid phase list")
    required_phases = list(audit_profile.required_phases)
    if any(phase not in required_phases for phase in TRUST_REQUIRED_AUDIT_PHASES):
        raise CatalogueTrustError("bootstrap audit profile omits a trust-required full-scan phase")
    coverage = report_snapshot.get("phase_coverage")
    if (
        type(coverage) is not dict
        or coverage.get("required") != required_phases
        or coverage.get("completed") != required_phases
        or coverage.get("incomplete") != []
        or report_snapshot.get("completion_status") != "complete"
    ):
        raise CatalogueTrustError("bootstrap audit did not complete every required phase")

    snapshot = report_snapshot.get("snapshot")
    if type(snapshot) is not dict or (
        snapshot.get("repository") != expected_repository
        or snapshot.get("memory_commit_sha") != subject.memory_commit_sha
        or snapshot.get("catalogue_descriptor_sha256") != subject.catalogue_current_sha256
        or snapshot.get("catalogue_family_root_sha256") != dict(subject.family_root_sha256)
    ):
        raise CatalogueTrustError("bootstrap audit report is not bound to the exact catalogue subject")

    event_head_sha256 = snapshot.get("event_head_sha256")
    event_root_sha256 = snapshot.get("event_root_sha256")
    if (
        type(event_head_sha256) is not str
        or _SHA256_REF_RE.fullmatch(event_head_sha256) is None
        or type(event_root_sha256) is not str
        or _SHA256_REF_RE.fullmatch(event_root_sha256) is None
    ):
        raise CatalogueTrustError(
            "bootstrap audit report does not bind exact EventLedger HEAD and root digests"
        )
    lineage_head_sha256 = snapshot.get("facet_assignment_lineage_head_sha256")
    if lineage_head_sha256 is not None and (
        type(lineage_head_sha256) is not str
        or _SHA256_REF_RE.fullmatch(lineage_head_sha256) is None
    ):
        raise CatalogueTrustError("bootstrap audit report lineage HEAD digest is malformed")
    lineage_root_sha256 = snapshot.get("facet_assignment_lineage_root_sha256")
    required_lineage_roots = {
        "assignment_event_sequence",
        "assignment_id",
        "reviewed_successor",
        "cardinality_group",
    }
    if (
        type(lineage_root_sha256) is not dict
        or set(lineage_root_sha256) != required_lineage_roots
        or any(
            value is not None
            and (type(value) is not str or _SHA256_REF_RE.fullmatch(value) is None)
            for value in lineage_root_sha256.values()
        )
        or ((lineage_head_sha256 is None) != all(
            value is None for value in lineage_root_sha256.values()
        ))
    ):
        raise CatalogueTrustError(
            "bootstrap audit report lineage HEAD and root digests are not consistently bound"
        )

    historical = _historical_audit_payload(historical_index_result)
    if (
        historical["commit_sha"] != subject.memory_commit_sha
        or type(historical["root_descriptor_count"]) is not int
        or historical["root_descriptor_count"] < len(CATALOGUE_FAMILIES)
        or type(historical["catalogue_root_descriptor_count"]) is not int
        or historical["catalogue_root_descriptor_count"] < len(CATALOGUE_FAMILIES)
        or type(historical["node_file_count"]) is not int
        or type(historical["reachable_node_count"]) is not int
        or historical["node_file_count"] != historical["reachable_node_count"]
        or type(historical["orphan_node_count"]) is not int
        or historical["orphan_node_count"] != 0
    ):
        raise CatalogueTrustError("historical index audit is incomplete or found orphan nodes")

    return {
        "format": PREDICATE_FORMAT,
        "schema_version": 1,
        "attestation_kind": "bootstrap",
        "auditor_protocol_version": AUDITOR_PROTOCOL_VERSION,
        "repository": expected_repository,
        "memory_commit_sha": subject.memory_commit_sha,
        "catalogue_current_sha256": subject.catalogue_current_sha256,
        "catalogue_family_root_sha256": dict(subject.family_root_sha256),
        "event_head_sha256": event_head_sha256,
        "event_root_sha256": event_root_sha256,
        "facet_assignment_lineage_head_sha256": lineage_head_sha256,
        "facet_assignment_lineage_root_sha256": dict(lineage_root_sha256),
        "audit_profile_sha256": audit_profile.sha256,
        "audit_report_sha256": content_digest(report_bytes),
        "audit_snapshot_sha256": content_digest(canonical_json_bytes(snapshot)),
        "completed_phases": required_phases,
        "required_phases": required_phases,
        "historical_index_audit_sha256": content_digest(canonical_json_bytes(historical)),
        "historical_index_counts": {
            "root_descriptor_count": historical["root_descriptor_count"],
            "catalogue_root_descriptor_count": historical["catalogue_root_descriptor_count"],
            "event_ledger_root_descriptor_count": historical["event_ledger_root_descriptor_count"],
            "facet_lineage_root_descriptor_count": historical["facet_lineage_root_descriptor_count"],
            "node_file_count": historical["node_file_count"],
            "reachable_node_count": historical["reachable_node_count"],
            "orphan_node_count": historical["orphan_node_count"],
            "node_total_bytes": historical["node_total_bytes"],
            "tree_get_attempts": historical["tree_get_attempts"],
            "api_get_attempts": historical["api_get_attempts"],
        },
    }


_BOOTSTRAP_KEYS = frozenset({
    "format",
    "schema_version",
    "attestation_kind",
    "auditor_protocol_version",
    "repository",
    "memory_commit_sha",
    "catalogue_current_sha256",
    "catalogue_family_root_sha256",
    "event_head_sha256",
    "event_root_sha256",
    "facet_assignment_lineage_head_sha256",
    "facet_assignment_lineage_root_sha256",
    "audit_profile_sha256",
    "audit_report_sha256",
    "audit_snapshot_sha256",
    "completed_phases",
    "required_phases",
    "historical_index_audit_sha256",
    "historical_index_counts",
})
_SUCCESSOR_KEYS = _BOOTSTRAP_KEYS | frozenset({
    "parent_memory_commit_sha",
    "parent_attestation_bundle_sha256",
    "bootstrap_attestation_bundle_sha256",
    "path_copy_proof_sha256",
    "path_copy_family",
    "path_copy_inserted_digest",
    "event_ledger_transition_sha256",
})


def _validate_predicate(
    predicate: Mapping[str, Any],
    subject: ExactCatalogueSubject,
    policy: TrustedSignerPolicy,
) -> str:
    if type(predicate) is not dict:
        raise CatalogueTrustError("attestation predicate must be a canonical JSON object")
    kind = predicate.get("attestation_kind")
    expected_keys = _BOOTSTRAP_KEYS if kind == "bootstrap" else (
        _SUCCESSOR_KEYS if kind == "path_copy" else frozenset()
    )
    if not expected_keys or set(predicate) != expected_keys:
        raise CatalogueTrustError("attestation predicate format or field set is unsupported")
    if (
        predicate.get("format") != PREDICATE_FORMAT
        or type(predicate.get("schema_version")) is not int
        or predicate.get("schema_version") != 1
        or predicate.get("auditor_protocol_version") != AUDITOR_PROTOCOL_VERSION
        or type(predicate.get("repository")) is not str
        or predicate.get("repository") != policy.repository
        or predicate.get("memory_commit_sha") != subject.memory_commit_sha
        or predicate.get("catalogue_current_sha256") != subject.catalogue_current_sha256
        or predicate.get("catalogue_family_root_sha256") != dict(subject.family_root_sha256)
        or predicate.get("audit_profile_sha256") != policy.audit_profile_sha256
    ):
        raise CatalogueTrustError("attestation predicate does not bind the exact commit/root/profile")

    _require_sha256(predicate.get("audit_report_sha256"), "audit report digest")
    _require_sha256(predicate.get("audit_snapshot_sha256"), "audit snapshot digest")
    _require_sha256(predicate.get("event_head_sha256"), "audit EventLedger HEAD digest")
    _require_sha256(predicate.get("event_root_sha256"), "audit EventLedger root digest")
    lineage_head_sha256 = predicate.get("facet_assignment_lineage_head_sha256")
    if lineage_head_sha256 is not None:
        _require_sha256(lineage_head_sha256, "audit facet-assignment lineage HEAD digest")
    lineage_root_sha256 = predicate.get("facet_assignment_lineage_root_sha256")
    expected_lineage_roots = {
        "assignment_event_sequence",
        "assignment_id",
        "reviewed_successor",
        "cardinality_group",
    }
    if (
        type(lineage_root_sha256) is not dict
        or set(lineage_root_sha256) != expected_lineage_roots
    ):
        raise CatalogueTrustError("attestation predicate lineage root map is malformed")
    for root_name, root_digest in lineage_root_sha256.items():
        if root_digest is not None:
            _require_sha256(
                root_digest,
                f"attestation predicate lineage {root_name} root digest",
            )
    if (lineage_head_sha256 is None) != all(
        root_digest is None for root_digest in lineage_root_sha256.values()
    ):
        raise CatalogueTrustError(
            "attestation predicate lineage HEAD and roots are not consistently pinned"
        )
    _require_sha256(
        predicate.get("historical_index_audit_sha256"),
        "historical index audit digest",
    )
    required = predicate.get("required_phases")
    completed = predicate.get("completed_phases")
    if (
        type(required) is not list
        or not required
        or len(required) > len(SUPPORTED_AUDIT_PHASES)
        or any(type(item) is not str for item in required)
        or len(set(required)) != len(required)
        or any(phase not in SUPPORTED_AUDIT_PHASES for phase in required)
        or type(completed) is not list
        or completed != required
        or any(phase not in required for phase in TRUST_REQUIRED_AUDIT_PHASES)
    ):
        raise CatalogueTrustError("attestation predicate does not prove complete phase coverage")
    counts = predicate.get("historical_index_counts")
    if type(counts) is not dict or set(counts) != {
        "root_descriptor_count",
        "catalogue_root_descriptor_count",
        "event_ledger_root_descriptor_count",
        "facet_lineage_root_descriptor_count",
        "node_file_count",
        "reachable_node_count",
        "orphan_node_count",
        "node_total_bytes",
        "tree_get_attempts",
        "api_get_attempts",
    }:
        raise CatalogueTrustError("attestation predicate historical-index counters are malformed")
    if (
        any(type(value) is not int or value < 0 for value in counts.values())
        or counts["root_descriptor_count"] < len(CATALOGUE_FAMILIES)
        or counts["catalogue_root_descriptor_count"] < len(CATALOGUE_FAMILIES)
        or counts["node_file_count"] != counts["reachable_node_count"]
        or counts["orphan_node_count"] != 0
    ):
        raise CatalogueTrustError("attestation predicate is incomplete or reports orphan nodes")

    if kind == "path_copy":
        _require_git_sha(predicate.get("parent_memory_commit_sha"), "parent memory commit")
        _require_sha256(
            predicate.get("parent_attestation_bundle_sha256"),
            "parent attestation bundle digest",
        )
        _require_sha256(
            predicate.get("bootstrap_attestation_bundle_sha256"),
            "bootstrap attestation bundle digest",
        )
        _require_sha256(predicate.get("path_copy_proof_sha256"), "path-copy proof digest")
        family = predicate.get("path_copy_family")
        if type(family) is not str or family not in CATALOGUE_FAMILIES:
            raise CatalogueTrustError("path-copy predicate family is invalid")
        _require_sha256(predicate.get("path_copy_inserted_digest"), "path-copy inserted digest")
        _require_sha256(
            predicate.get("event_ledger_transition_sha256"),
            "successor EventLedger/Lineage transition digest",
        )
    return kind


def verify_catalogue_root_attestation(
    bundle: bytes | None,
    subject: ExactCatalogueSubject,
    *,
    policy: TrustedSignerPolicy,
    verifier: ArtifactAttestationVerifier,
) -> VerifiedCatalogueRootAttestation:
    """Verify cryptographic signer identity and all user-controlled predicate fields."""
    if bundle is not None and (
        type(bundle) is not bytes or not bundle or len(bundle) > MAX_ATTESTATION_BYTES
    ):
        raise CatalogueTrustError("attestation bundle is missing or exceeds its byte limit")
    subject = _validated_catalogue_subject(subject)
    try:
        verified = verifier.verify(
            bundle,
            subject_bytes=subject.current_bytes,
            policy=policy,
        )
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError("exact-root attestation cryptographic verification failed") from None
    if type(verified) is not VerifiedArtifactAttestation:
        raise CatalogueTrustError("attestation verifier returned an untrusted result type")
    if (
        verified.signature_verified is not True
        or verified.transparency_verified is not True
        or verified.signer_repository != policy.repository
        or verified.signer_repository_id != policy.repository_id
        or verified.signer_repository_owner_id != policy.repository_owner_id
        or verified.signer_workflow != policy.signer_workflow
        or verified.signer_digest != policy.signer_digest
        or verified.predicate_type != policy.predicate_type
        or verified.subject_name != subject.subject_name
        or verified.subject_sha256 != subject.subject_sha256
        or (
            bundle is not None
            and verified.bundle_sha256 != content_digest(bundle)
        )
        or type(verified.bundle_sha256) is not str
        or _SHA256_REF_RE.fullmatch(verified.bundle_sha256) is None
    ):
        raise CatalogueTrustError("attestation signature, signer, transparency or subject identity is invalid")

    # Capture one detached canonical predicate snapshot before validation.
    # A verifier may retain references to nested dictionaries/lists; validate
    # and expose the same immutable snapshot, not two observations of mutable data.
    try:
        predicate_snapshot = _thaw_verified_json_value(verified.predicate)
        if type(predicate_snapshot) is not dict:
            raise CatalogueTrustError("attestation predicate must be a JSON object")
        predicate_bytes = canonical_json_bytes(predicate_snapshot)
        if len(predicate_bytes) > MAX_ATTESTATION_BYTES:
            raise CatalogueTrustError("attestation predicate exceeds its byte limit")
        predicate_snapshot = _strict_json_value(
            predicate_bytes.decode("utf-8", errors="strict"),
            "verified signer predicate",
        )
        if type(predicate_snapshot) is not dict:
            raise CatalogueTrustError("attestation predicate must be a JSON object")
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError(
            "attestation predicate could not be detached from verifier-owned data"
        ) from None

    kind = _validate_predicate(predicate_snapshot, subject, policy)
    bootstrap_digest = (
        verified.bundle_sha256
        if kind == "bootstrap"
        else predicate_snapshot["bootstrap_attestation_bundle_sha256"]
    )
    return VerifiedCatalogueRootAttestation(
        subject=subject,
        predicate=predicate_snapshot,
        bundle_sha256=verified.bundle_sha256,
        bootstrap_bundle_sha256=bootstrap_digest,
        _verification_seal=_VERIFIED_ROOT_ATTESTATION_SEAL,
    )



@dataclass(frozen=True, slots=True)
class CataloguePathCopyProof:
    family: str
    parent_commit_sha: str
    child_commit_sha: str
    inserted_digest: str
    old_root_sha256: str
    new_root_sha256: str
    old_ordered_node_sha256: str
    new_ordered_node_sha256: str
    old_membership_node_sha256: str
    new_membership_node_sha256: str
    old_record_count: int
    new_record_count: int
    node_reads: int
    unchanged_sibling_refs: int
    added_node_paths: tuple[str, ...]
    proof_sha256: str


def _validate_catalogue_transition_budgets(
    port: Any,
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> tuple[bool, Any]:
    """Require one captured network/read snapshot and an exact linked GET pair."""
    from .github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget

    # Validate caller-owned budget objects before consulting adapter getters.
    # An invalid subclass or forged parent chain must fail at the trust boundary
    # without allowing an adapter capability hook to mask the reason.
    if tree_get_budget is not None or request_budget is not None:
        if type(request_budget) is not GitHubGetRequestBudget:
            raise CatalogueTrustError(
                "API budget must be an exact GitHubGetRequestBudget"
            )
        if type(tree_get_budget) is not GitTreeRequestBudget:
            raise CatalogueTrustError(
                "Tree budget must be an exact GitTreeRequestBudget"
            )
        try:
            from .github_gitdata import _validate_tree_request_budget_chain
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        except ValueError as exc:
            raise CatalogueTrustError(str(exc)) from None

    snapshot = _current_catalogue_trust_capabilities(port)
    network_backed = snapshot[1]
    budgeted_reader = snapshot[2]
    no_budgets = tree_get_budget is None and request_budget is None
    if no_budgets:
        if network_backed:
            raise CatalogueTrustError(
                "network-backed Catalogue transitions require shared API and Tree GET budgets"
            )
        return network_backed, budgeted_reader

    if not callable(budgeted_reader):
        raise CatalogueTrustError(
            "budgeted Catalogue transitions require an exact linked API/Tree pair and captured budgeted reader"
        )
    return network_backed, budgeted_reader

def _charge_online_attestation_lookup(request_budget: Any | None) -> None:
    """Reserve the maximum bounded GH attestation lookup cost in the invocation budget."""
    from .github_gitdata import GitHubGetRequestBudget

    if type(request_budget) is not GitHubGetRequestBudget:
        raise CatalogueTrustError("online parent attestation lookup requires an exact API GET budget")
    if request_budget.limit - request_budget.used < MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS:
        raise CatalogueTrustError("online attestation lookup exceeds the remaining API GET budget")
    for _ in range(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS):
        request_budget.consume()


class _CountingReadPort:
    def __init__(
        self,
        port: Any,
        *,
        tree_get_budget: Any | None,
        request_budget: Any | None,
    ) -> None:
        # Keep capability classification and snapshot capture in the same
        # invocation context. Direct callers as well as the public proof wrapper
        # must resolve every adapter capability exactly once.
        with _catalogue_trust_read_context(port):
            network_backed, budgeted_reader = _validate_catalogue_transition_budgets(
                port,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            snapshot = _current_catalogue_trust_capabilities(port)
        self.port = port
        self.network_backed = network_backed
        self.budgeted_reader = budgeted_reader
        self.streaming_reader = snapshot[4]
        self.exact_reader = snapshot[5]
        self.tree_get_budget = tree_get_budget
        self.request_budget = request_budget
        self.cache: dict[tuple[str, str], bytes | None] = {}
        self.read_order: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        key = (commit_sha, path)
        if key in self.cache:
            return self.cache[key]
        if self.tree_get_budget is not None or self.request_budget is not None:
            if (
                self.tree_get_budget is None
                or self.request_budget is None
                or not callable(self.budgeted_reader)
            ):
                raise CatalogueTrustError(
                    "budgeted Catalogue path-copy read requires the exact budget-aware adapter"
                )
            value = self.budgeted_reader(
                commit_sha,
                path,
                tree_get_budget=self.tree_get_budget,
                request_budget=self.request_budget,
            )
        else:
            if self.network_backed:
                raise CatalogueTrustError(
                    "network-backed Catalogue path-copy reads require shared API/Tree GET budgets and a captured budgeted reader"
                )
            if callable(self.streaming_reader):
                value = self.streaming_reader(commit_sha, path)
            elif callable(self.exact_reader):
                value = self.exact_reader(commit_sha, path)
            else:
                raise CatalogueTrustError("Catalogue trust exact commit reader is unavailable")
        self.cache[key] = value
        self.read_order.append(key)
        return value

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: Any,
        request_budget: Any,
    ) -> bytes | None:
        if (
            tree_get_budget is not self.tree_get_budget
            or request_budget is not self.request_budget
            or not callable(self.budgeted_reader)
        ):
            raise CatalogueTrustError(
                "Catalogue path-copy proxy received a different API/Tree budget snapshot"
            )
        return self.read_file(commit_sha, path)


def _verify_catalogue_pair_path_copy_impl(
    port: Any,
    *,
    family: str,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_root_bytes: bytes,
    child_root_bytes: bytes,
    inserted_digest: str,
    tree_get_budget: Any | None = None,
    request_budget: Any | None = None,
    max_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
) -> CataloguePathCopyProof:
    """Prove one append changed one B+ path while retaining every other ref.

    The exact Git tree delta for the Catalogue index-node namespace is derived
    by the pinned GitData adapter from the two immutable commit trees; a caller
    cannot supply or omit paths. Added node blobs must be reachable from the new
    root. Modifications, deletions and unreferenced additions fail closed.
    Nodes on unchanged sibling paths are not read: their full NodeRefs must be
    identical in the parent and child immutable parents, and the parent must
    already carry a verified exact-root attestation.
    """
    if type(family) is not str or family not in CATALOGUE_FAMILIES:
        raise CatalogueTrustError("path-copy family is invalid")
    parent_sha = _require_git_sha(parent_commit_sha, "parent commit")
    child_sha = _require_git_sha(child_commit_sha, "child commit")
    digest = _require_sha256(inserted_digest, "inserted object digest")
    _validate_catalogue_transition_budgets(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if type(max_node_reads) is not int or not 1 <= max_node_reads <= MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS:
        raise CatalogueTrustError("path-copy node-read ceiling is invalid")
    trust_snapshot = _current_catalogue_trust_capabilities(port)
    verify_commit = trust_snapshot[7]
    if not callable(verify_commit):
        raise CatalogueTrustError("path-copy verifier requires an exact signed commit-parent verifier")
    try:
        if verify_commit(
            child_sha,
            expected_parent_sha=parent_sha,
            request_budget=request_budget,
        ) is not True:
            raise CatalogueTrustError("child commit is not the exact verified single-parent successor")
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError("child commit parent/signature verification failed") from None

    compare_trees = trust_snapshot[6]
    if not callable(compare_trees):
        raise CatalogueTrustError("path-copy verifier requires exact Git tree-delta enumeration")
    try:
        changed_node_paths = compare_trees(
            parent_sha,
            child_sha,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            max_changed_paths=MAX_CHANGED_NODE_PATHS,
        )
    except Exception:
        raise CatalogueTrustError("exact Catalogue node Git tree delta could not be enumerated") from None
    if type(changed_node_paths) is not dict or len(changed_node_paths) > MAX_CHANGED_NODE_PATHS:
        raise CatalogueTrustError("path-copy Git tree delta is missing or over its path limit")
    for path, status in changed_node_paths.items():
        if (
            type(path) is not str
            or not path.startswith(INDEX_NODE_PATH_PREFIX)
            or type(status) is not str
            or status != "added"
        ):
            raise CatalogueTrustError("Catalogue index node delta contains a modification or deletion")

    counter = _CountingReadPort(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    try:
        reader_budgeted = (
            counter.read_file_streaming_with_budget
            if tree_get_budget is not None
            else None
        )
        reader_budget_kwargs = {
            "tree_get_budget": tree_get_budget,
            "request_budget": request_budget,
            "budgeted_reader": reader_budgeted,
            "network_backed": counter.network_backed,
        }
        old_reader = PersistentCatalogueIndexReader(
            counter,
            parent_sha,
            parent_root_bytes,
            **reader_budget_kwargs,
        )
        new_reader = PersistentCatalogueIndexReader(
            counter,
            child_sha,
            child_root_bytes,
            **reader_budget_kwargs,
        )
        if not old_reader.height_metadata_enabled or not new_reader.height_metadata_enabled:
            raise CatalogueTrustError("bounded path-copy proof requires V3 authenticated-height roots")
        if (
            old_reader.fanout != new_reader.fanout
            or old_reader.leaf_capacity != new_reader.leaf_capacity
            or new_reader.record_count != old_reader.record_count + 1
        ):
            raise CatalogueTrustError("path-copy root geometry or record count changed unexpectedly")

        sibling_refs = 0
        new_node_paths: set[str] = set()
        visited: set[tuple[str, str, str]] = set()
        old_ordered_node_sha = old_reader.ordered_root.sha256
        new_ordered_node_sha = new_reader.ordered_root.sha256
        old_membership_node_sha = old_reader.membership_root.sha256
        new_membership_node_sha = new_reader.membership_root.sha256

        def read_node(
            reader: PersistentCatalogueIndexReader,
            ref: NodeRef,
            kind: str,
            *,
            is_root: bool,
        ) -> dict[str, Any]:
            nonlocal new_node_paths
            if reader.commit_sha == child_sha:
                new_node_paths.add(catalogue_index_node_path(ref.sha256, sharded=True))
            if ref.height is None or not 0 <= ref.height <= MAX_INDEX_TREE_HEIGHT:
                raise CatalogueTrustError("path-copy node has no valid authenticated height")
            identity = (reader.commit_sha, kind, ref.sha256)
            node = reader._read_node(ref, kind, is_root=is_root)
            path = catalogue_index_node_path(ref.sha256, sharded=True)
            if counter.cache.get((reader.commit_sha, path)) is None:
                raise CatalogueTrustError("V3 path-copy node was not read from its canonical shard")
            visited.add(identity)
            if len(counter.cache) > max_node_reads:
                raise CatalogueTrustError("path-copy proof exceeded its node-read ceiling")
            return node

        def parse_child(value: Any) -> NodeRef:
            try:
                return PersistentCatalogueIndexReader._parse_ref(value, "path-copy child")
            except CatalogueIndexError:
                raise CatalogueTrustError("path-copy child reference is malformed") from None

        def prove_node(
            old_ref: NodeRef,
            new_refs: list[NodeRef],
            kind: str,
            *,
            old_is_root: bool,
            new_refs_are_root: bool,
            depth: int,
        ) -> None:
            nonlocal sibling_refs
            if depth > MAX_INDEX_TREE_HEIGHT:
                raise CatalogueTrustError("path-copy proof exceeded the configured tree-height limit")
            if not 1 <= len(new_refs) <= 2:
                raise CatalogueTrustError("one old B+ node must map to one or two new path-copy nodes")
            if any(ref.height != old_ref.height for ref in new_refs):
                raise CatalogueTrustError("path-copy replacement node height differs from its parent")
            old_node = read_node(old_reader, old_ref, kind, is_root=old_is_root)
            new_nodes = [
                read_node(
                    new_reader,
                    ref,
                    kind,
                    is_root=new_refs_are_root and len(new_refs) == 1,
                )
                for ref in new_refs
            ]
            if type(old_node.get("leaf")) is not bool or any(
                type(node.get("leaf")) is not bool for node in new_nodes
            ):
                raise CatalogueTrustError("path-copy node leaf marker is invalid")

            if old_node["leaf"]:
                if any(node["leaf"] is not True for node in new_nodes):
                    raise CatalogueTrustError("path-copy leaf was replaced by an internal node")
                old_entries = old_node.get("entries")
                if type(old_entries) is not list:
                    raise CatalogueTrustError("parent path-copy leaf entries are malformed")
                new_entries = [
                    entry
                    for node in new_nodes
                    for entry in node.get("entries", [])
                ]
                if kind == "ordered":
                    expected_entries = list(old_entries) + [[old_reader.record_count, digest]]
                    if new_entries != expected_entries:
                        raise CatalogueTrustError("ordered path-copy leaf is not exactly one append")
                elif kind == "membership":
                    old_keys = list(old_entries)
                    if digest in old_keys or new_entries != sorted(old_keys + [digest]):
                        raise CatalogueTrustError("membership path-copy leaf is not exactly one unique insertion")
                else:
                    raise CatalogueTrustError("path-copy index kind is unsupported")
                return

            if any(node["leaf"] is not False for node in new_nodes):
                raise CatalogueTrustError("path-copy internal node was replaced by a leaf")
            old_child_values = old_node.get("children")
            if type(old_child_values) is not list:
                raise CatalogueTrustError("parent internal node child list is malformed")
            new_child_values: list[dict[str, Any]] = []
            for node in new_nodes:
                children = node.get("children")
                if type(children) is not list:
                    raise CatalogueTrustError("new internal node child list is malformed")
                new_child_values.extend(children)

            replacement: tuple[int, int] | None = None
            for index in range(len(old_child_values)):
                for replacement_length in (1, 2):
                    if len(new_child_values) != len(old_child_values) - 1 + replacement_length:
                        continue
                    if (
                        new_child_values[:index] == old_child_values[:index]
                        and new_child_values[index + replacement_length:]
                        == old_child_values[index + 1:]
                    ):
                        candidate = (index, replacement_length)
                        if replacement is not None:
                            raise CatalogueTrustError("path-copy child replacement is ambiguous")
                        replacement = candidate
            if replacement is None:
                raise CatalogueTrustError(
                    "path-copy internal node changed an untouched sibling reference"
                )
            index, replacement_length = replacement
            sibling_refs += len(old_child_values) - 1
            old_changed = parse_child(old_child_values[index])
            new_changed = [
                parse_child(value)
                for value in new_child_values[index:index + replacement_length]
            ]
            prove_node(
                old_changed,
                new_changed,
                kind,
                old_is_root=False,
                new_refs_are_root=False,
                depth=depth + 1,
            )

        def prove_tree(kind: str) -> None:
            old_root = old_reader.ordered_root if kind == "ordered" else old_reader.membership_root
            new_root = new_reader.ordered_root if kind == "ordered" else new_reader.membership_root
            if new_root.height == old_root.height:
                prove_node(
                    old_root,
                    [new_root],
                    kind,
                    old_is_root=True,
                    new_refs_are_root=True,
                    depth=0,
                )
                return
            if new_root.height != old_root.height + 1:
                raise CatalogueTrustError("path-copy root height did not stay constant or increase by one")
            new_root_node = read_node(new_reader, new_root, kind, is_root=True)
            if new_root_node.get("leaf") is not False:
                raise CatalogueTrustError("split path-copy root must be an internal node")
            children = new_root_node.get("children")
            if type(children) is not list or len(children) != 2:
                raise CatalogueTrustError("split path-copy root must contain exactly two children")
            prove_node(
                old_root,
                [parse_child(value) for value in children],
                kind,
                old_is_root=True,
                new_refs_are_root=False,
                depth=0,
            )

        prove_tree("ordered")
        prove_tree("membership")

        expected_added_paths: set[str] = set()
        for path in new_node_paths:
            child_raw = counter.cache.get((child_sha, path))
            if child_raw is None:
                raise CatalogueTrustError("new path-copy node blob is missing")
            parent_raw = counter.read_file(parent_sha, path)
            if parent_raw is None:
                expected_added_paths.add(path)
            elif parent_raw != child_raw:
                raise CatalogueTrustError("content-addressed path-copy node changed its immutable bytes")
        observed_added_paths = set(changed_node_paths)
        if observed_added_paths != expected_added_paths:
            raise CatalogueTrustError("Git tree node delta contains an unreferenced or missing path-copy node")

    except CatalogueTrustError:
        raise
    except (CatalogueIndexError, ValueError, TypeError, KeyError):
        raise CatalogueTrustError("path-copy transition failed strict node validation") from None

    old_root_digest = content_digest(parent_root_bytes)
    new_root_digest = content_digest(child_root_bytes)
    payload = {
        "family": family,
        "parent_commit_sha": parent_sha,
        "child_commit_sha": child_sha,
        "inserted_digest": digest,
        "old_root_sha256": old_root_digest,
        "new_root_sha256": new_root_digest,
        "old_ordered_node_sha256": old_ordered_node_sha,
        "new_ordered_node_sha256": new_ordered_node_sha,
        "old_membership_node_sha256": old_membership_node_sha,
        "new_membership_node_sha256": new_membership_node_sha,
        "old_record_count": old_reader.record_count,
        "new_record_count": new_reader.record_count,
        "node_reads": len(visited),
        "unchanged_sibling_refs": sibling_refs,
        "added_node_paths": sorted(expected_added_paths),
    }
    return CataloguePathCopyProof(
        family=family,
        parent_commit_sha=parent_sha,
        child_commit_sha=child_sha,
        inserted_digest=digest,
        old_root_sha256=old_root_digest,
        new_root_sha256=new_root_digest,
        old_ordered_node_sha256=old_ordered_node_sha,
        new_ordered_node_sha256=new_ordered_node_sha,
        old_membership_node_sha256=old_membership_node_sha,
        new_membership_node_sha256=new_membership_node_sha,
        old_record_count=old_reader.record_count,
        new_record_count=new_reader.record_count,
        node_reads=len(visited),
        unchanged_sibling_refs=sibling_refs,
        added_node_paths=tuple(sorted(expected_added_paths)),
        proof_sha256=content_digest(canonical_json_bytes(payload)),
    )

def verify_catalogue_pair_path_copy(*args: Any, **kwargs: Any):
    port = kwargs.get("port", args[0] if args else None)
    if port is None:
        raise TypeError("verify_catalogue_pair_path_copy requires a GitData port")
    with _catalogue_trust_read_context(port):
        return _verify_catalogue_pair_path_copy_impl(*args, **kwargs)



def _read_exact_commit_file(
    port: Any,
    commit_sha: str,
    path: str,
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> bytes | None:
    network_backed, budgeted = _validate_catalogue_transition_budgets(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if type(path) is not str or not path.startswith("memory/v1/") or ".." in path.split("/"):
        raise CatalogueTrustError("exact commit file path is outside memory/v1")
    if tree_get_budget is not None or request_budget is not None:
        return budgeted(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
    if network_backed:
        raise CatalogueTrustError(
            "network-backed exact commit reads require shared API and Tree GET budgets; captured budgeted reader is unavailable"
        )
    snapshot = _current_catalogue_trust_capabilities(port)
    streaming = snapshot[4]
    if callable(streaming):
        return streaming(commit_sha, path)
    reader = snapshot[5]
    if not callable(reader):
        raise CatalogueTrustError("exact commit read port is unavailable")
    return reader(commit_sha, path)


def _load_exact_event_ledger_head(
    port: Any,
    commit_sha: str,
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> tuple[dict[str, Any], bytes]:
    raw = _read_exact_commit_file(
        port,
        commit_sha,
        EVENT_LEDGER_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if raw is None:
        raise CatalogueTrustError("successor EventLedger HEAD is missing from an exact commit")
    head = _strict_json_object(raw, "exact EventLedger HEAD")
    required = {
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
    count = head.get("event_count")
    root_sha = head.get("root_sha256")
    if (
        set(head) != required
        or head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(head.get("schema_version")) is not int
        or head["schema_version"] != 2
        or type(count) is not int
        or count < 0
        or type(head.get("sequence")) is not int
        or head["sequence"] != count
        or type(root_sha) is not str
        or _SHA256_RE.fullmatch(root_sha) is None
        or head.get("root_path") != event_ledger_root_path(root_sha)
    ):
        raise CatalogueTrustError("exact EventLedger HEAD descriptor is malformed")
    if count == 0:
        if any(
            head.get(field) is not None
            for field in ("event_id_key", "event_sha256", "previous_event_sha256")
        ):
            raise CatalogueTrustError("empty exact EventLedger HEAD has a non-empty tail")
    elif (
        type(head.get("event_id_key")) is not str
        or _SHA256_RE.fullmatch(head["event_id_key"]) is None
        or type(head.get("event_sha256")) is not str
        or _SHA256_RE.fullmatch(head["event_sha256"]) is None
        or (
            head.get("previous_event_sha256") is not None
            and (
                type(head.get("previous_event_sha256")) is not str
                or _SHA256_RE.fullmatch(head["previous_event_sha256"]) is None
            )
        )
        or (count == 1 and head.get("previous_event_sha256") is not None)
        or (count > 1 and head.get("previous_event_sha256") is None)
    ):
        raise CatalogueTrustError("non-empty exact EventLedger HEAD has an invalid tail")

    root_raw = _read_exact_commit_file(
        port,
        commit_sha,
        head["root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if type(root_raw) is not bytes or content_digest(root_raw) != root_sha:
        raise CatalogueTrustError("exact EventLedger root descriptor is missing or corrupt")
    try:
        parse_payload_chunk_root_value_contract(root_raw)
    except Exception:
        raise CatalogueTrustError(
            "exact EventLedger root descriptor has an unsupported payload-map contract"
        ) from None
    root = _strict_json_object(root_raw, "exact EventLedger root descriptor")
    if type(root.get("event_count")) is not int or root["event_count"] != count:
        raise CatalogueTrustError("exact EventLedger root descriptor does not match its HEAD")
    return head, raw, root_raw

def _verify_event_ledger_index_append_delta(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_root_bytes: bytes,
    child_root_bytes: bytes,
    child_event: Mapping[str, Any],
    child_event_sha256: str,
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> dict[str, Any]:
    """Prove one bounded EventLedger append across all four index roots.

    The three event indexes are proved by bounded path-copy comparison. The
    payload map is independently reconstructed by replaying only the chunk
    references in the appended event manifest against the exact parent root.
    New v3 location descriptors and physical chunks are verified at the exact
    child commit, and every changed Git namespace must equal that derived set.
    The complete Historical Index Auditor remains responsible for the full
    historical graph and aggregate payload validation.
    """
    parent_sha = _require_git_sha(parent_commit_sha, "EventLedger delta parent commit")
    child_sha = _require_git_sha(child_commit_sha, "EventLedger delta child commit")
    _validate_catalogue_transition_budgets(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(parent_root_bytes) is not bytes
        or not parent_root_bytes
        or type(child_root_bytes) is not bytes
        or not child_root_bytes
        or content_digest(parent_root_bytes) == content_digest(child_root_bytes)
    ):
        raise CatalogueTrustError("EventLedger append delta root descriptors are invalid")
    trust_snapshot = _current_catalogue_trust_capabilities(port)
    compare_trees = trust_snapshot[6]
    if not callable(compare_trees):
        raise CatalogueTrustError(
            "EventLedger append delta requires exact Git tree-delta enumeration"
        )

    try:
        parent_payload_contract = parse_payload_chunk_root_value_contract(parent_root_bytes)
        child_payload_contract = parse_payload_chunk_root_value_contract(child_root_bytes)
        if parent_payload_contract.schema_version != child_payload_contract.schema_version:
            raise CatalogueTrustError(
                "EventLedger append cannot change the payload-chunk value contract"
            )

        def legacy_index_view(root_bytes: bytes, schema_version: int) -> bytes:
            if schema_version == 2:
                return root_bytes
            root_value = _strict_json_object(
                root_bytes,
                "EventLedger v3 root descriptor",
            )
            legacy_value = dict(root_value)
            legacy_value["format"] = EVENT_LEDGER_FORMAT
            legacy_value["schema_version"] = 2
            legacy_value.pop("payload_chunk_value", None)
            return canonical_json_bytes(legacy_value)

        old_pair = EventLedgerIndexPair.from_root_descriptor(
            port,
            parent_sha,
            legacy_index_view(parent_root_bytes, parent_payload_contract.schema_version),
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=trust_snapshot[2],
        )
        new_pair = EventLedgerIndexPair.from_root_descriptor(
            port,
            child_sha,
            legacy_index_view(child_root_bytes, child_payload_contract.schema_version),
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=trust_snapshot[2],
        )
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError(
            "exact EventLedger append delta root descriptors are malformed"
        ) from None

    if (
        old_pair.event_count + 1 != new_pair.event_count
        or new_pair.event_count != child_event.get("sequence")
        or old_pair.ordered.leaf_capacity != new_pair.ordered.leaf_capacity
        or old_pair.ordered.fanout != new_pair.ordered.fanout
        or old_pair.event_ids.leaf_capacity != new_pair.event_ids.leaf_capacity
        or old_pair.event_ids.fanout != new_pair.event_ids.fanout
        or old_pair.event_digests.leaf_capacity != new_pair.event_digests.leaf_capacity
        or old_pair.event_digests.fanout != new_pair.event_digests.fanout
        or old_pair.payload_chunks.leaf_capacity != new_pair.payload_chunks.leaf_capacity
        or old_pair.payload_chunks.fanout != new_pair.payload_chunks.fanout
    ):
        raise CatalogueTrustError(
            "EventLedger append delta changed index geometry or event count unexpectedly"
        )

    event_sha = _require_sha256(child_event_sha256, "EventLedger appended event digest")
    try:
        event_id_digest = event_id_key(child_event.get("event_id"))
        sequence_digest = event_sequence_key(new_pair.event_count)
    except EventLedgerIndexError:
        raise CatalogueTrustError(
            "successor EventLedger appended event identity is malformed"
        ) from None

    def parse_child_ref(value: Any) -> NodeRef:
        try:
            return PersistentCatalogueIndexReader._parse_ref(
                value,
                "EventLedger append child",
            )
        except CatalogueIndexError:
            raise CatalogueTrustError(
                "EventLedger append child reference is malformed"
            ) from None

    def prove_tree_append(
        old_tree: Any,
        new_tree: Any,
        *,
        expected_key: int | str,
        expected_value: str,
        max_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
    ) -> dict[str, Any]:
        """Replay the one event-index insertion from the exact immutable parent root.

        Reconstructing the path-copy result is stricter and less shape-dependent
        than recognizing one particular split layout: the resulting root
        reference must equal the child commit's root exactly, while every
        untouched sibling remains part of the lazily read parent snapshot.
        """
        if (
            getattr(old_tree, "_read_commit_sha", None) != parent_sha
            or getattr(new_tree, "_read_commit_sha", None) != child_sha
            or getattr(old_tree, "_read_port", None) is not port
            or getattr(new_tree, "_read_port", None) is not port
            or old_tree.kind != new_tree.kind
            or old_tree.leaf_capacity != new_tree.leaf_capacity
            or old_tree.fanout != new_tree.fanout
            or type(max_node_reads) is not int
            or not 1 <= max_node_reads <= MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS
            or type(old_tree.root.count) is not int
            or type(new_tree.root.count) is not int
            or new_tree.root.count != old_tree.root.count + 1
        ):
            raise CatalogueTrustError(
                "EventLedger append tree is not bound to the exact shared commit snapshot"
            )

        old_root_sha256 = old_tree.root.sha256
        old_count = old_tree.root.count

        def current_node_read_count() -> int:
            return (
                len(old_tree.nodes) - len(old_tree.created_nodes)
                + len(new_tree.nodes) - len(new_tree.created_nodes)
            )

        def load_parent_node(ref: NodeRef, *, is_root: bool) -> dict[str, Any]:
            # Enforce the proof ceiling before each uncached parent-node read.
            # The child root was already loaded when its exact snapshot opened.
            if ref.sha256 not in old_tree.nodes and current_node_read_count() >= max_node_reads:
                raise CatalogueTrustError(
                    "EventLedger append proof exceeded its B+ node-read ceiling"
                )
            return old_tree._load(ref, is_root=is_root)

        path_parent_node_shas: list[str] = []
        path_parent_child_counts: list[int] = []
        ref = old_tree.root
        is_root = True
        try:
            # First inspect only the actual insertion path. A legacy root needs
            # a whole-tree height scan only when this particular insert splits
            # every full ancestor and therefore splits the root.
            while True:
                node = load_parent_node(ref, is_root=is_root)
                if node["leaf"] is True:
                    entries = node["entries"]
                    keys = (
                        entries
                        if old_tree.kind == "membership"
                        else [entry[0] for entry in entries]
                    )
                    low = 0
                    high = len(keys)
                    while low < high:
                        middle = (low + high) // 2
                        if keys[middle] < expected_key:
                            low = middle + 1
                        else:
                            high = middle
                    key_exists = low < len(keys) and keys[low] == expected_key
                    leaf_would_split = (
                        not key_exists
                        and len(entries) + 1 > old_tree.leaf_capacity
                    )
                    break

                children = node["children"]
                path_parent_node_shas.append(ref.sha256)
                path_parent_child_counts.append(len(children))
                low = 0
                high = len(children)
                while low < high:
                    middle = (low + high) // 2
                    if children[middle]["max"] < expected_key:
                        low = middle + 1
                    else:
                        high = middle
                child_index = low if low < len(children) else len(children) - 1
                ref = parse_child_ref(children[child_index])
                is_root = False
                if len(path_parent_node_shas) > MAX_INDEX_TREE_HEIGHT:
                    raise CatalogueTrustError(
                        "EventLedger append insertion path exceeds the configured height limit"
                    )

            root_would_split = leaf_would_split and all(
                child_count == old_tree.fanout
                for child_count in path_parent_child_counts
            )
            cached_height = getattr(old_tree, "_maximum_height_cache", None)
            height_cache_is_current = (
                type(cached_height) is tuple
                and len(cached_height) == 2
                and cached_height[0] == old_tree.root
            )

            if (
                root_would_split
                and old_tree.root.height is None
                and not height_cache_is_current
            ):
                # Legacy v2 roots do not authenticate their height. Bound the
                # only full-tree scan before it starts, then seed the cache so
                # _planned_root() cannot repeat an unmetered 8,192-node scan.
                root = old_tree.root
                pending: list[tuple[NodeRef, bool, int]] = [(root, True, 0)]
                pending_hashes = {root.sha256}
                visited: set[str] = set()
                leaf_depth: int | None = None
                maximum_depth = 0
                child_node_reads = (
                    len(new_tree.nodes) - len(new_tree.created_nodes)
                )

                while pending:
                    current_ref, current_is_root, depth = pending.pop()
                    pending_hashes.discard(current_ref.sha256)
                    if current_ref.sha256 in visited:
                        continue
                    if depth > MAX_INDEX_TREE_HEIGHT:
                        raise CatalogueTrustError(
                            "parent EventLedger append tree exceeds the configured height limit"
                        )
                    current_node = load_parent_node(
                        current_ref,
                        is_root=current_is_root,
                    )
                    visited.add(current_ref.sha256)
                    if current_node["leaf"] is True:
                        if leaf_depth is None:
                            leaf_depth = depth
                        elif depth != leaf_depth:
                            raise CatalogueTrustError(
                                "parent EventLedger append tree leaves are not at a uniform depth"
                            )
                        maximum_depth = max(maximum_depth, depth)
                        continue

                    child_descriptors = current_node["children"]
                    next_refs = [
                        parse_child_ref(child)
                        for child in child_descriptors
                    ]
                    loaded_parent_hashes = (
                        set(old_tree.nodes) - set(old_tree.created_nodes)
                    )
                    for child_ref in reversed(next_refs):
                        if (
                            child_ref.sha256 in visited
                            or child_ref.sha256 in pending_hashes
                        ):
                            continue
                        pending.append((child_ref, False, depth + 1))
                        pending_hashes.add(child_ref.sha256)
                        # Bound the traversal frontier as well as actual reads.
                        # Every queued distinct child must be visited before
                        # the maximum height can be authenticated.
                        if (
                            len(loaded_parent_hashes | pending_hashes)
                            + child_node_reads
                            > max_node_reads
                        ):
                            raise CatalogueTrustError(
                                "EventLedger append proof exceeded its B+ node-read ceiling"
                            )

                if old_tree.root != root or leaf_depth is None:
                    raise CatalogueTrustError(
                        "parent EventLedger append root changed during bounded height verification"
                    )
                old_tree._maximum_height_cache = (root, maximum_depth)

            inserted = old_tree.insert(expected_key, expected_value)
        except CatalogueTrustError:
            raise
        except (CatalogueIndexError, EventLedgerIndexError, ValueError, TypeError, KeyError):
            raise CatalogueTrustError(
                "EventLedger append path-copy replay failed strict node validation"
            ) from None
        if inserted is not True or old_tree.root != new_tree.root:
            raise CatalogueTrustError(
                "EventLedger append child root is not the deterministic one-insert path-copy result"
            )

        # Only internal nodes on the insertion path contribute unchanged
        # sibling references. The bounded legacy-height scan may have loaded
        # the rest of the tree, but those unrelated edges are not path siblings.
        parent_snapshot_node_reads = len(old_tree.nodes) - len(old_tree.created_nodes)
        node_reads = parent_snapshot_node_reads + len(new_tree.nodes) - len(new_tree.created_nodes)
        if node_reads > max_node_reads:
            raise CatalogueTrustError(
                "EventLedger append proof exceeded its B+ node-read ceiling"
            )

        unchanged_sibling_refs = 0
        for digest in path_parent_node_shas:
            raw = old_tree.nodes.get(digest)
            if raw is None:
                raise CatalogueTrustError(
                    "parent EventLedger append path node is missing from its exact snapshot cache"
                )
            try:
                node = _strict_json_object(raw, "parent EventLedger append path node")
            except CatalogueTrustError:
                raise CatalogueTrustError(
                    "parent EventLedger append path node is not canonical"
                ) from None
            children = node.get("children")
            if type(children) is not list or not children:
                raise CatalogueTrustError(
                    "parent EventLedger append path node has malformed children"
                )
            unchanged_sibling_refs += len(children) - 1

        expected_node_blobs = {
            event_ledger_node_path(digest): raw
            for digest, raw in old_tree.created_nodes.items()
        }
        added_node_candidates = sorted(expected_node_blobs)
        return {
            "added_node_candidates": added_node_candidates,
            "expected_node_blobs": expected_node_blobs,
            "node_reads": node_reads,
            "unchanged_sibling_refs": unchanged_sibling_refs,
            "old_root_sha256": old_root_sha256,
            "new_root_sha256": new_tree.root.sha256,
            "old_count": old_count,
            "new_count": new_tree.root.count,
        }

    expected_trees = (
        (
            "ordered",
            old_pair.ordered,
            new_pair.ordered,
            old_pair.event_count,
            event_sha,
        ),
        (
            "event_ids",
            old_pair.event_ids,
            new_pair.event_ids,
            event_id_digest,
            event_sha,
        ),
        (
            "event_digests",
            old_pair.event_digests,
            new_pair.event_digests,
            event_sha,
            sequence_digest,
        ),
    )
    tree_proofs: dict[str, Any] = {}
    child_node_candidates: set[str] = set()
    expected_event_node_blobs: dict[str, bytes] = {}
    node_reads_used = 0
    for name, old_tree, new_tree, inserted_key, inserted_value in expected_trees:
        remaining_node_reads = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS - node_reads_used
        try:
            proof = prove_tree_append(
                old_tree,
                new_tree,
                expected_key=inserted_key,
                expected_value=inserted_value,
                max_node_reads=remaining_node_reads,
            )
        except CatalogueTrustError:
            raise
        except (CatalogueIndexError, EventLedgerIndexError, ValueError, TypeError, KeyError):
            raise CatalogueTrustError(
                "EventLedger append path-copy proof failed strict node validation"
            ) from None
        tree_proofs[name] = proof
        node_reads_used += proof["node_reads"]
        child_node_candidates.update(proof["added_node_candidates"])
        for node_path, expected_raw in proof["expected_node_blobs"].items():
            previous_raw = expected_event_node_blobs.get(node_path)
            if previous_raw is not None and previous_raw != expected_raw:
                raise CatalogueTrustError(
                    "EventLedger append indexes produced conflicting bytes for one content-addressed node"
                )
            expected_event_node_blobs[node_path] = expected_raw

    def exact_namespace_delta(prefix: str, expected: set[str]) -> None:
        try:
            changed = compare_trees(
                parent_sha,
                child_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                max_changed_paths=MAX_CHANGED_NODE_PATHS,
            )
        except Exception:
            raise CatalogueTrustError(
                "EventLedger exact namespace delta could not be enumerated"
            ) from None
        if (
            type(changed) is not dict
            or len(changed) > MAX_CHANGED_NODE_PATHS
            or any(
                type(path) is not str
                or not path.startswith(prefix)
                or status != "added"
                for path, status in changed.items()
            )
            or set(changed) != expected
        ):
            raise CatalogueTrustError(
                "EventLedger namespace delta contains an unexpected addition, modification or deletion"
            )

    payload_object_digest = child_event.get("payload_sha256")
    try:
        payload_object_path = event_payload_object_path(payload_object_digest)
    except Exception:
        raise CatalogueTrustError(
            "successor EventLedger payload-object digest is malformed"
        ) from None
    payload_object_raw = _read_exact_commit_file(
        port,
        child_sha,
        payload_object_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(payload_object_raw) is not bytes
        or content_digest(payload_object_raw) != payload_object_digest
    ):
        raise CatalogueTrustError(
            "successor EventLedger payload object is missing or corrupt"
        )
    metadata = child_event.get("metadata")
    record_kind = metadata.get("record_kind") if type(metadata) is dict else None
    payload_record: dict[str, Any] | None
    try:
        payload_record = _strict_json_object(
            payload_object_raw,
            "successor EventLedger payload object",
        )
    except CatalogueTrustError:
        # Non-assignment EventLedger payload bytes are opaque at this boundary.
        # Chunk-map changes are still rejected unless a canonical chunk manifest
        # can be derived and fully reconciled below. Assignment payloads are
        # parsed by the Lineage proof and therefore remain strict here.
        if record_kind == "facet_assignment":
            raise
        payload_record = None
    parent_payload_object_raw = _read_exact_commit_file(
        port,
        parent_sha,
        payload_object_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if parent_payload_object_raw is None:
        expected_payload_object_delta = {payload_object_path}
    elif parent_payload_object_raw == payload_object_raw:
        expected_payload_object_delta = set()
    else:
        raise CatalogueTrustError(
            "content-addressed EventLedger payload object changed immutable bytes"
        )
    exact_namespace_delta(EVENT_OBJECT_PATH_PREFIX, expected_payload_object_delta)
    # Reconstruct the fourth-root transition from the exact event payload
    # manifest. Simulating each insertion against the pinned parent B+ tree
    # proves the full multi-key path-copy result without scanning the map.
    manifest = None
    manifest_parts: dict[str, dict[str, Any]] = {}
    payload_manifest_namespace: str | None = None
    if payload_record is not None:
        manifest_key: str | None = None
        namespace: str | None = None
        expected_media_type: str | None = None
        if record_kind == "interaction_record":
            manifest_key = "transcript_payload"
            namespace = "interactions"
            expected_media_type = "application/vnd.sfra.interaction-entries+json"
        elif record_kind == "computation_artifact":
            manifest_key = "payload"
            namespace = "artifacts"

        manifest_value = (
            payload_record.get(manifest_key)
            if manifest_key is not None
            else None
        )
        if record_kind == "interaction_record" and manifest_value is None:
            entries = payload_record.get("entries", [])
            if type(entries) is not list or any(type(entry) is not dict for entry in entries):
                raise CatalogueTrustError(
                    "successor inline interaction entries are malformed"
                )
        elif manifest_value is not None:
            if (
                record_kind == "interaction_record"
                and payload_record.get("entries", []) != []
            ):
                raise CatalogueTrustError(
                    "successor chunked interaction also contains inline transcript entries"
                )
            try:
                manifest = parse_payload_chunk_manifest(
                    manifest_value,
                    namespace=namespace,
                    expected_media_type=expected_media_type,
                    max_total_bytes=MAX_EVENT_PAYLOAD_BYTES,
                    max_parts=MAX_SUCCESSOR_PAYLOAD_CHUNK_REFERENCES,
                )
            except PayloadChunkManifestError:
                raise CatalogueTrustError(
                    "successor payload chunk manifest is malformed or exceeds the bounded delta reference limit"
                ) from None
            if (
                parent_payload_contract.schema_version == 2
                and manifest.version != 1
            ):
                raise CatalogueTrustError(
                    "EventLedger v2 payload maps require the legacy v1 flat-path manifest contract"
                )
            payload_manifest_namespace = manifest.namespace
            for part in manifest.parts:
                try:
                    map_key = payload_chunk_key(manifest.namespace, part.sha256)
                except (EventLedgerIndexError, TypeError, ValueError):
                    raise CatalogueTrustError(
                        "successor payload chunk manifest contains an invalid namespace/digest key"
                    ) from None
                manifest_parts[map_key] = {
                    "path": part.path,
                    "sha256": part.sha256,
                    "byte_size": part.byte_size,
                    "path_scheme": part.path_scheme,
                }
        elif record_kind == "computation_artifact":
            raise CatalogueTrustError(
                "successor computation artifact is missing its versioned payload manifest"
            )
    old_payload_tree = old_pair.payload_chunks
    new_payload_tree = new_pair.payload_chunks
    if (
        getattr(old_payload_tree, "_read_commit_sha", None) != parent_sha
        or getattr(new_payload_tree, "_read_commit_sha", None) != child_sha
        or getattr(old_payload_tree, "_read_port", None) is not port
        or getattr(new_payload_tree, "_read_port", None) is not port
        or old_payload_tree.kind != "mapping"
        or new_payload_tree.kind != "mapping"
    ):
        raise CatalogueTrustError(
            "EventLedger payload index is not bound to the exact parent/child snapshots"
        )

    # The payload-map proof shares the same invocation ceiling as the three
    # event indexes above. Its initial root reads have already happened while
    # opening the parent/child EventLedger snapshots, so include those cached
    # nodes before permitting any further lazy read.
    remaining_payload_node_reads = (
        MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS - node_reads_used
    )

    def current_payload_tree_node_reads() -> int:
        return (
            len(old_payload_tree.nodes) - len(old_payload_tree.created_nodes)
            + len(new_payload_tree.nodes) - len(new_payload_tree.created_nodes)
        )

    # Seed a monotonic counter with the root/path nodes already fetched while
    # opening the two immutable snapshots. Do not derive the counter from the
    # live cache after this point: _maximum_height() deliberately evicts fetched
    # nodes after a complete legacy-tree scan, but those HTTP reads still count.
    payload_tree_node_reads_used = current_payload_tree_node_reads()
    if payload_tree_node_reads_used > remaining_payload_node_reads:
        raise CatalogueTrustError(
            "successor payload map proof exceeded its shared B+ node-read ceiling"
        )

    # Guard the actual lazy-load boundary rather than checking only after all
    # manifest lookups and insertions. This also covers a legacy root split's
    # maximum-height scan and any path re-reads after its bounded scan evicts
    # fetched nodes from the in-memory cache.
    for payload_tree in (old_payload_tree, new_payload_tree):
        original_load = payload_tree._load

        def bounded_payload_node_load(
            ref: NodeRef,
            *,
            is_root: bool | None = None,
            _tree: Any = payload_tree,
            _load: Any = original_load,
        ) -> dict[str, Any]:
            nonlocal payload_tree_node_reads_used
            if ref.sha256 not in _tree.nodes:
                if payload_tree_node_reads_used >= remaining_payload_node_reads:
                    raise CatalogueTrustError(
                        "successor payload map proof exceeded its shared B+ node-read ceiling"
                    )
                # Count the uncached load attempt before delegating. This remains
                # monotonic even if _load() later evicts its fetched-node cache.
                payload_tree_node_reads_used += 1
            return _load(ref, is_root=is_root)

        # These two opened trees are private to this proof invocation. Replacing
        # their loader keeps every later get()/insert() read under the same cap.
        payload_tree._load = bounded_payload_node_load

    payload_insertions: list[tuple[str, str]] = []
    payload_values: dict[str, str] = {}
    for map_key, part in sorted(manifest_parts.items()):
        try:
            parent_value = old_payload_tree.get(map_key)
            child_value = new_payload_tree.get(map_key)
        except (CatalogueIndexError, EventLedgerIndexError, ValueError, TypeError):
            raise CatalogueTrustError(
                "successor payload chunk lookup failed at an exact EventLedger root"
            ) from None
        if type(child_value) is not str:
            raise CatalogueTrustError(
                "successor EventLedger payload map omits a chunk from the exact event manifest"
            )
        if parent_value is not None and parent_value != child_value:
            raise CatalogueTrustError(
                "successor EventLedger payload map changed an existing immutable chunk reference"
            )
        if parent_payload_contract.schema_version == 2:
            if child_value != part["sha256"]:
                raise CatalogueTrustError(
                    "EventLedger v2 payload map value disagrees with the event chunk digest"
                )
        elif not _SHA256_REF_RE.fullmatch(child_value):
            raise CatalogueTrustError(
                "EventLedger v3 payload map value is not a location-descriptor SHA-256 reference"
            )
        payload_values[map_key] = child_value
        if parent_value is None:
            payload_insertions.append((map_key, child_value))

    if len(payload_insertions) > MAX_SUCCESSOR_PAYLOAD_CHUNK_REFERENCES:
        raise CatalogueTrustError(
            "successor payload index insertion count exceeds the bounded delta reference limit"
        )
    expected_payload_count = old_payload_tree.root.count + len(payload_insertions)
    if new_payload_tree.root.count != expected_payload_count:
        raise CatalogueTrustError(
            "successor payload chunks map count does not equal the exact event-manifest insertion set"
        )

    try:
        for map_key, descriptor_or_digest in payload_insertions:
            old_payload_tree.insert(map_key, descriptor_or_digest)
    except (CatalogueIndexError, EventLedgerIndexError, ValueError, TypeError):
        raise CatalogueTrustError(
            "successor payload map could not be reconstructed from the exact event manifest"
        ) from None
    if old_payload_tree.root != new_payload_tree.root:
        raise CatalogueTrustError(
            "successor payload chunks map root is not the exact bounded insertion of the event manifest"
        )

    payload_tree_node_reads = (
        len(old_payload_tree.nodes) - len(old_payload_tree.created_nodes)
        + len(new_payload_tree.nodes) - len(new_payload_tree.created_nodes)
    )
    if payload_tree_node_reads > MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS:
        raise CatalogueTrustError(
            "successor payload map proof exceeded its B+ node-read ceiling"
        )

    expected_payload_node_blobs: dict[str, bytes] = {}
    visited_payload_node_shas: set[str] = set()
    pending_payload_nodes = [old_payload_tree.root.sha256]
    while pending_payload_nodes:
        node_sha = pending_payload_nodes.pop()
        if node_sha in visited_payload_node_shas:
            continue
        visited_payload_node_shas.add(node_sha)
        raw = old_payload_tree.created_nodes.get(node_sha)
        if raw is None:
            continue
        expected_payload_node_blobs[event_ledger_node_path(node_sha)] = raw
        try:
            node_value = _strict_json_object(raw, "reconstructed EventLedger payload index node")
        except CatalogueTrustError:
            raise CatalogueTrustError(
                "reconstructed EventLedger payload index node is not canonical"
            ) from None
        if node_value.get("leaf") is False:
            children = node_value.get("children")
            if type(children) is not list:
                raise CatalogueTrustError(
                    "reconstructed EventLedger payload index child list is malformed"
                )
            pending_payload_nodes.extend(
                child.get("sha256") for child in children if type(child) is dict
            )

    expected_payload_chunk_paths = {"interactions": set(), "artifacts": set()}
    expected_location_descriptor_paths: set[str] = set()
    resolved_chunk_paths: dict[str, str] = {}
    new_payload_keys = {key for key, _value in payload_insertions}
    for map_key, part in sorted(manifest_parts.items()):
        if payload_manifest_namespace not in {"interactions", "artifacts"}:
            raise CatalogueTrustError(
                "successor payload chunk manifest has no supported namespace"
            )
        namespace = payload_manifest_namespace
        digest = part["sha256"]
        descriptor_or_digest = payload_values[map_key]
        is_new_reference = map_key in new_payload_keys
        if parent_payload_contract.schema_version == 2:
            chunk_path = part["path"]
        else:
            descriptor_path = payload_chunk_location_object_path(descriptor_or_digest)
            descriptor_raw = _read_exact_commit_file(
                port,
                child_sha,
                descriptor_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            try:
                descriptor = parse_payload_chunk_location_object(
                    descriptor_raw,
                    expected_object_sha256=descriptor_or_digest,
                    namespace=namespace,
                    chunk_sha256=digest,
                )
            except PayloadChunkLocationObjectError:
                raise CatalogueTrustError(
                    "successor payload location descriptor is missing, corrupt or bound to another chunk"
                ) from None
            if (
                descriptor.location.path != part["path"]
                or descriptor.location.path_scheme != part["path_scheme"]
            ):
                raise CatalogueTrustError(
                    "successor EventLedger location descriptor disagrees with the exact payload manifest path"
                )
            if (
                is_new_reference
                and descriptor.location.path_scheme != SHA256_PREFIX_2_V1
            ):
                raise CatalogueTrustError(
                    "new EventLedger v3 payload chunks must use sha256-prefix-2-v1 locations"
                )
            chunk_path = descriptor.location.path
            parent_descriptor_raw = _read_exact_commit_file(
                port,
                parent_sha,
                descriptor_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if is_new_reference:
                if parent_descriptor_raw is not None:
                    raise CatalogueTrustError(
                        "new EventLedger payload reference reuses an unindexed parent location descriptor"
                    )
                expected_location_descriptor_paths.add(descriptor_path)
            elif parent_descriptor_raw != descriptor_raw:
                raise CatalogueTrustError(
                    "existing EventLedger payload location descriptor changed across immutable commits"
                )

        resolved_chunk_paths[map_key] = chunk_path
        if is_new_reference:
            parent_chunk_raw = _read_exact_commit_file(
                port,
                parent_sha,
                chunk_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if parent_chunk_raw is not None:
                raise CatalogueTrustError(
                    "new EventLedger payload reference reuses an unindexed parent chunk path"
                )
            expected_payload_chunk_paths[namespace].add(chunk_path)

    if manifest is not None:
        def read_manifest_part(part: Any) -> bytes | None:
            try:
                map_key = payload_chunk_key(manifest.namespace, part.sha256)
            except (EventLedgerIndexError, TypeError, ValueError):
                raise CatalogueTrustError(
                    "successor payload manifest contains an invalid namespace/digest key"
                ) from None
            if resolved_chunk_paths.get(map_key) != part.path:
                raise CatalogueTrustError(
                    "successor payload manifest path is not bound to the exact EventLedger location"
                )
            child_chunk_raw = _read_exact_commit_file(
                port,
                child_sha,
                part.path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if map_key not in new_payload_keys:
                parent_chunk_raw = _read_exact_commit_file(
                    port,
                    parent_sha,
                    part.path,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                if parent_chunk_raw != child_chunk_raw:
                    raise CatalogueTrustError(
                        "existing EventLedger payload chunk changed across immutable commits"
                    )
            return child_chunk_raw

        try:
            verify_payload_chunk_manifest(
                manifest,
                read_part=read_manifest_part,
            )
        except CatalogueTrustError:
            raise
        except PayloadChunkManifestError:
            raise CatalogueTrustError(
                "successor payload manifest parts or aggregate bytes are invalid at the exact child commit"
            ) from None

    for namespace in ("interactions", "artifacts"):
        exact_namespace_delta(
            f"memory/v1/{namespace}/chunks/",
            expected_payload_chunk_paths[namespace],
        )
    exact_namespace_delta(
        PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
        expected_location_descriptor_paths,
    )

    if len(set(child_node_candidates).union(expected_payload_node_blobs)) > MAX_CHANGED_NODE_PATHS:
        raise CatalogueTrustError(
            "successor EventLedger node delta exceeds its changed-path ceiling"
        )

    expected_node_additions: set[str] = set()
    # Every added event-index and payload-map node is deterministically
    # reconstructed from the exact parent snapshot. Root equality and a
    # content-addressed path alone do not prove that the child commit actually
    # stores those bytes at every newly referenced descendant path.
    all_expected_node_blobs = dict(expected_event_node_blobs)
    for node_path, expected_raw in expected_payload_node_blobs.items():
        previous_raw = all_expected_node_blobs.get(node_path)
        if previous_raw is not None and previous_raw != expected_raw:
            raise CatalogueTrustError(
                "EventLedger event and payload indexes produced conflicting bytes for one content-addressed node"
            )
        all_expected_node_blobs[node_path] = expected_raw
    all_child_node_candidates = (
        child_node_candidates | set(expected_payload_node_blobs)
    )
    if set(all_expected_node_blobs) != all_child_node_candidates:
        raise CatalogueTrustError(
            "EventLedger append node proof does not cover every generated child path"
        )
    for node_path in sorted(all_child_node_candidates):
        child_raw = _read_exact_commit_file(
            port,
            child_sha,
            node_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        parent_raw = _read_exact_commit_file(
            port,
            parent_sha,
            node_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if type(child_raw) is not bytes:
            raise CatalogueTrustError("child EventLedger append node is missing")
        if child_raw != all_expected_node_blobs[node_path]:
            raise CatalogueTrustError(
                "child EventLedger append node differs from deterministic parent path-copy output"
            )
        if parent_raw is None:
            expected_node_additions.add(node_path)
        elif parent_raw != child_raw:
            raise CatalogueTrustError(
                "content-addressed EventLedger append node changed immutable bytes"
            )
    exact_namespace_delta(EVENT_LEDGER_NODE_PATH_PREFIX, expected_node_additions)

    child_root_path = event_ledger_root_path(content_digest(child_root_bytes))
    exact_namespace_delta(EVENT_LEDGER_ROOT_PATH_PREFIX, {child_root_path})
    child_event_path = event_record_path(event_sha)
    exact_namespace_delta(EVENT_RECORD_PATH_PREFIX, {child_event_path})

    payload = {
        "child_commit_sha": child_sha,
        "child_event_sha256": event_sha,
        "child_event_root_sha256": content_digest(child_root_bytes),
        "event_index_tree_proofs": {
            name: {
                "added_node_candidates": proof["added_node_candidates"],
                "new_count": proof["new_count"],
                "new_root_sha256": proof["new_root_sha256"],
                "node_reads": proof["node_reads"],
                "old_count": proof["old_count"],
                "old_root_sha256": proof["old_root_sha256"],
                "unchanged_sibling_refs": proof["unchanged_sibling_refs"],
            }
            for name, proof in sorted(tree_proofs.items())
        },
        "parent_commit_sha": parent_sha,
        "parent_event_root_sha256": content_digest(parent_root_bytes),
        "payload_chunk_root_sha256": new_pair.payload_chunks.root.sha256,
        "payload_chunk_count": new_pair.payload_chunk_count,
        "payload_chunk_delta": {
            "inserted_reference_count": len(payload_insertions),
            "schema_version": child_payload_contract.schema_version,
            "node_reads": payload_tree_node_reads,
            "new_location_descriptor_count": len(expected_location_descriptor_paths),
            "new_chunk_file_count": sum(
                len(paths) for paths in expected_payload_chunk_paths.values()
            ),
        },
    }
    return {
        "sha256": content_digest(canonical_json_bytes(payload)),
        "node_reads": (
            sum(item["node_reads"] for item in tree_proofs.values())
            + payload_tree_node_reads
        ),
        "unchanged_sibling_refs": sum(
            item["unchanged_sibling_refs"] for item in tree_proofs.values()
        ),
        "payload_record": (
            payload_record if record_kind == "facet_assignment" else None
        ),
        "payload_chunk_delta": payload["payload_chunk_delta"],
    }

def _load_exact_lineage_head(
    port: Any,
    commit_sha: str,
    event_head: Mapping[str, Any],
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> tuple[
    dict[str, Any] | None,
    bytes | None,
    bytes | None,
    str | None,
    dict[str, str | None],
]:
    raw = _read_exact_commit_file(
        port,
        commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if raw is None:
        return None, None, None, None, {
            "assignment_event_sequence": None,
            "assignment_id": None,
            "reviewed_successor": None,
            "cardinality_group": None,
        }
    try:
        head = validate_facet_assignment_lineage_head(
            raw,
            expected_event_count=event_head["event_count"],
            expected_event_ledger_root_sha256=event_head["root_sha256"],
        )
    except Exception:
        raise CatalogueTrustError(
            "exact facet-assignment lineage HEAD is not anchored to its EventLedger root"
        ) from None
    root_raw = _read_exact_commit_file(
        port,
        commit_sha,
        head["lineage_root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(root_raw) is not bytes
        or content_digest(root_raw) != head["lineage_root_sha256"]
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root is missing or corrupt")
    root = _strict_json_object(root_raw, "exact facet-assignment lineage root descriptor")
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
        or root.get("format") != FACET_ASSIGNMENT_LINEAGE_FORMAT
        or type(root.get("schema_version")) is not int
        or root["schema_version"] != 1
        or root.get("assignment_event_sequence_key")
        != "sha256(domain-separated-assignment-event-sequence-v1)"
        or root.get("assignment_id_key")
        != "sha256(domain-separated-assignment-id-v1)"
        or root.get("reviewed_successor_key")
        != "sha256(domain-separated-assignment-predecessor-id-v1)"
        or root.get("cardinality_group_key")
        != "sha256(domain-separated-target-type-target-id-facet-id-v1)"
        or root.get("reference_path")
        != "sha256-content-addressed-lineage-reference-v1"
        or type(root.get("assignment_event_count")) is not int
        or root["assignment_event_count"] != head["assignment_event_count"]
        or type(root.get("last_assignment_event_sequence")) not in (int, type(None))
        or type(root.get("leaf_capacity")) is not int
        or root["leaf_capacity"] < 2
        or type(root.get("fanout")) is not int
        or root["fanout"] < 2
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root does not match its HEAD")
    count_fields = (
        "assignment_id_count",
        "reviewed_successor_count",
        "cardinality_group_count",
    )
    if any(type(root.get(field)) is not int or root[field] < 0 for field in count_fields):
        raise CatalogueTrustError("exact facet-assignment lineage root counts are malformed")
    if max(root[field] for field in count_fields) > root["assignment_event_count"]:
        raise CatalogueTrustError("exact facet-assignment lineage root counts exceed its event count")
    assignment_count = root["assignment_event_count"]
    last_sequence = root["last_assignment_event_sequence"]
    if (
        (assignment_count == 0 and last_sequence is not None)
        or (
            assignment_count > 0
            and (
                type(last_sequence) is not int
                or last_sequence < assignment_count
                or last_sequence > head["event_count"]
            )
        )
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root sequence tail is malformed")
    reference_fields = (
        ("assignment_event_sequence_root", assignment_count),
        ("assignment_id_root", root["assignment_id_count"]),
        ("reviewed_successor_root", root["reviewed_successor_count"]),
        ("cardinality_group_root", root["cardinality_group_count"]),
    )
    for field, expected_count in reference_fields:
        node_ref = root.get(field)
        if (
            type(node_ref) is not dict
            or set(node_ref) != {"count", "max", "min", "sha256"}
            or type(node_ref.get("sha256")) is not str
            or _SHA256_RE.fullmatch(node_ref["sha256"]) is None
            or type(node_ref.get("count")) is not int
            or node_ref["count"] != expected_count
        ):
            raise CatalogueTrustError("exact facet-assignment lineage root references are malformed")
        minimum = node_ref.get("min")
        maximum = node_ref.get("max")
        if expected_count == 0:
            if (minimum, maximum) != ("", ""):
                raise CatalogueTrustError("empty facet-assignment lineage root range is malformed")
        elif (
            type(minimum) is not str
            or type(maximum) is not str
            or _SHA256_RE.fullmatch(minimum) is None
            or _SHA256_RE.fullmatch(maximum) is None
            or minimum > maximum
        ):
            raise CatalogueTrustError("facet-assignment lineage root key range is malformed")
    root_digests = {
        "assignment_event_sequence": root["assignment_event_sequence_root"]["sha256"],
        "assignment_id": root["assignment_id_root"]["sha256"],
        "reviewed_successor": root["reviewed_successor_root"]["sha256"],
        "cardinality_group": root["cardinality_group_root"]["sha256"],
    }
    return head, raw, root_raw, head["lineage_root_sha256"], root_digests

def _verify_lineage_namespace_noop(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    *,
    parent_lineage_head_raw: bytes | None,
    child_lineage_head_raw: bytes | None,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> None:
    """Reject any Lineage node/root/reference mutation for a non-assignment event."""
    compare_trees = _current_catalogue_trust_capabilities(port)[6]
    if not callable(compare_trees):
        raise CatalogueTrustError(
            "Lineage continuity requires exact Git tree-delta enumeration"
        )
    for prefix in (
        FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
        FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    ):
        try:
            changed = compare_trees(
                parent_commit_sha,
                child_commit_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                max_changed_paths=MAX_CHANGED_NODE_PATHS,
            )
        except Exception:
            raise CatalogueTrustError(
                "Lineage exact namespace delta could not be enumerated"
            ) from None
        if changed != {}:
            raise CatalogueTrustError(
                "non-assignment successor changed the exact Lineage node/root/reference namespace"
            )
    try:
        changed_head = compare_trees(
            parent_commit_sha,
            child_commit_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            max_changed_paths=1,
        )
    except Exception:
        raise CatalogueTrustError("Lineage HEAD delta could not be enumerated") from None
    if parent_lineage_head_raw is None and child_lineage_head_raw is None:
        expected_head_delta: dict[str, str] = {}
    elif parent_lineage_head_raw is not None and child_lineage_head_raw is not None:
        if parent_lineage_head_raw == child_lineage_head_raw:
            raise CatalogueTrustError(
                "successor did not re-anchor the Lineage HEAD to its new EventLedger root"
            )
        expected_head_delta = {FACET_ASSIGNMENT_LINEAGE_HEAD_PATH: "modified"}
    else:
        raise CatalogueTrustError(
            "non-assignment successor changed Lineage sidecar presence"
        )
    if changed_head != expected_head_delta:
        raise CatalogueTrustError(
            "non-assignment successor Lineage HEAD tree delta is unexpected"
        )


def _verify_facet_assignment_lineage_index_append_delta(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_lineage_root_bytes: bytes | None,
    child_lineage_root_bytes: bytes,
    child_event: Mapping[str, Any],
    child_event_sha256: str,
    payload_record: Mapping[str, Any],
    parent_current: Mapping[str, Any],
    *,
    parent_lineage_head_raw: bytes | None,
    child_lineage_head_raw: bytes,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> dict[str, Any]:
    """Prove the exact bounded four-root Lineage append for one assignment event."""
    parent_sha = _require_git_sha(parent_commit_sha, "Lineage delta parent commit")
    child_sha = _require_git_sha(child_commit_sha, "Lineage delta child commit")
    trust_snapshot = _current_catalogue_trust_capabilities(port)
    if type(child_lineage_root_bytes) is not bytes or not child_lineage_root_bytes:
        raise CatalogueTrustError("child Lineage append root descriptor is missing")
    child_root_descriptor = _strict_json_object(
        child_lineage_root_bytes,
        "child Lineage append root descriptor",
    )
    if parent_lineage_root_bytes is None:
        try:
            old_index = FacetAssignmentLineageIndex.create_empty(
                leaf_capacity=child_root_descriptor.get("leaf_capacity"),
                fanout=child_root_descriptor.get("fanout"),
            )
        except Exception:
            raise CatalogueTrustError(
                "canonical empty parent Lineage index cannot be reconstructed"
            ) from None
    else:
        try:
            old_index = FacetAssignmentLineageIndex.from_root_descriptor(
                port,
                parent_sha,
                parent_lineage_root_bytes,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                network_backed=trust_snapshot[1],
                capabilities_captured=True,
                budgeted_reader=trust_snapshot[2],
            )
        except FacetAssignmentLineageError:
            raise CatalogueTrustError(
                "exact parent Lineage index group cannot be opened"
            ) from None
    try:
        new_index = FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            child_sha,
            child_lineage_root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            network_backed=trust_snapshot[1],
            capabilities_captured=True,
            budgeted_reader=trust_snapshot[2],
        )
    except FacetAssignmentLineageError:
        raise CatalogueTrustError(
            "exact child Lineage index group cannot be opened"
        ) from None

    sequence = child_event.get("sequence")
    event_sha = _require_sha256(child_event_sha256, "facet-assignment event digest")
    assignment_sha = _require_sha256(
        child_event.get("payload_sha256"),
        "facet-assignment payload digest",
    )
    if (
        type(sequence) is not int
        or sequence < 1
        or new_index.assignment_event_count != old_index.assignment_event_count + 1
        or new_index.last_assignment_event_sequence != sequence
    ):
        raise CatalogueTrustError(
            "facet-assignment Lineage root does not append exactly the child event sequence"
        )
    if (
        old_index.assignment_sequences.leaf_capacity
        != new_index.assignment_sequences.leaf_capacity
        or old_index.assignment_sequences.fanout != new_index.assignment_sequences.fanout
    ):
        raise CatalogueTrustError("Lineage append changed its configured B+ tree geometry")

    if (
        payload_record.get("format") != "sfra.facet-assignment.v1"
        or type(payload_record.get("schema_version")) is not int
        or payload_record.get("schema_version") != 1
    ):
        raise CatalogueTrustError(
            "facet-assignment payload format or schema version is unsupported"
        )
    assignment_id = payload_record.get("assignment_id")
    event_target = child_event.get("target")
    if (
        type(event_target) is not dict
        or set(event_target) != {"target_id", "target_type"}
        or event_target.get("target_type") != "facet_assignment"
        or event_target.get("target_id") != assignment_id
    ):
        raise CatalogueTrustError(
            "facet-assignment EventLedger target does not bind the exact logical assignment ID"
        )
    try:
        derived_assignment_id = logical_record_id(payload_record, "assignment_id")
    except Exception:
        raise CatalogueTrustError("facet-assignment logical ID cannot be derived") from None
    if (
        type(assignment_id) is not str
        or _SHA256_RE.fullmatch(assignment_id) is None
        or assignment_id != derived_assignment_id
    ):
        raise CatalogueTrustError(
            "facet-assignment payload logical ID is not bound to its exact object"
        )

    taxonomy_pointer = parent_current.get("taxonomy")
    if type(taxonomy_pointer) is not dict:
        raise CatalogueTrustError("parent Catalogue taxonomy pointer is malformed")
    taxonomy_id = taxonomy_pointer.get("taxonomy_id")
    taxonomy_version = taxonomy_pointer.get("version")
    taxonomy_status = taxonomy_pointer.get("status")
    taxonomy_path = taxonomy_pointer.get("path")
    taxonomy_sha = taxonomy_pointer.get("sha256")
    if (
        type(taxonomy_id) is not str
        or not taxonomy_id
        or type(taxonomy_version) is not int
        or taxonomy_version < 1
        or taxonomy_status not in {"draft", "review", "active", "retired"}
        or type(taxonomy_path) is not str
        or not taxonomy_path.startswith("memory/v1/taxonomy/")
        or ".." in taxonomy_path.split("/")
        or type(taxonomy_sha) is not str
        or _SHA256_REF_RE.fullmatch(taxonomy_sha) is None
    ):
        raise CatalogueTrustError(
            "parent Catalogue taxonomy pointer cannot anchor the assignment event"
        )
    taxonomy_raw = _read_exact_commit_file(
        port,
        parent_sha,
        taxonomy_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if type(taxonomy_raw) is not bytes or content_digest(taxonomy_raw) != taxonomy_sha:
        raise CatalogueTrustError(
            "event-time taxonomy snapshot is missing or corrupt at the exact parent commit"
        )
    taxonomy = _strict_json_object(taxonomy_raw, "exact event-time taxonomy snapshot")
    if (
        taxonomy.get("taxonomy_id") != taxonomy_id
        or type(taxonomy.get("version")) is not int
        or taxonomy["version"] != taxonomy_version
        or taxonomy.get("status") != taxonomy_status
    ):
        raise CatalogueTrustError(
            "exact event-time taxonomy snapshot disagrees with the parent Catalogue pointer"
        )
    assignment_taxonomy = payload_record.get("taxonomy")
    if (
        type(assignment_taxonomy) is not dict
        or assignment_taxonomy.get("taxonomy_id") != taxonomy_id
        or assignment_taxonomy.get("version") != taxonomy_version
        or assignment_taxonomy.get("taxonomy_sha256") != taxonomy_sha
    ):
        raise CatalogueTrustError(
            "facet-assignment payload is not bound to the exact event-time taxonomy"
        )
    try:
        validate_taxonomy(taxonomy)
        validate_facet_assignment(payload_record, taxonomy)
    except FacetValidationError:
        raise CatalogueTrustError(
            "facet-assignment payload fails exact taxonomy validation"
        ) from None
    facet_id = payload_record.get("facet_id")
    facet = next(
        (
            item for item in taxonomy.get("facets", [])
            if type(item) is dict and item.get("facet_id") == facet_id
        ),
        None,
    )
    if type(facet) is not dict:
        raise CatalogueTrustError("facet-assignment payload references an unknown taxonomy facet")
    cardinality_one = facet.get("cardinality") == "one"

    sequence_key = facet_assignment_sequence_key(sequence)
    old_sequence_value = old_index.assignment_sequences.get(sequence_key)
    child_reference_sha = new_index.assignment_sequences.get(sequence_key)
    if old_sequence_value is not None or (
        type(child_reference_sha) is not str
        or _SHA256_RE.fullmatch(child_reference_sha) is None
    ):
        raise CatalogueTrustError(
            "facet-assignment sequence root does not contain one new exact reference"
        )
    reference_path = facet_assignment_lineage_reference_path(child_reference_sha)
    reference_raw = _read_exact_commit_file(
        port,
        child_sha,
        reference_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(reference_raw) is not bytes
        or content_digest(reference_raw) != child_reference_sha
    ):
        raise CatalogueTrustError(
            "child facet-assignment reference blob is missing or corrupt"
        )
    try:
        reference = FacetAssignmentLineageReference.from_bytes(reference_raw)
    except FacetAssignmentLineageError:
        raise CatalogueTrustError(
            "child facet-assignment reference blob is malformed"
        ) from None
    if (
        reference.sequence != sequence
        or reference.event_sha256 != event_sha
        or reference.assignment_sha256 != assignment_sha
    ):
        raise CatalogueTrustError(
            "child facet-assignment reference is not bound to its exact event and payload"
        )
    parent_reference_raw = _read_exact_commit_file(
        port,
        parent_sha,
        reference_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if parent_reference_raw is not None:
        raise CatalogueTrustError(
            "new facet-assignment reference unexpectedly exists in the exact parent commit"
        )

    def read_assignment_object(commit_sha: str, digest: str) -> dict[str, Any]:
        _require_sha256(digest, "lineage assignment payload digest")
        raw = _read_exact_commit_file(
            port,
            commit_sha,
            event_payload_object_path(digest),
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if type(raw) is not bytes or content_digest(raw) != digest:
            raise CatalogueTrustError(
                "referenced facet-assignment immutable object is missing or corrupt"
            )
        return _strict_json_object(raw, "referenced facet-assignment immutable object")

    assignment_id_key = facet_assignment_id_key(assignment_id)
    old_assignment_reference = old_index.get_assignment_reference(assignment_id)
    if old_assignment_reference is None:
        assignment_id_entry: tuple[str, str] | None = (
            assignment_id_key,
            child_reference_sha,
        )
        if new_index.assignment_ids.get(assignment_id_key) != child_reference_sha:
            raise CatalogueTrustError(
                "child assignment-ID root does not add the first immutable assignment reference"
            )
    else:
        if (
            old_assignment_reference.assignment_sha256 != assignment_sha
            or old_assignment_reference.sequence >= sequence
            or new_index.get_assignment_reference(assignment_id) != old_assignment_reference
        ):
            raise CatalogueTrustError(
                "child assignment-ID root changed an existing immutable logical assignment"
            )
        assignment_id_entry = None

    reviewed_states = {"confirmed", "rejected", "disputed"}
    assignment_state = payload_record.get("state")
    reviewed_successor_entry: tuple[str, str] | None = None
    if assignment_state in reviewed_states:
        predecessor_id = payload_record.get("supersedes")
        if type(predecessor_id) is not str or _SHA256_RE.fullmatch(predecessor_id) is None:
            raise CatalogueTrustError("reviewed facet assignment has no valid predecessor ID")
        predecessor_reference = old_index.get_assignment_reference(predecessor_id)
        if predecessor_reference is None or predecessor_reference.sequence >= sequence:
            raise CatalogueTrustError(
                "reviewed facet assignment predecessor is missing or not earlier than its event"
            )
        predecessor = read_assignment_object(parent_sha, predecessor_reference.assignment_sha256)
        if predecessor.get("assignment_id") != predecessor_id:
            raise CatalogueTrustError(
                "reviewed facet assignment predecessor object has a different logical ID"
            )
        actor = child_event.get("actor")
        if type(actor) is not dict:
            raise CatalogueTrustError("reviewed facet assignment event actor is malformed")
        try:
            validate_assignment_review_transition(
                payload_record,
                [predecessor],
                actor_type=actor.get("actor_type"),
                actor_id=actor.get("actor_id"),
                event_created_at=child_event.get("created_at"),
            )
        except FacetValidationError:
            raise CatalogueTrustError(
                "reviewed facet assignment does not validly supersede its exact predecessor"
            ) from None
        predecessor_key = facet_assignment_predecessor_key(predecessor_id)
        if old_index.get_reviewed_successor_reference(predecessor_id) is not None:
            raise CatalogueTrustError(
                "reviewed facet assignment predecessor already has a successor"
            )
        if new_index.get_reviewed_successor_reference(predecessor_id) != reference:
            raise CatalogueTrustError(
                "child reviewed-successor root does not point to the exact appended reference"
            )
        reviewed_successor_entry = (predecessor_key, child_reference_sha)
    elif new_index.reviewed_successors.root != old_index.reviewed_successors.root:
        raise CatalogueTrustError(
            "non-review facet assignment changed the reviewed-successor index"
        )

    group_key = cardinality_group_key_for_assignment(
        payload_record,
        cardinality_one=cardinality_one,
    )
    cardinality_group_entry: tuple[str, str] | None = None
    if group_key is not None:
        try:
            validate_cardinality_one_assignment(
                old_index,
                payload_record,
                cardinality_one=True,
                load_assignment=lambda digest: read_assignment_object(parent_sha, digest),
            )
        except FacetAssignmentLineageError:
            raise CatalogueTrustError(
                "facet-assignment conflicts with its prior exact cardinality representative"
            ) from None
        old_group_reference = old_index.get_cardinality_representative(group_key)
        if old_group_reference is None:
            if new_index.get_cardinality_representative(group_key) != reference:
                raise CatalogueTrustError(
                    "child cardinality-group root does not add the exact new representative"
                )
            cardinality_group_entry = (group_key, child_reference_sha)
        elif new_index.get_cardinality_representative(group_key) != old_group_reference:
            raise CatalogueTrustError(
                "child cardinality-group root changed an existing representative"
            )
    elif new_index.cardinality_groups.root != old_index.cardinality_groups.root:
        raise CatalogueTrustError(
            "non-cardinality-one facet assignment changed the cardinality-group index"
        )

    compare_trees = trust_snapshot[6]
    if not callable(compare_trees):
        raise CatalogueTrustError(
            "Lineage append delta requires exact Git tree-delta enumeration"
        )

    def exact_namespace_delta(prefix: str, expected: set[str]) -> None:
        try:
            changed = compare_trees(
                parent_sha,
                child_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                max_changed_paths=MAX_CHANGED_NODE_PATHS,
            )
        except Exception:
            raise CatalogueTrustError(
                "Lineage exact namespace delta could not be enumerated"
            ) from None
        if (
            type(changed) is not dict
            or len(changed) > MAX_CHANGED_NODE_PATHS
            or any(
                type(path) is not str
                or not path.startswith(prefix)
                or status != "added"
                for path, status in changed.items()
            )
            or set(changed) != expected
        ):
            raise CatalogueTrustError(
                "Lineage namespace delta contains an unexpected addition, modification or deletion"
            )

    try:
        changed_head = compare_trees(
            parent_sha,
            child_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            max_changed_paths=1,
        )
    except Exception:
        raise CatalogueTrustError("Lineage HEAD delta could not be enumerated") from None
    expected_head_status = (
        "added" if parent_lineage_head_raw is None else "modified"
    )
    if changed_head != {FACET_ASSIGNMENT_LINEAGE_HEAD_PATH: expected_head_status}:
        raise CatalogueTrustError(
            "Lineage HEAD tree delta is not one exact sidecar update"
        )

    expected_trees = (
        (
            "assignment_event_sequence",
            old_index.assignment_sequences,
            new_index.assignment_sequences,
            (sequence_key, child_reference_sha),
        ),
        (
            "assignment_id",
            old_index.assignment_ids,
            new_index.assignment_ids,
            assignment_id_entry,
        ),
        (
            "reviewed_successor",
            old_index.reviewed_successors,
            new_index.reviewed_successors,
            reviewed_successor_entry,
        ),
        (
            "cardinality_group",
            old_index.cardinality_groups,
            new_index.cardinality_groups,
            cardinality_group_entry,
        ),
    )
    tree_proofs: dict[str, Any] = {}
    child_node_candidates: set[str] = set()
    node_reads_used = 0

    def prove_mapping_tree_append(
        old_tree: Any,
        new_tree: Any,
        expected_entry: tuple[str, str] | None,
        *,
        max_node_reads: int,
    ) -> dict[str, Any]:
        old_virtual_empty = (
            old_tree._read_port is None
            and old_tree._read_commit_sha is None
            and old_tree.root.count == 0
        )
        if (
            type(old_tree) is not PersistentBPlusTree
            or type(new_tree) is not PersistentBPlusTree
            or (not old_virtual_empty and (
                old_tree._read_commit_sha != parent_sha
                or old_tree._read_port is not port
            ))
            or new_tree._read_commit_sha != child_sha
            or new_tree._read_port is not port
            or old_tree.kind != "mapping"
            or new_tree.kind != "mapping"
            or old_tree.leaf_capacity != new_tree.leaf_capacity
            or old_tree.fanout != new_tree.fanout
            or type(max_node_reads) is not int
            or (expected_entry is not None and not 1 <= max_node_reads <= MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS)
        ):
            raise CatalogueTrustError(
                "Lineage append tree is not bound to its exact shared commit snapshot"
            )
        if expected_entry is None:
            if old_tree.root != new_tree.root:
                raise CatalogueTrustError(
                    "Lineage mapping root changed without its expected logical insertion"
                )
            # When the parent has no Lineage sidecar, all four empty roots are
            # virtual in-memory values. The first sidecar commit must still
            # materialize the canonical empty leaf for an unchanged index.
            # Count that one child-root read and include its path in the exact
            # node-namespace delta; otherwise the first assignment would look
            # like an unreferenced orphan even though the root descriptor names it.
            if old_virtual_empty:
                if max_node_reads < 1:
                    raise CatalogueTrustError(
                        "Lineage append proof exceeded its B+ node-read ceiling"
                    )
                try:
                    node = new_tree._load(new_tree.root, is_root=True)
                except Exception:
                    raise CatalogueTrustError(
                        "first Lineage sidecar empty root is missing or malformed"
                    ) from None
                if (
                    node.get("leaf") is not True
                    or node.get("entries") != []
                    or new_tree.root.count != 0
                ):
                    raise CatalogueTrustError(
                        "first Lineage sidecar unchanged index is not its canonical empty leaf"
                    )
                return {
                    "added_node_candidates": [
                        facet_assignment_lineage_node_path(new_tree.root.sha256)
                    ],
                    "node_reads": 1,
                    "unchanged_sibling_refs": 0,
                    "old_root_sha256": old_tree.root.sha256,
                    "new_root_sha256": new_tree.root.sha256,
                    "old_count": old_tree.root.count,
                    "new_count": new_tree.root.count,
                    "old_height": 0,
                    "new_height": 0,
                }
            return {
                "added_node_candidates": [],
                "node_reads": 0,
                "unchanged_sibling_refs": 0,
                "old_root_sha256": old_tree.root.sha256,
                "new_root_sha256": new_tree.root.sha256,
                "old_count": old_tree.root.count,
                "new_count": new_tree.root.count,
                "old_height": 0,
                "new_height": 0,
            }
        expected_key, expected_value = expected_entry
        if (
            type(expected_key) is not str
            or _SHA256_RE.fullmatch(expected_key) is None
            or type(expected_value) is not str
            or _SHA256_RE.fullmatch(expected_value) is None
            or old_tree.root == new_tree.root
        ):
            raise CatalogueTrustError("Lineage mapping insertion descriptor is malformed")

        visited: set[tuple[str | None, str, str]] = set()
        child_paths: set[str] = set()
        sibling_refs = 0

        def read_node(tree: Any, ref: NodeRef, *, is_root: bool) -> dict[str, Any]:
            commit_sha = getattr(tree, "_read_commit_sha", None)
            node = tree._load(ref, is_root=is_root)
            visited.add((commit_sha, tree.kind, ref.sha256))
            if commit_sha == child_sha:
                child_paths.add(facet_assignment_lineage_node_path(ref.sha256))
            if len(visited) > max_node_reads:
                raise CatalogueTrustError(
                    "Lineage append proof exceeded its B+ node-read ceiling"
                )
            return node

        def parse_ref(value: Any) -> NodeRef:
            try:
                return PersistentCatalogueIndexReader._parse_ref(
                    value,
                    "Lineage append child",
                )
            except CatalogueIndexError:
                raise CatalogueTrustError(
                    "Lineage append child reference is malformed"
                ) from None

        def tree_height(tree: Any) -> int:
            ref = tree.root
            depth = 0
            is_root = True
            while True:
                node = read_node(tree, ref, is_root=is_root)
                if node["leaf"] is True:
                    return depth
                children = node.get("children")
                if type(children) is not list or not children:
                    raise CatalogueTrustError(
                        "Lineage append tree contains an empty internal node"
                    )
                ref = parse_ref(children[0])
                depth += 1
                is_root = False
                if depth > MAX_INDEX_TREE_HEIGHT:
                    raise CatalogueTrustError(
                        "Lineage append tree exceeds the configured height limit"
                    )

        def prove_node(
            old_ref: NodeRef,
            new_refs: list[NodeRef],
            *,
            old_is_root: bool,
            new_refs_are_root: bool,
            depth: int,
        ) -> None:
            nonlocal sibling_refs
            if depth > MAX_INDEX_TREE_HEIGHT or not 1 <= len(new_refs) <= 2:
                raise CatalogueTrustError(
                    "Lineage append path-copy replacement exceeds its structural bound"
                )
            old_node = read_node(old_tree, old_ref, is_root=old_is_root)
            new_nodes = [
                read_node(
                    new_tree,
                    ref,
                    is_root=new_refs_are_root and len(new_refs) == 1,
                )
                for ref in new_refs
            ]
            if type(old_node.get("leaf")) is not bool or any(
                type(node.get("leaf")) is not bool for node in new_nodes
            ):
                raise CatalogueTrustError("Lineage append node leaf marker is malformed")
            if old_node["leaf"] is True:
                if any(node["leaf"] is not True for node in new_nodes):
                    raise CatalogueTrustError(
                        "Lineage append leaf was replaced by an internal node"
                    )
                old_entries = old_node.get("entries")
                if type(old_entries) is not list:
                    raise CatalogueTrustError(
                        "parent Lineage append leaf entries are malformed"
                    )
                new_entries = [
                    entry
                    for node in new_nodes
                    for entry in node.get("entries", [])
                ]
                expected_entries = sorted(
                    list(old_entries) + [[expected_key, expected_value]],
                    key=lambda entry: entry[0],
                )
                if new_entries != expected_entries:
                    raise CatalogueTrustError(
                        "Lineage append leaf is not exactly one expected insertion"
                    )
                return
            if any(node["leaf"] is not False for node in new_nodes):
                raise CatalogueTrustError(
                    "Lineage append internal node was replaced by a leaf"
                )
            old_children = old_node.get("children")
            if type(old_children) is not list or not old_children:
                raise CatalogueTrustError(
                    "parent Lineage append child list is malformed"
                )
            new_children: list[dict[str, Any]] = []
            for node in new_nodes:
                children = node.get("children")
                if type(children) is not list or not children:
                    raise CatalogueTrustError(
                        "child Lineage append child list is malformed"
                    )
                new_children.extend(children)
            replacements: list[tuple[int, int]] = []
            for index in range(len(old_children)):
                for replacement_length in (1, 2):
                    if len(new_children) != len(old_children) - 1 + replacement_length:
                        continue
                    if (
                        new_children[:index] == old_children[:index]
                        and new_children[index + replacement_length:]
                        == old_children[index + 1:]
                    ):
                        replacements.append((index, replacement_length))
            if len(replacements) != 1:
                raise CatalogueTrustError(
                    "Lineage append changed an untouched sibling reference or has an ambiguous path"
                )
            index, replacement_length = replacements[0]
            sibling_refs += len(old_children) - 1
            old_changed = parse_ref(old_children[index])
            new_changed = [
                parse_ref(value)
                for value in new_children[index:index + replacement_length]
            ]
            prove_node(
                old_changed,
                new_changed,
                old_is_root=False,
                new_refs_are_root=False,
                depth=depth + 1,
            )

        old_height = tree_height(old_tree)
        new_height = tree_height(new_tree)
        if new_height == old_height:
            prove_node(
                old_tree.root,
                [new_tree.root],
                old_is_root=True,
                new_refs_are_root=True,
                depth=0,
            )
        elif new_height == old_height + 1:
            root_node = read_node(new_tree, new_tree.root, is_root=True)
            root_children = root_node.get("children")
            if (
                root_node.get("leaf") is not False
                or type(root_children) is not list
                or len(root_children) != 2
            ):
                raise CatalogueTrustError(
                    "Lineage append root split must contain exactly two children"
                )
            prove_node(
                old_tree.root,
                [parse_ref(value) for value in root_children],
                old_is_root=True,
                new_refs_are_root=False,
                depth=0,
            )
        else:
            raise CatalogueTrustError("Lineage append changed B+ height by more than one")
        return {
            "added_node_candidates": sorted(child_paths),
            "node_reads": len(visited),
            "unchanged_sibling_refs": sibling_refs,
            "old_root_sha256": old_tree.root.sha256,
            "new_root_sha256": new_tree.root.sha256,
            "old_count": old_tree.root.count,
            "new_count": new_tree.root.count,
            "old_height": old_height,
            "new_height": new_height,
        }

    for name, old_tree, new_tree, expected_entry in expected_trees:
        remaining = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS - node_reads_used
        try:
            proof = prove_mapping_tree_append(
                old_tree,
                new_tree,
                expected_entry,
                max_node_reads=remaining,
            )
        except CatalogueTrustError:
            raise
        except (CatalogueIndexError, FacetAssignmentLineageError, ValueError, TypeError, KeyError):
            raise CatalogueTrustError(
                "Lineage append path-copy proof failed strict node validation"
            ) from None
        tree_proofs[name] = proof
        node_reads_used += proof["node_reads"]
        child_node_candidates.update(proof["added_node_candidates"])

    def exact_namespace_delta(prefix: str, expected: set[str]) -> None:
        try:
            changed = compare_trees(
                parent_sha,
                child_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                max_changed_paths=MAX_CHANGED_NODE_PATHS,
            )
        except Exception:
            raise CatalogueTrustError(
                "Lineage exact namespace delta could not be enumerated"
            ) from None
        if (
            type(changed) is not dict
            or len(changed) > MAX_CHANGED_NODE_PATHS
            or any(
                type(path) is not str
                or not path.startswith(prefix)
                or status != "added"
                for path, status in changed.items()
            )
            or set(changed) != expected
        ):
            raise CatalogueTrustError(
                "Lineage namespace delta contains an unexpected addition, modification or deletion"
            )

    try:
        changed_head = compare_trees(
            parent_sha,
            child_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            max_changed_paths=1,
        )
    except Exception:
        raise CatalogueTrustError("Lineage HEAD delta could not be enumerated") from None
    expected_head_status = (
        "added" if parent_lineage_head_raw is None else "modified"
    )
    if changed_head != {FACET_ASSIGNMENT_LINEAGE_HEAD_PATH: expected_head_status}:
        raise CatalogueTrustError(
            "Lineage HEAD tree delta is not one exact sidecar update"
        )

    expected_trees = (
        (
            "assignment_event_sequence",
            old_index.assignment_sequences,
            new_index.assignment_sequences,
            (sequence_key, child_reference_sha),
        ),
        (
            "assignment_id",
            old_index.assignment_ids,
            new_index.assignment_ids,
            assignment_id_entry,
        ),
        (
            "reviewed_successor",
            old_index.reviewed_successors,
            new_index.reviewed_successors,
            reviewed_successor_entry,
        ),
        (
            "cardinality_group",
            old_index.cardinality_groups,
            new_index.cardinality_groups,
            cardinality_group_entry,
        ),
    )
    tree_proofs: dict[str, Any] = {}
    child_node_candidates: set[str] = set()
    node_reads_used = 0

    def prove_mapping_tree_append(
        old_tree: Any,
        new_tree: Any,
        expected_entry: tuple[str, str] | None,
        *,
        max_node_reads: int,
    ) -> dict[str, Any]:
        old_virtual_empty = (
            old_tree._read_port is None
            and old_tree._read_commit_sha is None
            and old_tree.root.count == 0
        )
        if (
            type(old_tree) is not PersistentBPlusTree
            or type(new_tree) is not PersistentBPlusTree
            or (not old_virtual_empty and (
                old_tree._read_commit_sha != parent_sha
                or old_tree._read_port is not port
            ))
            or new_tree._read_commit_sha != child_sha
            or new_tree._read_port is not port
            or old_tree.kind != "mapping"
            or new_tree.kind != "mapping"
            or old_tree.leaf_capacity != new_tree.leaf_capacity
            or old_tree.fanout != new_tree.fanout
            or type(max_node_reads) is not int
            or (expected_entry is not None and not 1 <= max_node_reads <= MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS)
        ):
            raise CatalogueTrustError(
                "Lineage append tree is not bound to its exact shared commit snapshot"
            )
        if expected_entry is None:
            if old_tree.root != new_tree.root:
                raise CatalogueTrustError(
                    "Lineage mapping root changed without its expected logical insertion"
                )
            return {
                "added_node_candidates": [],
                "node_reads": 0,
                "unchanged_sibling_refs": 0,
                "old_root_sha256": old_tree.root.sha256,
                "new_root_sha256": new_tree.root.sha256,
                "old_count": old_tree.root.count,
                "new_count": new_tree.root.count,
                "old_height": 0,
                "new_height": 0,
            }
        expected_key, expected_value = expected_entry
        if (
            type(expected_key) is not str
            or _SHA256_RE.fullmatch(expected_key) is None
            or type(expected_value) is not str
            or _SHA256_RE.fullmatch(expected_value) is None
            or old_tree.root == new_tree.root
        ):
            raise CatalogueTrustError("Lineage mapping insertion descriptor is malformed")

        visited: set[tuple[str | None, str, str]] = set()
        child_paths: set[str] = set()
        sibling_refs = 0

        def read_node(tree: Any, ref: NodeRef, *, is_root: bool) -> dict[str, Any]:
            commit_sha = getattr(tree, "_read_commit_sha", None)
            node = tree._load(ref, is_root=is_root)
            visited.add((commit_sha, tree.kind, ref.sha256))
            if commit_sha == child_sha:
                child_paths.add(facet_assignment_lineage_node_path(ref.sha256))
            if len(visited) > max_node_reads:
                raise CatalogueTrustError(
                    "Lineage append proof exceeded its B+ node-read ceiling"
                )
            return node

        def parse_ref(value: Any) -> NodeRef:
            try:
                return PersistentCatalogueIndexReader._parse_ref(
                    value,
                    "Lineage append child",
                )
            except CatalogueIndexError:
                raise CatalogueTrustError(
                    "Lineage append child reference is malformed"
                ) from None

        def tree_height(tree: Any) -> int:
            ref = tree.root
            depth = 0
            is_root = True
            while True:
                node = read_node(tree, ref, is_root=is_root)
                if node["leaf"] is True:
                    return depth
                children = node.get("children")
                if type(children) is not list or not children:
                    raise CatalogueTrustError(
                        "Lineage append tree contains an empty internal node"
                    )
                ref = parse_ref(children[0])
                depth += 1
                is_root = False
                if depth > MAX_INDEX_TREE_HEIGHT:
                    raise CatalogueTrustError(
                        "Lineage append tree exceeds the configured height limit"
                    )

        def prove_node(
            old_ref: NodeRef,
            new_refs: list[NodeRef],
            *,
            old_is_root: bool,
            new_refs_are_root: bool,
            depth: int,
        ) -> None:
            nonlocal sibling_refs
            if depth > MAX_INDEX_TREE_HEIGHT or not 1 <= len(new_refs) <= 2:
                raise CatalogueTrustError(
                    "Lineage append path-copy replacement exceeds its structural bound"
                )
            old_node = read_node(old_tree, old_ref, is_root=old_is_root)
            new_nodes = [
                read_node(
                    new_tree,
                    ref,
                    is_root=new_refs_are_root and len(new_refs) == 1,
                )
                for ref in new_refs
            ]
            if type(old_node.get("leaf")) is not bool or any(
                type(node.get("leaf")) is not bool for node in new_nodes
            ):
                raise CatalogueTrustError("Lineage append node leaf marker is malformed")
            if old_node["leaf"] is True:
                if any(node["leaf"] is not True for node in new_nodes):
                    raise CatalogueTrustError(
                        "Lineage append leaf was replaced by an internal node"
                    )
                old_entries = old_node.get("entries")
                if type(old_entries) is not list:
                    raise CatalogueTrustError(
                        "parent Lineage append leaf entries are malformed"
                    )
                new_entries = [
                    entry
                    for node in new_nodes
                    for entry in node.get("entries", [])
                ]
                expected_entries = sorted(
                    list(old_entries) + [[expected_key, expected_value]],
                    key=lambda entry: entry[0],
                )
                if new_entries != expected_entries:
                    raise CatalogueTrustError(
                        "Lineage append leaf is not exactly one expected insertion"
                    )
                return
            if any(node["leaf"] is not False for node in new_nodes):
                raise CatalogueTrustError(
                    "Lineage append internal node was replaced by a leaf"
                )
            old_children = old_node.get("children")
            if type(old_children) is not list or not old_children:
                raise CatalogueTrustError(
                    "parent Lineage append child list is malformed"
                )
            new_children: list[dict[str, Any]] = []
            for node in new_nodes:
                children = node.get("children")
                if type(children) is not list or not children:
                    raise CatalogueTrustError(
                        "child Lineage append child list is malformed"
                    )
                new_children.extend(children)
            replacements: list[tuple[int, int]] = []
            for index in range(len(old_children)):
                for replacement_length in (1, 2):
                    if len(new_children) != len(old_children) - 1 + replacement_length:
                        continue
                    if (
                        new_children[:index] == old_children[:index]
                        and new_children[index + replacement_length:]
                        == old_children[index + 1:]
                    ):
                        replacements.append((index, replacement_length))
            if len(replacements) != 1:
                raise CatalogueTrustError(
                    "Lineage append changed an untouched sibling reference or has an ambiguous path"
                )
            index, replacement_length = replacements[0]
            sibling_refs += len(old_children) - 1
            old_changed = parse_ref(old_children[index])
            new_changed = [
                parse_ref(value)
                for value in new_children[index:index + replacement_length]
            ]
            prove_node(
                old_changed,
                new_changed,
                old_is_root=False,
                new_refs_are_root=False,
                depth=depth + 1,
            )

        old_height = tree_height(old_tree)
        new_height = tree_height(new_tree)
        if new_height == old_height:
            prove_node(
                old_tree.root,
                [new_tree.root],
                old_is_root=True,
                new_refs_are_root=True,
                depth=0,
            )
        elif new_height == old_height + 1:
            root_node = read_node(new_tree, new_tree.root, is_root=True)
            root_children = root_node.get("children")
            if (
                root_node.get("leaf") is not False
                or type(root_children) is not list
                or len(root_children) != 2
            ):
                raise CatalogueTrustError(
                    "Lineage append root split must contain exactly two children"
                )
            prove_node(
                old_tree.root,
                [parse_ref(value) for value in root_children],
                old_is_root=True,
                new_refs_are_root=False,
                depth=0,
            )
        else:
            raise CatalogueTrustError("Lineage append changed B+ height by more than one")
        return {
            "added_node_candidates": sorted(child_paths),
            "node_reads": len(visited),
            "unchanged_sibling_refs": sibling_refs,
            "old_root_sha256": old_tree.root.sha256,
            "new_root_sha256": new_tree.root.sha256,
            "old_count": old_tree.root.count,
            "new_count": new_tree.root.count,
            "old_height": old_height,
            "new_height": new_height,
        }

    for name, old_tree, new_tree, expected_entry in expected_trees:
        remaining = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS - node_reads_used
        try:
            proof = prove_mapping_tree_append(
                old_tree,
                new_tree,
                expected_entry,
                max_node_reads=remaining,
            )
        except CatalogueTrustError:
            raise
        except (CatalogueIndexError, FacetAssignmentLineageError, ValueError, TypeError, KeyError):
            raise CatalogueTrustError(
                "Lineage append path-copy proof failed strict node validation"
            ) from None
        tree_proofs[name] = proof
        node_reads_used += proof["node_reads"]
        child_node_candidates.update(proof["added_node_candidates"])

    def exact_namespace_delta(prefix: str, expected: set[str]) -> None:
        try:
            changed = compare_trees(
                parent_sha,
                child_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                max_changed_paths=MAX_CHANGED_NODE_PATHS,
            )
        except Exception:
            raise CatalogueTrustError(
                "Lineage exact namespace delta could not be enumerated"
            ) from None
        if (
            type(changed) is not dict
            or len(changed) > MAX_CHANGED_NODE_PATHS
            or any(
                type(path) is not str
                or not path.startswith(prefix)
                or status != "added"
                for path, status in changed.items()
            )
            or set(changed) != expected
        ):
            raise CatalogueTrustError(
                "Lineage namespace delta contains an unexpected addition, modification or deletion"
            )

    expected_node_additions: set[str] = set()
    for node_path in child_node_candidates:
        child_raw = _read_exact_commit_file(
            port,
            child_sha,
            node_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        parent_raw = _read_exact_commit_file(
            port,
            parent_sha,
            node_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if type(child_raw) is not bytes:
            raise CatalogueTrustError("child Lineage append node is missing")
        if parent_raw is None:
            expected_node_additions.add(node_path)
        elif parent_raw != child_raw:
            raise CatalogueTrustError(
                "content-addressed Lineage append node changed immutable bytes"
            )
    exact_namespace_delta(
        FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
        expected_node_additions,
    )
    child_root_path = facet_assignment_lineage_root_path(
        content_digest(child_lineage_root_bytes)
    )
    exact_namespace_delta(
        FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
        {child_root_path},
    )
    exact_namespace_delta(
        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
        {reference_path},
    )
    proof_payload = {
        "assignment_id": assignment_id,
        "assignment_sha256": assignment_sha,
        "child_commit_sha": child_sha,
        "child_lineage_root_sha256": content_digest(child_lineage_root_bytes),
        "event_sequence": sequence,
        "event_sha256": event_sha,
        "parent_commit_sha": parent_sha,
        "parent_lineage_root_sha256": (
            None if parent_lineage_root_bytes is None
            else content_digest(parent_lineage_root_bytes)
        ),
        "reference_sha256": child_reference_sha,
        "taxonomy_sha256": taxonomy_sha,
        "tree_proofs": tree_proofs,
    }
    return {
        "sha256": content_digest(canonical_json_bytes(proof_payload)),
        "node_reads": sum(item["node_reads"] for item in tree_proofs.values()),
        "unchanged_sibling_refs": sum(
            item["unchanged_sibling_refs"] for item in tree_proofs.values()
        ),
        "tree_proofs": tree_proofs,
        "reference_sha256": child_reference_sha,
    }


def _verify_successor_event_ledger_transition(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_current: Mapping[str, Any],
    child_current: Mapping[str, Any],
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> dict[str, Any]:
    """Bind the child Store commit and both Auditor snapshots to exact index roots."""
    parent_head, parent_head_raw, parent_event_root_raw = _load_exact_event_ledger_head(
        port,
        parent_commit_sha,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    child_head, child_head_raw, child_event_root_raw = _load_exact_event_ledger_head(
        port,
        child_commit_sha,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    parent_generation = parent_current.get("generation")
    child_generation = child_current.get("generation")
    if (
        type(parent_generation) is not int
        or type(child_generation) is not int
        or parent_generation != parent_head["event_count"]
        or child_generation != child_head["event_count"]
        or child_head["event_count"] != parent_head["event_count"] + 1
        or child_head.get("previous_event_sha256") != parent_head.get("event_sha256")
    ):
        raise CatalogueTrustError(
            "successor EventLedger HEAD does not extend the exact parent event hash-chain tail"
        )

    def verify_catalogue_head(current: Mapping[str, Any], head: Mapping[str, Any]) -> None:
        catalogue_event_head = current.get("event_head")
        if head["event_count"] == 0:
            if catalogue_event_head is not None:
                raise CatalogueTrustError(
                    "empty EventLedger HEAD disagrees with the exact Catalogue event head"
                )
            return
        if (
            type(catalogue_event_head) is not dict
            or set(catalogue_event_head) != {"event_id", "event_sha256", "sequence"}
            or type(catalogue_event_head.get("event_id")) is not str
            or type(catalogue_event_head.get("event_sha256")) is not str
            or type(catalogue_event_head.get("sequence")) is not int
            or catalogue_event_head["sequence"] != head["event_count"]
            or catalogue_event_head["event_sha256"] != head["event_sha256"]
        ):
            raise CatalogueTrustError(
                "exact Catalogue event head disagrees with its EventLedger HEAD"
            )
        try:
            observed_event_id_key = event_id_key(catalogue_event_head["event_id"])
        except Exception:
            raise CatalogueTrustError(
                "exact Catalogue event head contains a malformed event ID"
            ) from None
        if observed_event_id_key != head["event_id_key"]:
            raise CatalogueTrustError(
                "exact Catalogue event head disagrees with its EventLedger HEAD"
            )

    verify_catalogue_head(parent_current, parent_head)
    verify_catalogue_head(child_current, child_head)

    child_event_raw = _read_exact_commit_file(
        port,
        child_commit_sha,
        event_record_path(child_head["event_sha256"]),
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(child_event_raw) is not bytes
        or content_digest(child_event_raw) != child_head["event_sha256"]
    ):
        raise CatalogueTrustError("successor EventLedger tail event is missing or corrupt")
    try:
        child_event = _validated_event_record(child_event_raw)
    except EventLedgerIndexError:
        raise CatalogueTrustError("successor EventLedger tail event envelope is malformed") from None
    metadata = child_event.get("metadata")
    record_kind = metadata.get("record_kind") if type(metadata) is dict else None
    event_types_by_record_kind = {
        "knowledge_record": {"knowledge_record_added"},
        "interaction_record": {"interaction_record_added", "decision_recorded"},
        "computation_artifact": {"computation_artifact_added"},
        "facet_assignment": {"facet_assignment_proposed", "facet_assignment_reviewed"},
    }
    try:
        observed_event_id_key = event_id_key(child_event["event_id"])
    except Exception:
        raise CatalogueTrustError("successor EventLedger tail event ID is malformed") from None
    if (
        observed_event_id_key != child_head["event_id_key"]
        or type(child_event.get("sequence")) is not int
        or child_event["sequence"] != child_head["event_count"]
        or child_event.get("previous_event_sha256")
        != child_head.get("previous_event_sha256")
        or type(record_kind) is not str
        or record_kind not in event_types_by_record_kind
        or child_event.get("event_type") not in event_types_by_record_kind.get(record_kind, set())
        or type(child_current.get("event_head")) is not dict
        or child_current["event_head"].get("event_id") != child_event["event_id"]
        or child_current.get("updated_at") != child_event.get("created_at")
    ):
        raise CatalogueTrustError(
            "successor tail event does not match its EventLedger event timestamp or exact Catalogue heads"
        )

    event_index_delta = _verify_event_ledger_index_append_delta(
        port,
        parent_commit_sha,
        child_commit_sha,
        parent_event_root_raw,
        child_event_root_raw,
        child_event,
        child_head["event_sha256"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )

    (
        parent_lineage,
        parent_lineage_raw,
        parent_lineage_root_raw,
        parent_lineage_root_sha,
        parent_lineage_root_digests,
    ) = _load_exact_lineage_head(
        port,
        parent_commit_sha,
        parent_head,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    (
        child_lineage,
        child_lineage_raw,
        child_lineage_root_raw,
        child_lineage_root_sha,
        child_lineage_root_digests,
    ) = _load_exact_lineage_head(
        port,
        child_commit_sha,
        child_head,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if record_kind != "facet_assignment" and (
        (parent_lineage is None) != (child_lineage is None)
    ):
        raise CatalogueTrustError(
            "successor changed facet-assignment lineage sidecar presence without an assignment event"
        )
    parent_assignment_count = (
        0 if parent_lineage is None else parent_lineage["assignment_event_count"]
    )
    if child_lineage is None:
        if record_kind == "facet_assignment" or parent_lineage is not None:
            raise CatalogueTrustError("successor facet-assignment lineage HEAD is missing")
        child_assignment_count = 0
    else:
        child_assignment_count = child_lineage["assignment_event_count"]
    expected_assignment_count = parent_assignment_count + (
        1 if record_kind == "facet_assignment" else 0
    )
    if child_assignment_count != expected_assignment_count:
        raise CatalogueTrustError(
            "successor facet-assignment lineage count does not match its appended event"
        )
    if (
        record_kind != "facet_assignment"
        and parent_lineage_root_sha is not None
        and child_lineage_root_sha != parent_lineage_root_sha
    ):
        raise CatalogueTrustError(
            "successor changed facet-assignment lineage roots without an assignment event"
        )
    if record_kind == "facet_assignment" and child_lineage_root_sha == parent_lineage_root_sha:
        raise CatalogueTrustError(
            "successor assignment event did not append to the facet-assignment lineage roots"
        )

    if record_kind == "facet_assignment":
        if child_lineage_root_raw is None or child_lineage_raw is None:
            raise CatalogueTrustError("child Lineage exact root or HEAD bytes are missing")
        lineage_index_delta = _verify_facet_assignment_lineage_index_append_delta(
            port,
            parent_commit_sha,
            child_commit_sha,
            parent_lineage_root_raw,
            child_lineage_root_raw,
            child_event,
            child_head["event_sha256"],
            event_index_delta["payload_record"],
            parent_current,
            parent_lineage_head_raw=parent_lineage_raw,
            child_lineage_head_raw=child_lineage_raw,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        lineage_index_delta_sha256 = lineage_index_delta["sha256"]
    else:
        _verify_lineage_namespace_noop(
            port,
            parent_commit_sha,
            child_commit_sha,
            parent_lineage_head_raw=parent_lineage_raw,
            child_lineage_head_raw=child_lineage_raw,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        lineage_index_delta_sha256 = None

    transition = {
        "child_event_head_sha256": content_digest(child_head_raw),
        "child_event_root_sha256": child_head["root_sha256"],
        "child_lineage_head_sha256": (
            None if child_lineage_raw is None else content_digest(child_lineage_raw)
        ),
        "child_lineage_root_sha256": child_lineage_root_sha,
        "parent_event_head_sha256": content_digest(parent_head_raw),
        "parent_event_root_sha256": parent_head["root_sha256"],
        "parent_lineage_head_sha256": (
            None if parent_lineage_raw is None else content_digest(parent_lineage_raw)
        ),
        "parent_lineage_root_sha256": parent_lineage_root_sha,
        "tail_event_sha256": child_head["event_sha256"],
        "event_ledger_index_delta_sha256": event_index_delta["sha256"],
        "facet_assignment_lineage_index_delta_sha256": lineage_index_delta_sha256,
    }
    parent_audit_snapshot = {
        "event_head_sha256": content_digest(parent_head_raw),
        "event_root_sha256": parent_head["root_sha256"],
        "facet_assignment_lineage_head_sha256": (
            None if parent_lineage_raw is None else content_digest(parent_lineage_raw)
        ),
        "facet_assignment_lineage_root_sha256": parent_lineage_root_digests,
    }
    child_audit_snapshot = {
        "event_head_sha256": content_digest(child_head_raw),
        "event_root_sha256": child_head["root_sha256"],
        "facet_assignment_lineage_head_sha256": (
            None if child_lineage_raw is None else content_digest(child_lineage_raw)
        ),
        "facet_assignment_lineage_root_sha256": child_lineage_root_digests,
    }
    return {
        "sha256": content_digest(canonical_json_bytes(transition)),
        "parent_audit_snapshot": parent_audit_snapshot,
        "child_audit_snapshot": child_audit_snapshot,
    }

def _build_successor_predicate_impl(
    parent_bundle: bytes | None,
    parent_subject: ExactCatalogueSubject,
    subject: ExactCatalogueSubject,
    *,
    port: Any,
    family: str,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_root_bytes: bytes,
    child_root_bytes: bytes,
    inserted_digest: str,
    audit_profile: Any,
    audit_report: Mapping[str, Any],
    historical_index_result: Any,
    policy: TrustedSignerPolicy,
    verifier: ArtifactAttestationVerifier,
    verified_parent_attestation: VerifiedCatalogueRootAttestation | None = None,
    tree_get_budget: Any | None = None,
    request_budget: Any | None = None,
    max_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
) -> dict[str, Any]:
    """Build a successor predicate from independently verified parent bytes.

    Both Catalogue subjects are reconstructed from their exact canonical bytes.
    A preverified parent result is accepted only when it carries the module seal
    and rebinds to these exact subject bytes; caller-created lookalikes fail.
    The path-copy proof is recomputed from the supplied exact graph inputs.
    """
    _validate_catalogue_transition_budgets(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    parent_subject = _validated_catalogue_subject(parent_subject)
    subject = _validated_catalogue_subject(subject)
    if verified_parent_attestation is None:
        if parent_bundle is None:
            _charge_online_attestation_lookup(request_budget)
        parent_attestation = verify_catalogue_root_attestation(
            parent_bundle,
            parent_subject,
            policy=policy,
            verifier=verifier,
        )
    else:
        if parent_bundle is not None or not validate_verified_catalogue_root_attestation(
            verified_parent_attestation,
            parent_subject,
        ):
            raise CatalogueTrustError(
                "preverified parent attestation is not a sealed exact-subject result"
            )
        parent_attestation = verified_parent_attestation
    # Reject an untrusted parent before constructing child audit evidence. The
    # builder may perform a full nine-phase scan, so parent trust must already
    # be established before that potentially expensive work is accepted.
    child_audit_predicate = build_bootstrap_predicate(
        subject,
        expected_repository=policy.repository,
        audit_profile=audit_profile,
        audit_report=audit_report,
        historical_index_result=historical_index_result,
    )
    # Reconstruct the exact catalogue descriptors and root blobs from their
    # immutable commits. The subject bytes alone do not prove that the caller
    # read those bytes from the claimed commit.
    parent_subject_roots = dict(parent_subject.family_root_sha256)
    child_subject_roots = dict(subject.family_root_sha256)
    parent_current_raw = _read_exact_commit_file(
        port,
        parent_subject.memory_commit_sha,
        MEMORY_CATALOGUE_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    child_current_raw = _read_exact_commit_file(
        port,
        subject.memory_commit_sha,
        MEMORY_CATALOGUE_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        parent_current_raw != parent_subject.current_bytes
        or child_current_raw != subject.current_bytes
    ):
        raise CatalogueTrustError("Catalogue subject bytes are not present at their exact commits")

    parent_current = _strict_json_object(parent_current_raw, "parent catalogue/current.json")
    child_current = _strict_json_object(child_current_raw, "child catalogue/current.json")
    event_ledger_transition = _verify_successor_event_ledger_transition(
        port,
        parent_subject.memory_commit_sha,
        subject.memory_commit_sha,
        parent_current,
        child_current,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    event_ledger_transition_sha256 = event_ledger_transition["sha256"]
    parent_snapshot_binding = event_ledger_transition["parent_audit_snapshot"]
    child_snapshot_binding = event_ledger_transition["child_audit_snapshot"]
    parent_indexes = parent_current.get("catalogue_indexes")
    child_indexes = child_current.get("catalogue_indexes")
    if type(parent_indexes) is not dict or type(child_indexes) is not dict:
        raise CatalogueTrustError("parent or child Catalogue family root pointers are malformed")
    for catalogue_family in CATALOGUE_FAMILIES:
        old_pointer = parent_indexes.get(catalogue_family)
        new_pointer = child_indexes.get(catalogue_family)
        if type(old_pointer) is not dict or type(new_pointer) is not dict:
            raise CatalogueTrustError("Catalogue family root pointer is malformed")
        for exact_commit_sha, pointer in (
            (parent_subject.memory_commit_sha, old_pointer),
            (subject.memory_commit_sha, new_pointer),
        ):
            root_path = pointer.get("path")
            root_digest = pointer.get("sha256")
            root_raw = _read_exact_commit_file(
                port,
                exact_commit_sha,
                root_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if (
                type(root_raw) is not bytes
                or content_digest(root_raw) != root_digest
            ):
                raise CatalogueTrustError("Catalogue family root descriptor is missing or corrupt")
            if catalogue_family == family:
                expected_raw = (
                    parent_root_bytes
                    if exact_commit_sha == parent_subject.memory_commit_sha
                    else child_root_bytes
                )
                if root_raw != expected_raw:
                    raise CatalogueTrustError("path-copy root bytes do not match the exact commit subject")
            elif old_pointer != new_pointer and exact_commit_sha == subject.memory_commit_sha:
                raise CatalogueTrustError("non-selected Catalogue family pointer changed")

    proof = verify_catalogue_pair_path_copy(
        port,
        family=family,
        parent_commit_sha=parent_commit_sha,
        child_commit_sha=child_commit_sha,
        parent_root_bytes=parent_root_bytes,
        child_root_bytes=child_root_bytes,
        inserted_digest=inserted_digest,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        max_node_reads=max_node_reads,
    )
    if (
        type(parent_attestation) is not VerifiedCatalogueRootAttestation
        or type(parent_attestation.subject) is not ExactCatalogueSubject
        or type(subject) is not ExactCatalogueSubject
    ):
        raise CatalogueTrustError("successor requires exact verified parent and child catalogue subjects")
    parent_predicate = _thaw_verified_json_value(parent_attestation.predicate)
    for field, expected_value in parent_snapshot_binding.items():
        if parent_predicate.get(field) != expected_value:
            raise CatalogueTrustError(
                "parent audit attestation EventLedger/Lineage snapshot is not bound to its exact commit roots"
            )
    for field, expected_value in child_snapshot_binding.items():
        if child_audit_predicate.get(field) != expected_value:
            raise CatalogueTrustError(
                "child audit report EventLedger/Lineage snapshot is not bound to its exact commit roots"
            )
    parent_roots = dict(parent_attestation.subject.family_root_sha256)
    child_roots = dict(subject.family_root_sha256)
    if (
        proof.parent_commit_sha != parent_attestation.subject.memory_commit_sha
        or proof.child_commit_sha != subject.memory_commit_sha
        or parent_predicate.get("catalogue_family_root_sha256") != parent_roots
        or parent_roots.get(proof.family) != proof.old_root_sha256
        or child_roots.get(proof.family) != proof.new_root_sha256
        or proof.new_record_count != proof.old_record_count + 1
    ):
        raise CatalogueTrustError("successor proof is not linked to the exact attested parent/root")

    # A path-copy proof covers exactly one family's ordered and membership
    # trees. It cannot authorize changing any of the other three family roots.
    # Their exact digests must remain inherited from the previously audited
    # parent subject; otherwise a successor could smuggle an unaudited graph
    # into the new current.json while presenting a valid proof for one family.
    for other_family in CATALOGUE_FAMILIES:
        if other_family != proof.family and child_roots.get(other_family) != parent_roots.get(other_family):
            raise CatalogueTrustError(
                "successor path-copy changed a non-selected catalogue family root"
            )

    # The complete Catalogue descriptor is also part of the signed subject.
    # Permit only the one-family root/count update plus the Store's monotonic
    # generation, event head and timestamp fields. Taxonomy, source snapshots,
    # namespace, format and all other descriptor metadata remain inherited.
    parent_current = _strict_json_object(
        parent_attestation.subject.current_bytes,
        "parent catalogue/current.json",
    )
    child_current = _strict_json_object(
        subject.current_bytes,
        "child catalogue/current.json",
    )
    if set(parent_current) != set(child_current):
        raise CatalogueTrustError("successor Catalogue descriptor field set changed")
    mutable_catalogue_fields = {
        "catalogue_indexes",
        "event_head",
        "generation",
        "updated_at",
    }
    for field in set(parent_current) - mutable_catalogue_fields:
        if child_current[field] != parent_current[field]:
            raise CatalogueTrustError(
                "successor changed Catalogue metadata outside the append transition"
            )
    parent_generation = parent_current.get("generation")
    child_generation = child_current.get("generation")
    if (
        type(parent_generation) is not int
        or parent_generation < 0
        or type(child_generation) is not int
        or child_generation != parent_generation + 1
    ):
        raise CatalogueTrustError("successor Catalogue generation is not one monotonic append")
    parent_indexes = parent_current.get("catalogue_indexes")
    child_indexes = child_current.get("catalogue_indexes")
    if (
        type(parent_indexes) is not dict
        or type(child_indexes) is not dict
        or set(parent_indexes) != set(CATALOGUE_FAMILIES)
        or set(child_indexes) != set(CATALOGUE_FAMILIES)
    ):
        raise CatalogueTrustError("successor Catalogue family root set is incomplete")
    for other_family in CATALOGUE_FAMILIES:
        old_pointer = parent_indexes.get(other_family)
        new_pointer = child_indexes.get(other_family)
        if type(old_pointer) is not dict or type(new_pointer) is not dict:
            raise CatalogueTrustError("successor Catalogue family pointer is malformed")
        if other_family != proof.family:
            if new_pointer != old_pointer:
                raise CatalogueTrustError(
                    "successor changed a non-selected Catalogue family pointer"
                )
            continue
        if (
            new_pointer.get("sha256") != proof.new_root_sha256
            or old_pointer.get("sha256") != proof.old_root_sha256
            or type(old_pointer.get("count")) is not int
            or type(new_pointer.get("count")) is not int
            or old_pointer["count"] != proof.old_record_count
            or new_pointer["count"] != proof.new_record_count
        ):
            raise CatalogueTrustError(
                "successor selected-family pointer does not match the exact path-copy proof"
            )

    child_event_head = child_current.get("event_head")
    if (
        type(child_event_head) is not dict
        or set(child_event_head) != {"event_id", "event_sha256", "sequence"}
        or type(child_event_head.get("event_id")) is not str
        or not child_event_head["event_id"]
        or type(child_event_head.get("event_sha256")) is not str
        or _SHA256_REF_RE.fullmatch(child_event_head["event_sha256"]) is None
        or type(child_event_head.get("sequence")) is not int
        or child_event_head["sequence"] != child_generation
    ):
        raise CatalogueTrustError("successor Catalogue event head is not bound to its generation")
    if (
        type(child_current.get("updated_at")) is not str
        or not child_current["updated_at"]
    ):
        raise CatalogueTrustError("successor Catalogue timestamp is malformed")
    return {
        "format": PREDICATE_FORMAT,
        "schema_version": 1,
        "attestation_kind": "path_copy",
        "auditor_protocol_version": AUDITOR_PROTOCOL_VERSION,
        "repository": child_audit_predicate["repository"],
        "memory_commit_sha": subject.memory_commit_sha,
        "catalogue_current_sha256": subject.catalogue_current_sha256,
        "catalogue_family_root_sha256": dict(subject.family_root_sha256),
        "event_head_sha256": child_audit_predicate["event_head_sha256"],
        "event_root_sha256": child_audit_predicate["event_root_sha256"],
        "facet_assignment_lineage_head_sha256": (
            child_audit_predicate["facet_assignment_lineage_head_sha256"]
        ),
        "facet_assignment_lineage_root_sha256": dict(
            child_audit_predicate["facet_assignment_lineage_root_sha256"]
        ),
        "audit_profile_sha256": child_audit_predicate["audit_profile_sha256"],
        "audit_report_sha256": child_audit_predicate["audit_report_sha256"],
        "audit_snapshot_sha256": child_audit_predicate["audit_snapshot_sha256"],
        "completed_phases": child_audit_predicate["completed_phases"],
        "required_phases": child_audit_predicate["required_phases"],
        "historical_index_audit_sha256": child_audit_predicate["historical_index_audit_sha256"],
        "historical_index_counts": child_audit_predicate["historical_index_counts"],
        "parent_memory_commit_sha": proof.parent_commit_sha,
        "parent_attestation_bundle_sha256": parent_attestation.bundle_sha256,
        "bootstrap_attestation_bundle_sha256": parent_attestation.bootstrap_bundle_sha256,
        "path_copy_proof_sha256": proof.proof_sha256,
        "path_copy_family": proof.family,
        "path_copy_inserted_digest": proof.inserted_digest,
        "event_ledger_transition_sha256": event_ledger_transition_sha256,
    }

def build_successor_predicate(*args: Any, **kwargs: Any):
    port = kwargs.get("port")
    if port is None:
        raise TypeError("build_successor_predicate requires a GitData port")
    with _catalogue_trust_read_context(port):
        return _build_successor_predicate_impl(*args, **kwargs)



def _verify_successor_attestation_impl(
    bundle: bytes,
    subject: ExactCatalogueSubject,
    *,
    parent_bundle: bytes | None,
    parent_subject: ExactCatalogueSubject,
    port: Any,
    family: str,
    parent_commit_sha: str,
    child_commit_sha: str,
    parent_root_bytes: bytes,
    child_root_bytes: bytes,
    inserted_digest: str,
    audit_profile: Any,
    audit_report: Mapping[str, Any],
    historical_index_result: Any,
    policy: TrustedSignerPolicy,
    verifier: ArtifactAttestationVerifier,
    tree_get_budget: Any | None = None,
    request_budget: Any | None = None,
    max_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
) -> VerifiedCatalogueRootAttestation:
    _validate_catalogue_transition_budgets(
        port,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if bundle is None:
        _charge_online_attestation_lookup(request_budget)
    verified = verify_catalogue_root_attestation(
        bundle,
        subject,
        policy=policy,
        verifier=verifier,
    )
    expected = build_successor_predicate(
        parent_bundle,
        parent_subject,
        subject,
        port=port,
        family=family,
        parent_commit_sha=parent_commit_sha,
        child_commit_sha=child_commit_sha,
        parent_root_bytes=parent_root_bytes,
        child_root_bytes=child_root_bytes,
        inserted_digest=inserted_digest,
        audit_profile=audit_profile,
        audit_report=audit_report,
        historical_index_result=historical_index_result,
        policy=policy,
        verifier=verifier,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
        max_node_reads=max_node_reads,
    )
    if _thaw_verified_json_value(verified.predicate) != expected:
        raise CatalogueTrustError("successor attestation does not bind the exact parent proof and child root")
    return VerifiedCatalogueRootAttestation(
        subject=verified.subject,
        predicate=verified.predicate,
        bundle_sha256=verified.bundle_sha256,
        bootstrap_bundle_sha256=(
            verified.predicate["bootstrap_attestation_bundle_sha256"]
            if verified.predicate["attestation_kind"] == "path_copy"
            else verified.bundle_sha256
        ),
        _verification_seal=_VERIFIED_ROOT_ATTESTATION_SEAL,
    )

def verify_successor_attestation(*args: Any, **kwargs: Any):
    port = kwargs.get("port")
    if port is None:
        raise TypeError("verify_successor_attestation requires a GitData port")
    with _catalogue_trust_read_context(port):
        return _verify_successor_attestation_impl(*args, **kwargs)



def _load_exact_event_ledger_root_snapshot(
    port: Any,
    commit_sha: str,
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> tuple[dict[str, Any], bytes, bytes]:
    raw = _read_exact_commit_file(
        port,
        commit_sha,
        EVENT_LEDGER_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if raw is None:
        raise CatalogueTrustError("successor EventLedger HEAD is missing from an exact commit")
    head = _strict_json_object(raw, "exact EventLedger HEAD")
    required = {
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
    count = head.get("event_count")
    root_sha = head.get("root_sha256")
    if (
        set(head) != required
        or head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(head.get("schema_version")) is not int
        or head["schema_version"] != 2
        or type(count) is not int
        or count < 0
        or type(head.get("sequence")) is not int
        or head["sequence"] != count
        or type(root_sha) is not str
        or _SHA256_RE.fullmatch(root_sha) is None
        or head.get("root_path") != event_ledger_root_path(root_sha)
    ):
        raise CatalogueTrustError("exact EventLedger HEAD descriptor is malformed")
    if count == 0:
        if any(
            head.get(field) is not None
            for field in ("event_id_key", "event_sha256", "previous_event_sha256")
        ):
            raise CatalogueTrustError("empty exact EventLedger HEAD has a non-empty tail")
    elif (
        type(head.get("event_id_key")) is not str
        or _SHA256_RE.fullmatch(head["event_id_key"]) is None
        or type(head.get("event_sha256")) is not str
        or _SHA256_RE.fullmatch(head["event_sha256"]) is None
        or (
            head.get("previous_event_sha256") is not None
            and (
                type(head.get("previous_event_sha256")) is not str
                or _SHA256_RE.fullmatch(head["previous_event_sha256"]) is None
            )
        )
        or (count == 1 and head.get("previous_event_sha256") is not None)
        or (count > 1 and head.get("previous_event_sha256") is None)
    ):
        raise CatalogueTrustError("non-empty exact EventLedger HEAD has an invalid tail")

    root_raw = _read_exact_commit_file(
        port,
        commit_sha,
        head["root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if type(root_raw) is not bytes or content_digest(root_raw) != root_sha:
        raise CatalogueTrustError("exact EventLedger root descriptor is missing or corrupt")
    root = _strict_json_object(root_raw, "exact EventLedger root descriptor")
    if (
        root.get("format") != EVENT_LEDGER_FORMAT
        or type(root.get("schema_version")) is not int
        or root["schema_version"] != 2
        or type(root.get("event_count")) is not int
        or root["event_count"] != count
    ):
        raise CatalogueTrustError("exact EventLedger root descriptor does not match its HEAD")
    return head, raw, root_raw


def _load_exact_lineage_root_snapshot(
    port: Any,
    commit_sha: str,
    event_head: Mapping[str, Any],
    *,
    tree_get_budget: Any | None,
    request_budget: Any | None,
) -> tuple[
    dict[str, Any] | None,
    bytes | None,
    str | None,
    dict[str, str | None],
    bytes | None,
]:
    raw = _read_exact_commit_file(
        port,
        commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if raw is None:
        return None, None, None, {
            "assignment_event_sequence": None,
            "assignment_id": None,
            "reviewed_successor": None,
            "cardinality_group": None,
        }, None
    try:
        head = validate_facet_assignment_lineage_head(
            raw,
            expected_event_count=event_head["event_count"],
            expected_event_ledger_root_sha256=event_head["root_sha256"],
        )
    except Exception:
        raise CatalogueTrustError(
            "exact facet-assignment lineage HEAD is not anchored to its EventLedger root"
        ) from None
    root_raw = _read_exact_commit_file(
        port,
        commit_sha,
        head["lineage_root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(root_raw) is not bytes
        or content_digest(root_raw) != head["lineage_root_sha256"]
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root is missing or corrupt")
    root = _strict_json_object(root_raw, "exact facet-assignment lineage root descriptor")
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
        or root.get("format") != FACET_ASSIGNMENT_LINEAGE_FORMAT
        or type(root.get("schema_version")) is not int
        or root["schema_version"] != 1
        or root.get("assignment_event_sequence_key")
        != "sha256(domain-separated-assignment-event-sequence-v1)"
        or root.get("assignment_id_key")
        != "sha256(domain-separated-assignment-id-v1)"
        or root.get("reviewed_successor_key")
        != "sha256(domain-separated-assignment-predecessor-id-v1)"
        or root.get("cardinality_group_key")
        != "sha256(domain-separated-target-type-target-id-facet-id-v1)"
        or root.get("reference_path")
        != "sha256-content-addressed-lineage-reference-v1"
        or type(root.get("assignment_event_count")) is not int
        or root["assignment_event_count"] != head["assignment_event_count"]
        or type(root.get("last_assignment_event_sequence")) not in (int, type(None))
        or type(root.get("leaf_capacity")) is not int
        or root["leaf_capacity"] < 2
        or type(root.get("fanout")) is not int
        or root["fanout"] < 2
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root does not match its HEAD")
    count_fields = (
        "assignment_id_count",
        "reviewed_successor_count",
        "cardinality_group_count",
    )
    if any(type(root.get(field)) is not int or root[field] < 0 for field in count_fields):
        raise CatalogueTrustError("exact facet-assignment lineage root counts are malformed")
    if max(root[field] for field in count_fields) > root["assignment_event_count"]:
        raise CatalogueTrustError("exact facet-assignment lineage root counts exceed its event count")
    assignment_count = root["assignment_event_count"]
    last_sequence = root["last_assignment_event_sequence"]
    if (
        (assignment_count == 0 and last_sequence is not None)
        or (
            assignment_count > 0
            and (
                type(last_sequence) is not int
                or last_sequence < assignment_count
                or last_sequence > head["event_count"]
            )
        )
    ):
        raise CatalogueTrustError("exact facet-assignment lineage root sequence tail is malformed")
    reference_fields = (
        ("assignment_event_sequence_root", assignment_count),
        ("assignment_id_root", root["assignment_id_count"]),
        ("reviewed_successor_root", root["reviewed_successor_count"]),
        ("cardinality_group_root", root["cardinality_group_count"]),
    )
    for field, expected_count in reference_fields:
        node_ref = root.get(field)
        if (
            type(node_ref) is not dict
            or set(node_ref) != {"count", "max", "min", "sha256"}
            or type(node_ref.get("sha256")) is not str
            or _SHA256_RE.fullmatch(node_ref["sha256"]) is None
            or type(node_ref.get("count")) is not int
            or node_ref["count"] != expected_count
        ):
            raise CatalogueTrustError("exact facet-assignment lineage root references are malformed")
        minimum = node_ref.get("min")
        maximum = node_ref.get("max")
        if expected_count == 0:
            if (minimum, maximum) != ("", ""):
                raise CatalogueTrustError("empty facet-assignment lineage root range is malformed")
        elif (
            type(minimum) is not str
            or type(maximum) is not str
            or _SHA256_RE.fullmatch(minimum) is None
            or _SHA256_RE.fullmatch(maximum) is None
            or minimum > maximum
        ):
            raise CatalogueTrustError("facet-assignment lineage root key range is malformed")
    root_digests = {
        "assignment_event_sequence": root["assignment_event_sequence_root"]["sha256"],
        "assignment_id": root["assignment_id_root"]["sha256"],
        "reviewed_successor": root["reviewed_successor_root"]["sha256"],
        "cardinality_group": root["cardinality_group_root"]["sha256"],
    }
    return head, raw, head["lineage_root_sha256"], root_digests, root_raw


def _read_exact_catalogue_sidecar_snapshot_impl(
    port: Any,
    commit_sha: str,
    attestation_predicate: Mapping[str, Any],
    *,
    tree_get_budget: Any | None = None,
    request_budget: Any | None = None,
) -> tuple[bytes, bytes, bytes | None, bytes | None]:
    """Read and bind EventLedger/Lineage sidecar roots before any lazy node read.

    The return tuple contains exact immutable HEAD/root bytes in this order:
    EventLedger HEAD, EventLedger root, Lineage HEAD (optional), Lineage root
    (optional). Store reuses these bytes rather than resolving the same paths
    again after it has started opening index nodes.
    """
    if not isinstance(attestation_predicate, Mapping):
        raise CatalogueTrustError("verified Catalogue predicate is not a mapping")
    expected_event_head = attestation_predicate.get("event_head_sha256")
    expected_event_root = attestation_predicate.get("event_root_sha256")
    expected_lineage_head = attestation_predicate.get(
        "facet_assignment_lineage_head_sha256"
    )
    expected_lineage_roots = attestation_predicate.get(
        "facet_assignment_lineage_root_sha256"
    )
    if (
        type(expected_event_head) is not str
        or _SHA256_REF_RE.fullmatch(expected_event_head) is None
        or type(expected_event_root) is not str
        or _SHA256_REF_RE.fullmatch(expected_event_root) is None
        or (
            expected_lineage_head is not None
            and (
                type(expected_lineage_head) is not str
                or _SHA256_REF_RE.fullmatch(expected_lineage_head) is None
            )
        )
        or not isinstance(expected_lineage_roots, Mapping)
    ):
        raise CatalogueTrustError("verified Catalogue predicate has malformed sidecar bindings")

    event_head, event_head_raw, event_root_raw = _load_exact_event_ledger_root_snapshot(
        port,
        commit_sha,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        content_digest(event_head_raw) != expected_event_head
        or event_head["root_sha256"] != expected_event_root
        or content_digest(event_root_raw) != expected_event_root
    ):
        raise CatalogueTrustError(
            "exact EventLedger HEAD/root bytes do not match the Catalogue attestation"
        )

    (
        lineage_head,
        lineage_head_raw,
        lineage_root_sha256,
        lineage_root_digests,
        lineage_root_raw,
    ) = _load_exact_lineage_root_snapshot(
        port,
        commit_sha,
        event_head,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    observed_lineage_head = (
        None if lineage_head_raw is None else content_digest(lineage_head_raw)
    )
    if observed_lineage_head != expected_lineage_head:
        raise CatalogueTrustError(
            "exact Lineage HEAD bytes do not match the Catalogue attestation"
        )
    expected_roots = {
        "assignment_event_sequence",
        "assignment_id",
        "reviewed_successor",
        "cardinality_group",
    }
    try:
        frozen_expected_roots = {
            key: expected_lineage_roots[key]
            for key in expected_roots
        }
        if set(expected_lineage_roots) != expected_roots:
            raise ValueError("unexpected lineage root keys")
    except Exception:
        raise CatalogueTrustError(
            "verified Catalogue predicate lineage root map is malformed"
        ) from None
    if frozen_expected_roots != lineage_root_digests:
        raise CatalogueTrustError(
            "exact Lineage root digests do not match the Catalogue attestation"
        )
    if (
        (lineage_head_raw is None) != (lineage_root_raw is None)
        or (lineage_head_raw is None) != (lineage_root_sha256 is None)
    ):
        raise CatalogueTrustError("exact Lineage HEAD/root snapshot is incomplete")
    return event_head_raw, event_root_raw, lineage_head_raw, lineage_root_raw
def read_exact_catalogue_sidecar_snapshot(*args: Any, **kwargs: Any):
    port = kwargs.get("port", args[0] if args else None)
    if port is None:
        raise TypeError("read_exact_catalogue_sidecar_snapshot requires a GitData port")
    with _catalogue_trust_read_context(port):
        return _read_exact_catalogue_sidecar_snapshot_impl(*args, **kwargs)


