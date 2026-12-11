"""Temporary CI test-name tracing while the Foundation suite is localized."""
from __future__ import annotations

import sys


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int, str]) -> None:
    sys.__stdout__.write(f"SFRA_TEST_START {nodeid}\n")
    sys.__stdout__.flush()


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int, str]) -> None:
    sys.__stdout__.write(f"SFRA_TEST_FINISH {nodeid}\n")
    sys.__stdout__.flush()
