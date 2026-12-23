from __future__ import annotations

import pytest

from sfra_context_builder.validation import (
    ContractValidationError,
    has_literal_task_marker,
    parse_candidate,
    parse_search_batch,
    parse_search_request,
)
from conftest import make_batch, make_candidate, make_request


def test_short_focus_ids_are_deterministic():
    request = parse_search_request(make_request(focus=["Voice", "Rules"]))
    assert [item.aspect_id for item in request.focus] == ["focus_001", "focus_002"]


def test_extended_focus_supports_any_and_all():
    request = parse_search_request(make_request(focus=[{
        "id": "x", "label": "X", "entities": ["A"], "terms": ["B"], "match_mode": "all"
    }]))
    assert request.focus[0].match_mode == "all"


def test_duplicate_focus_id_is_rejected():
    with pytest.raises(ContractValidationError, match="duplicate focus id"):
        parse_search_request(make_request(focus=[
            {"id": "x", "label": "one"}, {"id": "x", "label": "two"}
        ]))


@pytest.mark.parametrize("budget", [0, -1, True, "100"])
def test_invalid_budget_is_rejected(budget):
    with pytest.raises(ContractValidationError):
        parse_search_request(make_request(budget_tokens=budget))


def test_unknown_request_field_is_rejected():
    with pytest.raises(ContractValidationError, match="unsupported fields"):
        parse_search_request(make_request(arbitrary=True))


def test_search_batch_requires_complete_inspected_and_candidates():
    with pytest.raises(ContractValidationError):
        parse_search_batch({"complete": True, "candidates": []})


def test_invalid_coordinate_order_is_rejected():
    candidate = make_candidate("n1", "text", line_start=4, line_end=2)
    with pytest.raises(ContractValidationError, match="line_end"):
        parse_search_batch(make_batch(candidate))


@pytest.mark.parametrize("with_relevance", [False, True])
def test_score_requires_explicit_direction_regardless_of_relevance_tier(with_relevance):
    candidate = make_candidate("n1", "text")
    if not with_relevance:
        candidate.pop("relevance")
    candidate["score"] = 0.7
    with pytest.raises(ContractValidationError, match="score_direction"):
        parse_search_batch(make_batch(candidate))


def test_unhashable_match_mode_is_a_validation_error_not_type_error():
    with pytest.raises(ContractValidationError, match="match_mode"):
        parse_search_request(make_request(focus=[{
            "id": "x", "label": "X", "match_mode": ["any"]
        }]))


def test_non_finite_signal_is_rejected():
    candidate = make_candidate("n1", "text", signals={"bm25": float("nan")})
    with pytest.raises(ContractValidationError, match="finite"):
        parse_search_batch(make_batch(candidate))


def test_search_request_accepts_explicit_hard_source_filters():
    from sfra_context_builder.validation import SUPPORTED_LITERAL_TASK_MARKERS

    request = parse_search_request({
        "query": "literal task scan",
        "excluded_paths": ["Хогвартс/Устройство Хогвартса.md", "разобрать/Не использовать.md"],
        "literal_line_markers": list(SUPPORTED_LITERAL_TASK_MARKERS),
    })
    assert request.excluded_paths == (
        "Хогвартс/Устройство Хогвартса.md",
        "разобрать/Не использовать.md",
    )
    assert request.literal_line_markers == SUPPORTED_LITERAL_TASK_MARKERS


@pytest.mark.parametrize(
    "path",
    [
        "/absolute.md",
        "../outside.md",
        "a/../outside.md",
        "a//b.md",
        "a" + chr(92) + "b.md",
        "./relative.md",
        "folder/" + chr(127) + "note.md",
        "C:/outside.md",
        " leading.md",
        "trailing.md ",
        "folder/" + chr(0x85) + "note.md",
        "folder/" + chr(0x9F) + "note.md",
    ],
)
def test_search_request_rejects_noncanonical_excluded_paths(path):
    with pytest.raises(ContractValidationError, match="canonical relative POSIX"):
        parse_search_request({"query": "x", "excluded_paths": [path]})


