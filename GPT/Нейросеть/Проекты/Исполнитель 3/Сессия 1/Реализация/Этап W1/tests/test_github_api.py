from __future__ import annotations
from io import BytesIO
from urllib.error import HTTPError

import pytest

import sfra_web_adapter.github_api as github_api
from sfra_web_adapter import GitHubAPIError, GitHubREST, GitHubCommentStatusStore
from sfra_web_adapter.ledger import MarkerLedger, authenticated_markers


def client():
    return GitHubREST(token="synthetic-test-token", repository="yeatu/obsidianGP")


def test_rest_client_rejects_unapproved_repository_endpoint_and_empty_token():
    with pytest.raises(ValueError, match="token"):
        GitHubREST(token="", repository="yeatu/obsidianGP")
    with pytest.raises(ValueError, match="allowlisted"):
        GitHubREST(token="x", repository="other/repo")
    with pytest.raises(ValueError, match="endpoint"):
        GitHubREST(token="x", repository="yeatu/obsidianGP", api_url="https://example.invalid")


def test_http_error_is_sanitized_and_does_not_echo_response_body(monkeypatch):
    def forbidden(request, timeout):
        raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(b"private response body"))
    monkeypatch.setattr(github_api, "urlopen", forbidden)
    with pytest.raises(GitHubAPIError) as error:
        client().get_issue(9)
    assert "private response body" not in str(error.value)
    assert str(error.value) == "GitHub API request failed"


def test_comment_history_uses_bounded_pagination(monkeypatch):
    instance = client()
    calls = []
    def paged(method, path, payload=None):
        calls.append(path)
        if path.endswith("page=1"):
            return [{"body": str(i)} for i in range(100)]
        return [{"body": "last"}]
    monkeypatch.setattr(instance, "_request", paged)
    assert len(instance.list_comments(9)) == 101
    assert len(calls) == 2
    assert "page=1" in calls[0] and "page=2" in calls[1]

def test_comment_history_over_pagination_limit_fails_closed(monkeypatch):
    instance = client()
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: [{"body": ""}] * 100)
    with pytest.raises(GitHubAPIError, match="pagination limit"):
        instance.list_comments(9)


def test_comment_body_accepts_exact_60_kib_utf8_limit_and_rejects_overflow(monkeypatch):
    instance = client()
    calls = []
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
    exact_limit = "я" * (30 * 1024)
    assert len(exact_limit.encode("utf-8")) == 60 * 1024

    instance.create_comment(9, exact_limit)
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert calls[0][2] == {"body": exact_limit}

    with pytest.raises(ValueError, match="60 KiB"):
        instance.create_comment(9, exact_limit + "x")
    assert len(calls) == 1


def test_issue_number_rejects_unbounded_integer_before_rest_request():
    instance = client()
    calls = []
    instance._request = lambda *args, **kwargs: calls.append(args)
    huge_issue_number = 1 << (63 * 10_000)

    with pytest.raises(ValueError, match="signed 64-bit range"):
        instance.get_issue(huge_issue_number)
    with pytest.raises(ValueError, match="signed 64-bit range"):
        instance.list_comments(huge_issue_number)
    with pytest.raises(ValueError, match="signed 64-bit range"):
        instance.create_comment(huge_issue_number, "bounded comment")

    assert calls == []


def test_issue_number_accepts_signed_64bit_upper_bound(monkeypatch):
    instance = client()
    calls = []
    maximum = (1 << 63) - 1

    def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "POST":
            return None
        if path.endswith("/comments?per_page=100&page=1"):
            return []
        return {}

    monkeypatch.setattr(instance, "_request", fake_request)

    assert instance.get_issue(maximum) == {}
    assert instance.list_comments(maximum) == []
    instance.create_comment(maximum, "bounded comment")

    assert [method for method, _path, _payload in calls] == ["GET", "GET", "POST"]
    assert all(f"/issues/{maximum}" in path for _method, path, _payload in calls)


@pytest.mark.parametrize("issue_number", [True, 0, -1, "9/labels"])
def test_issue_number_is_rejected_before_rest_request(issue_number):
    instance = client()
    calls = []
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
        with pytest.raises(ValueError, match="positive built-in integer"):
            instance.get_issue(issue_number)
        with pytest.raises(ValueError, match="positive built-in integer"):
            instance.list_comments(issue_number)
        with pytest.raises(ValueError, match="positive built-in integer"):
            instance.create_comment(issue_number, "bounded comment")
        assert calls == []
    finally:
        monkeypatch.undo()


