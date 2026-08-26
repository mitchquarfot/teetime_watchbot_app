import os
import unittest
from unittest.mock import patch

from cps_diagnostic import _safe_url, _sanitize_text


class CpsDiagnosticSafetyTests(unittest.TestCase):
    def test_safe_url_removes_query_and_fragment(self):
        self.assertEqual(
            _safe_url("https://example.test/path?token=secret#fragment"),
            "https://example.test/path",
        )

    def test_credentials_are_redacted(self):
        with patch.dict(
            os.environ,
            {"CPS_EMAIL": "person@example.com", "CPS_PASSWORD": "top-secret"},
        ):
            result = _sanitize_text("person@example.com used top-secret")
        self.assertEqual(result, "[REDACTED] used [REDACTED]")


if __name__ == "__main__":
    unittest.main()