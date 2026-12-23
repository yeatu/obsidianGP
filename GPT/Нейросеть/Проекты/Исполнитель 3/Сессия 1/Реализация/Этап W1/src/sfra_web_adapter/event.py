"""Fail-closed gate for owner-authored issues.opened request events."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
from typing import Mapping

EXPECTED_REPOSITORY = "yeatu/obsidianGP"
EXPECTED_AUTHOR = "yeatu"
TITLE_PREFIX = "[SFRA]"
SYNTHETIC_TEST_TITLE_PREFIX = "[SFRA] [SYNTHETIC-TEST]"
MAX_BODY_BYTES = 32 * 1024

class EventRejection(ValueError):
    """An event is not an authorized SFRA request."""


def validate_production_issue_title(title: object) -> None:
    """Reject titles that are not production SFRA requests or are reserved probes."""
    if type(title) is not str or not title.startswith(TITLE_PREFIX):
        raise EventRejection("wrong_title_prefix")
    if title.startswith(SYNTHETIC_TEST_TITLE_PREFIX):
        raise EventRejection("synthetic_issue_not_allowed")

@dataclass(frozen=True, slots=True)
class OpenedIssueRequest:
    issue_number: int
    repository: str
    author: str
    title: str
    body: bytes
    body_sha256: str

def _parse_opened_issue_event(payload: Mapping[str, object], *, event_name: str,
                               action: str, allow_synthetic_probe: bool,
                               allowed_author: str = EXPECTED_AUTHOR,
                               expected_repository: str = EXPECTED_REPOSITORY) -> OpenedIssueRequest:
    """Validate event metadata and bind exact UTF-8 body bytes."""
    if type(event_name) is not str or type(action) is not str or (
        event_name != "issues" or action != "opened"
    ):
        raise EventRejection("unsupported_event")
    if (
        type(allowed_author) is not str
        or not allowed_author
        or type(expected_repository) is not str
        or not expected_repository
    ):
        raise EventRejection("invalid_policy")
    repository, issue, sender = payload.get("repository"), payload.get("issue"), payload.get("sender")
    if not isinstance(repository, Mapping) or not isinstance(issue, Mapping):
        raise EventRejection("invalid_event_shape")
    full_name = repository.get("full_name")
    if type(full_name) is not str or full_name != expected_repository:
        raise EventRejection("wrong_repository")
    if "pull_request" in issue:
        raise EventRejection("pull_request_not_allowed")
    number = issue.get("number")
    if type(number) is not int or number < 1:
        raise EventRejection("invalid_issue_number")
    title = issue.get("title")
    if allow_synthetic_probe:
        if type(title) is not str or not title.startswith(TITLE_PREFIX):
            raise EventRejection("wrong_title_prefix")
    else:
        validate_production_issue_title(title)
    user = issue.get("user")
    if (
        not isinstance(user, Mapping)
        or type(user.get("login")) is not str
        or user.get("login") != allowed_author
    ):
        raise EventRejection("author_not_allowed")
    if (
        not isinstance(sender, Mapping)
        or type(sender.get("login")) is not str
        or sender.get("login") != allowed_author
    ):
        raise EventRejection("sender_not_allowed")
    raw_body = issue.get("body")
    if raw_body is None:
        body = b""
    elif type(raw_body) is str:
        try:
            body = raw_body.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise EventRejection("invalid_utf8") from exc
    else:
        raise EventRejection("invalid_body_type")
    if len(body) > MAX_BODY_BYTES:
        raise EventRejection("body_too_large")
    return OpenedIssueRequest(number, full_name, allowed_author, title, body,
                              hashlib.sha256(body).hexdigest())


def parse_opened_issue_event(payload: Mapping[str, object], *, event_name: str,
                              action: str, allowed_author: str = EXPECTED_AUTHOR,
                              expected_repository: str = EXPECTED_REPOSITORY) -> OpenedIssueRequest:
    """Validate a production W1 Issue event; synthetic probe titles are forbidden."""
    return _parse_opened_issue_event(
        payload,
        event_name=event_name,
        action=action,
        allow_synthetic_probe=False,
        allowed_author=allowed_author,
        expected_repository=expected_repository,
    )


def parse_synthetic_probe_issue_event(
    payload: Mapping[str, object],
    *,
    event_name: str,
    action: str,
    allowed_author: str = EXPECTED_AUTHOR,
    expected_repository: str = EXPECTED_REPOSITORY,
) -> OpenedIssueRequest:
    """Validate the reserved synthetic-test envelope for the isolated probe only."""
    request = _parse_opened_issue_event(
        payload,
        event_name=event_name,
        action=action,
        allow_synthetic_probe=True,
        allowed_author=allowed_author,
        expected_repository=expected_repository,
    )
    if not request.title.startswith(SYNTHETIC_TEST_TITLE_PREFIX):
        raise EventRejection("synthetic_probe_title_required")
    return request
