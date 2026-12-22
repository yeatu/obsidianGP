from __future__ import annotations

import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import uuid
from types import SimpleNamespace


class PilotFailure(RuntimeError):
    pass


_FULL_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_MAX_SOURCE_TREE_ENTRIES = 500_000
_MAX_MARKDOWN_DOCUMENTS = 100_000
_MAX_MARKDOWN_DOCUMENT_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_MARKDOWN_BYTES = 2 * 1024 * 1024 * 1024


def resolve_path_without_symlinks(path: Path, label: str) -> Path:
    """Reject symlinks in the supplied path before resolving it canonically."""
    try:
        supplied = Path(path).expanduser()
        if ".." in supplied.parts:
            raise PilotFailure(f"{label} path contains a parent traversal component")
        candidate = supplied.absolute()
        for component in (candidate, *candidate.parents):
            if component.is_symlink():
                raise PilotFailure(f"{label} path contains a symbolic link")
        return candidate.resolve(strict=True)
    except PilotFailure:
        raise
    except (OSError, RuntimeError, ValueError):
        raise PilotFailure(f"{label} path cannot be resolved safely") from None


def validate_full_commit_sha(value: str, label: str) -> str:
    if not isinstance(value, str) or _FULL_COMMIT_SHA_RE.fullmatch(value) is None:
        raise PilotFailure(f"{label} must be a full lowercase 40-character commit SHA")
    return value


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def list_markdown_files(vault_root: Path) -> list[Path]:
    """Enumerate Markdown files without following symlinks or special files."""
    if ".." in vault_root.parts:
        raise PilotFailure("source root path contains a parent traversal component")
    try:
        root_candidate = vault_root.absolute()
    except (OSError, RuntimeError, ValueError):
        raise PilotFailure("source root cannot be resolved safely") from None
    for component in (root_candidate, *root_candidate.parents):
        try:
            if component.is_symlink():
                raise PilotFailure("source root path contains a symbolic link")
        except OSError:
            raise PilotFailure("source root path cannot be safely inspected") from None
    try:
        root = root_candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise PilotFailure("source root cannot be resolved safely") from None
    if not root.is_dir():
        raise PilotFailure("source root is not a directory")

    pending = [root]
    markdown_files: list[Path] = []
    entry_count = 0
    total_markdown_bytes = 0
    while pending:
        directory = pending.pop()
        try:
            entries = []
            with os.scandir(directory) as scan:
                for entry in scan:
                    entry_count += 1
                    if entry_count > _MAX_SOURCE_TREE_ENTRIES:
                        raise PilotFailure("source tree exceeds the configured entry limit")
                    entries.append(entry)
            entries.sort(key=lambda entry: (entry.name.casefold(), entry.name))
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                try:
                    if entry.is_symlink():
                        raise PilotFailure(
                            "source tree contains a symbolic link: " + relative
                        )
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        if path.suffix.lower() == ".md":
                            info = entry.stat(follow_symlinks=False)
                            if info.st_size > _MAX_MARKDOWN_DOCUMENT_BYTES:
                                raise PilotFailure(
                                    "Markdown document exceeds the configured byte limit: "
                                    + relative
                                )
                            markdown_files.append(path)
                            if len(markdown_files) > _MAX_MARKDOWN_DOCUMENTS:
                                raise PilotFailure(
                                    "source tree exceeds the Markdown document limit"
                                )
                            total_markdown_bytes += info.st_size
                            if total_markdown_bytes > _MAX_TOTAL_MARKDOWN_BYTES:
                                raise PilotFailure(
                                    "source tree exceeds the configured Markdown byte limit"
                                )
                    else:
                        raise PilotFailure(
                            "source tree contains a non-regular filesystem entry: "
                            + relative
                        )
                except OSError:
                    raise PilotFailure(
                        "source tree changed during safe enumeration: " + relative
                    ) from None
        except OSError:
            raise PilotFailure("source tree cannot be safely enumerated") from None

    return sorted(
        markdown_files,
        key=lambda item: (
            item.relative_to(root).as_posix().casefold(),
            item.relative_to(root).as_posix(),
        ),
    )


def load_node_identity_inventory(database_path):
    """Read only the persisted source-path/Node-ID/Content-Hash tuples."""
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            """
            SELECT documents.source_path, structural_nodes.node_id,
                   structural_nodes.content_hash
            FROM structural_nodes
            JOIN documents USING (document_pk)
            ORDER BY documents.source_path, structural_nodes.node_id
            """
        ).fetchall()
    finally:
        connection.close()

    inventory = tuple(
        (source_path, node_id, content_hash)
        for source_path, node_id, content_hash in rows
    )
    if any(
        not all(isinstance(value, str) and value for value in row)
        for row in inventory
    ):
        raise PilotFailure("full-corpus E1 identity inventory contains malformed values")
    if len({node_id for _, node_id, _ in inventory}) != len(inventory):
        raise PilotFailure("persisted full-corpus E1 Node IDs are not unique")
    return inventory


def make_runtime(snapshot):
    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_search.runtime import search_structural_database
    from sfra_context_builder import ContextBuilder, TiktokenCounter
    from sfra_context_integrations import (
        E1DependencyResolver, E1SourceReader, E2SearchAdapter, SearchVaultService
    )
    from sfra_context_integrations.pipeline import (
        ContextIntegrationPipeline, SourceReadRequest
    )

    counter = TiktokenCounter("o200k_base")
    api = SimpleNamespace(
        read_source_scope=read_source_scope,
        resolve_current_node=resolve_current_node,
    )
    reader = E1SourceReader(api, snapshot, counter)
    adapter = E2SearchAdapter(
        snapshot, reader, search_call=search_structural_database, search_limit=30
    )
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=adapter,
        context_builder=ContextBuilder(counter),
        source_reader=reader,
        dependency_resolver=E1DependencyResolver(reader),
    )
    return reader, adapter, SearchVaultService(pipeline), SourceReadRequest


def _same_line_code_span_end(line, position, delimiter_length):
    """Return a same-line matching code-span end, or None for a literal run."""
    backtick = chr(96)
    cursor = position
    while cursor < len(line):
        if line[cursor] != backtick:
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(line) and line[run_end] == backtick:
            run_end += 1
        # Backslash escapes do not apply inside a code span, so even a
        # backslash immediately before this run cannot escape its closing role.
        if run_end - cursor == delimiter_length:
            return run_end
        cursor = run_end
    return None


def _markdown_container_content(line):
    """Return fence-detection text after blockquote/list container prefixes."""
    position = 0
    quote_depth = 0
    list_indent = 0
    while True:
        remaining = line[position:]
        quote = re.match(r"^ {0,3}> ?", remaining)
        if quote is not None:
            position += quote.end()
            quote_depth += 1
            continue
        list_marker = re.match(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]", remaining)
        if list_marker is not None:
            position += list_marker.end()
            list_indent += list_marker.end()
            continue
        break
    quote_line = line
    quote_position = 0
    while True:
        quote = re.match(r"^ {0,3}> ?", quote_line[quote_position:])
        if quote is None:
            break
        quote_position += quote.end()
    quote_line = quote_line[quote_position:]
    return line[position:], quote_line, quote_depth, list_indent

def _markdown_fence_closing_candidates(line, quote_depth, list_indent):
    """Strip the opening fence's list/blockquote containers in either nesting order."""
    pending = [(line, quote_depth, list_indent == 0)]
    visited = set()
    candidates = []
    while pending:
        remaining, quotes_left, list_consumed = pending.pop()
        state = (remaining, quotes_left, list_consumed)
        if state in visited:
            continue
        visited.add(state)
        if quotes_left == 0 and list_consumed:
            candidates.append(remaining)
            continue
        if quotes_left:
            quote = re.match(r"^ {0,3}> ?", remaining)
            if quote is not None:
                pending.append(
                    (remaining[quote.end():], quotes_left - 1, list_consumed)
                )
        if not list_consumed:
            list_prefix = " " * list_indent
            if remaining.startswith(list_prefix):
                pending.append(
                    (remaining[list_indent:], quotes_left, True)
                )
    return candidates


