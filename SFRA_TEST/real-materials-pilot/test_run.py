from __future__ import annotations

import json
from pathlib import Path
import runpy


_RUNNER = Path(__file__).with_name("run.py")
extract_json_section = runpy.run_path(str(_RUNNER))["extract_json_section"]


def test_extract_json_section_uses_fence_newline_not_escaped_json_newline() -> None:
    payload = {
        "content_status": "included",
        "items": [{"raw_text": "first line\nsecond line"}],
    }
    comment = (
        "SFRA source content v1\n"
        "```json\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n```\n"
    )

    parsed = extract_json_section(comment, "SFRA source content v1")

    assert parsed == payload
    assert parsed["items"][0]["raw_text"] == "first line\nsecond line"


def test_extract_json_section_handles_crlf_comment_lines() -> None:
    payload = {"content_status": "included", "items": [{"node_id": "node_example"}]}
    comment = (
        "SFRA source content v1\r\n"
        "```json\r\n"
        + json.dumps(payload)
        + "\r\n```\r\n"
    )

    parsed = extract_json_section(comment, "SFRA source content v1")

    assert parsed == payload
