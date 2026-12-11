"""Smoke checks for the Gateway runtime's supported CI interpreter."""

import sys
import unittest


class PythonRuntimeSmokeTests(unittest.TestCase):
    def test_ci_uses_the_declared_python_312_minimum(self) -> None:
        self.assertGreaterEqual(sys.version_info[:2], (3, 12))

    def test_gateway_https_transport_imports_in_supported_runtime(self) -> None:
        from github_gateway.transport import GitHubApiTransport

        self.assertTrue(callable(GitHubApiTransport.get))


if __name__ == "__main__":
    unittest.main()