def _markdown_lines_outside_fenced_blocks(raw_text):
    """Return Markdown lines outside fenced blocks and inline HTML comments."""
    protected_text, code_span_less_than = _protect_inline_code_spans_from_block_markup(raw_text)
    visible_lines = []
    fence_char = None
    fence_length = 0
    fence_quote_depth = None
    fence_list_indent = None
    in_html_comment = False
    in_indented_code = False
    in_raw_html_block = False
    raw_html_block_tags = (
        "address|article|aside|base|basefont|blockquote|body|caption|center|col|"
        "colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|"
        "footer|form|frame|frameset|h1|h2|h3|h4|h5|h6|head|header|hr|html|"
        "iframe|legend|li|link|main|menu|menuitem|meta|nav|noframes|ol|"
        "optgroup|option|p|param|search|section|source|summary|table|tbody|"
        "td|tfoot|th|thead|title|tr|track|ul"
    )
    raw_html_block_start = re.compile(
        r"^ {0,3}</?(?:" + raw_html_block_tags + r")(?=[\s/>])",
        re.IGNORECASE,
    )
    backtick = chr(96)
    for line in re.split(r"\r\n|\r|\n", protected_text):
        container_line, blockquote_line, blockquote_depth, list_indent = _markdown_container_content(line)
        if fence_char is not None:
            if blockquote_depth == fence_quote_depth:
                for closing_line in _markdown_fence_closing_candidates(
                    line,
                    fence_quote_depth,
                    fence_list_indent or 0,
                ):
                    closing = re.match(r"^ {0,3}(\x60+|~+)[ \t]*$", closing_line)
                    if (
                        closing is not None
                        and closing.group(1)[0] == fence_char
                        and len(closing.group(1)) >= fence_length
                    ):
                        fence_char = None
                        fence_length = 0
                        fence_quote_depth = None
                        fence_list_indent = None
                        break
            continue

        if not in_raw_html_block:
            opening = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", container_line)
            if not in_html_comment and opening is not None:
                marker = opening.group(1)
                info = opening.group(2)
                if marker[0] != backtick or backtick not in info:
                    fence_char = marker[0]
                    fence_length = len(marker)
                    fence_quote_depth = blockquote_depth
                    fence_list_indent = list_indent
                    in_indented_code = False
                    continue

            if not in_html_comment and raw_html_block_start.match(container_line):
                in_raw_html_block = True
                in_indented_code = False

        # A CommonMark raw HTML block is opaque to Markdown block parsing
        # until its terminating blank line. Its indented text is still HTML
        # content, not an indented Markdown code block.
        inside_raw_html_block = in_raw_html_block
        if inside_raw_html_block and not container_line.strip():
            in_raw_html_block = False
            inside_raw_html_block = True

        # CommonMark indented code blocks are non-rendered source code too.
        # Preserve their blank-line boundaries but never feed their contents
        # to semantic, heading, task-marker, or HTML-comment extraction.
        if not in_html_comment and not inside_raw_html_block:
            if in_indented_code:
                if not container_line.strip():
                    visible_lines.append("")
                    continue
                if container_line.startswith("    ") or container_line.startswith("\t"):
                    visible_lines.append("")
                    continue
                in_indented_code = False
            if container_line.startswith("    ") or container_line.startswith("\t"):
                in_indented_code = True
                visible_lines.append("")
                continue

        # A leading HTML comment is not whitespace. Keep a barrier so text
        # after it cannot be promoted into an ATX heading or task-list line.
        visible_parts = []
        position = 0
        commented_prefix = False
        visible_prefix_has_non_whitespace = False
        while position < len(line):
            if in_html_comment:
                if not visible_prefix_has_non_whitespace:
                    commented_prefix = True
                closing_index = line.find("-->", position)
                if closing_index < 0:
                    position = len(line)
                    break
                in_html_comment = False
                position = closing_index + 3
                continue

            if line[position] == backtick:
                run_end = position + 1
                while run_end < len(line) and line[run_end] == backtick:
                    run_end += 1
                backslashes = 0
                check = position - 1
                while check >= 0 and line[check] == chr(92):
                    backslashes += 1
                    check -= 1
                if backslashes % 2 == 0:
                    close_end = _same_line_code_span_end(
                        line,
                        run_end,
                        run_end - position,
                    )
                    if close_end is not None:
                        visible_span = line[position:close_end]
                        visible_parts.append(visible_span)
                        if visible_span.strip():
                            visible_prefix_has_non_whitespace = True
                        position = close_end
                        continue
                visible_run = line[position:run_end]
                visible_parts.append(visible_run)
                if visible_run.strip():
                    visible_prefix_has_non_whitespace = True
                position = run_end
                continue

            if line.startswith("<!--", position):
                if not visible_prefix_has_non_whitespace:
                    commented_prefix = True
                closing_index = line.find("-->", position + 4)
                if closing_index < 0:
                    in_html_comment = True
                    position = len(line)
                    break
                position = closing_index + 3
                continue

            character = line[position]
            visible_parts.append(character)
            if not character.isspace():
                visible_prefix_has_non_whitespace = True
            position += 1

        visible_line = "".join(visible_parts)
        if commented_prefix:
            visible_line = "\x00" + visible_line
        visible_lines.append(visible_line)
    return [line.replace(code_span_less_than, "<") for line in visible_lines]



