"""Small GitHub REST client. Never logs request/response bodies or credentials."""
from __future__ import annotations
import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_COMMENT_BODY_BYTES = 60 * 1024
MAX_ISSUE_NUMBER_BITS = 63


def _validate_issue_number(value: object) -> int:
    """Reject bool/subclasses and unbounded integers before URL formatting."""
    if (
        type(value) is not int
        or value < 1
        or int.bit_length(value) > MAX_ISSUE_NUMBER_BITS
    ):
        raise ValueError(
            "issue_number must be a positive built-in integer within the signed 64-bit range"
        )
    return value

class GitHubAPIError(RuntimeError):
    """Sanitized GitHub API failure; response bodies are deliberately omitted."""

class GitHubREST:
    MAX_COMMENT_PAGES = 10
    COMMENTS_PER_PAGE = 100

    def __init__(self, *, token: str, repository: str, api_url: str = "https://api.github.com"):
        if type(token) is not str or not token:
            raise ValueError("GitHub token is required")
        if type(repository) is not str or repository != "yeatu/obsidianGP":
            raise ValueError("repository is not allowlisted")
        if type(api_url) is not str or api_url.rstrip("/") != "https://api.github.com":
            raise ValueError("only the approved GitHub API endpoint is supported")
        self._token = token
        self._repository = repository
        self._api = api_url.rstrip("/")

    def _request(self, method: str, path: str, payload: object | None = None) -> Any:
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(self._api + path, data=data, method=method, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + self._token,
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        })
        try:
            with urlopen(request, timeout=20) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise GitHubAPIError("GitHub API response exceeded the 1 MiB limit")
                return json.loads(raw.decode("utf-8")) if raw else None
        except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubAPIError("GitHub API request failed") from exc

    def get_issue(self, issue_number: int) -> dict[str, object]:
        issue_number = _validate_issue_number(issue_number)
        result = self._request("GET", f"/repos/{self._repository}/issues/{issue_number}")
        if not isinstance(result, dict):
            raise GitHubAPIError("GitHub Issue response has an invalid shape")
        return result

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        issue_number = _validate_issue_number(issue_number)
        collected: list[dict[str, object]] = []
        for page in range(1, self.MAX_COMMENT_PAGES + 1):
            result = self._request(
                "GET",
                f"/repos/{self._repository}/issues/{issue_number}/comments"
                f"?per_page={self.COMMENTS_PER_PAGE}&page={page}",
            )
            if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
                raise GitHubAPIError("GitHub comments response has an invalid shape")
            collected.extend(result)
            if len(result) < self.COMMENTS_PER_PAGE:
                return collected
        raise GitHubAPIError("Issue comment history exceeds the bounded pagination limit")

    def create_comment(self, issue_number: int, body: str) -> None:
        issue_number = _validate_issue_number(issue_number)
        # Use the concrete runtime type rather than isinstance(): an arbitrary
        # object may spoof __class__ and execute caller code during that check.
        if not issubclass(type(body), str):
            raise ValueError("comment body must be text")
        # Reject oversized input before UTF-8 conversion. This builtin length
        # operation bypasses caller-defined str-subclass hooks and ensures the
        # later bounded encoding can allocate at most four times 60 KiB.
        body_chars = str.__len__(body)
        if body_chars == 0 or body_chars > MAX_COMMENT_BODY_BYTES:
            raise ValueError("comment body is empty or exceeds 60 KiB")
        normalized_body = str.__str__(body)
        try:
            encoded_body = str.encode(normalized_body, "utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ValueError("comment body is not valid UTF-8 text") from None
        if len(encoded_body) > MAX_COMMENT_BODY_BYTES:
            raise ValueError("comment body is empty or exceeds 60 KiB")
        self._request(
            "POST",
            f"/repos/{self._repository}/issues/{issue_number}/comments",
            {"body": normalized_body},
        )