@pytest.mark.parametrize("marker", ["TODO", "- [ ]", "todo —", "## TODO:", "* [X] "])
def test_search_request_rejects_markers_outside_literal_allowlist(marker):
    with pytest.raises(ContractValidationError, match="unsupported or duplicate"):
        parse_search_request({"query": "x", "literal_line_markers": [marker]})


def test_literal_task_marker_matches_only_standalone_nonempty_task_lines():
    from sfra_context_builder.validation import has_literal_task_marker
    markers = ("- [ ] ", "TODO:", "FIXME:")
    assert has_literal_task_marker("раздел\n- [ ] Исправить поиск", markers)
    assert has_literal_task_marker("todo: проверить буквально", markers)
    assert has_literal_task_marker("  FIXME: уточнить контракт", markers)
    assert not has_literal_task_marker("нужно TODO: проверить поиск", markers)
    assert not has_literal_task_marker("> - [ ] quoted task", markers)
    fenced = chr(96) * 3 + "md\n- [ ] code example\n" + chr(96) * 3
    assert not has_literal_task_marker(fenced, markers)
    assert not has_literal_task_marker("- [ ] ", markers)

@pytest.mark.parametrize(
    "separator",
    [chr(0x2028), chr(0x2029), chr(0x85), chr(0x0B), chr(0x0C)],
)
def test_literal_task_marker_does_not_treat_unicode_separators_as_markdown_line_ends(separator):
    from sfra_context_builder.validation import has_literal_task_marker

    markers = ("- [ ] ", "TODO:", "FIXME:")
    raw_text = "ordinary paragraph" + separator + "- [ ] not a separate Markdown line"
    assert not has_literal_task_marker(raw_text, markers)


@pytest.mark.parametrize("line_ending", [chr(10), chr(13), chr(13) + chr(10)])
def test_literal_task_marker_recognizes_markdown_line_endings(line_ending):
    from sfra_context_builder.validation import has_literal_task_marker

    assert has_literal_task_marker(
        "ordinary paragraph" + line_ending + "- [ ] an actual task line",
        ("- [ ] ",),
    )

def test_literal_task_marker_ignores_html_comments_and_raw_html_code_or_quote_blocks():
    from sfra_context_builder.validation import has_literal_task_marker

    markers = ("- [ ] ", "TODO:", "FIXME:")
    commented = "<!--\n- [ ] commented task\nTODO: commented work\n-->"
    html_pre = "<pre>\n- [ ] code example\nTODO: code example\n</pre>"
    html_code = "<code>\n- [ ] code example\n</code>"
    html_quote = "<blockquote>\n- [ ] quoted task\n</blockquote>"
    html_pre_commented_close = "<pre>\n<!-- </pre> -->\n- [ ] code hidden after commented close\n</pre>"

    assert not has_literal_task_marker(commented, markers)
    assert not has_literal_task_marker(html_pre, markers)
    assert not has_literal_task_marker(html_code, markers)
    assert not has_literal_task_marker(html_quote, markers)
    assert not has_literal_task_marker(html_pre_commented_close, markers)
    assert has_literal_task_marker("<!-- note -->\n- [ ] real task", markers)
    assert has_literal_task_marker("- [ ] real task <!-- note -->", markers)

    # A fence-like example inside a comment must not open a Markdown fence
    # that then hides a real task after the comment closes.
    commented_fence = "<!--\n" + chr(96) * 3 + "markdown\n- [ ] comment example\n-->\n- [ ] real task"
    assert has_literal_task_marker(commented_fence, markers)
    assert not has_literal_task_marker("<!-- note --> - [ ] not a standalone line", markers)



