"""Search-only normalization. Original text is never modified."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Iterable

WORD_RE = re.compile(r"[^\W_]+(?:['’ʼ-][^\W_]+)*", re.UNICODE)
MAX_SEARCH_QUERY_CHARS = 4_096
MAX_SEARCH_QUERY_TERMS = 64
MAX_SEARCH_ENTITY_NAMES = 32
MAX_SEARCH_ENTITY_CHARS = 256
MAX_SEARCH_RESULTS = 500
SUBWORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Grouped integer or decimal. Spaces are permitted only as 3-digit group separators.
NUMBER_RE = re.compile(
    r"(?<![\w])(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?(?![\w])",
    re.UNICODE,
)


class Morphology:
    """Prefer pymorphy3; use NLTK Snowball Russian stemmer as a local fallback."""
    def __init__(self) -> None:
        self.engine = "pymorphy3"
        try:
            import pymorphy3  # type: ignore
            self._analyzer = pymorphy3.MorphAnalyzer(lang="ru")
            self._stemmer = None
        except ImportError:
            try:
                from nltk.stem.snowball import RussianStemmer  # type: ignore
                self._analyzer = None
                self._stemmer = RussianStemmer()
                self.engine = "nltk-snowball-fallback"
            except ImportError as exc:
                raise RuntimeError("Install pymorphy3 and pymorphy3-dicts-ru, or nltk for fallback stemming") from exc

    def normalize_word(self, word: str) -> str:
        normalized = unicodedata.normalize("NFC", word).casefold()
        if not any("а" <= ch <= "я" or ch == "ё" for ch in normalized):
            return normalized
        if self._analyzer is not None:
            try:
                return self._analyzer.parse(normalized)[0].normal_form
            except Exception:
                return normalized
        try:
            return self._stemmer.stem(normalized)
        except Exception:
            return normalized

    def normalize_text(self, text: str) -> str:
        words: list[str] = []
        for token in WORD_RE.findall(unicodedata.normalize("NFC", text)):
            # Hyphens/apostrophes are boundaries for lexical search; preserve parts.
            parts = SUBWORD_RE.findall(token)
            words.extend(self.normalize_word(part) for part in parts)
        return " ".join(words)


def tokenize(text: str) -> list[str]:
    return [part.casefold() for token in WORD_RE.findall(unicodedata.normalize("NFC", text)) for part in SUBWORD_RE.findall(token)]


def alias_key(text: str) -> str:
    return " ".join(tokenize(text))


def canonical_number(value: str) -> str | None:
    """Return an exact decimal key; grouped-space integers collapse to digits."""
    compact = value.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    # A single comma or dot followed by 1-2 digits is treated as decimal notation.
    # For 3 digits after a separator, this implementation treats it as decimal too;
    # grouped thousands are expressed with spaces to avoid locale ambiguity.
    if compact.count(",") + compact.count(".") > 1:
        return None
    compact = compact.replace(",", ".")
    try:
        number = Decimal(compact)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    normalized = number.normalize()
    if normalized == normalized.to_integral_value():
        return str(normalized.quantize(Decimal(1)))
    return format(normalized, "f")


def extract_numbers(text: str) -> list[tuple[str, str, int, int]]:
    """(canonical_key, surface, start, end) for valid numeric tokens."""
    found: list[tuple[str, str, int, int]] = []
    for match in NUMBER_RE.finditer(text):
        key = canonical_number(match.group(0))
        if key is not None:
            found.append((key, match.group(0), match.start(), match.end()))
    return found


def _non_numeric_query_tokens(text: str) -> list[str]:
    """Return lexical tokens only; numeric expressions are searched by exact value."""
    lexical: list[str] = []
    for match in WORD_RE.finditer(unicodedata.normalize("NFC", text)):
        parts = SUBWORD_RE.findall(match.group(0))
        # Do not put digits into FTS5: a grouped number must match as one value,
        # not as unrelated digit tokens in the same document.
        if all(part.isdigit() for part in parts):
            continue
        lexical.extend(part.casefold() for part in parts if not part.isdigit())
    return lexical


def build_fts_query(text: str) -> str:
    """Build safe exact-channel FTS5 query restricted to original-text columns."""
    parts = list(dict.fromkeys(_non_numeric_query_tokens(text)))
    if not parts:
        return ""
    columns = ("title_original", "path_original", "heading_original", "raw_text")
    clauses = []
    for part in parts:
        quoted = f'"{part.replace(chr(34), chr(34) * 2)}"'
        clauses.append("(" + " OR ".join(f"{column} : {quoted}" for column in columns) + ")")
    return " AND ".join(clauses)


def build_morph_fts_query(text: str, morphology: Morphology) -> str:
    """Build safe morphology query restricted to lemma/stem columns."""
    parts = [morphology.normalize_word(p) for p in _non_numeric_query_tokens(text)]
    parts = list(dict.fromkeys(p for p in parts if p))
    if not parts:
        return ""
    columns = ("title_lemmas", "heading_lemmas", "raw_lemmas")
    clauses = []
    for part in parts:
        quoted = f'"{part.replace(chr(34), chr(34) * 2)}"'
        clauses.append("(" + " OR ".join(f"{column} : {quoted}" for column in columns) + ")")
    return " AND ".join(clauses)



def validate_search_request(
    query: object,
    entities: Iterable[str] | None = None,
) -> list[str]:
    """Validate and bound user-controlled lexical query and entity filters.

    Entity iterables are consumed only up to the configured maximum plus one
    item, so an oversized or unbounded iterator cannot be materialized before
    the search starts.
    """
    if type(query) is not str:
        raise TypeError("query must be a built-in string")
    if len(query) > MAX_SEARCH_QUERY_CHARS:
        raise ValueError(
            f"query exceeds the {MAX_SEARCH_QUERY_CHARS}-character search limit"
        )
    unique_lexical_terms = set(_non_numeric_query_tokens(query))
    unique_numeric_terms = {
        key for key, _surface, _start, _end in extract_numbers(query)
    }
    if len(unique_lexical_terms) + len(unique_numeric_terms) > MAX_SEARCH_QUERY_TERMS:
        raise ValueError(
            f"query exceeds the {MAX_SEARCH_QUERY_TERMS}-term search limit"
        )

    if entities is None:
        return []
    if isinstance(entities, (str, bytes, bytearray)):
        raise TypeError("entities must be an iterable of entity-name strings, not text")

    try:
        iterator = iter(entities)
    except TypeError:
        raise TypeError("entities must be an iterable of entity-name strings") from None
    except Exception:
        raise ValueError("entities could not be enumerated safely") from None

    names: list[str] = []
    for _ in range(MAX_SEARCH_ENTITY_NAMES + 1):
        try:
            name = next(iterator)
        except StopIteration:
            break
        except Exception:
            # Iterator callbacks are caller-controlled. Do not leak arbitrary
            # exceptions or continue to database access after partial input.
            raise ValueError("entity iterable could not be consumed safely") from None
        if len(names) >= MAX_SEARCH_ENTITY_NAMES:
            raise ValueError(
                f"entities exceeds the {MAX_SEARCH_ENTITY_NAMES}-name search limit"
            )
        if type(name) is not str:
            raise TypeError("each entity name must be a built-in string")
        if not name.strip():
            raise ValueError("entity names must be non-empty")
        if len(name) > MAX_SEARCH_ENTITY_CHARS:
            raise ValueError(
                f"entity name exceeds the {MAX_SEARCH_ENTITY_CHARS}-character search limit"
            )
        names.append(name)
    return names



def validate_search_limit(value: object) -> int:
    """Return a clamped result count without invoking caller-defined conversions."""
    if type(value) is not int:
        raise TypeError("limit must be a built-in integer")
    return max(1, min(value, MAX_SEARCH_RESULTS))
