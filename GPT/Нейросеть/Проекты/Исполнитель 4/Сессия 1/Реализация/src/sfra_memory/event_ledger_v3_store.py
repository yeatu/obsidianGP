"""Candidate-only atomic Store append integration for EventLedger v3.

Knowledge, Interaction, Computation Artifact and facet-assignment records
share the four-family catalogue. Entity/Relation writes reuse the bounded
exact-commit Entity Registry validator. The EventLedger and assignment lineage
sidecar are updated in the same immutable commit; the v1 and v2 writers remain
unchanged, with no implicit migration or reinterpretation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import codecs
import hashlib
import json
import re
import unicodedata
from importlib.resources import files as resource_files
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import CanonicalizationError, canonical_json_bytes, content_digest, logical_record_id
from .catalogue_index import CatalogueIndexError, CatalogueIndexPair
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)