@pytest.mark.parametrize("tag", ["div", "section", "article", "main", "p", "h2", "tbody", "li"])
def test_literal_task_marker_ignores_raw_html_block_containers(tag):
    from sfra_context_builder.validation import has_literal_task_marker

    markers = ("- [ ] ", "TODO:")
    raw_text = (
        f"<{tag}>\n"
        "- [ ] this is raw HTML, not a Markdown task\n"
        "TODO: this is raw HTML, not a Markdown task\n"
        f"</{tag}>"
    )

    assert not has_literal_task_marker(raw_text, markers)
    assert has_literal_task_marker(raw_text + "\n- [ ] actual Markdown task", markers)


def test_literal_task_marker_keeps_nested_raw_html_blocks_opaque():
    from sfra_context_builder.validation import has_literal_task_marker

    markers = ("- [ ] ", "TODO:")
    nested = (
        "<div>\n"
        "<div>\n"
        "- [ ] hidden in inner block\n"
        "</div>\n"
        "TODO: still hidden in outer block\n"
        "</div>"
    )

    assert not has_literal_task_marker(nested, markers)
    assert has_literal_task_marker(nested + "\n- [ ] visible after outer close", markers)


def test_literal_task_marker_does_not_close_raw_html_block_inside_comment():
    from sfra_context_builder.validation import has_literal_task_marker

    raw_text = (
        "<div>\n"
        "<!-- </div> -->\n"
        "- [ ] remains inside raw HTML\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ] ",))


@pytest.mark.parametrize(
    "element",
    [
        '<span data-close="</div>">double-quoted attribute</span>',
        "<span data-close='</div>'>single-quoted attribute</span>",
    ],
)
def test_literal_task_marker_does_not_close_raw_html_block_on_tag_text_inside_attribute(element):
    from sfra_context_builder.validation import has_literal_task_marker

    raw_text = (
        "<div>\n"
        f"{element}\n"
        "- [ ] remains inside raw HTML\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ] ",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] outside the HTML block",
        ("- [ ] ",),
    )


def test_literal_task_marker_tracks_adjacent_same_tag_blocks_on_one_line():
    from sfra_context_builder.validation import has_literal_task_marker

    adjacent = (
        "<div>\n"
        "- [ ] hidden in first block\n"
        "</div><div>\n"
        "- [ ] hidden in second block\n"
        "</div>\n"
        "- [ ] visible after both blocks"
    )

    assert has_literal_task_marker(adjacent, ("- [ ] ",))
    assert not has_literal_task_marker(
        adjacent.replace("- [ ] visible after both blocks", ""),
        ("- [ ] ",),
    )


@pytest.mark.parametrize("opening", ["<div />", "<div></div>", "<DIV/>"])
def test_literal_task_marker_does_not_keep_closed_html_blocks_active(opening):
    from sfra_context_builder.validation import has_literal_task_marker

    assert has_literal_task_marker(opening + "\n- [ ] real Markdown task", ("- [ ] ",))

def test_literal_task_marker_does_not_treat_unquoted_attribute_slash_as_self_closing_tag():
    from sfra_context_builder.validation import has_literal_task_marker

    raw_text = (
        "<div data-path=/>\n"
        "- [ ] remains inside the raw HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ] ",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] outside the raw HTML block",
        ("- [ ] ",),
    )



def test_literal_task_marker_ignores_multiline_raw_html_opening_tags_and_nested_same_tag():
    markers = ("- [ ]",)
    opening = '<div\n data-example="multiline opener">\n'
    nested = (
        '<div>\n'
        '  <div\n'
        '    data-example="nested multiline opener">\n'
        '- [ ] hidden inside nested raw HTML\n'
        '  </div>\n'
        '</div>\n'
    )
    assert has_literal_task_marker(
        opening + "- [ ] hidden before opener closes\n</div>",
        markers,
    ) is False
    assert has_literal_task_marker(
        opening + nested + "</div>\n- [ ] visible after outer close",
        markers,
    ) is True


def test_literal_task_marker_recognizes_task_after_multiline_self_closing_raw_tag():
    raw = '<div\n data-example="self closing"\n />\n- [ ] visible after self-closing tag'
    assert has_literal_task_marker(raw, ("- [ ]",)) is True



