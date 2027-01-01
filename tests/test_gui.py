"""Offscreen smoke tests for the actual Qt widgets and background worker."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from yt_transcriber.app import Window, announce
from yt_transcriber.core import Result


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_worker(self, window):
        until = time.monotonic() + 5
        while window.worker is not None and time.monotonic() < until:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertIsNone(window.worker)

    def test_window_and_background_flow(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            input_file = folder / "file.wav"
            input_file.touch()
            result_path = folder / "file.txt"
            def fake(job, cancel, phase, progress):
                phase("Тест этапа")
                progress(50)
                result_path.write_text("Тест!", encoding="utf-8")
                return Result("Тест!", result_path)

            window = Window()
            window.show()
            try:
                self.app.processEvents()
                self.assertEqual(window.source.accessibleName(), "Ссылка или путь к медиафайлу")
                self.assertGreater(window.language.count(), 50)
                self.assertEqual(window.language.itemData(0), "multi")
                announce(window.status, "Проверка события")
                window.source.setText(str(input_file))
                window.key.setText("test")
                window.destination.setText(directory)
                with patch("yt_transcriber.app.run_job", side_effect=fake):
                    window.start()
                    self.wait_worker(window)
                self.assertEqual(window.transcript.toPlainText(), "Тест!")
                self.assertEqual(window.saved_path.text(), str(result_path))
                self.assertTrue(window.start_button.isEnabled())
                self.assertTrue(window.save_as_button.isEnabled())
                self.assertFalse(window.cancel_button.isEnabled())
            finally:
                window.close()
                self.app.processEvents()
