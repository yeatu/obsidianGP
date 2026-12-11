"""Version gate for EventLedger payload-chunk mapping values.

This pure contract module keeps the existing v2 digest-only map distinct from
an explicitly versioned v3 exact-location map. A v3 B+ value is a SHA-256
reference to a separate immutable location-descriptor blob; the descriptor
JSON has its own format marker. It is not wired into the v2 Store, Reader or
Auditor and performs no migration or persistence operation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .canonical import canonical_json_bytes

EVENT_LEDGER_V2_FORMAT = "sfra.memory.event-ledger-index.v2"
EVENT_LEDGER_V3_FORMAT = "sfra.memory.event-ledger-index.v3"
PAYLOAD_CHUNK_KEY_V1 = (
    "sha256(domain-separated-payload-chunk-namespace-and-digest-v1)"
)
PAYLOAD_CHUNK_DIGEST_VALUE_V1 = "sha256-digest-v1"
PAYLOAD_CHUNK_LOCATION_DESCRIPTOR_FORMAT_V1 = "sfra.memory.payload-chunk-location.v1"
PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1 = (
    "sha256-reference-to-" + PAYLOAD_CHUNK_LOCATION_DESCRIPTOR_FORMAT_V1
)
# Keep the original Python symbol as a compatibility alias. Its value now
# names the actual B+ mapping representation, not the descriptor JSON format.
PAYLOAD_CHUNK_LOCATION_VALUE_V1 = PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1
MAX_ROOT_DESCRIPTOR_BYTES = 512 * 1024
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class PayloadChunkRootContractError(ValueError):
    """An EventLedger root does not declare one supported chunk-map value contract."""


@dataclass(frozen=True, slots=True)
class PayloadChunkRootValueContract:
    """The key/value interpretation declared by one EventLedger root descriptor."""

    schema_version: int
    key_format: str
    value_format: str

    @property
    def uses_exact_locations(self) -> bool:
        return self.value_format == PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1


def payload_chunk_root_contract_fields(schema_version: int) -> dict[str, str]:
    """Return only the payload-map contract fields for a new root descriptor.

    v2 deliberately omits a value marker because its historical values are the
    digest strings themselves. v3 must declare that map values are SHA-256
    references to canonical location-descriptor blobs. This helper does not
    create or publish a full root.
    """
    if type(schema_version) is not int:
        raise PayloadChunkRootContractError("EventLedger schema version must be an integer")
    if schema_version == 2:
        return {"payload_chunk_key": PAYLOAD_CHUNK_KEY_V1}
    if schema_version == 3:
        return {
            "payload_chunk_key": PAYLOAD_CHUNK_KEY_V1,
            "payload_chunk_value": PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1,
        }
    raise PayloadChunkRootContractError("unsupported EventLedger payload-chunk root version")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PayloadChunkRootContractError(
                "EventLedger root descriptor contains duplicate JSON keys"
            )
        result[key] = value
    return result


def parse_payload_chunk_root_value_contract(
    root_bytes: bytes,
) -> PayloadChunkRootValueContract:
    """Read the payload-chunk value contract from one canonical root descriptor.

    This validates the payload-map version gate only. The EventLedger parser
    remains responsible for validating every other root field and B+ reference.
    """
    if (
        not isinstance(root_bytes, bytes)
        or not root_bytes
        or len(root_bytes) > MAX_ROOT_DESCRIPTOR_BYTES
    ):
        raise PayloadChunkRootContractError(
            "EventLedger root descriptor is empty or exceeds the configured size limit"
        )
    try:
        root = json.loads(
            root_bytes.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_object,
        )
    except PayloadChunkRootContractError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise PayloadChunkRootContractError(
            "EventLedger root descriptor is not valid unambiguous UTF-8 JSON"
        ) from None
    if (
        not isinstance(root, dict)
        or canonical_json_bytes(root) != root_bytes
    ):
        raise PayloadChunkRootContractError(
            "EventLedger root descriptor is not a canonical JSON object"
        )

    schema_version = root.get("schema_version")
    ledger_format = root.get("format")
    if type(schema_version) is not int:
        raise PayloadChunkRootContractError("EventLedger root schema version is invalid")
    if root.get("payload_chunk_key") != PAYLOAD_CHUNK_KEY_V1:
        raise PayloadChunkRootContractError("EventLedger payload-chunk key contract is unsupported")
    chunk_count = root.get("payload_chunk_count")
    chunk_ref = root.get("payload_chunk_root")
    # Match the existing EventLedger NodeRef.as_json() envelope:
    # {count, max, min, sha256}; it has no separate "kind" member.
    if (
        type(chunk_count) is not int
        or chunk_count < 0
        or not isinstance(chunk_ref, dict)
        or set(chunk_ref) != {"count", "max", "min", "sha256"}
        or type(chunk_ref.get("count")) is not int
        or chunk_ref["count"] != chunk_count
        or not isinstance(chunk_ref.get("sha256"), str)
        or not _SHA256_REF_RE.fullmatch(chunk_ref["sha256"])
    ):
        raise PayloadChunkRootContractError("EventLedger payload-chunk root reference is malformed")
    minimum = chunk_ref.get("min")
    maximum = chunk_ref.get("max")
    if chunk_count:
        if (
            not isinstance(minimum, str)
            or not isinstance(maximum, str)
            or not _SHA256_REF_RE.fullmatch(minimum)
            or not _SHA256_REF_RE.fullmatch(maximum)
            or minimum > maximum
        ):
            raise PayloadChunkRootContractError("EventLedger payload-chunk root range is malformed")
    elif (minimum, maximum) != ("", ""):
        raise PayloadChunkRootContractError("empty EventLedger payload-chunk root range is malformed")

    if schema_version == 2 and ledger_format == EVENT_LEDGER_V2_FORMAT:
        if "payload_chunk_value" in root:
            raise PayloadChunkRootContractError(
                "EventLedger v2 must retain digest-only payload-chunk values"
            )
        return PayloadChunkRootValueContract(
            schema_version=2,
            key_format=PAYLOAD_CHUNK_KEY_V1,
            value_format=PAYLOAD_CHUNK_DIGEST_VALUE_V1,
        )

    if schema_version == 3 and ledger_format == EVENT_LEDGER_V3_FORMAT:
        if root.get("payload_chunk_value") != PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1:
            raise PayloadChunkRootContractError(
                "EventLedger v3 must explicitly declare the payload-chunk location value format"
            )
        return PayloadChunkRootValueContract(
            schema_version=3,
            key_format=PAYLOAD_CHUNK_KEY_V1,
            value_format=PAYLOAD_CHUNK_LOCATION_REFERENCE_VALUE_V1,
        )

    raise PayloadChunkRootContractError(
        "EventLedger root format and schema version do not declare a supported payload-chunk contract"
    )