class _VisibleSemanticHTMLParser(HTMLParser):
    """Collect Markdown prose while excluding non-visible raw HTML sections."""

    _BLOCK_TAGS = frozenset({
        "address", "article", "aside", "blockquote", "br", "dd", "details",
        "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
        "nav", "ol", "p", "section", "summary", "table", "tbody", "td",
        "tfoot", "th", "thead", "tr", "ul",
    })
    _HIDDEN_TAGS = frozenset({
        "head",
        "iframe",
        "noframes",
        "noscript",
        "pre",
        "script",
        "style",
        "template",
        "textarea",
        "title",
    })

    def __init__(self, *, hide_code: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self._hide_code = hide_code
        self._hidden_tags: list[str] = []
        self._details_stack: list[dict[str, bool | int | None]] = []
        self._element_stack: list[str] = []
        self._block_tags: list[str] = []
        self._structural_line_blocked = False
        self._structural_line_has_visible_text = False
        self._visible_parts: list[str] = []

    def _is_content_hidden(self) -> bool:
        if self._hidden_tags:
            return True
        return any(
            state["inherited_hidden"]
            or (not state["open"] and not state["summary_open"])
            for state in self._details_stack
        )

    def handle_starttag(self, tag: str, attrs) -> None:
        attribute_values = {
            name.casefold(): value
            for name, value in attrs
            if type(name) is str
        }
        style_values = [
            value
            for name, value in attrs
            if type(name) is str and name.casefold() == "style"
        ]
        hidden_presentation = any(
            (
                name.casefold() == "display"
                and type(value) is str
                and value.strip().casefold() == "none"
            )
            or (
                name.casefold() == "visibility"
                and type(value) is str
                and value.strip().casefold() in {"hidden", "collapse"}
            )
            or (
                name.casefold() == "opacity"
                and type(value) is str
                and re.fullmatch(
                    r"(?:0+(?:\.0*)?|\.0+)(?:%)?",
                    value.strip().casefold(),
                ) is not None
            )
            for name, value in attrs
            if type(name) is str
        )
        hidden_style = False
        for style_value in style_values:
            if type(style_value) is not str:
                continue
            for declaration in style_value.split(";"):
                property_name, separator, property_value = declaration.partition(":")
                if not separator:
                    continue
                property_name = property_name.strip().casefold()
                property_value = property_value.split("!", 1)[0].strip().casefold()
                if (
                    (property_name == "display" and property_value == "none")
                    or (
                        property_name == "visibility"
                        and property_value in {"hidden", "collapse"}
                    )
                    or (
                        property_name == "content-visibility"
                        and property_value == "hidden"
                    )
                    or (
                        property_name == "opacity"
                        and re.fullmatch(r"(?:0+(?:\.0*)?|\.0+)(?:%)?", property_value)
                        is not None
                    )
                ):
                    hidden_style = True
                    break
            if hidden_style:
                break

        if tag == "details":
            inherited_hidden = self._is_content_hidden()
            self._details_stack.append({
                "open": "open" in attribute_values,
                "summary_seen": False,
                "summary_open": False,
                "summary_element_depth": None,
                "element_depth": len(self._element_stack),
                "inherited_hidden": inherited_hidden,
            })
            if not self._hide_code and not inherited_hidden:
                self._visible_parts.append("\n")
        elif tag == "summary" and self._details_stack:
            state = self._details_stack[-1]
            is_direct_child = (
                bool(self._element_stack)
                and self._element_stack[-1] == "details"
                and len(self._element_stack) == state["element_depth"] + 1
            )
            if (
                is_direct_child
                and not state["open"]
                and not state["summary_seen"]
                and not state["inherited_hidden"]
            ):
                state["summary_seen"] = True
                state["summary_open"] = True
                state["summary_element_depth"] = len(self._element_stack)

        hidden_element = (
            "hidden" in attribute_values
            or hidden_style
            or hidden_presentation
            or (tag == "dialog" and "open" not in attribute_values)
        )
        void_element = tag in {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }
        if not void_element:
            self._element_stack.append(tag)
        if (
            tag in self._HIDDEN_TAGS
            or (tag == "code" and self._hide_code)
            or (hidden_element and not void_element)
        ):
            if self._hide_code and not self._structural_line_has_visible_text:
                self._structural_line_blocked = True
            if not self._hide_code and not self._hidden_tags and not self._is_content_hidden():
                self._visible_parts.append("\n")
            self._hidden_tags.append(tag)
            return
        if not self._is_content_hidden() and tag in self._BLOCK_TAGS:
            if self._hide_code:
                if tag in {"br", "hr"}:
                    self._structural_line_blocked = True
                else:
                    self._block_tags.append(tag)
            self._visible_parts.append("\n")
            if self._hide_code:
                self._structural_line_has_visible_text = False

    def handle_endtag(self, tag: str) -> None:
        # Track the actual HTML nesting so only a direct summary child can
        # expose the first summary of a closed details element.
        matched_depth = None
        for index in range(len(self._element_stack) - 1, -1, -1):
            if self._element_stack[index] == tag:
                matched_depth = index
                break

        if tag == "summary" and matched_depth is not None:
            for state in reversed(self._details_stack):
                if state["summary_element_depth"] == matched_depth:
                    state["summary_open"] = False
                    state["summary_element_depth"] = None
                    break

        if matched_depth is not None:
            # Closing any ancestor removes details elements nested inside it,
            # including malformed/unclosed descendants. Keep only details
            # states whose opening tag is still an ancestor of the closing tag.
            self._details_stack = [
                state
                for state in self._details_stack
                if state["element_depth"] < matched_depth
            ]
            del self._element_stack[matched_depth:]

        for index in range(len(self._hidden_tags) - 1, -1, -1):
            if self._hidden_tags[index] == tag:
                del self._hidden_tags[index:]
                if self._hide_code:
                    if not self._structural_line_has_visible_text:
                        self._structural_line_blocked = True
                elif not self._is_content_hidden():
                    self._visible_parts.append("\n")
                return

        if tag in self._BLOCK_TAGS:
            if self._hide_code:
                for index in range(len(self._block_tags) - 1, -1, -1):
                    if self._block_tags[index] == tag:
                        del self._block_tags[index:]
                        break
                self._structural_line_blocked = True
                self._structural_line_has_visible_text = False
            elif not self._is_content_hidden():
                self._visible_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._is_content_hidden():
            if self._hide_code:
                for part in re.findall(r"\r\n|\r|\n", data):
                    self._visible_parts.append(part)
                    self._structural_line_blocked = False
                    self._structural_line_has_visible_text = False
            return
        if not self._hide_code:
            self._visible_parts.append(data)
            return
        for part in re.split(r"(\r\n|\r|\n)", data):
            if part in {"\r\n", "\r", "\n"}:
                self._visible_parts.append(part)
                self._structural_line_blocked = False
                self._structural_line_has_visible_text = False
                continue
            if not part:
                continue
            if self._structural_line_blocked or self._block_tags:
                if not self._structural_line_blocked:
                    self._visible_parts.append("\x00")
                self._structural_line_blocked = True
            elif part.strip():
                self._structural_line_has_visible_text = True
            self._visible_parts.append(part)

    def visible_text(self) -> str:
        return "".join(self._visible_parts)


def _markdown_code_span_end(text: str, position: int, delimiter_length: int):
    """Return the matching exact-length backtick run, including across newlines."""
    backtick = chr(96)
    cursor = position
    while cursor < len(text):
        if text[cursor] != backtick:
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(text) and text[run_end] == backtick:
            run_end += 1
        if run_end - cursor == delimiter_length:
            return run_end
        cursor = run_end
    return None


def _markdown_code_span_open_end(text: str, position: int):
    """Return the end and length of an unescaped backtick delimiter run."""
    run_end = position + 1
    while run_end < len(text) and text[run_end] == chr(96):
        run_end += 1
    backslashes = 0
    check = position - 1
    while check >= 0 and text[check] == chr(92):
        backslashes += 1
        check -= 1
    if backslashes % 2:
        return None
    return run_end, run_end - position


def _protect_inline_code_spans_from_block_markup(text: str) -> tuple[str, str]:
    """Prevent HTML-comment/raw-block scanning from interpreting code-span text."""
    sentinel_codepoint = 0xE000
    while chr(sentinel_codepoint) in text:
        sentinel_codepoint += 1
        if sentinel_codepoint > 0xF8FF:
            raise PilotFailure("could not allocate an HTML-safe inline-code sentinel")
    sentinel = chr(sentinel_codepoint)
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        parts.append(text[position:run_end])
        code_text = text[run_end:close_end - delimiter_length]
        parts.append(code_text.replace("<", sentinel))
        parts.append(text[close_end - delimiter_length:close_end])
        position = close_end
    return "".join(parts), sentinel


def _protect_markdown_code_spans_from_html_parsing(text: str) -> str:
    """Keep single- and multi-line code spans visible without parsing literal HTML."""
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        parts.append(text[position:run_end])
        code_text = text[run_end:close_end - delimiter_length]
        parts.append(
            code_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        parts.append(text[close_end - delimiter_length:close_end])
        position = close_end
    return "".join(parts)


def _mask_markdown_code_spans_from_structural_checks(text: str) -> str:
    """Mask full code spans while preserving line breaks for heading/task inventories."""
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        span = text[position:close_end]
        parts.append(re.sub(r"[^\r\n]", "\x00", span))
        position = close_end
    return "".join(parts)


def _strip_markdown_link_destinations(text: str) -> str:
    """Keep rendered link labels but discard non-rendered inline/reference destinations."""
    output = []
    position = 0
    while position < len(text):
        if text[position] == chr(96):
            opening = _markdown_code_span_open_end(text, position)
            if opening is not None:
                run_end, delimiter_length = opening
                close_end = _markdown_code_span_end(text, run_end, delimiter_length)
                if close_end is not None:
                    output.append(text[position:close_end])
                    position = close_end
                    continue

        if text.startswith("](", position):
            preceding_backslashes = 0
            check = position - 1
            while check >= 0 and text[check] == chr(92):
                preceding_backslashes += 1
                check -= 1
            if preceding_backslashes % 2 == 0:
                cursor = position + 2
                nested_parentheses = 0
                angle_destination = False
                escaped = False
                while cursor < len(text):
                    character = text[cursor]
                    if escaped:
                        escaped = False
                    elif character == chr(92):
                        escaped = True
                    elif angle_destination:
                        if character == ">":
                            angle_destination = False
                    elif character == "<" and nested_parentheses == 0:
                        angle_destination = True
                    elif character == "(":
                        nested_parentheses += 1
                    elif character == ")":
                        if nested_parentheses == 0:
                            output.append("]")
                            position = cursor + 1
                            break
                        nested_parentheses -= 1
                    cursor += 1
                else:
                    output.append(text[position])
                    position += 1
                if position == cursor + 1:
                    continue
                continue

        if text[position] == "]":
            preceding_backslashes = 0
            check = position - 1
            while check >= 0 and text[check] == chr(92):
                preceding_backslashes += 1
                check -= 1
            if preceding_backslashes % 2 == 0:
                cursor = position + 1
                while cursor < len(text) and text[cursor] in " \\t":
                    cursor += 1
                if cursor < len(text) and text[cursor] == "[":
                    label_end = cursor + 1
                    escaped = False
                    while label_end < len(text):
                        character = text[label_end]
                        if escaped:
                            escaped = False
                        elif character == chr(92):
                            escaped = True
                        elif character == "]":
                            output.append("]")
                            position = label_end + 1
                            break
                        label_end += 1
                    else:
                        output.append(text[position])
                        position += 1
                    if position == label_end + 1:
                        continue
                    continue

        output.append(text[position])
        position += 1
    return "".join(output)


def _visible_markdown_text_for_semantic_checks(raw_text: str) -> str:
    """Project reader-facing Markdown text, excluding non-rendered content and link targets."""
    visible_lines = _markdown_lines_outside_fenced_blocks(raw_text)
    projected_lines = []
    for line in visible_lines:
        # Reference definitions are metadata, not visible document prose.
        if re.match(r"^ {0,3}\[[^\]]+\]:[ \t]*\S", line):
            continue
        projected_lines.append(line)
    protected = _protect_markdown_code_spans_from_html_parsing("\n".join(projected_lines))
    projected = _strip_markdown_link_destinations(protected)
    parser = _VisibleSemanticHTMLParser()
    parser.feed(projected)
    parser.close()
    return parser.visible_text()


def _visible_markdown_lines_for_structural_checks(raw_text):
    """Return Markdown lines after fences, comments, code spans and hidden HTML are removed."""
    markdown_lines = _markdown_lines_outside_fenced_blocks(raw_text)
    markdown_text = "\n".join(markdown_lines)
    masked_code = _mask_markdown_code_spans_from_structural_checks(markdown_text)
    projected = _strip_markdown_link_destinations(masked_code)
    parser = _VisibleSemanticHTMLParser(hide_code=True)
    parser.feed(projected)
    parser.close()
    return _markdown_lines_outside_fenced_blocks(parser.visible_text())


def _markdown_bullet_inventory(raw_text):
    """Return exact visible top-level Markdown task bullets."""
    return tuple(
        line for line in _visible_markdown_lines_for_structural_checks(raw_text)
        if line.startswith("- ")
    )


def _markdown_heading_texts(raw_text):
    """Return exact visible ATX Markdown heading titles."""
    headings = set()
    for line in _visible_markdown_lines_for_structural_checks(raw_text):
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            continue
        marker_count = len(stripped) - len(stripped.lstrip("#"))
        if (
            marker_count < 1
            or marker_count > 6
            or marker_count >= len(stripped)
            or stripped[marker_count] not in " \t"
        ):
            continue
        heading_text = stripped[marker_count:].strip()
        heading_text = re.sub(r"[ \t]+#+[ \t]*$", "", heading_text).strip()
        if heading_text:
            headings.add(heading_text)
    return headings


def find_candidate(
    search_result,
    expected_path,
    expected_heading=None,
    expected_content_terms=None,
):
    """Select the requested source node, not merely any node from its file."""
    candidates = search_result.batch.candidates
    required_terms = tuple(expected_content_terms or ())

    def matches_expected_content(item):
        raw_text = getattr(item, "raw_text", None)
        if not isinstance(raw_text, str):
            return False
        normalized = _visible_markdown_text_for_semantic_checks(raw_text).casefold()
        return all(
            isinstance(term, str) and term and term.casefold() in normalized
            for term in required_terms
        )

    path_matches = [
        item for item in candidates
        if getattr(item, "source_path", None) == expected_path
    ]
    match = next(
        (
            item for item in path_matches
            if (
                expected_heading is None
                or expected_heading in tuple(getattr(item, "heading_path", ()))
            )
            and matches_expected_content(item)
        ),
        None,
    )
    if match is None:
        observed = [
            {
                "source_path": getattr(item, "source_path", None),
                "heading_path": list(getattr(item, "heading_path", ())),
            }
            for item in candidates[:10]
        ]
        requirement = "path"
        if expected_heading is not None:
            requirement += " and heading"
        if required_terms:
            requirement += " and semantic content"
        raise PilotFailure(
            "expected " + requirement + " not retrieved: "
            + expected_path
            + ("; heading: " + expected_heading if expected_heading is not None else "")
            + ("; content terms: " + str(list(required_terms)) if required_terms else "")
            + "; candidates: " + str(observed)
        )
    return match, len(candidates)


def build_search_vault_payload(spec):
    """Keep source filters as typed Issue payload fields, never as query prose."""
    payload = {
        "query": spec["query"],
        "task": "Read-only W1 quality pilot " + spec["label"],
        "budget_tokens": spec.get("search_budget_tokens", 6000),
    }
    for field in ("excluded_paths", "literal_line_markers"):
        if field in spec:
            payload[field] = list(spec[field])
    return payload


def _projection_field(item, field, default=None):
    if isinstance(item, dict):
        return item.get(field, default)
    return getattr(item, field, default)


def verify_structured_search_filter_projection(
    case_label,
    items,
    *,
    excluded_paths=(),
    literal_line_markers=(),
    check_markers=True,
    allow_required_context=False,
):
    """Reject exclusions everywhere; apply task markers only to retrieval candidates."""
    if not isinstance(items, (list, tuple)):
        raise PilotFailure(case_label + ": filtered result collection is invalid")
    excluded = frozenset(excluded_paths)
    markers = tuple(literal_line_markers) if check_markers else ()
    checked = 0
    for item in items:
        source_path = _projection_field(item, "source_path")
        raw_text = _projection_field(item, "raw_text", "")
        if not isinstance(source_path, str) or not source_path:
            raise PilotFailure(case_label + ": filtered result has no canonical source path")
        if source_path in excluded:
            raise PilotFailure(
                case_label + ": result contains explicitly excluded path " + source_path
            )
        if markers:
            marker_required = True
            if allow_required_context:
                inclusion_reason = _projection_field(item, "inclusion_reason")
                if inclusion_reason in {"required_dependency", "required_parent_context"}:
                    marker_required = False
                elif inclusion_reason != "retrieval_candidate":
                    raise PilotFailure(
                        case_label + ": W1 projection item has an unsupported inclusion reason"
                    )
            if marker_required:
                if not isinstance(raw_text, str):
                    raise PilotFailure(case_label + ": task-marker result has no source text")
                visible_lines = _visible_markdown_lines_for_structural_checks(raw_text)
                if not any(
                    line.startswith(marker)
                    for line in visible_lines
                    for marker in markers
                ):
                    raise PilotFailure(
                        case_label + ": result does not contain a requested literal task marker"
                    )
        checked += 1
    return checked


def _matching_projection_item(case_label, surface, items, candidate):
    matches = [
        item for item in items
        if (
            _projection_field(item, "node_id") == candidate.node_id
            and _projection_field(item, "source_path") == candidate.source_path
        )
    ]
    if len(matches) != 1:
        raise PilotFailure(
            case_label + ": selected node must appear exactly once in " + surface
        )
    item = matches[0]
    if tuple(_projection_field(item, "heading_path", ())) != tuple(candidate.heading_path):
        raise PilotFailure(
            case_label + ": selected node heading identity changed in " + surface
        )
    if _projection_field(item, "content_hash") != candidate.content_hash:
        raise PilotFailure(
            case_label + ": selected node content hash changed in " + surface
        )
    raw_text = _projection_field(item, "raw_text")
    if not isinstance(raw_text, str) or raw_text != candidate.raw_text:
        raise PilotFailure(
            case_label + ": selected node content is missing or changed in " + surface
        )
    return item


def require_expected_search_content(
    case_label,
    candidate,
    included_items,
    projected_items,
    projection_content_status,
    *,
    expected_heading=None,
    expected_bullet_count=None,
    expected_bullets=(),
    expected_subheadings=(),
    expected_content_terms=(),
):
    """Bind semantic assertions to the exact selected node in B1 and W1."""
    task_bullets = tuple(expected_bullets or ())
    subheadings = tuple(expected_subheadings or ())
    content_terms = tuple(expected_content_terms or ())
    if projection_content_status != "included":
        raise PilotFailure(
            case_label + ": W1 search projection does not expose included content"
        )
    if expected_heading is not None and expected_heading not in candidate.heading_path:
        raise PilotFailure(
            case_label + ": selected node is not under expected heading " + expected_heading
        )

    included = _matching_projection_item(
        case_label, "B1 Context Pack", included_items, candidate
    )
    projected = _matching_projection_item(
        case_label, "W1 search projection", projected_items, candidate
    )

    def verify_text(raw_text, surface):
        actual_bullets = _markdown_bullet_inventory(raw_text)
        if expected_bullet_count is not None and len(actual_bullets) != expected_bullet_count:
            raise PilotFailure(
                case_label + ": " + surface + " exposes "
                + str(len(actual_bullets)) + " task bullets; expected "
                + str(expected_bullet_count)
            )
        if task_bullets and tuple(actual_bullets) != task_bullets:
            raise PilotFailure(
                case_label + ": " + surface + " task list differs from the pinned expected list"
            )
        visible_headings = _markdown_heading_texts(raw_text)
        for subheading in subheadings:
            if subheading not in visible_headings:
                raise PilotFailure(
                    case_label + ": " + surface + " omitted expected subheading "
                    + subheading
                )
        normalized = _visible_markdown_text_for_semantic_checks(raw_text).casefold()
        missing = [
            term for term in content_terms
            if not isinstance(term, str) or not term or term.casefold() not in normalized
        ]
        if missing:
            raise PilotFailure(
                case_label + ": " + surface + " omitted expected semantic content "
                + str(missing)
            )

    verify_text(candidate.raw_text, "retrieved node")
    verify_text(_projection_field(included, "raw_text"), "B1 Context Pack")
    verify_text(_projection_field(projected, "raw_text"), "W1 search projection")
    return {
        "node_id": candidate.node_id,
        "source_path": candidate.source_path,
        "heading_path": list(candidate.heading_path),
        "task_bullet_count": expected_bullet_count,
        "task_bullets_verified": bool(task_bullets),
        "subheadings": list(subheadings),
        "content_terms": list(content_terms),
        "included_in_b1": True,
        "included_in_w1": True,
        "exact_node_identity_preserved": True,
    }


def run_case(spec, snapshot, runtime, second_runtime):
    from sfra_context_builder import parse_search_request

    reader, _, service, _ = runtime
    reader2, _, _, _ = second_runtime
    request = parse_search_request({
        "query": spec["query"],
        "task": "SFRA real-materials pilot " + spec["label"],
        "budget_tokens": 6000,
    })

    # One pipeline call supplies both E2 candidates and the B1 Context Pack.
    # Exact E1 source reads below use the same pinned E3 reader directly, and
    # the second fresh index verifies the same logical ID without a duplicate
    # repeat search over the full corpus.
    integrated = service.search(request)
    candidate, count = find_candidate(integrated.search, spec["expected_path"])

    address = reader.resolve_current_node(candidate.node_id, snapshot.ref)
    if address.get("status") != "ok":
        raise PilotFailure(spec["label"] + ": current-node resolution failed")
    if address.get("address", {}).get("content_hash") != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": E1/E2 Content Hash mismatch")

    node_read = reader.read_scope(candidate.node_id, candidate.content_hash, "node", snapshot.ref)
    document_read = reader.read_scope(
        candidate.node_id, candidate.content_hash, "document", snapshot.ref
    )
    if node_read.get("status") != "ok" or not node_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": node source read failed")
    if document_read.get("status") != "ok" or not document_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": document source read failed")

    node = node_read["fragments"][0]
    document = next(
        (item for item in document_read["fragments"] if item.get("role") == "document"),
        document_read["fragments"][0],
    )
    if sha256_text(node["raw_text"]) != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": node hash verification failed")
    if sha256_text(document["raw_text"]) != candidate.document_hash:
        raise PilotFailure(spec["label"] + ": document hash verification failed")

    second_address = reader2.resolve_current_node(candidate.node_id, second_runtime[0].pinned_snapshot.ref)
    stable = (
        second_address.get("status") == "ok"
        and second_address.get("address", {}).get("content_hash") == candidate.content_hash
        and second_address.get("address", {}).get("source_path") == candidate.source_path
    )
    if not stable:
        raise PilotFailure(spec["label"] + ": Node ID changed across independent full-corpus builds")

    pack = integrated.context_pack
    if pack.get("status") not in {"ok", "budget_limited"}:
        raise PilotFailure(spec["label"] + ": unexpected B1 Context Pack status")

    return {
        "case": spec["label"],
        "query": spec["query"],
        "matched_path": candidate.source_path,
        "candidate_count": count,
        "node_id": candidate.node_id,
        "content_hash": candidate.content_hash,
        "document_hash": candidate.document_hash,
        "relevance_tier": candidate.relevance_tier,
        "node_read_status": node_read["status"],
        "node_bytes": len(node["raw_text"].encode("utf-8")),
        "document_read_status": document_read["status"],
        "document_bytes": len(document["raw_text"].encode("utf-8")),
        "node_hash_verified": True,
        "document_hash_verified": True,
        "context_pack_status": pack["status"],
        "included": len(pack.get("Included", [])),
        "deferred": len(pack.get("Deferred", [])),
        "stable_node_id_on_fresh_build": stable,
    }


