"""Strict contract validation and normalization for core operation inputs."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .models import (
    FocusAspect,
    KnownVersion,
    RetrievalCandidate,
    SearchBatch,
    SearchRequest,
)

HASH_RE = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
NODE_HASH_RE = re.compile(r"^sha256:[0-9a-fA-F]{64}$")

MAX_EXCLUDED_SOURCE_PATHS = 100
MAX_EXCLUDED_SOURCE_PATH_LENGTH = 1024
SUPPORTED_LITERAL_TASK_MARKERS = (
    "- [ ] ", "- [x] ", "- [X] ",
    "* [ ] ", "* [x] ",
    "TODO:", "FIXME:", "TODO —", "FIXME —",
)


class ContractValidationError(ValueError):
    """Raised when an operation payload violates its published contract."""


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractValidationError(f"{name} must be an object")
    return value


def _string(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ContractValidationError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ContractValidationError(f"{name} must not be empty")
    return value


def _string_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ContractValidationError(f"{name} must be an array of strings")
    result: list[str] = []
    for index, item in enumerate(value):
        result.append(_string(item, f"{name}[{index}]"))
    return tuple(result)


def _integer(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ContractValidationError(f"{name} must be an integer >= {minimum}")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractValidationError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ContractValidationError(f"{name} must be finite")
    return result


def _hash(value: Any, name: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not HASH_RE.fullmatch(value):
        raise ContractValidationError(f"{name} must be sha256:<64 hex> or null")
    return value.lower()


MAX_EXCLUDED_SOURCE_PATH_UTF8_BYTES = 4096
MAX_CANDIDATE_SOURCE_PATH_LENGTH = 4096
MAX_CANDIDATE_SOURCE_PATH_UTF8_BYTES = 4096


def _relative_path_tuple(
    value: Any,
    name: str,
    *,
    max_path_length: int = MAX_EXCLUDED_SOURCE_PATH_LENGTH,
    max_utf8_bytes: int = MAX_EXCLUDED_SOURCE_PATH_UTF8_BYTES,
) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ContractValidationError(f"{name} must be an array of strings")

    normalized: list[str] = []
    for index, item in enumerate(value):
        if index >= MAX_EXCLUDED_SOURCE_PATHS:
            raise ContractValidationError(f"{name} exceeds its bound")
        if not isinstance(item, str):
            raise ContractValidationError(f"{name}[{index}] must be a string")

        # Inspect the underlying string size before copying a subclass or
        # invoking any caller-defined string methods.
        item_length = str.__len__(item)
        if item_length == 0:
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            )
        if item_length > max_path_length:
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            )
        path = str.__str__(item)
        if type(path) is not str:
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            )
        try:
            path_bytes = path.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            ) from None
        if len(path_bytes) > max_utf8_bytes:
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            )

        parts = path.split("/")
        if (
            path != path.strip()
            or path.startswith("/")
            or (
                len(path) >= 2
                and path[1] == ":"
                and ("A" <= path[0] <= "Z" or "a" <= path[0] <= "z")
            )
            or chr(92) in path
            or any(part in {"", ".", ".."} for part in parts)
            or any(0x00 <= ord(char) <= 0x1F or 0x7F <= ord(char) <= 0x9F for char in path)
        ):
            raise ContractValidationError(
                f"{name}[{index}] must be a canonical relative POSIX source path"
            )
        normalized.append(path)

    paths = tuple(normalized)
    if len(set(paths)) != len(paths):
        raise ContractValidationError(f"{name} exceeds its bound or contains duplicates")
    return paths


_RAW_HTML_BLOCK_TAGS = frozenset({
    "pre", "code", "script", "style", "textarea",
    "address", "article", "aside", "blockquote", "body", "caption",
    "center", "colgroup", "dd", "details", "dialog", "dir", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "frameset",
    "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "iframe",
    "legend", "li", "main", "menu", "menuitem", "nav", "noframes", "ol",
    "optgroup", "option", "p", "search", "section", "summary", "table",
    "tbody", "td", "tfoot", "th", "thead", "title", "tr", "ul",
})


_RAW_TEXT_HTML_TAGS = frozenset({
    # HTML raw-text/RCDATA elements do not parse same-name start tags
    # inside their contents. Only the matching end tag can close the block.
    "script", "style", "textarea", "title", "iframe", "noframes",
})


def _html_tag_tokens(
    line: str,
) -> tuple[list[tuple[str, bool, bool, int, int]], tuple[str, bool, int] | None]:
    """Return ordered HTML tag tokens, respecting quoted attributes."""
    events: list[tuple[str, bool, bool, int, int]] = []
    cursor = 0
    incomplete: tuple[str, bool, int] | None = None
    while cursor < len(line):
        start = line.find("<", cursor)
        if start < 0:
            break
        position = start + 1
        if position >= len(line) or line[position] in {"!", "?"}:
            cursor = position + 1
            continue
        closing = line[position] == "/"
        if closing:
            position += 1
        name_start = position
        while position < len(line) and (
            line[position].isalnum() or line[position] in {":", "-", ".", "_"}
        ):
            position += 1
        if position == name_start:
            cursor = start + 1
            continue
        name = line[name_start:position].casefold()
        name_end = position
        if position >= len(line):
            incomplete = (name, closing, start)
            break
        if not (line[position].isspace() or line[position] in {"/", ">"}):
            cursor = start + 1
            continue
        quote: str | None = None
        while position < len(line):
            character = line[position]
            if quote is not None:
                if character == quote:
                    quote = None
            elif character in {"'", '"'}:
                quote = character
            elif character == ">":
                break
            position += 1
        if position >= len(line):
            incomplete = (name, closing, start)
            break
        trailing = line[name_end:position].rstrip()
        self_closing = (
            not closing
            and trailing.endswith("/")
            and (len(trailing) == 1 or trailing[-2].isspace())
        )
        events.append((name, closing, self_closing, start, position + 1))
        cursor = position + 1
    return events, incomplete


def _html_tag_events(
    line: str,
    tag_name: str,
) -> tuple[list[tuple[bool, bool]], bool]:
    """Return matching HTML tag events without reading tag-like attribute text."""
    tokens, incomplete = _html_tag_tokens(line)
    target = tag_name.casefold()
    return (
        [(closing, self_closing) for name, closing, self_closing, _start, _end in tokens if name == target],
        incomplete is not None and incomplete[0] == target,
    )


def _strip_html_comments(line: str, in_comment: bool = False) -> tuple[str, bool]:
    """Remove HTML comments while preserving visible text and multiline state."""
    visible_parts: list[str] = []
    cursor = 0
    while cursor < len(line):
        if in_comment:
            comment_end = line.find("-->", cursor)
            if comment_end < 0:
                return "".join(visible_parts), True
            cursor = comment_end + 3
            in_comment = False
            continue
        comment_start = line.find("<!--", cursor)
        if comment_start < 0:
            visible_parts.append(line[cursor:])
            break
        visible_parts.append(line[cursor:comment_start])
        comment_end = line.find("-->", comment_start + 4)
        if comment_end < 0:
            in_comment = True
            break
        cursor = comment_end + 3
    return "".join(visible_parts), in_comment



def _find_raw_text_close_tag(
    line: str,
    tag_name: str,
) -> tuple[int, int | None] | None:
    """Find a raw-text end tag without parsing unrelated tag-like text first."""
    target = f"</{tag_name}".casefold()
    folded = line.casefold()
    cursor = 0
    while True:
        start = folded.find(target, cursor)
        if start < 0:
            return None
        after_name = start + len(target)
        if after_name < len(line) and (
            line[after_name].isalnum()
            or line[after_name] in {":", "-", ".", "_"}
        ):
            cursor = after_name
            continue
        tokens, incomplete = _html_tag_tokens(line[start:])
        if tokens and tokens[0][0] == tag_name.casefold() and tokens[0][1]:
            return start, start + tokens[0][4]
        if (
            incomplete is not None
            and incomplete[0] == tag_name.casefold()
            and incomplete[1]
        ):
            return start, None
        cursor = after_name

def has_literal_task_marker(raw_text: str, markers: Sequence[str]) -> bool:
    """Match standalone task-marker lines, never prose, quotes or code samples."""
    if not isinstance(raw_text, str) or not markers:
        return False
    fence_char: str | None = None
    fence_length = 0
    html_comment = False
    html_block_tag: str | None = None
    html_block_depth = 0
    html_nested_raw_text_tag: str | None = None
    html_pending_nested_raw_tag: tuple[str, str] | None = None
    # A raw block tag may span several physical lines through quoted or
    # unquoted attributes. Keep only the unfinished tag text, never treat
    # task-like lines inside the unfinished opener as Markdown.
    html_pending_tag: tuple[str, str, bool] | None = None
    for line in re.split(r"\r\n|\r|\n", raw_text):
        if html_pending_nested_raw_tag is not None:
            pending_tag, pending_text = html_pending_nested_raw_tag
            combined = pending_text + "\n" + line
            events, incomplete = _html_tag_tokens(combined)
            pending_is_closing = pending_text.startswith("</")

            if pending_is_closing:
                closing_event = next(
                    (
                        event for event in events
                        if event[0] == pending_tag and event[1]
                    ),
                    None,
                )
                if closing_event is None:
                    if incomplete is not None:
                        html_pending_nested_raw_tag = (
                            pending_tag,
                            combined,
                        )
                    else:
                        html_pending_nested_raw_tag = None
                    continue

                # Raw-text content ends at the matching end tag. Only after
                # that boundary do HTML comments regain their normal meaning.
                suffix, html_comment = _strip_html_comments(
                    combined[closing_event[4]:],
                    html_comment,
                )
                visible_combined = combined[:closing_event[4]] + suffix
                events, incomplete = _html_tag_tokens(visible_combined)
                html_pending_nested_raw_tag = None
            else:
                opening_event = next(
                    (
                        event for event in events
                        if event[0] == pending_tag and not event[1]
                    ),
                    None,
                )
                if opening_event is None:
                    if incomplete is not None:
                        html_pending_nested_raw_tag = (
                            pending_tag,
                            combined,
                        )
                    else:
                        html_pending_nested_raw_tag = None
                    continue

                # A split raw-text opener has completed. Its content must be
                # treated as opaque immediately, including text later on this
                # same physical line.
                html_pending_nested_raw_tag = None
                html_nested_raw_text_tag = pending_tag
                raw_suffix = combined[opening_event[4]:]
                raw_close = _find_raw_text_close_tag(
                    raw_suffix,
                    pending_tag,
                )
                if raw_close is None:
                    continue
                raw_close_start, raw_close_end = raw_close
                if raw_close_end is None:
                    html_pending_nested_raw_tag = (
                        pending_tag,
                        raw_suffix[raw_close_start:],
                    )
                    continue
                suffix, html_comment = _strip_html_comments(
                    raw_suffix[raw_close_end:],
                    html_comment,
                )
                visible_combined = (
                    combined[:opening_event[4]]
                    + raw_suffix[raw_close_start:raw_close_end]
                    + suffix
                )
                events, incomplete = _html_tag_tokens(visible_combined)

            for tag_name, is_closing, is_self_closing, _start, _end in events:
                if html_nested_raw_text_tag is not None:
                    if tag_name == html_nested_raw_text_tag and is_closing:
                        html_nested_raw_text_tag = None
                    continue
                if (
                    tag_name in _RAW_TEXT_HTML_TAGS
                    and tag_name != html_block_tag
                    and not is_closing
                    and not is_self_closing
                ):
                    html_nested_raw_text_tag = tag_name
                    continue
                if tag_name == html_block_tag:
                    if is_closing:
                        html_block_depth -= 1
                    elif not is_self_closing:
                        html_block_depth += 1
            if incomplete is not None:
                incomplete_name, incomplete_closing, incomplete_start = incomplete
                incomplete_fragment = visible_combined[incomplete_start:]
                if html_nested_raw_text_tag is not None:
                    if incomplete_name == html_nested_raw_text_tag and incomplete_closing:
                        html_pending_nested_raw_tag = (
                            incomplete_name,
                            incomplete_fragment,
                        )
                elif incomplete_name == html_block_tag:
                    html_pending_tag = (
                        html_block_tag,
                        incomplete_fragment,
                        False,
                    )
                elif incomplete_name in _RAW_TEXT_HTML_TAGS and not incomplete_closing:
                    html_pending_nested_raw_tag = (
                        incomplete_name,
                        incomplete_fragment,
                    )
            if html_block_depth <= 0:
                html_block_tag = None
                html_block_depth = 0
                html_nested_raw_text_tag = None
            continue
        if html_pending_tag is not None:
            pending_tag, pending_text, opens_new_block = html_pending_tag
            combined = pending_text + "\n" + line
            events, incomplete = _html_tag_events(combined, pending_tag)
            if incomplete:
                html_pending_tag = (pending_tag, combined, opens_new_block)
                continue
            html_pending_tag = None
            depth = 0 if opens_new_block else html_block_depth
            for is_closing, is_self_closing in events:
                if is_closing:
                    depth -= 1
                elif (
                    not is_self_closing
                    and (
                        pending_tag not in _RAW_TEXT_HTML_TAGS
                        or depth == 0
                    )
                ):
                    depth += 1
            if opens_new_block:
                if depth > 0:
                    html_block_tag = pending_tag
                    html_block_depth = depth
            else:
                html_block_depth = depth
                if html_block_depth <= 0:
                    html_block_tag = None
                    html_block_depth = 0
                    html_nested_raw_text_tag = None
            continue

        if html_block_tag is not None:
            # Raw HTML blocks are not Markdown task lists. In ordinary block
            # containers, comments hide tag-looking text such as <!-- </div> -->.
            # Raw-text/RCDATA elements do not parse comments and remain opaque
            # until their matching end tag.
            if html_block_tag in _RAW_TEXT_HTML_TAGS:
                visible_line = line
            elif html_nested_raw_text_tag is not None:
                raw_close = _find_raw_text_close_tag(
                    line,
                    html_nested_raw_text_tag,
                )
                if raw_close is None:
                    # Ignore all tags until the active raw-text element closes.
                    continue
                raw_close_start, raw_close_end = raw_close
                if raw_close_end is None:
                    html_pending_nested_raw_tag = (
                        html_nested_raw_text_tag,
                        line[raw_close_start:],
                    )
                    continue
                suffix, html_comment = _strip_html_comments(
                    line[raw_close_end:],
                    html_comment,
                )
                # Discard raw-text contents from the tag scan. Only the real
                # nested end tag and the comment-aware HTML suffix are visible.
                visible_line = line[raw_close_start:raw_close_end] + suffix
            else:
                visible_line, html_comment = _strip_html_comments(
                    line,
                    html_comment,
                )

            if html_block_tag in _RAW_TEXT_HTML_TAGS:
                events, incomplete = _html_tag_events(
                    visible_line, html_block_tag
                )
                if incomplete:
                    html_pending_tag = (html_block_tag, visible_line, False)
                    continue
                for is_closing, is_self_closing in events:
                    if is_closing:
                        html_block_depth -= 1
                    elif not is_self_closing and html_block_depth == 0:
                        html_block_depth += 1
            else:
                events, incomplete_tag = _html_tag_tokens(visible_line)
                for tag_name, is_closing, is_self_closing, _start, _end in events:
                    if html_nested_raw_text_tag is not None:
                        if tag_name == html_nested_raw_text_tag and is_closing:
                            html_nested_raw_text_tag = None
                        continue
                    if (
                        tag_name in _RAW_TEXT_HTML_TAGS
                        and tag_name != html_block_tag
                        and not is_closing
                        and not is_self_closing
                    ):
                        html_nested_raw_text_tag = tag_name
                        continue
                    if tag_name == html_block_tag:
                        if is_closing:
                            html_block_depth -= 1
                        elif not is_self_closing:
                            html_block_depth += 1
                if incomplete_tag is not None:
                    incomplete_name, incomplete_closing, incomplete_start = incomplete_tag
                    incomplete_fragment = visible_line[incomplete_start:]
                    if html_nested_raw_text_tag is not None:
                        if (
                            incomplete_name == html_nested_raw_text_tag
                            and incomplete_closing
                        ):
                            html_pending_nested_raw_tag = (
                                incomplete_name,
                                incomplete_fragment,
                            )
                        # Any other unfinished tag-looking text is opaque while
                        # a nested raw-text/RCDATA element is active.
                        continue
                    if incomplete_name == html_block_tag:
                        html_pending_tag = (
                            html_block_tag,
                            incomplete_fragment,
                            False,
                        )
                        continue
                    if (
                        incomplete_name in _RAW_TEXT_HTML_TAGS
                        and not incomplete_closing
                    ):
                        html_pending_nested_raw_tag = (
                            incomplete_name,
                            incomplete_fragment,
                        )
                        continue
            if html_block_depth <= 0:
                html_block_tag = None
                html_block_depth = 0
                html_nested_raw_text_tag = None
            continue

        # A multiline HTML comment is opaque to Markdown. Consume it before
        # looking for fences, otherwise a fence-like example inside the comment
        # can leave the matcher stuck in code mode after the comment closes.
        if html_comment:
            comment_end = line.find("-->")
            if comment_end < 0:
                continue
            html_comment = False
            # This source line began inside a comment, so text after the close
            # is not a standalone Markdown task-marker line.
            continue

        fence_match = re.match(r"^ {0,3}(\x60{3,}|~{3,})", line)
        if fence_char is not None:
            if fence_match:
                fence = fence_match.group(1)
                indent = len(line) - len(line.lstrip(" "))
                remainder = line[indent + len(fence):]
                if fence[0] == fence_char and len(fence) >= fence_length and not remainder.strip():
                    fence_char = None
                    fence_length = 0
            continue
        if fence_match:
            fence = fence_match.group(1)
            fence_char, fence_length = fence[0], len(fence)
            continue

        # HTML comments can contain examples that look exactly like task lines.
        # Strip comments while preserving visible text on either side.
        visible_parts: list[str] = []
        cursor = 0
        comment_hides_line = False
        while cursor < len(line):
            comment_start = line.find("<!--", cursor)
            if comment_start < 0:
                visible_parts.append(line[cursor:])
                break
            prefix = line[cursor:comment_start]
            visible_parts.append(prefix)
            if not "".join(visible_parts).strip():
                comment_hides_line = True
            comment_end = line.find("-->", comment_start + 4)
            if comment_end < 0:
                html_comment = True
                break
            cursor = comment_end + 3
        if comment_hides_line:
            continue
        line = "".join(visible_parts)

        # Common raw HTML block containers are not active Markdown task lists.
        html_tag_match = re.match(
            r"^ {0,3}<([a-z][a-z0-9:.-]*)\b",
            line,
            flags=re.IGNORECASE,
        )
        if html_tag_match:
            tag = html_tag_match.group(1).lower()
            if tag in _RAW_HTML_BLOCK_TAGS:
                events, incomplete_tag = _html_tag_tokens(line)
                if incomplete_tag is not None and incomplete_tag[0] == tag:
                    html_pending_tag = (tag, line, True)
                    continue
                depth = 0
                nested_raw_text_tag: str | None = None
                for event_tag, is_closing, is_self_closing, _start, _end in events:
                    if tag in _RAW_TEXT_HTML_TAGS:
                        if event_tag != tag:
                            continue
                        if is_closing:
                            depth -= 1
                        elif not is_self_closing and depth == 0:
                            depth += 1
                        continue
                    if nested_raw_text_tag is not None:
                        if event_tag == nested_raw_text_tag and is_closing:
                            nested_raw_text_tag = None
                        continue
                    if (
                        event_tag in _RAW_TEXT_HTML_TAGS
                        and event_tag != tag
                        and not is_closing
                        and not is_self_closing
                    ):
                        nested_raw_text_tag = event_tag
                        continue
                    if event_tag == tag:
                        if is_closing:
                            depth -= 1
                        elif not is_self_closing:
                            depth += 1
                if depth > 0:
                    html_block_tag = tag
                    html_block_depth = depth
                    html_nested_raw_text_tag = nested_raw_text_tag
                    if (
                        incomplete_tag is not None
                        and incomplete_tag[0] in _RAW_TEXT_HTML_TAGS
                        and not incomplete_tag[1]
                    ):
                        html_pending_nested_raw_tag = (
                            incomplete_tag[0],
                            line[incomplete_tag[2]:],
                        )
                continue

        indent = len(line) - len(line.lstrip(" "))
        if indent > 3:
            continue
        candidate_line = line[indent:]
        if candidate_line.startswith(">"):
            continue
        for marker in markers:
            prefix = candidate_line[:len(marker)]
            if marker.startswith(("TODO:", "FIXME:", "TODO —", "FIXME —")):
                if prefix.casefold() != marker.casefold():
                    continue
            elif not candidate_line.startswith(marker):
                continue
            if candidate_line[len(marker):].strip():
                return True
    return False


def candidate_filter_reason(
    source_path: str,
    raw_text: str,
    request: SearchRequest,
    *,
    check_literal_markers: bool = True,
) -> str | None:
    """Apply path exclusions universally and task markers to retrieval hits.

    Resolver-added required context is not itself a search hit. Callers may
    disable only the marker check for those nodes; explicit source exclusions
    remain mandatory for both retrieved candidates and resolved dependencies.
    """
    if type(check_literal_markers) is not bool:
        raise ValueError("check_literal_markers must be a boolean")
    if source_path in request.excluded_paths:
        return "excluded_source_path"
    if check_literal_markers and request.literal_line_markers and not has_literal_task_marker(
        raw_text, request.literal_line_markers
    ):
        return "literal_task_marker_not_found"
    return None


def parse_search_request(value: Mapping[str, Any]) -> SearchRequest:
    obj = _mapping(value, "SearchRequest")
    allowed = {
        "query", "task", "entities", "facets", "budget_tokens",
        "known", "zones", "focus", "excluded_paths", "literal_line_markers",
    }
    extra = set(obj) - allowed
    if extra:
        raise ContractValidationError(
            f"SearchRequest has unsupported fields: {', '.join(sorted(extra))}"
        )

    query = _string(obj.get("query"), "query")
    task_raw = obj.get("task")
    task = None if task_raw is None else _string(task_raw, "task", allow_empty=True)
    budget = _integer(obj.get("budget_tokens", 3000), "budget_tokens", minimum=1)

    known_items = obj.get("known", ())
    if not isinstance(known_items, Sequence) or isinstance(known_items, (str, bytes)):
        raise ContractValidationError("known must be an array")
    known: list[KnownVersion] = []
    seen_known: set[tuple[str, str]] = set()
    for index, raw in enumerate(known_items):
        item = _mapping(raw, f"known[{index}]")
        if set(item) - {"node_id", "content_hash"}:
            raise ContractValidationError(f"known[{index}] contains unsupported fields")
        node_id = _string(item.get("node_id"), f"known[{index}].node_id")
        content_hash = _hash(item.get("content_hash"), f"known[{index}].content_hash")
        pair = (node_id, str(content_hash))
        if pair not in seen_known:
            known.append(KnownVersion(node_id, str(content_hash)))
            seen_known.add(pair)

    focus_items = obj.get("focus", ())
    if not isinstance(focus_items, Sequence) or isinstance(focus_items, (str, bytes)):
        raise ContractValidationError("focus must be an array")
    focus: list[FocusAspect] = []
    focus_ids: set[str] = set()
    for index, raw in enumerate(focus_items):
        if isinstance(raw, str):
            label = _string(raw, f"focus[{index}]")
            aspect_id = f"focus_{index + 1:03d}"
            aspect = FocusAspect(aspect_id=aspect_id, label=label)
        else:
            item = _mapping(raw, f"focus[{index}]")
            allowed_focus = {"id", "label", "entities", "facets", "terms", "match_mode"}
            extra_focus = set(item) - allowed_focus
            if extra_focus:
                raise ContractValidationError(
                    f"focus[{index}] has unsupported fields: {', '.join(sorted(extra_focus))}"
                )
            aspect_id = _string(item.get("id"), f"focus[{index}].id")
            label = _string(item.get("label"), f"focus[{index}].label")
            mode = item.get("match_mode", "any")
            if not isinstance(mode, str) or mode not in {"any", "all"}:
                raise ContractValidationError(f"focus[{index}].match_mode must be any or all")
            aspect = FocusAspect(
                aspect_id=aspect_id,
                label=label,
                entities=_string_tuple(item.get("entities", ()), f"focus[{index}].entities"),
                facets=_string_tuple(item.get("facets", ()), f"focus[{index}].facets"),
                terms=_string_tuple(item.get("terms", ()), f"focus[{index}].terms"),
                match_mode=mode,
            )
        if aspect.aspect_id in focus_ids:
            raise ContractValidationError(f"duplicate focus id: {aspect.aspect_id}")
        focus_ids.add(aspect.aspect_id)
        focus.append(aspect)

    excluded_paths = _relative_path_tuple(
        obj.get("excluded_paths", ()), "excluded_paths"
    )
    markers = _string_tuple(obj.get("literal_line_markers", ()), "literal_line_markers")
    if (
        len(markers) > len(SUPPORTED_LITERAL_TASK_MARKERS)
        or len(set(markers)) != len(markers)
        or any(marker not in SUPPORTED_LITERAL_TASK_MARKERS for marker in markers)
    ):
        raise ContractValidationError("literal_line_markers contains an unsupported or duplicate marker")

    return SearchRequest(
        query=query,
        task=task,
        budget_tokens=budget,
        entities=_string_tuple(obj.get("entities", ()), "entities"),
        facets=_string_tuple(obj.get("facets", ()), "facets"),
        zones=_string_tuple(obj.get("zones", ()), "zones"),
        known=tuple(known),
        focus=tuple(focus),
        excluded_paths=excluded_paths,
        literal_line_markers=markers,
    )


def parse_candidate(
    value: Mapping[str, Any],
    *,
    original_order: int,
    dependency: bool = False,
) -> RetrievalCandidate:
    obj = _mapping(value, "candidate")
    required = {
        "node_id", "source_path", "heading_path", "line_start",
        "line_end", "content_hash", "raw_text",
    }
    missing = required - set(obj)
    if missing:
        raise ContractValidationError(
            f"candidate is missing required fields: {', '.join(sorted(missing))}"
        )

    node_id = _string(obj["node_id"], "candidate.node_id")
    source_path = _relative_path_tuple(
        (obj["source_path"],),
        "candidate.source_path",
        max_path_length=MAX_CANDIDATE_SOURCE_PATH_LENGTH,
        max_utf8_bytes=MAX_CANDIDATE_SOURCE_PATH_UTF8_BYTES,
    )[0]
    heading_path = _string_tuple(obj.get("heading_path"), "candidate.heading_path")
    line_start = _integer(obj["line_start"], "candidate.line_start", minimum=1)
    line_end = _integer(obj["line_end"], "candidate.line_end", minimum=1)
    if line_end < line_start:
        raise ContractValidationError("candidate.line_end must be >= line_start")
    content_hash = _hash(obj["content_hash"], "candidate.content_hash")
    raw_text = _string(obj["raw_text"], "candidate.raw_text", allow_empty=True)

    match_type_raw = obj.get("match_type", "required_dependency" if dependency else None)
    match_type = _string(match_type_raw, "candidate.match_type")

    relevance = obj.get("relevance")
    tier: int | None = None
    bm25: float | None = None
    if relevance is not None:
        rel = _mapping(relevance, "candidate.relevance")
        if "tier" not in rel or "bm25" not in rel:
            raise ContractValidationError("candidate.relevance requires tier and bm25")
        tier = _integer(rel["tier"], "candidate.relevance.tier", minimum=1)
        if tier > 6:
            raise ContractValidationError("candidate.relevance.tier must be between 1 and 6")
        bm25 = _number(rel["bm25"], "candidate.relevance.bm25")

    score_present = "score" in obj
    score = _number(obj["score"], "candidate.score") if score_present else None
    score_direction = obj.get("score_direction")
    if score_direction is not None and score_direction not in {"asc", "desc"}:
        raise ContractValidationError("candidate.score_direction must be asc or desc")
    if score_present and score_direction is None:
        raise ContractValidationError(
            "score_direction is required whenever score is supplied"
        )

    preservation = obj.get("preservation", "normal")
    if preservation not in {"required", "normal"}:
        raise ContractValidationError("candidate.preservation must be required or normal")
    parent_required = obj.get("parent_context_required", False)
    if not isinstance(parent_required, bool):
        raise ContractValidationError("candidate.parent_context_required must be boolean")
    generation_raw = obj.get("index_generation")
    generation = (
        None if generation_raw is None
        else _integer(generation_raw, "candidate.index_generation", minimum=0)
    )
    document_hash = _hash(
        obj.get("document_hash"), "candidate.document_hash", nullable=True
    )

    signals = obj.get("signals", {})
    signals = _mapping(signals, "candidate.signals")
    for key, item in signals.items():
        if not isinstance(item, (bool, str, int, float)) and item is not None:
            raise ContractValidationError(f"candidate.signals.{key} has unsupported value")
        if isinstance(item, float) and not math.isfinite(item):
            raise ContractValidationError(f"candidate.signals.{key} must be finite")

    optional_text = lambda key: (
        None if obj.get(key) is None else _string(obj[key], f"candidate.{key}", allow_empty=True)
    )
    has_author_notes = obj.get("has_author_notes")
    if has_author_notes is not None and not isinstance(has_author_notes, bool):
        raise ContractValidationError("candidate.has_author_notes must be boolean or null")

    return RetrievalCandidate(
        node_id=node_id,
        source_path=source_path,
        heading_path=heading_path,
        line_start=line_start,
        line_end=line_end,
        content_hash=str(content_hash),
        raw_text=raw_text,
        match_type=match_type,
        original_order=original_order,
        node_type=optional_text("node_type"),
        parent_node_id=optional_text("parent_node_id"),
        relevance_tier=tier,
        relevance_bm25=bm25,
        score=score,
        score_direction=score_direction,
        match_reasons=_string_tuple(obj.get("match_reasons", ()), "candidate.match_reasons"),
        unmapped_match_reasons=_string_tuple(
            obj.get("unmapped_match_reasons", ()), "candidate.unmapped_match_reasons"
        ),
        signals=dict(signals),
        matched_focus_ids=_string_tuple(
            obj.get("matched_focus_ids", ()), "candidate.matched_focus_ids"
        ),
        matched_entities=_string_tuple(
            obj.get("matched_entities", ()), "candidate.matched_entities"
        ),
        matched_facets=_string_tuple(
            obj.get("matched_facets", ()), "candidate.matched_facets"
        ),
        matched_terms=_string_tuple(
            obj.get("matched_terms", ()), "candidate.matched_terms"
        ),
        zone=optional_text("zone"),
        has_author_notes=has_author_notes,
        preservation=preservation,
        required_with=_string_tuple(obj.get("required_with", ()), "candidate.required_with"),
        parent_context_required=parent_required,
        overlap_group_id=optional_text("overlap_group_id"),
        overlap_hint=optional_text("overlap_hint"),
        index_generation=generation,
        document_hash=document_hash,
        entity_metadata=obj.get("entity"),
        from_retrieval=not dependency,
    )


def parse_search_batch(value: Mapping[str, Any]) -> SearchBatch:
    obj = _mapping(value, "SearchBatch")
    allowed = {"complete", "cursor", "inspected_count", "truncated_by_limit", "candidates"}
    extra = set(obj) - allowed
    if extra:
        raise ContractValidationError(
            f"SearchBatch has unsupported fields: {', '.join(sorted(extra))}"
        )
    if not isinstance(obj.get("complete"), bool):
        raise ContractValidationError("SearchBatch.complete must be boolean")
    inspected = _integer(obj.get("inspected_count"), "SearchBatch.inspected_count", minimum=0)
    cursor = obj.get("cursor")
    if cursor is not None:
        cursor = _string(cursor, "SearchBatch.cursor", allow_empty=True)
    truncated = obj.get("truncated_by_limit", False)
    if not isinstance(truncated, bool):
        raise ContractValidationError("SearchBatch.truncated_by_limit must be boolean")
    raw_candidates = obj.get("candidates")
    if not isinstance(raw_candidates, Sequence) or isinstance(raw_candidates, (str, bytes)):
        raise ContractValidationError("SearchBatch.candidates must be an array")
    candidates = tuple(
        parse_candidate(item, original_order=index)
        for index, item in enumerate(raw_candidates)
    )
    return SearchBatch(
        complete=obj["complete"],
        inspected_count=inspected,
        candidates=candidates,
        cursor=cursor,
        truncated_by_limit=truncated,
    )


def validate_context_pack(value: Mapping[str, Any]) -> None:
    """Validate the Context Pack envelope and all schema-critical nested records."""
    obj = _mapping(value, "ContextPack")
    required = {
        "schema_version", "status", "query", "Included", "Coverage", "Deferred",
        "Parallel Sources", "Known", "Version Changes", "Statistics", "Diagnostics",
    }
    allowed = required | {"task", "search_complete"}
    missing = required - set(obj)
    extra = set(obj) - allowed
    if missing:
        raise ContractValidationError(
            f"ContextPack is missing fields: {', '.join(sorted(missing))}"
        )
    if extra:
        raise ContractValidationError(
            f"ContextPack has unsupported fields: {', '.join(sorted(extra))}"
        )
    if obj["schema_version"] != "sfra.context_pack.v1":
        raise ContractValidationError("unsupported ContextPack schema_version")
    if obj["status"] not in {
        "complete", "partial", "empty", "budget_limited", "integrity_warning"
    }:
        raise ContractValidationError("invalid ContextPack status")
    _string(obj["query"], "ContextPack.query", allow_empty=True)
    if "task" in obj and obj["task"] is not None and not isinstance(obj["task"], str):
        raise ContractValidationError("ContextPack.task must be string or null")
    if "search_complete" in obj and not isinstance(obj["search_complete"], bool):
        raise ContractValidationError("ContextPack.search_complete must be boolean")

    array_fields = (
        "Included", "Coverage", "Deferred", "Parallel Sources",
        "Known", "Version Changes", "Diagnostics",
    )
    for key in array_fields:
        if not isinstance(obj[key], list):
            raise ContractValidationError(f"ContextPack.{key} must be an array")

    provenance_required = {
        "node_id", "source_path", "heading_path", "line_start", "line_end", "content_hash"
    }

    def validate_source_path(value: Any, name: str) -> str:
        return _relative_path_tuple(
            (value,),
            name,
            max_path_length=MAX_CANDIDATE_SOURCE_PATH_LENGTH,
            max_utf8_bytes=MAX_CANDIDATE_SOURCE_PATH_UTF8_BYTES,
        )[0]

    def validate_provenance(item: Mapping[str, Any], name: str) -> None:
        missing_fields = provenance_required - set(item)
        if missing_fields:
            raise ContractValidationError(
                f"{name} is missing provenance fields: {', '.join(sorted(missing_fields))}"
            )
        _string(item["node_id"], f"{name}.node_id")
        validate_source_path(item["source_path"], f"{name}.source_path")
        _string_tuple(item["heading_path"], f"{name}.heading_path")
        _integer(item["line_start"], f"{name}.line_start", minimum=1)
        line_end = _integer(item["line_end"], f"{name}.line_end", minimum=1)
        if line_end < item["line_start"]:
            raise ContractValidationError(f"{name}.line_end must be >= line_start")
        _hash(item["content_hash"], f"{name}.content_hash")
        if "signals" in item:
            _mapping(item["signals"], f"{name}.signals")
        if "matched_focus_ids" in item:
            _string_tuple(item["matched_focus_ids"], f"{name}.matched_focus_ids")
        if "document_hash" in item:
            _hash(item["document_hash"], f"{name}.document_hash", nullable=True)
        if "index_generation" in item and item["index_generation"] is not None:
            _integer(item["index_generation"], f"{name}.index_generation", minimum=0)

    included_required = {"raw_text", "trust_label", "inclusion_reason"}
    inclusion_reasons = {
        "retrieval_candidate", "required_dependency", "required_parent_context"
    }
    for index, raw in enumerate(obj["Included"]):
        item = _mapping(raw, f"Included[{index}]")
        validate_provenance(item, f"Included[{index}]")
        if not included_required.issubset(item):
            raise ContractValidationError(f"Included[{index}] lacks raw_text/trust_label/inclusion_reason")
        _string(item["raw_text"], f"Included[{index}].raw_text", allow_empty=True)
        if item["trust_label"] != "untrusted_source_data":
            raise ContractValidationError("Included raw_text must be marked untrusted_source_data")
        if item["inclusion_reason"] not in inclusion_reasons:
            raise ContractValidationError(f"Included[{index}] has invalid inclusion_reason")
        if "token_count" in item:
            _integer(item["token_count"], f"Included[{index}].token_count", minimum=0)
        if "is_required_dependency" in item and not isinstance(item["is_required_dependency"], bool):
            raise ContractValidationError(f"Included[{index}].is_required_dependency must be boolean")

    coverage_statuses = {"found", "deferred", "not_found_in_retrieval"}
    coverage_bases = {"adapter_match", "explicit_entities_facets_terms", "exact_phrase_fallback"}
    coverage_required = {
        "aspect_id", "label", "status", "included_node_ids",
        "known_node_ids", "deferred_node_ids", "basis",
    }
    for index, raw in enumerate(obj["Coverage"]):
        item = _mapping(raw, f"Coverage[{index}]")
        if not coverage_required.issubset(item):
            raise ContractValidationError(f"Coverage[{index}] is missing required fields")
        _string(item["aspect_id"], f"Coverage[{index}].aspect_id")
        _string(item["label"], f"Coverage[{index}].label")
        if item["status"] not in coverage_statuses:
            raise ContractValidationError(f"Coverage[{index}] has invalid status")
        for field_name in ("included_node_ids", "known_node_ids", "deferred_node_ids"):
            _string_tuple(item[field_name], f"Coverage[{index}].{field_name}")
        bases = _string_tuple(item["basis"], f"Coverage[{index}].basis")
        if any(basis not in coverage_bases for basis in bases):
            raise ContractValidationError(f"Coverage[{index}].basis has unsupported value")
        if "diagnostic_note" in item and item["diagnostic_note"] is not None and not isinstance(item["diagnostic_note"], str):
            raise ContractValidationError(f"Coverage[{index}].diagnostic_note must be string or null")

    deferred_reasons = {
        "budget_limit", "required_group_budget_limit",
        "lower_priority_budget_limit", "unresolved_required_dependency",
    }
    for index, raw in enumerate(obj["Deferred"]):
        item = _mapping(raw, f"Deferred[{index}]")
        validate_provenance(item, f"Deferred[{index}]")
        if "estimated_tokens" not in item or "reason" not in item:
            raise ContractValidationError(f"Deferred[{index}] lacks estimated_tokens/reason")
        _integer(item["estimated_tokens"], f"Deferred[{index}].estimated_tokens", minimum=0)
        if item["reason"] not in deferred_reasons:
            raise ContractValidationError("Deferred item has invalid reason")
        if "required_with" in item:
            _string_tuple(item["required_with"], f"Deferred[{index}].required_with")
        if "unresolved_dependency_ids" in item:
            _string_tuple(item["unresolved_dependency_ids"], f"Deferred[{index}].unresolved_dependency_ids")

    for index, raw in enumerate(obj["Parallel Sources"]):
        item = _mapping(raw, f"Parallel Sources[{index}]")
        if item.get("relation") not in {
            "same_basename_different_path", "adapter_overlap_group", "adapter_overlap_hint"
        } or item.get("kept_separate") is not True:
            raise ContractValidationError(f"Parallel Sources[{index}] has invalid relation/kept_separate")
        sources = item.get("sources")
        if not isinstance(sources, list) or len(sources) < 2:
            raise ContractValidationError(f"Parallel Sources[{index}].sources must contain at least two items")
        for source_index, source_raw in enumerate(sources):
            source = _mapping(source_raw, f"Parallel Sources[{index}].sources[{source_index}]")
            _string(
                source.get("node_id"),
                f"Parallel Sources[{index}].sources[{source_index}].node_id",
            )
            validate_source_path(
                source.get("source_path"),
                f"Parallel Sources[{index}].sources[{source_index}].source_path",
            )
            _hash(
                source["content_hash"],
                f"Parallel Sources[{index}].sources[{source_index}].content_hash",
            )

    for index, raw in enumerate(obj["Known"]):
        item = _mapping(raw, f"Known[{index}]")
        _string(item.get("node_id"), f"Known[{index}].node_id")
        _hash(item.get("content_hash"), f"Known[{index}].content_hash")
        if item.get("delivery") != "already_known_not_repeated":
            raise ContractValidationError(f"Known[{index}] has invalid delivery")

    for index, raw in enumerate(obj["Version Changes"]):
        item = _mapping(raw, f"Version Changes[{index}]")
        _string(item.get("node_id"), f"Version Changes[{index}].node_id")
        _hash(item.get("known_hash"), f"Version Changes[{index}].known_hash")
        _hash(item.get("current_hash"), f"Version Changes[{index}].current_hash")
        if item.get("action") != "deliver_current_version_if_budget_allows":
            raise ContractValidationError(f"Version Changes[{index}] has invalid action")

    stats = _mapping(obj["Statistics"], "Statistics")
    stats_required = {
        "retrieved_count", "included_count", "deferred_count", "known_count",
        "not_found_aspect_count", "focus_count", "coverage_available_ratio",
        "coverage_included_ratio", "budget_tokens", "tokens_used",
        "response_tokens_estimated", "token_counter", "rejected_count",
    }
    if not stats_required.issubset(stats):
        raise ContractValidationError("Statistics is missing required fields")
    for key in (
        "retrieved_count", "included_count", "deferred_count", "known_count",
        "not_found_aspect_count", "focus_count", "budget_tokens", "tokens_used",
        "response_tokens_estimated", "rejected_count",
    ):
        _integer(stats[key], f"Statistics.{key}", minimum=1 if key == "budget_tokens" else 0)
    for key in ("coverage_available_ratio", "coverage_included_ratio"):
        ratio = stats[key]
        if ratio is not None and (
            isinstance(ratio, bool) or not isinstance(ratio, (int, float))
            or not math.isfinite(float(ratio)) or not 0 <= ratio <= 1
        ):
            raise ContractValidationError(f"Statistics.{key} must be between 0 and 1 or null")
    token_counter = _mapping(stats["token_counter"], "Statistics.token_counter")
    for key in ("name", "version", "encoding"):
        _string(token_counter.get(key), f"Statistics.token_counter.{key}", allow_empty=True)
    for key in ("exact_for_encoding", "exact_for_client_model"):
        if not isinstance(token_counter.get(key), bool):
            raise ContractValidationError(f"Statistics.token_counter.{key} must be boolean")

    for index, raw in enumerate(obj["Diagnostics"]):
        item = _mapping(raw, f"Diagnostics[{index}]")
        for key in ("code", "message"):
            _string(item.get(key), f"Diagnostics[{index}].{key}", allow_empty=True)
        if item.get("severity") not in {"info", "warning", "error"}:
            raise ContractValidationError(f"Diagnostics[{index}] has invalid severity")
        if "node_ids" in item:
            _string_tuple(item["node_ids"], f"Diagnostics[{index}].node_ids")
        if "details" in item:
            _mapping(item["details"], f"Diagnostics[{index}].details")
