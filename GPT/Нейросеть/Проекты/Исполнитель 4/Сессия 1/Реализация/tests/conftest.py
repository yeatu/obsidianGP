"""Temporary CI test-name tracing while the Foundation suite is localized."""
from __future__ import annotations

from typing import Any


_terminal_reporter: Any | None = None


def pytest_configure(config: Any) -> None:
    global _terminal_reporter
    _terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int, str]) -> None:
    if _terminal_reporter is not None:
        _terminal_reporter.write_line(f"SFRA_TEST_START {nodeid}")


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int, str]) -> None:
    if _terminal_reporter is not None:
        _terminal_reporter.write_line(f"SFRA_TEST_FINISH {nodeid}")