class InMemoryIssueClient:
    """GitHub REST-shaped in-memory adapter; no network methods or token."""

    def __init__(self):
        self.issues = {}
        self.comments = {}

    def set_issue(self, number, body):
        self.issues[number] = {
            "number": number,
            "title": "[SFRA] read-only real-materials pilot",
            "body": body,
            "user": {"login": "yeatu"},
        }

    def get_issue(self, number):
        return dict(self.issues[number])

    def list_comments(self, number):
        return list(self.comments.get(number, []))

    def create_comment(self, number, body):
        self.comments.setdefault(number, []).append({
            "body": body,
            "user": {
                "login": "github-actions[bot]",
                "id": 41898282,
                "type": "Bot",
            },
        })


class CapturingApplication:
    def __init__(self, service, method, expected_snapshot=None):
        self.service = service
        self.method = method
        self.expected_snapshot = expected_snapshot
        self.last_result = None
        self.last_error_type = None
        self.last_request_type = None
        self.last_result_snapshot_type = None
        self.last_result_snapshot_matches = None

    def _capture(self, request, call):
        self.last_result = None
        self.last_error_type = None
        self.last_request_type = type(request).__name__
        self.last_result_snapshot_type = None
        self.last_result_snapshot_matches = None
        try:
            result = call(request)
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            raise
        self.last_result = result
        result_snapshot = getattr(result, "snapshot", None)
        if result_snapshot is None:
            result_snapshot = getattr(
                getattr(result, "request", None), "snapshot", None
            )
        if result_snapshot is not None:
            self.last_result_snapshot_type = type(result_snapshot).__name__
            if self.expected_snapshot is not None:
                self.last_result_snapshot_matches = result_snapshot == self.expected_snapshot
        return result

    def search(self, request):
        if self.method != "search":
            raise PilotFailure("capturing application is not a search service")
        return self._capture(request, self.service.search)

    def read(self, request):
        if self.method != "read":
            raise PilotFailure("capturing application is not a read service")
        return self._capture(request, self.service.read)


