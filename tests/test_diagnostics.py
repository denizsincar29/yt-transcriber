import tempfile
import unittest
from pathlib import Path

from yt_transcriber.diagnostics import DiagnosticLog, redact


class DiagnosticTests(unittest.TestCase):
    def test_mask_known_secret_and_url(self):
        result = redact("API secret-test-key; https://example.com/path?sig=abc; Authorization: Bearer another-key", ("secret-test-key",))
        for secret in ("secret-test-key", "sig=abc", "another-key"):
            self.assertNotIn(secret, result)
        self.assertIn("URL скрыт", result)

    def test_cookie_header_and_terminal_escape_redacted(self):
        result = redact("\x1b[0;31mERROR\x1b[0m\nCookie: SID=fake-session")
        self.assertIn("ERROR", result)
        self.assertNotIn("\x1b", result)
        self.assertNotIn("fake-session", result)

    def test_file_contains_redacted_message(self):
        with tempfile.TemporaryDirectory() as directory:
            log = DiagnosticLog(Path(directory))
            try:
                path = log.path
                self.assertIsNotNone(path)
                log.append("ошибка с test-secret", secrets=("test-secret",))
                data = path.read_text(encoding="utf-8")
                self.assertIn("ошибка", data)
                self.assertNotIn("test-secret", data)
            finally:
                log.close()

    def test_no_file_fallback(self):
        log = DiagnosticLog(None)
        self.assertIsNone(log.path)
        self.assertIn("ошибка", log.append("ошибка"))
