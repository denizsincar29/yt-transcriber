"""Offscreen smoke tests for the actual Qt widgets and background worker."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox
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
            def fake(job, cancel, phase, progress, diagnostic):
                phase("Тест этапа")
                progress(50)
                result_path.write_text("Тест!", encoding="utf-8")
                return Result("Тест!", result_path)

            with patch('yt_transcriber.app.load_api_key', return_value=('test', 'stored')):
                window = Window()
            window.show()
            try:
                self.app.processEvents()
                self.assertEqual(window.windowTitle(), "Транскрибатор аудио и видео")
                self.assertEqual(window.source.accessibleName(), "Ссылка или путь к медиафайлу")
                self.assertGreater(window.language.count(), 50)
                self.assertEqual(window.language.itemData(0), "multi")
                announce(window.status, "Проверка события")
                window.source.setText(str(input_file))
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

    def test_first_launch_key_is_saved_and_reused(self):
        stored = {}
        def get_password(service, user):
            return stored.get((service, user))
        def set_password(service, user, password):
            stored[(service, user)] = password
        with (
            patch.dict(os.environ, {"DEEPGRAM_API_KEY": ""}),
            patch("yt_transcriber.credentials.keyring.get_password", side_effect=get_password),
            patch("yt_transcriber.credentials.keyring.set_password", side_effect=set_password),
            patch("yt_transcriber.app.QInputDialog.getText", return_value=("fake-test-key", True)) as dialog,
        ):
            first = Window()
            try:
                self.assertEqual(first.api_key, "")
                self.assertTrue(first.ensure_api_key())
                self.assertEqual(first.api_key, "fake-test-key")
                self.assertEqual(first.key_source, "stored")
                self.assertEqual(dialog.call_args.args[3], QLineEdit.EchoMode.Password)
                self.assertNotIn("fake-test-key", first.key_button.text())
                self.assertFalse(first.settings.contains("api_key"))
            finally:
                first.close()
            second = Window()
            try:
                self.assertTrue(second.ensure_api_key())
                self.assertEqual(second.api_key, "fake-test-key")
                self.assertEqual(dialog.call_count, 1)
            finally:
                second.close()

    def test_unavailable_keyring_explicit_session_only(self):
        with (
            patch("yt_transcriber.app.load_api_key", return_value=("", "")),
            patch("yt_transcriber.app.save_api_key", return_value=False),
            patch("yt_transcriber.app.QInputDialog.getText", return_value=("test-key", True)),
            patch("yt_transcriber.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes),
        ):
            window = Window()
            try:
                self.assertTrue(window.ensure_api_key())
                self.assertEqual(window.key_source, "session")
                self.assertEqual(window.api_key, "test-key")
            finally:
                window.close()

    def test_cancelled_first_launch(self):
        with (
            patch("yt_transcriber.app.load_api_key", return_value=("", "")),
            patch("yt_transcriber.app.QInputDialog.getText", return_value=("", False)),
            patch("yt_transcriber.app.save_api_key") as save,
        ):
            window = Window()
            try:
                self.assertFalse(window.ensure_api_key())
                self.assertEqual(window.api_key, "")
                save.assert_not_called()
            finally:
                window.close()

    def test_create_missing_destination_and_continue(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            input_file = folder / "input.wav"
            input_file.touch()
            destination = folder / "new" / "transcripts"
            with patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")):
                window = Window()
            window.show()
            try:
                window.source.setText(str(input_file))
                window.destination.setText(str(destination))
                def create():
                    dialog = QApplication.activeModalWidget()
                    if isinstance(dialog, QMessageBox):
                        dialog.defaultButton().click()
                def fake(job, cancel, phase, progress, diagnostic):
                    output = job.destination / "input.txt"
                    output.write_text("Done.", encoding="utf-8")
                    return Result("Done.", output)
                QTimer.singleShot(0, create)
                with patch("yt_transcriber.app.run_job", side_effect=fake):
                    window.start()
                    self.wait_worker(window)
                self.assertTrue(destination.is_dir())
                self.assertTrue((destination / "input.txt").is_file())
            finally:
                window.close()

    def test_cancel_missing_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "not-created"
            with patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")):
                window = Window()
            try:
                window.destination.setText(str(destination))
                with patch.object(window, "_confirm_create_destination", return_value=False):
                    self.assertIsNone(window._prepare_destination())
                self.assertFalse(destination.exists())
            finally:
                window.close()

    def test_file_as_destination_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "not-a-folder"
            destination.write_text("keep", encoding="utf-8")
            with patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")):
                window = Window()
            try:
                window.destination.setText(str(destination))
                with patch.object(window, "_validation_error") as error:
                    self.assertIsNone(window._prepare_destination())
                    error.assert_called_once()
                self.assertEqual(destination.read_text(encoding="utf-8"), "keep")
            finally:
                window.close()

    def test_destination_creation_error(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "denied"
            with patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")):
                window = Window()
            try:
                window.destination.setText(str(destination))
                with (
                    patch.object(window, "_confirm_create_destination", return_value=True),
                    patch("pathlib.Path.mkdir", side_effect=PermissionError("denied")),
                    patch.object(window, "_validation_error") as error,
                ):
                    self.assertIsNone(window._prepare_destination())
                    error.assert_called_once()
                self.assertFalse(destination.exists())
            finally:
                window.close()

    def test_background_error_in_journal_and_clipboard(self):
        from yt_transcriber.core import TranscriptionError
        with tempfile.TemporaryDirectory() as directory:
            input_file = Path(directory) / "file.wav"
            input_file.touch()
            with patch("yt_transcriber.app.load_api_key", return_value=("fake-private-api-key", "stored")):
                window = Window()
            window.show()
            try:
                window.source.setText(str(input_file))
                window.destination.setText(directory)
                def fail(job, cancel, phase, progress, diagnostic):
                    phase("Этап теста")
                    diagnostic("yt-dlp: предупреждение: тест")
                    raise TranscriptionError("Тестовая ошибка https://example.com/private?token=secret fake-private-api-key")
                with patch("yt_transcriber.app.run_job", side_effect=fail):
                    window.start()
                    self.wait_worker(window)
                self.app.processEvents()
                text = window.journal.toPlainText()
                self.assertIn("Тестовая ошибка", text)
                self.assertIn("yt-dlp: предупреждение", text)
                self.assertIn("Этап теста", text)
                self.assertNotIn("fake-private-api-key", text)
                self.assertNotIn("token=secret", text)
                self.assertTrue(window.journal.hasFocus())
                window.copy_log()
                self.assertEqual(QApplication.clipboard().text(), text)
            finally:
                window.close()

    def test_selected_destination_remembered_without_job(self):
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as directory:
            settings_file = str(Path(directory) / "settings.ini")
            output = str(Path(directory) / "output")
            Path(output).mkdir()
            def new_settings(*_):
                return QSettings(settings_file, QSettings.Format.IniFormat)
            with (
                patch("yt_transcriber.app.QSettings", side_effect=new_settings),
                patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")),
                patch("yt_transcriber.app.QFileDialog.getExistingDirectory", return_value=output),
            ):
                first = Window()
                first.choose_destination()
                self.assertEqual(new_settings().value("destination", type=str), output)
                first.close()
                second = Window()
                try:
                    self.assertEqual(second.destination.text(), output)
                finally:
                    second.close()

    def test_typed_missing_destination_remembered_without_job(self):
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as directory:
            settings_file = str(Path(directory) / "settings.ini")
            output = str(Path(directory) / "not-yet-created" / "output")
            def new_settings(*_):
                return QSettings(settings_file, QSettings.Format.IniFormat)
            with (
                patch("yt_transcriber.app.QSettings", side_effect=new_settings),
                patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")),
            ):
                first = Window()
                first.destination.setText(output)
                first.destination.editingFinished.emit()
                self.assertEqual(new_settings().value("destination", type=str), output)
                first.close()
                second = Window()
                try:
                    self.assertEqual(second.destination.text(), output)
                    self.assertFalse(Path(output).exists())
                finally:
                    second.close()

    def test_youtube_permission_required_and_remembered_in_session(self):
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            settings_path = str(folder / "settings.ini")
            def new_settings(*_):
                return QSettings(settings_path, QSettings.Format.IniFormat)
            with (
                patch("yt_transcriber.app.QSettings", side_effect=new_settings),
                patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")),
            ):
                window = Window()
                try:
                    window.source.setText("https://www.youtube.com/watch?v=test")
                    window.destination.setText(directory)
                    window.youtube_browser.setCurrentIndex(window.youtube_browser.findData("firefox"))
                    with (
                        patch("yt_transcriber.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No),
                        patch("yt_transcriber.app.run_job") as blocked,
                    ):
                        window.start()
                        self.assertIsNone(window.worker)
                        blocked.assert_not_called()
                    def fake(job, cancel, phase, progress, diagnostic):
                        self.assertEqual(job.youtube_browser, "firefox")
                        return Result("Done.", folder / "test.txt")
                    with (
                        patch("yt_transcriber.app.QMessageBox.question",
                              return_value=QMessageBox.StandardButton.Yes) as consent,
                        patch("yt_transcriber.app.run_job", side_effect=fake),
                    ):
                        window.start()
                        self.wait_worker(window)
                        window.start()
                        self.wait_worker(window)
                        consent.assert_called_once()
                    self.assertEqual(window.transcript.toPlainText(), "Done.")
                finally:
                    window.close()
                second = Window()
                try:
                    self.assertEqual(second.youtube_browser.currentData(), "firefox")
                    self.assertEqual(second.approved_browsers, set())
                finally:
                    second.close()

    def test_youtube_browser_not_used_for_local_file(self):
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            input_file = folder / "file.wav"
            input_file.touch()
            with (
                patch("yt_transcriber.app.QSettings", side_effect=lambda *_: QSettings(
                    str(folder / "settings.ini"), QSettings.Format.IniFormat)),
                patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")),
            ):
                window = Window()
                try:
                    window.youtube_browser.setCurrentIndex(window.youtube_browser.findData("firefox"))
                    window.source.setText(str(input_file))
                    window.destination.setText(directory)
                    def fake(job, cancel, phase, progress, diagnostic):
                        self.assertEqual(job.youtube_browser, "")
                        return Result("Done.", folder / "test.txt")
                    with (
                        patch("yt_transcriber.app.QMessageBox.question") as consent,
                        patch("yt_transcriber.app.run_job", side_effect=fake),
                    ):
                        window.start()
                        self.wait_worker(window)
                        consent.assert_not_called()
                    self.assertEqual(window.transcript.toPlainText(), "Done.")
                finally:
                    window.close()

    def test_readonly_journal_and_transcript_accessible_caret(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QAccessible, QTextCursor
        from PySide6.QtTest import QTest
        sample = "Первый ряд\nВторой ряд\nТретий ряд"
        with patch("yt_transcriber.app.load_api_key", return_value=("test", "stored")):
            window = Window()
        window.show()
        try:
            self.app.processEvents()
            for edit in (window.journal, window.transcript):
                with self.subTest(field=edit.accessibleName()):
                    self.assertTrue(edit.isReadOnly())
                    self.assertTrue(edit.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByKeyboard)
                    edit.setPlainText(sample)
                    edit.moveCursor(QTextCursor.MoveOperation.Start)
                    edit.setFocus()
                    self.app.processEvents()
                    interface = QAccessible.queryAccessibleInterface(edit)
                    text_interface = interface.textInterface()
                    self.assertIsNotNone(text_interface)
                    self.assertEqual(text_interface.cursorPosition(), 0)
                    QTest.keyClick(edit, Qt.Key.Key_Right)
                    self.assertEqual(edit.textCursor().position(), 1)
                    self.assertEqual(text_interface.cursorPosition(), 1)
                    QTest.keyClick(edit, Qt.Key.Key_Down)
                    self.assertGreater(edit.textCursor().position(), 1)
                    self.assertEqual(text_interface.cursorPosition(), edit.textCursor().position())
                    QTest.keyClick(edit, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
                    self.assertEqual(text_interface.cursorPosition(), len(sample))
                    QTest.keyClick(edit, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
                    self.assertEqual(text_interface.cursorPosition(), 0)
                    QTest.keyClick(edit, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
                    self.assertEqual(edit.textCursor().selectedText(), sample[0])
                    QTest.keyClicks(edit, "Z")
                    self.assertEqual(edit.toPlainText(), sample)
                    QTest.keyClick(edit, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
                    QTest.keyClick(edit, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
                    self.assertEqual(QApplication.clipboard().text(), sample)
        finally:
            window.close()