def test_literal_task_marker_ignores_same_name_start_tags_inside_raw_text_elements():
    markers = ("- [ ]",)
    for tag in ("script", "style", "textarea", "title", "iframe", "noframes"):
        raw = (
            f"<{tag}>\n"
            f'const example = "<{tag}>";\n'
            f"</{tag}>\n"
            "- [ ] visible after raw-text close"
        )
        assert has_literal_task_marker(raw, markers) is True, tag



def test_literal_task_marker_recognizes_raw_text_close_after_html_comment_spelling():
    markers = ("- [ ]",)
    for tag in ("script", "style", "textarea", "title", "iframe", "noframes"):
        raw = (
            f"<{tag}>\n"
            "<!-- legacy comment-like raw text\n"
            f"</{tag}>\n"
            "- [ ] visible after raw-text close"
        )
        assert has_literal_task_marker(raw, markers) is True, tag



@pytest.mark.parametrize("tag", ["script", "style", "textarea", "title", "iframe", "noframes"])
def test_literal_task_marker_ignores_outer_close_text_inside_nested_raw_text_element(tag):
    raw_text = (
        "<div>\n"
        f"<{tag}>\n"
        'const example = "</div>";\n'
        f"</{tag}>\n"
        "- [ ] still inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_handles_nested_raw_text_element_open_and_close_on_one_line():
    raw_text = (
        "<div><script>const example = '</div>';</script>\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_handles_multiline_nested_raw_text_opening_attributes():
    raw_text = (
        "<div>\n"
        "<script\n"
        ' data-example="quoted outer close follows\n'
        "</div>\n"
        '">\n'
        'const value = "still in script";\n'
        "</script>\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_clears_nested_raw_text_state_after_pending_outer_close():
    raw_text = (
        "<div>\n"
        "<script>\n"
        "</script></div\n"
        ">\n"
        "- [ ] visible after pending outer close\n"
        "<div>\n"
        "- [ ] hidden in the next HTML block\n"
        "</div>"
    )

    assert has_literal_task_marker(raw_text, ("- [ ]",))
    assert not has_literal_task_marker(
        raw_text.replace("- [ ] visible after pending outer close\n", ""),
        ("- [ ]",),
    )


def test_literal_task_marker_ignores_unfinished_outer_close_inside_nested_raw_text():
    raw_text = (
        "<div>\n"
        "<script>\n"
        'const example = "</div\n'
        '>";\n'
        "</script>\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_tracks_multiline_nested_raw_text_opening_in_outer_opener_line():
    raw_text = (
        '<div><script\n'
        ' data-example="quoted outer close follows\n'
        "</div>\n"
        '">\n'
        'const value = "still in script";\n'
        "</script>\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )



def test_literal_task_marker_handles_multiline_unclosed_nested_raw_text_attributes_inside_html_block():
    raw_text = (
        "<div>\n"
        '<script data-example="quoted outer close follows </div>\n'
        '">\n'
        'const value = "still inside script";\n'
        "</script>\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_does_not_close_outer_html_block_on_comment_after_nested_raw_text_close():
    raw_text = (
        "<div>\n"
        "<script>\n"
        "const value = 1;\n"
        "</script><!-- </div> -->\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_does_not_close_outer_html_block_on_comment_after_pending_raw_text_close():
    raw_text = (
        "<div>\n"
        "<script>\n"
        "const value = 1;\n"
        "</script\n"
        "><!-- </div> -->\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_still_recognizes_outer_close_after_nested_raw_text_on_same_line():
    raw_text = (
        "<div>\n"
        "<script>const value = 1;</script></div>\n"
        "- [ ] visible after outer close"
    )

    assert has_literal_task_marker(raw_text, ("- [ ]",))


def test_literal_task_marker_finds_raw_text_close_after_unfinished_tag_like_content():
    raw_text = (
        "<div>\n"
        "<script>\n"
        'const example = "<div class="\n'
        "</script><!-- </div> -->\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_keeps_split_raw_text_opener_active_until_close():
    raw_text = (
        "<div>\n"
        "<script\n"
        ' type="text/javascript">\n'
        'const value = "</div>";\n'
        "</script><!-- </div> -->\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_handles_split_raw_text_opener_and_split_closer():
    raw_text = (
        "<div>\n"
        "<script\n"
        ' type="text/javascript">\n'
        'const value = "</div>";\n'
        "</script\n"
        "><!-- </div> -->\n"
        "- [ ] remains inside the outer HTML block\n"
        "</div>"
    )

    assert not has_literal_task_marker(raw_text, ("- [ ]",))
    assert has_literal_task_marker(
        raw_text + "\n- [ ] visible after outer close",
        ("- [ ]",),
    )


def test_literal_task_marker_recognizes_outer_close_after_split_raw_text_opener():
    raw_text = (
        "<div>\n"
        "<script\n"
        ' type="text/javascript">const value = 1;</script></div>\n'
        "- [ ] visible after outer close"
    )

    assert has_literal_task_marker(raw_text, ("- [ ]",))


def test_search_request_snapshots_path_subclasses_before_string_methods():
    class HostilePath(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        def strip(self):
            raise AssertionError("caller-defined strip must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-defined split must not run")

        def __getitem__(self, _key):
            raise AssertionError("caller-defined __getitem__ must not run")

    request = parse_search_request({
        "query": "bounded path snapshot",
        "excluded_paths": [HostilePath("folder/note.md")],
    })

    assert request.excluded_paths == ("folder/note.md",)
    assert type(request.excluded_paths[0]) is str


def test_search_request_rejects_overlong_path_subclass_before_string_copy():
    from sfra_context_builder.validation import MAX_EXCLUDED_SOURCE_PATH_LENGTH

    class OversizedPath(str):
        def __str__(self):
            raise AssertionError("path must be rejected before string copy")

    path = OversizedPath("a" * (MAX_EXCLUDED_SOURCE_PATH_LENGTH + 1))
    with pytest.raises(ContractValidationError, match="canonical relative POSIX"):
        parse_search_request({
            "query": "bounded path length",
            "excluded_paths": [path],
        })


def test_search_request_rejects_unpaired_surrogate_in_excluded_path():
    path = "folder/" + chr(0xD800) + "note.md"
    with pytest.raises(ContractValidationError, match="canonical relative POSIX"):
        parse_search_request({
            "query": "utf8 path",
            "excluded_paths": [path],
        })


@pytest.mark.parametrize(
    "path",
    [
        "/absolute.md",
        "../outside.md",
        "a/../outside.md",
        "a//b.md",
        "a" + chr(92) + "b.md",
        "./relative.md",
        "folder/" + chr(127) + "note.md",
        "C:/outside.md",
        " leading.md",
        "trailing.md ",
        "folder/" + chr(0x85) + "note.md",
        "folder/" + chr(0x9F) + "note.md",
        "x" * 4097,
        "é" * 2049,
    ],
)
def test_candidate_rejects_noncanonical_source_paths(path):
    candidate = make_candidate("n1", "text", source_path=path)
    with pytest.raises(ContractValidationError, match="canonical relative POSIX"):
        parse_candidate(candidate, original_order=0)


def test_candidate_accepts_long_canonical_source_path_with_search_bound():
    path = "x" * 1025
    candidate = make_candidate("n1", "text", source_path=path)

    parsed = parse_candidate(candidate, original_order=0)

    assert parsed.source_path == path


def test_candidate_detaches_string_subclass_source_path_before_use():
    class HostilePath(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        def strip(self):
            raise AssertionError("caller-defined strip must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-defined split must not run")

        def __getitem__(self, _key):
            raise AssertionError("caller-defined __getitem__ must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined __eq__ must not run")

        __hash__ = str.__hash__

    candidate = make_candidate(
        "n1", "text", source_path=HostilePath("tasks/guide.md")
    )
    parsed = parse_candidate(candidate, original_order=0)

    assert type(parsed.source_path) is str
    assert parsed.source_path == "tasks/guide.md"