def extract_json_section(comment, heading):
    heading_pos = comment.find(heading)
    if heading_pos < 0:
        safe_headings = [
            line[:120] for line in comment.splitlines()[:8]
            if line.startswith("SFRA ") or line.startswith("<!-- SFRA")
        ]
        raise PilotFailure(
            "W1 in-memory comment is missing " + heading
            + "; safe headings=" + repr(safe_headings)
        )
    fence = chr(96) * 3 + "json"
    fence_pos = comment.find(fence, heading_pos + len(heading))
    if fence_pos < 0:
        raise PilotFailure("W1 in-memory section has no JSON fence: " + heading)
    payload_start = comment.find("\n", fence_pos)
    if payload_start < 0:
        raise PilotFailure("W1 in-memory JSON section has no payload line: " + heading)
    payload_end = comment.find(chr(96) * 3, payload_start + 1)
    if payload_end < 0:
        raise PilotFailure("W1 in-memory JSON section has no closing fence: " + heading)
    encoded = comment[payload_start + 1:payload_end].strip("\r\n")
    return json.loads(encoded)


def run_w1_offline_cases(specs, snapshot, runtime, second_runtime, worker_commit_sha):
    """Exercise real W1 Issue parsing, worker, handler and content projection offline."""
    from sfra_context_integrations import ReadSourceService
    from sfra_issue_core import IssueWorkerCore
    from sfra_web_adapter.content_response import (
        project_read_source_result,
        project_search_result,
    )
    from sfra_web_adapter.handler import handle_opened_event, prepare_opened_event
    from sfra_web_adapter.ports import GitHubCommentStatusStore, GitHubIssueReader

    reader, _, search_service, _ = runtime
    reader2 = second_runtime[0]
    read_service = ReadSourceService(reader)
    search_capture = CapturingApplication(search_service, "search", snapshot.ref)
    read_capture = CapturingApplication(read_service, "read", snapshot.ref)
    client = InMemoryIssueClient()
    status_store = GitHubCommentStatusStore(client)
    worker = IssueWorkerCore(
        issue_reader=GitHubIssueReader(client),
        status_store=status_store,
        search_application=search_capture,
        read_source_application=read_capture,
    )

    def invoke(issue_number, operation, payload):
        body = json.dumps(
            {
                "protocol_version": "sfra.issue.v1",
                "request_id": str(uuid.uuid4()),
                "operation": operation,
                "payload": payload,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        client.set_issue(issue_number, body)
        event = {
            "repository": {"full_name": "yeatu/obsidianGP"},
            "sender": {"login": "yeatu"},
            "issue": {
                "number": issue_number,
                "title": "[SFRA] read-only real-materials pilot",
                "body": body,
                "user": {"login": "yeatu"},
            },
        }
        prepared = prepare_opened_event(
            event, event_name="issues", action="opened", comments=client
        )

        def response_projection(requested_operation):
            if requested_operation == "search_vault":
                return project_search_result(search_capture.last_result)
            if requested_operation == "read_source":
                return project_read_source_result(read_capture.last_result)
            raise PilotFailure("W1 requested an unsupported content projection")

        outcome = handle_opened_event(
            event,
            event_name="issues",
            action="opened",
            comments=client,
            worker=worker,
            snapshot=snapshot.ref,
            worker_commit_sha=worker_commit_sha,
            response_projection=response_projection,
            content_snapshot=snapshot,
            prepared=prepared,
        )
        comments = client.comments.get(issue_number, [])
        if len(comments) != 2:
            raise PilotFailure("W1 did not produce exactly STARTED and terminal in-memory comments")
        final_comment = comments[-1]["body"]
        status = status_store.get_status(issue_number)
        if status is None:
            raise PilotFailure("W1 in-memory " + operation + " did not store a typed transport status")
        status_mapping = status.to_mapping()
        if outcome != "COMPLETED" or status.transport_status != "COMPLETED":
            projector_error_type = None
            result_type = (
                type(search_capture.last_result).__name__
                if operation == "search_vault"
                else type(read_capture.last_result).__name__
            )
            try:
                from sfra_issue_core.projector import SafeResultProjector
                SafeResultProjector().project(
                    operation,
                    search_capture.last_result
                    if operation == "search_vault"
                    else read_capture.last_result,
                )
            except Exception as exc:
                projector_error_type = type(exc).__name__
            raise PilotFailure(
                "W1 in-memory " + operation + " outcome was " + str(outcome)
                + "; transport_status=" + str(status.transport_status)
                + "; error_code=" + str(status.error_code)
                + "; status_operation=" + str(status.operation)
                + "; application_error_type=" + str(
                    search_capture.last_error_type
                    if operation == "search_vault" else read_capture.last_error_type
                )
                + "; request_type=" + str(
                    search_capture.last_request_type
                    if operation == "search_vault" else read_capture.last_request_type
                )
                + "; result_snapshot_type=" + str(
                    search_capture.last_result_snapshot_type
                    if operation == "search_vault" else read_capture.last_result_snapshot_type
                )
                + "; result_snapshot_matches=" + str(
                    search_capture.last_result_snapshot_matches
                    if operation == "search_vault" else read_capture.last_result_snapshot_matches
                )
                + "; result_type=" + result_type
                + "; projector_error_type=" + str(projector_error_type)
            )
        status_mapping = status.to_mapping()
        expected_heading = "SFRA transport status v" + str(status.status_schema_version)
        if expected_heading not in final_comment:
            raise PilotFailure("W1 terminal comment omitted its typed status heading")
        projection = extract_json_section(final_comment, "SFRA source content v1")
        if outcome != "COMPLETED" or status_mapping.get("transport_status") != "COMPLETED":
            raise PilotFailure("W1 real-materials operation did not complete")
        if status_mapping.get("result", {}).get("operation") != operation:
            raise PilotFailure("W1 transport status operation does not match the request")
        if len(final_comment.encode("utf-8")) > 60 * 1024:
            raise PilotFailure("W1 in-memory comment exceeded the 60 KiB limit")
        return projection, final_comment

    results = []
    results_by_label = {}
    for index, spec in enumerate(specs):
        search_issue_number = 990100 + index * 2
        read_issue_number = search_issue_number + 1
        search_projection, search_comment = invoke(
            search_issue_number,
            "search_vault",
            build_search_vault_payload(spec),
        )
        search_result = search_capture.last_result
        if search_result is None:
            raise PilotFailure(spec["label"] + ": W1 search application returned no result")

        excluded_paths = tuple(spec.get("excluded_paths", ()))
        literal_line_markers = tuple(spec.get("literal_line_markers", ()))
        if excluded_paths or literal_line_markers:
            candidate_items = search_result.search.batch.candidates
            included_items = search_result.context_pack.get("Included", [])
            projected_items = search_projection.get("items", [])
            verify_structured_search_filter_projection(
                spec["label"] + " SearchVault candidates",
                candidate_items,
                excluded_paths=excluded_paths,
                literal_line_markers=literal_line_markers,
            )
            verify_structured_search_filter_projection(
                spec["label"] + " B1 Context Pack",
                included_items,
                excluded_paths=excluded_paths,
                check_markers=False,
            )
            verify_structured_search_filter_projection(
                spec["label"] + " W1 projection",
                projected_items,
                excluded_paths=excluded_paths,
                literal_line_markers=literal_line_markers,
                allow_required_context=True,
            )
            if spec.get("filter_only") is True:
                positive_control = results_by_label.get(spec.get("positive_control_case"))
                expected_absent_path = spec.get("expected_absent_path")
                if (
                    positive_control is None
                    or positive_control.get("matched_path") != expected_absent_path
                ):
                    raise PilotFailure(
                        spec["label"] + ": exclusion lacks a successful unfiltered positive control"
                    )
                snapshot.verify_current()
                case_result = {
                    "case": spec["label"],
                    "matched_path": None,
                    "search_outcome": "COMPLETED",
                    "positive_control_case": spec["positive_control_case"],
                    "positive_control_retrieved_path": expected_absent_path,
                    "excluded_paths": list(excluded_paths),
                    "excluded_paths_absent_from_search": True,
                    "excluded_paths_absent_from_b1": True,
                    "excluded_paths_absent_from_w1": True,
                    "search_candidate_count": len(candidate_items),
                    "b1_included_count": len(included_items),
                    "w1_projected_item_count": len(projected_items),
                    "read_outcome": "NOT_RUN_FILTER_ONLY",
                    "comments_written_to_github": False,
                    "search_comment_bytes": len(search_comment.encode("utf-8")),
                }
                results.append(case_result)
                results_by_label[spec["label"]] = case_result
                continue

        candidate, candidate_count = find_candidate(
            search_result.search,
            spec["expected_path"],
            expected_heading=spec.get("expected_heading"),
            expected_content_terms=spec.get("expected_content_terms"),
        )
        address = reader.resolve_current_node(candidate.node_id, snapshot.ref)
        if (
            address.get("status") != "ok"
            or address.get("address", {}).get("content_hash") != candidate.content_hash
        ):
            raise PilotFailure(spec["label"] + ": W1 search target did not resolve through E1")
        document_read = reader.read_scope(
            candidate.node_id, candidate.content_hash, "document", snapshot.ref
        )
        if document_read.get("status") != "ok" or not document_read.get("fragments"):
            raise PilotFailure(spec["label"] + ": W1 target document scope read failed")
        document_fragment = next(
            (item for item in document_read["fragments"] if item.get("role") == "document"),
            document_read["fragments"][0],
        )
        if sha256_text(document_fragment["raw_text"]) != candidate.document_hash:
            raise PilotFailure(spec["label"] + ": W1 target document hash verification failed")

        second_address = reader2.resolve_current_node(
            candidate.node_id, reader2.pinned_snapshot.ref
        )
        stable = (
            second_address.get("status") == "ok"
            and second_address.get("address", {}).get("content_hash") == candidate.content_hash
            and second_address.get("address", {}).get("source_path") == candidate.source_path
        )
        if not stable:
            raise PilotFailure(spec["label"] + ": W1 target Node ID changed across independent builds")

        included = search_result.context_pack.get("Included", [])
        target_included = [
            item for item in included
            if (
                item.get("node_id") == candidate.node_id
                and item.get("source_path") == candidate.source_path
            )
        ]
        projected_target = [
            item for item in search_projection.get("items", [])
            if (
                item.get("node_id") == candidate.node_id
                and item.get("source_path") == candidate.source_path
            )
        ]
        expected_content = None
        if any(
            key in spec
            for key in (
                "expected_heading",
                "expected_bullet_count",
                "expected_bullets",
                "expected_subheadings",
                "expected_content_terms",
            )
        ):
            expected_content = require_expected_search_content(
                spec["label"],
                candidate,
                included,
                search_projection.get("items", []),
                search_projection.get("content_status"),
                expected_heading=spec.get("expected_heading"),
                expected_bullet_count=spec.get("expected_bullet_count"),
                expected_bullets=spec.get("expected_bullets", ()),
                expected_subheadings=spec.get("expected_subheadings", ()),
                expected_content_terms=spec.get("expected_content_terms", ()),
            )
        for item in search_projection.get("items", []):
            if sha256_text(item["raw_text"]) != item["content_hash"]:
                raise PilotFailure(spec["label"] + ": W1 search projection failed its content hash")

        read_projection, read_comment = invoke(
            read_issue_number,
            "read_source",
            {
                "node_id": candidate.node_id,
                "expected_hash": candidate.content_hash,
                "scope": "node",
                "budget_tokens": 6000,
            },
        )
        read_result = read_capture.last_result
        if read_result is None or read_result.status != "ok" or not read_result.fragments:
            raise PilotFailure(spec["label"] + ": W1 read_source did not return verified fragments")
        fragment = read_result.fragments[0]
        if sha256_text(fragment.raw_text) != candidate.content_hash:
            raise PilotFailure(spec["label"] + ": W1 read_source bytes do not match E2 Content Hash")
        if read_projection.get("content_status") != "included" or len(read_projection.get("items", [])) != 1:
            raise PilotFailure(spec["label"] + ": W1 read_source did not publish its bounded verified fragment")
        projected_fragment = read_projection["items"][0]
        if (
            projected_fragment.get("node_id") != candidate.node_id
            or projected_fragment.get("source_path") != spec["expected_path"]
            or projected_fragment.get("content_hash") != candidate.content_hash
            or sha256_text(projected_fragment.get("raw_text", "")) != candidate.content_hash
        ):
            raise PilotFailure(spec["label"] + ": W1 read_source projection provenance mismatch")

        snapshot.verify_current()
        case_result = {
            "case": spec["label"],
            "target_path": spec["expected_path"],
            "matched_path": candidate.source_path,
            "matched_heading_path": list(candidate.heading_path),
            "search_outcome": "COMPLETED",
            "search_candidate_count": candidate_count,
            "target_node_in_b1_included": bool(target_included),
            "target_node_in_w1_search_projection": bool(projected_target),
            "search_projection_content_status": search_projection.get("content_status"),
            "search_projection_items": len(search_projection.get("items", [])),
            "read_outcome": "COMPLETED",
            "read_source_status": read_result.status,
            "read_projection_content_status": read_projection["content_status"],
            "read_projection_items": len(read_projection["items"]),
            "read_source_bytes": len(fragment.raw_text.encode("utf-8")),
            "read_source_hash_verified": True,
            "node_read_status": read_result.status,
            "node_bytes": len(fragment.raw_text.encode("utf-8")),
            "document_read_status": document_read["status"],
            "document_bytes": len(document_fragment["raw_text"].encode("utf-8")),
            "document_hash_verified": True,
            "context_pack_status": search_result.context_pack.get("status"),
            "included": len(included),
            "deferred": len(search_result.context_pack.get("Deferred", [])),
            "stable_node_id_on_fresh_build": stable,
            "relevance_tier": candidate.relevance_tier,
            "semantic_projection_acceptance": expected_content,
            "search_comment_bytes": len(search_comment.encode("utf-8")),
            "read_comment_bytes": len(read_comment.encode("utf-8")),
            "comments_written_to_github": False,
        }
        results.append(case_result)
        results_by_label[spec["label"]] = case_result

    if any(
        item["comments_written_to_github"] is not False
        for item in results
    ):
        raise PilotFailure("offline W1 test unexpectedly recorded a remote comment write")
    return results


def validate_pinned_markdown_inventory(
    vault_git_root,
    vault_root,
    markdown_files,
    tracked_markdown_paths,
    expected_commit_sha,
):
    """Verify both HEAD and the enumerated paths before reading source text."""
    try:
        initial_head = git(
            vault_git_root,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )
        if initial_head != expected_commit_sha:
            raise PilotFailure(
                "source checkout HEAD differs from the pinned commit before collision scan"
            )
        actual_paths = frozenset(
            Path(item).relative_to(vault_root).as_posix()
            for item in markdown_files
        )
        expected_paths = frozenset(tracked_markdown_paths)
        if (
            len(actual_paths) != len(markdown_files)
            or actual_paths != expected_paths
        ):
            raise PilotFailure(
                "Markdown inventory differs from the pinned source Git tree"
            )
        final_head = git(
            vault_git_root,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )
        if final_head != expected_commit_sha:
            raise PilotFailure(
                "source checkout HEAD changed during Markdown inventory preflight"
            )
    except PilotFailure:
        raise
    except (OSError, ValueError, TypeError):
        raise PilotFailure(
            "Markdown inventory cannot be matched to the pinned source Git tree"
        ) from None



def scan_node_id_collisions(vault_root, markdown_files=None):
    from collections import Counter
    from sfra_indexer import parse_markdown, read_vault_markdown_file, source_address_node_ids
    from sfra_indexer.identity import deterministic_node_id

    namespace = "github:yeatu/obsidianGP@main:ГП"
    collisions = []
    if markdown_files is None:
        markdown_files = list_markdown_files(vault_root)
    total_nodes = 0
    disambiguated_nodes = 0
    final_ids = set()
    for source_file in markdown_files:
        relative_path = source_file.relative_to(vault_root).as_posix()
        parsed = parse_markdown(
            read_vault_markdown_file(vault_root, relative_path),
            relative_path,
        )
        nodes = list(parsed.iter_nodes())
        base_ids = {
            node.local_key: deterministic_node_id(namespace, node)
            for node in nodes
        }
        counts = Counter(base_ids.values())
        final_by_key = source_address_node_ids(namespace, parsed)
        total_nodes += len(nodes)
        disambiguated_nodes += sum(
            1 for node in nodes if counts[base_ids[node.local_key]] > 1
        )

        for node in nodes:
            base_id = base_ids[node.local_key]
            if counts[base_id] > 1:
                collisions.append({
                    "base_node_id": base_id,
                    "path": relative_path,
                    "local_key": node.local_key,
                    "parent_key": node.parent_key,
                    "node_type": node.node_type,
                    "heading_path": list(node.heading_path),
                    "line_start": node.line_start,
                    "line_end": node.line_end,
                    "byte_start": node.byte_start,
                    "byte_end": node.byte_end,
                    "content_hash": sha256_text(node.raw_text),
                    "resolved_node_id": final_by_key[node.local_key],
                })
            final_id = final_by_key[node.local_key]
            if final_id in final_ids:
                raise PilotFailure("final source-address-v1 Node ID repeated across source files")
            final_ids.add(final_id)

    return {
        "documents": len(markdown_files),
        "nodes": total_nodes,
        "base_address_duplicate_count": len(collisions),
        "disambiguated_node_count": disambiguated_nodes,
        "unresolved_collision_count": 0,
        "final_unique_node_ids": len(final_ids),
        "collisions": collisions,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-git-root", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()

    # Preserve the user-supplied path until every ancestor is checked.
    # Resolving first would erase evidence that an input traversed a symlink.
    source_git = resolve_path_without_symlinks(
        args.source_git_root,
        "source Git checkout",
    )
    source_root = resolve_path_without_symlinks(
        args.source_root,
        "source root",
    )
    source_sha = validate_full_commit_sha(os.environ["SFRA_SOURCE_SHA"], "source SHA")
    code_sha = validate_full_commit_sha(os.environ["SFRA_CODE_SHA"], "code SHA")
    run_id = os.environ["SFRA_RUN_ID"]

    code_git = Path.cwd().resolve(strict=True)
    if git(code_git, "rev-parse", "HEAD") != code_sha:
        raise PilotFailure("code checkout differs from pinned code SHA")
    if git(code_git, "remote", "get-url", "origin") not in {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
    }:
        raise PilotFailure("code origin is not the canonical repository")
    if git(source_git, "rev-parse", "HEAD") != source_sha:
        raise PilotFailure("source checkout differs from pinned base SHA")
    if source_root != source_git / "ГП":
        raise PilotFailure("source root is not the exact ГП subtree")
    if git(source_git, "remote", "get-url", "origin") not in {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
    }:
        raise PilotFailure("source origin is not the canonical repository")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout is not clean before the pilot")

    from sfra_web_adapter.ephemeral_snapshot import (
        build_ephemeral_pinned_snapshot,
        _tracked_markdown_inventory,
    )
    from sfra_indexer import get_database_summary

    specs = (
        {
            "label": "government-reform-1944",
            "query": "роль короны Дамблдор двойная система полномочия 1944",
            "expected_path": "государство/Государственное и политическое устройство/Магическая реформа (1944).md",
        },
        {
            "label": "hogwarts-profile-and-faculties",
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "expected_path": "Хоггвартс/Устройство Хогвартса.md",
        },
        {
            "label": "structured-exact-source-exclusion",
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "excluded_paths": ["Хоггвартс/Устройство Хогвартса.md"],
            "filter_only": True,
            "positive_control_case": "hogwarts-profile-and-faculties",
            "expected_absent_path": "Хоггвартс/Устройство Хогвартса.md",
            "search_budget_tokens": 4000,
        },
        {
            "label": "student-memory-intervention-open-questions",
            "query": (
                "Сохраняются ли приобретённые привычки, автоматические реакции и "
                "практические навыки; какой объём учебных знаний остаётся доступен; "
                "нормально ли запоминаются события после пробуждения?"
            ),
            "expected_path": "Хоггвартс/Испытание 1 курс 1 семестр/Состояние учеников.md",
            "expected_heading": "7. Что установлено и что ещё требует решения",
            "expected_content_terms": [
                "приобретённые привычки",
                "практические навыки",
                "учебных знаний",
                "после пробуждения",
            ],
            "search_budget_tokens": 2000,
            "read_budget_tokens": 1200,
        },
        {
            "label": "hogwarts-open-work-register",
            "query": (
                "Открытые вопросы и направления дальнейшей работы: магическая система "
                "и факультеты, Кубок Хогвартса, ученическая экономика, награды и школьные пространства."
            ),
            "expected_path": "Хоггвартс/Устройство Хогвартса.md",
            "expected_heading": "7. Открытые вопросы и направления дальнейшей работы",
            "expected_bullet_count": 21,
            "expected_bullets": [
                "- Завершить карту соответствия категорий магии факультетам.",
                "- Определить операционный смысл значений татуировки: 0%, 25%, 50%, 75% и 100%.",
                "- Описать процедуру выявления генетической предрасположенности и точность оценки Распределяющей Шляпы.",
                "- Определить, может ли профиль меняться со временем или отражает постоянную генетическую основу, и как показывать поздно проявившиеся способности.",
                "- Определить состав учеников, включаемых в знаменатель средней результативности, и момент фиксации численности.",
                "- Установить критерии сравнения достижений разной сложности.",
                "- Формализовать смешанные достижения, если часть направлений ещё не присвоена ученику.",
                "- Описать процедуру решения аналитика, подтверждение результата и порядок его оспаривания.",
                "- Определить учёт личных очков за не присвоенное направление в отдельном школьном зачёте.",
                "- Формализовать критерии базовой цены, качества, дополнительной полезности и размера выплаты.",
                "- Разработать механизм против фиктивных сделок, повторных выплат и инфляции личных баллов без обязательного фиксированного бюджета.",
                "- Уточнить формулы и параметры скидки, надбавки и школьной компенсации.",
                "- Определить максимальный штраф за плохое исполнение.",
                "- Решить, применять ли возрастной коэффициент к обычным товарам и услугам и как его считать.",
                "- Определить, когда младшему исполнителю требуется подтверждение компетентности.",
                "- Описать подтверждение внешкольных заданий через сов.",
                "- Определить, получают ли факультеты, занявшие места ниже первого, отдельные награды.",
                "- Детализировать сроки и квоты наград только при практической необходимости.",
                "- Уточнить категории доступа к библиотечной информации, не смешивая уровень обучения с допуском к опасной магии.",
                "- Разработать правила пребывания у Запретного леса и на приграничной территории Хогвартса.",
                "- При необходимости определить, как именно работает защита тишины в библиотеке и индивидуальный купол вокруг стола.",
            ],
            "expected_subheadings": [
                "7.1. Магическая система и факультеты",
                "7.2. Кубок",
                "7.3. Ученическая экономика",
                "7.4. Награды и школьные пространства",
            ],
            "search_budget_tokens": 1200,
            "read_budget_tokens": 1200,
        },
        {
            "label": "postwar-portal-network",
            "query": "портальная сеть Священные маги Великобритания 1944",
            "expected_path": "История/великобритания/Великобритании после 1944.md",
        },
        {
            "label": "harry-potter-character-profile",
            "query": "Гарри Поттер лидерские качества импульсивность страх неудачи",
            "expected_path": "персонажи/ученики/Аристократия/Гарри и Адель Поттер/Гарри Поттер.md",
        },
    )

    # Inspect every Markdown file before E1 persistence, then confirm that
    # collision-aware source-address IDs uniquely represent the full tree.
    markdown_files = list_markdown_files(source_root)
    tracked_markdown = _tracked_markdown_inventory(source_git)
    validate_pinned_markdown_inventory(
        source_git,
        source_root,
        markdown_files,
        tracked_markdown,
        source_sha,
    )
    collision_scan = scan_node_id_collisions(source_root, markdown_files)
    visible_paths = {
        item.relative_to(source_root).as_posix()
        for item in markdown_files
    }
    if len(visible_paths) != collision_scan["documents"]:
        raise PilotFailure("full ГП Markdown source count changed during preflight")
    if collision_scan["final_unique_node_ids"] != collision_scan["nodes"]:
        raise PilotFailure("full ГП source-address Node IDs are not unique")
    if collision_scan["unresolved_collision_count"] != 0:
        raise PilotFailure("full ГП source-address collisions remain unresolved")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout changed during full-corpus preflight")

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sfra-real-materials-pilot-") as temp:
        root = Path(temp)
        first = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-a", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-a",
            markdown_files=markdown_files,
        )
        second = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-b", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-b",
            markdown_files=markdown_files,
        )
        snapshot, snapshot2 = first.snapshot, second.snapshot
        snapshot.verify_current()
        snapshot2.verify_current()

        first_inventory = load_node_identity_inventory(first.index_result.database_path)
        second_inventory = load_node_identity_inventory(second.index_result.database_path)
        if first_inventory != second_inventory:
            raise PilotFailure(
                "independent full-corpus E1 builds produced different "
                "source-path/Node-ID/Content-Hash inventories"
            )
        full_corpus_identity_stability = {
            "first_node_count": len(first_inventory),
            "second_node_count": len(second_inventory),
            "unique_node_ids": len({node_id for _, node_id, _ in first_inventory}),
            "source_path_node_id_content_hash_inventory_matches": True,
        }

        runtime, runtime2 = make_runtime(snapshot), make_runtime(snapshot2)
        counts = get_database_summary(first.index_result.database_path)
        w1_results = run_w1_offline_cases(
            specs, snapshot, runtime, runtime2, worker_commit_sha=code_sha
        )
        results = w1_results

        snapshot.verify_current()
        snapshot2.verify_current()
        if git(source_git, "rev-parse", "HEAD") != source_sha:
            raise PilotFailure("source HEAD changed during the pilot")
        if git(source_git, "status", "--porcelain", "--untracked-files=all"):
            raise PilotFailure("source checkout changed during the pilot")

        report = {
            "status": "success",
            "full_corpus_preflight": {
                "markdown_documents": collision_scan["documents"],
                "structural_nodes": collision_scan["nodes"],
                "base_address_duplicate_count": collision_scan["base_address_duplicate_count"],
                "disambiguated_node_count": collision_scan["disambiguated_node_count"],
                "unresolved_collision_count": collision_scan["unresolved_collision_count"],
                "final_unique_node_ids": collision_scan["final_unique_node_ids"],
                "colliding_documents": sorted({
                    item["path"] for item in collision_scan["collisions"]
                }),
            },
            "source": {
                "repository": "yeatu/obsidianGP", "ref": "main", "path": "ГП/",
                "commit_sha": source_sha,
                "documents_seen": first.index_result.documents_seen,
                "documents_indexed": first.index_result.documents_indexed,
                "documents_skipped": first.index_result.documents_skipped,
                "nodes_saved": first.index_result.nodes_saved,
                "passages_saved": first.index_result.passages_saved,
                "active_documents": counts["active_documents"],
                "active_nodes": counts["active_nodes"],
                "passages": counts["passages"],
                "empty_documents": counts["empty_documents"],
            },
            "implementation": {
                "code_commit_sha": code_sha,
                "node_id_strategy": snapshot.manifest.get("node_id_strategy"),
                "node_id_source_identity": snapshot.manifest.get("node_id_source_identity"),
            },
            "full_corpus_identity_stability": full_corpus_identity_stability,
            "snapshots": {
                "first_id": snapshot.ref.snapshot_id,
                "second_id": snapshot2.ref.snapshot_id,
                "first_manifest_sha256": snapshot.ref.manifest_sha256,
                "first_database_sha256": "sha256:" + hashlib.sha256(
                    snapshot.database_path.read_bytes()
                ).hexdigest(),
                "second_manifest_sha256": snapshot2.ref.manifest_sha256,
                "second_database_sha256": "sha256:" + hashlib.sha256(
                    snapshot2.database_path.read_bytes()
                ).hexdigest(),
            },
            "queries": results,
            "w1_offline": {
                "network_requests": 0,
                "github_issue_comments_written": 0,
                "completed_search_cases": len(w1_results),
                "completed_search_and_read_pairs": sum(
                    1 for item in w1_results if item.get("read_outcome") == "COMPLETED"
                ),
                "structured_filter_searches": sum(
                    1 for item in w1_results if item.get("excluded_paths") is not None
                ),
                "cases": w1_results,
            },
            "read_only": {
                "source_head_unchanged": True,
                "source_checkout_clean": True,
                "source_text_emitted": False,
                "source_or_index_artifact_uploaded": False,
                "temporary_builds_removed_on_exit": True,
            },
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        rows = [
            "# SFRA real-materials pilot", "",
            "Source SHA: " + source_sha,
            "Runtime code SHA: " + code_sha,
            "Markdown files indexed: " + str(report["source"]["documents_indexed"]),
            "Structural nodes: " + str(report["source"]["nodes_saved"]),
            "Independent full-corpus identity inventories match: "
                + str(report["full_corpus_identity_stability"]["source_path_node_id_content_hash_inventory_matches"]),
            "Base-address duplicate nodes disambiguated: "
                + str(report["full_corpus_preflight"]["disambiguated_node_count"]),
            "Unresolved Node ID collisions: "
                + str(report["full_corpus_preflight"]["unresolved_collision_count"]),
            "Passages: " + str(report["source"]["passages_saved"]),
            "Elapsed seconds: " + str(report["elapsed_seconds"]), "",
            "| Test | Retrieved note | Node read | Document read | Context Pack | Stable ID |",
            "|---|---|---:|---:|---|---:|",
        ]
        for item in results:
            if item.get("read_outcome") != "COMPLETED":
                rows.append(
                    "| " + item["case"] + " | structured-filter search only | "
                    + "Not run | Not run | B1/W1 exclusions verified | Not measured |"
                )
                continue
            rows.append(
                "| " + item["case"] + " | " + item["matched_path"] + " | "
                + item["node_read_status"] + " | " + item["document_read_status"] + " | "
                + item["context_pack_status"] + " (" + str(item["included"]) + " / "
                + str(item["deferred"]) + ") | " + str(item["stable_node_id_on_fresh_build"]) + " |"
            )
        rows.extend([
            "",
            "## W1 in-memory Issue flow",
            "",
            "| Case | Search | Read source | Read bytes | W1 search content |",
            "|---|---|---|---:|---|",
        ])
        for item in w1_results:
            rows.append(
                "| " + item["case"] + " | " + item["search_outcome"] + " | "
                + item["read_outcome"] + " | " + str(item.get("read_source_bytes", 0)) + " | "
                + item.get("search_projection_content_status", "not read") + " |"
            )
        rows.extend([
            "",
            "W1 ran through the real Issue parser/worker/handler/content projector with "
            "in-memory GitHub REST-shaped ports only; zero network Issue/comment writes.",
            "",
            "Source remained pinned and clean. No source text or index artifact was emitted.",
        ])
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PilotFailure as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
    except Exception as exc:
        payload = {"status": "failed", "error_type": type(exc).__name__}
        if type(exc).__name__ in {"AttributeError", "KeyError", "TypeError", "ValueError"}:
            payload["message"] = str(exc)
        if type(exc).__name__ == "EphemeralSnapshotError":
            payload["reason"] = str(exc)
            cause = exc.__cause__
            if cause is not None:
                payload["cause_type"] = type(cause).__name__
                if type(cause).__name__ == "IntegrityError":
                    payload["constraint"] = str(cause)
                elif type(cause).__name__ in {"ValueError", "AttributeError", "KeyError", "TypeError", "StateError"}:
                    payload["cause_message"] = str(cause)
        print(json.dumps(payload, ensure_ascii=False))
        raise SystemExit(1)