def test_oversized_comment_str_subclass_is_rejected_before_custom_hooks(monkeypatch):
    instance = client()
    calls = []

    class HostileComment(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined encode must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
    body = HostileComment("x" * (github_api.MAX_COMMENT_BODY_BYTES + 1))

    with pytest.raises(ValueError, match="60 KiB"):
        instance.create_comment(9, body)

    assert calls == []


def test_bounded_comment_str_subclass_uses_builtin_encoding_and_detaches(monkeypatch):
    instance = client()
    calls = []

    class HostileComment(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined encode must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
    instance.create_comment(9, HostileComment("bounded comment"))

    assert len(calls) == 1
    assert type(calls[0][2]["body"]) is str
    assert calls[0][2]["body"] == "bounded comment"


def test_comment_utf8_byte_limit_is_checked_after_bounded_character_preflight(monkeypatch):
    instance = client()
    calls = []
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
    body = "я" * (github_api.MAX_COMMENT_BODY_BYTES // 2 + 1)

    with pytest.raises(ValueError, match="60 KiB"):
        instance.create_comment(9, body)

    assert calls == []


def test_comment_body_rejects_unpaired_surrogates_before_rest_request(monkeypatch):
    instance = client()
    calls = []
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))

    with pytest.raises(ValueError, match="UTF-8"):
        instance.create_comment(9, "unpaired-\ud800")

    assert calls == []


def test_rest_client_rejects_string_subclasses_for_connection_identity():
    class HostileText(str):
        def __eq__(self, other):
            raise AssertionError("caller-defined equality must not run")

        def rstrip(self, *_args, **_kwargs):
            raise AssertionError("caller-defined rstrip must not run")

    with pytest.raises(ValueError, match="token"):
        GitHubREST(token=HostileText("token"), repository="yeatu/obsidianGP")
    with pytest.raises(ValueError, match="allowlisted"):
        GitHubREST(token="token", repository=HostileText("yeatu/obsidianGP"))
    with pytest.raises(ValueError, match="endpoint"):
        GitHubREST(
            token="token",
            repository="yeatu/obsidianGP",
            api_url=HostileText("https://api.github.com"),
        )


def test_rest_client_rejects_integer_subclasses_before_url_formatting(monkeypatch):
    class HostileIssueNumber(int):
        def __format__(self, *_args, **_kwargs):
            raise AssertionError("caller-defined issue-number formatting must not run")

        def __str__(self):
            raise AssertionError("caller-defined issue-number stringification must not run")

    instance = client()
    calls = []
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="positive built-in integer"):
        instance.get_issue(HostileIssueNumber(9))
    with pytest.raises(ValueError, match="positive built-in integer"):
        instance.list_comments(HostileIssueNumber(9))
    with pytest.raises(ValueError, match="positive built-in integer"):
        instance.create_comment(HostileIssueNumber(9), "bounded")
    assert calls == []


def test_comment_body_rejects_spoofed_class_before_string_operations(monkeypatch):
    class HostileObject:
        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not run")

    instance = client()
    calls = []
    monkeypatch.setattr(instance, "_request", lambda *args, **kwargs: calls.append(args))

    with pytest.raises(ValueError, match="comment body must be text"):
        instance.create_comment(9, HostileObject())

    assert calls == []


class FakeComments:
    def __init__(self):
        self.comments = []
    def list_comments(self, issue_number):
        return list(self.comments)
    def create_comment(self, issue_number, body):
        self.comments.append({"body": body, "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}})


def test_comment_status_store_preserves_first_digest_on_retry_or_changed_body():
    comments = FakeComments()
    store = GitHubCommentStatusStore(comments)
    first = "sha256:" + "a" * 64
    changed = "sha256:" + "b" * 64
    assert store.bind_request_body_sha256(9, first) == first
    assert len(comments.comments) == 1
    markers = authenticated_markers(9, comments.comments)
    assert len(markers) == 1
    assert markers[0].body_sha256 == "a" * 64
    assert markers[0].state == "STARTED"
    assert store.bind_request_body_sha256(9, first) == first
    assert store.bind_request_body_sha256(9, changed) == first
    assert len(comments.comments) == 1


@pytest.mark.parametrize(
    "digest",
    [
        "a" * 64,
        "SHA256:" + "a" * 64,
        "sha256:" + "A" * 64,
        "sha256:" + "a" * 63,
        "sha256:" + "a" * 64 + "x",
        "sha256:",
        None,
    ],
)
def test_comment_status_store_rejects_malformed_v2_digest_before_reading_or_writing(digest):
    comments = FakeComments()
    store = GitHubCommentStatusStore(comments)
    with pytest.raises(ValueError, match="sha256:<64 lowercase hex>"):
        store.bind_request_body_sha256(9, digest)
    assert comments.comments == []


def test_comment_status_store_fails_closed_on_conflicting_authenticated_markers():
    comments = FakeComments()
    comments.comments.extend([
        {
            "body": MarkerLedger._marker(9, "a" * 64, "STARTED"),
            "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
        },
        {
            "body": MarkerLedger._marker(9, "b" * 64, "STARTED"),
            "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
        },
    ])
    store = GitHubCommentStatusStore(comments)

    baseline = store.bind_request_body_sha256(9, "sha256:" + "a" * 64)

    assert baseline.startswith("sha256:")
    assert baseline != "sha256:" + "a" * 64
    assert len(authenticated_markers(9, comments.comments)) == 2
