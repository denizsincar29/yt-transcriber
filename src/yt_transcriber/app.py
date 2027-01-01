"""Accessible native Qt interface. No third-party screen reader bridge needed."""
from __future__ import annotations

import sys
import platform
import traceback
from importlib.metadata import version, PackageNotFoundError
from pathlib import Path

from PySide6.QtCore import QIODevice, QSaveFile, QSettings, QStandardPaths, QThread, QTimer, QUrl, Signal, Qt
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QDesktopServices, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QInputDialog, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QVBoxLayout, QWidget,
)

from .core import (Cancellation, Cancelled, Job, Result, TranscriptionError,
                   is_youtube_url, run_job, source_kind)
from .credentials import load_api_key, save_api_key
from .diagnostics import DiagnosticLog, redact
from .languages import LANGUAGES


class Worker(QThread):
    phase = Signal(str)
    diagnostic = Signal(str)
    progress = Signal(int)
    success = Signal(object)
    failure = Signal(str)
    cancelled = Signal()

    def __init__(self, job: Job, parent=None):
        super().__init__(parent)
        self.job = job
        self.token = Cancellation()

    def run(self):
        try:
            result = run_job(self.job, self.token, self.phase.emit, self.progress.emit,
                             self.diagnostic.emit)
        except Cancelled:
            self.cancelled.emit()
        except Exception as exc:
            if self.token.cancelled:
                self.cancelled.emit()
            else:
                secrets = (self.job.api_key, self.job.source)
                if not isinstance(exc, TranscriptionError):
                    self.diagnostic.emit(redact(traceback.format_exc(), secrets))
                message = f"{type(exc).__name__}: {exc}"
                self.failure.emit(redact(message, secrets))
        else:
            self.success.emit(result)

    def request_cancel(self):
        self.token.cancel()


def announce(widget: QWidget, message: str, urgent: bool = False) -> None:
    """Qt 6.8+ accessibility event; delivery depends on platform and reader."""
    event = QAccessibleAnnouncementEvent(widget, message)
    event.setPoliteness(QAccessible.AnnouncementPoliteness.Assertive if urgent
                        else QAccessible.AnnouncementPoliteness.Polite)
    QAccessible.updateAccessibility(event)


def button(text: str, callback) -> QPushButton:
    control = QPushButton(text)
    control.clicked.connect(callback)
    return control


def configure_readable_text(edit: QPlainTextEdit, name: str) -> None:
    """Keep the text read-only while exposing a navigable accessibility caret."""
    edit.setReadOnly(True)
    # setReadOnly() resets the interaction flags to mouse selection only.
    edit.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByKeyboard
        | Qt.TextInteractionFlag.TextSelectableByMouse
    )
    edit.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    edit.setTabChangesFocus(True)
    edit.setAccessibleName(name)
    edit.setAccessibleDescription("Для чтения используйте стрелки и Home/End. Ctrl+A выделяет весь текст.")


def field_row(edit: QLineEdit, browse: QPushButton) -> QWidget:
    widget = QWidget()
    layout = QHBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(edit, 1)
    layout.addWidget(browse)
    return widget


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Транскрибатор аудио и видео")
        self.resize(780, 620)
        self.worker: Worker | None = None
        self.result: Result | None = None
        self.close_after = False
        self.cancelling = False
        self.outcome = ""
        self.settings = QSettings("yt-transcriber", "yt-transcriber")
        self.api_key, self.key_source = load_api_key()
        self.approved_browsers: set[str] = set()
        log_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        self.diagnostics = DiagnosticLog(Path(log_dir) / "logs" if log_dir else None)

        container = QWidget()
        self.setCentralWidget(container)
        layout = QVBoxLayout(container)
        form = QFormLayout()
        layout.addLayout(form)

        self.source = QLineEdit()
        self.source.setAccessibleName("Ссылка или путь к медиафайлу")
        self.source.setPlaceholderText("Ссылка YouTube, TikTok или другого сайта; локальный файл")
        self.source.setAccessibleDescription("Поддерживаются ссылки на отдельные ролики и аудиозаписи из источников yt-dlp, а также локальные медиафайлы.")
        self.browse_source = button("Выбрать &файл…", self.choose_source)
        source_label = QLabel("&Источник:")
        source_label.setBuddy(self.source)
        form.addRow(source_label, field_row(self.source, self.browse_source))

        self.key_button = button("Настроить &ключ…", self.configure_api_key)
        self._refresh_key_button()
        form.addRow("Ключ Deepgram:", self.key_button)

        self.youtube_browser = QComboBox()
        self.youtube_browser.setAccessibleName("Сессия YouTube")
        self.youtube_browser.setAccessibleDescription(
            "Настройка действует только для YouTube. Выберите браузер, в котором вы вошли в свой аккаунт YouTube. "
            "Перед первым использованием сессии потребуется подтверждение."
        )
        for label, code in (("Без входа", ""), ("Firefox", "firefox"),
                            ("Google Chrome", "chrome"), ("Microsoft Edge", "edge")):
            self.youtube_browser.addItem(label, code)
        saved_browser = self.settings.value("youtube_browser", "", type=str)
        self.youtube_browser.setCurrentIndex(max(0, self.youtube_browser.findData(saved_browser)))
        self.youtube_browser.currentIndexChanged.connect(self._remember_youtube_browser)
        self.youtube_login = button("Открыть &YouTube для входа", self.open_youtube_login)
        self.youtube_login.setAccessibleName("Открыть YouTube в браузере для входа")
        browser_label = QLabel("Сессия &YouTube:")
        browser_label.setBuddy(self.youtube_browser)
        browser_row = QWidget()
        browser_layout = QHBoxLayout(browser_row)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.addWidget(self.youtube_browser, 1)
        browser_layout.addWidget(self.youtube_login)
        form.addRow(browser_label, browser_row)

        self.language = QComboBox()
        self.language.setAccessibleName("Язык речи")
        self.language.setAccessibleDescription(
            "Авто распознаёт смешанную речь; конкретный язык использует одноязычную модель."
        )
        for name, code in LANGUAGES:
            self.language.addItem(name, code)
        saved_language = self.settings.value("language", "multi", type=str)
        selected = self.language.findData(saved_language)
        self.language.setCurrentIndex(max(0, selected))
        form.addRow("&Язык:", self.language)

        default_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        if not default_dir or not Path(default_dir).is_dir():
            default_dir = str(Path.home())
        saved_destination = self.settings.value("destination", "", type=str).strip()
        # Preserve the user's chosen path even if the folder has been removed.
        # The existing create-folder dialog handles that case when they start.
        self.destination = QLineEdit(saved_destination or default_dir)
        self.destination.setAccessibleName("Папка для TXT")
        self.destination.editingFinished.connect(self._remember_destination)
        self.browse_destination = button("Выбрать &папку…", self.choose_destination)
        dest_label = QLabel("Папка для &TXT:")
        dest_label.setBuddy(self.destination)
        form.addRow(dest_label, field_row(self.destination, self.browse_destination))

        actions = QHBoxLayout()
        self.start_button = button("&Начать", self.start)
        self.cancel_button = button("&Отменить", self.cancel)
        self.cancel_button.setEnabled(False)
        actions.addWidget(self.start_button)
        actions.addWidget(self.cancel_button)
        actions.addStretch()
        layout.addLayout(actions)

        self.status = QLabel("Готово к работе.")
        self.status.setAccessibleName("Состояние: готово к работе")
        self.status.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("Ход текущего этапа")
        self.progress.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        self.journal = QPlainTextEdit()
        configure_readable_text(self.journal, "Журнал работы и ошибок")
        self.journal.document().setMaximumBlockCount(500)
        self.journal.setMaximumHeight(130)
        journal_label = QLabel("&Журнал работы и ошибок:")
        journal_label.setBuddy(self.journal)
        layout.addWidget(journal_label)
        layout.addWidget(self.journal)
        journal_actions = QHBoxLayout()
        self.copy_log_button = button("Скопировать &журнал", self.copy_log)
        self.open_log_button = button("Открыть папку логов", self.open_logs)
        self.open_log_button.setEnabled(self.diagnostics.path is not None)
        journal_actions.addWidget(self.copy_log_button)
        journal_actions.addWidget(self.open_log_button)
        journal_actions.addStretch()
        layout.addLayout(journal_actions)

        self.transcript = QPlainTextEdit()
        configure_readable_text(self.transcript, "Распознанный текст")
        # No syntax highlighting, rich text, custom painting or per-word widgets.
        transcript_label = QLabel("&Результат:")
        transcript_label.setBuddy(self.transcript)
        layout.addWidget(transcript_label)
        layout.addWidget(self.transcript, 1)

        self.saved_path = QLineEdit()
        self.saved_path.setReadOnly(True)
        self.saved_path.setAccessibleName("Путь к сохранённому TXT")
        saved_label = QLabel("Сохранённый &файл:")
        saved_label.setBuddy(self.saved_path)
        layout.addWidget(saved_label)
        layout.addWidget(self.saved_path)

        results = QHBoxLayout()
        self.save_as_button = button("Сохранить &как…", self.save_as)
        self.open_directory_button = button("Открыть папку результата", self.open_directory)
        self.save_as_button.setEnabled(False)
        self.open_directory_button.setEnabled(False)
        results.addWidget(self.save_as_button)
        results.addWidget(self.open_directory_button)
        results.addStretch()
        layout.addLayout(results)

        # Explicit tab chain for keyboard and screen-reader users.
        chain = [
            self.source, self.browse_source, self.key_button, self.youtube_browser,
            self.youtube_login, self.language,
            self.destination, self.browse_destination, self.start_button,
            self.cancel_button, self.status, self.progress, self.journal, self.copy_log_button,
            self.open_log_button, self.transcript, self.saved_path,
            self.save_as_button, self.open_directory_button,
        ]
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)
        self.source.setFocus()

        self.shortcuts = [
            QShortcut(QKeySequence(key), self, activated=callback)
            for key, callback in (
                ("Ctrl+L", self.source.setFocus),
                ("Ctrl+Return", self.start),
                ("Ctrl+Enter", self.start),
                ("Ctrl+Shift+X", self.cancel),
                ("Ctrl+Shift+L", self.focus_journal),
                ("Ctrl+S", self.save_as),
            )
        ]
        packages = []
        for package in ("yt-transcriber", "PySide6-Essentials", "yt-dlp"):
            try:
                packages.append(f"{package} {version(package)}")
            except PackageNotFoundError:
                pass
        self._log(f"Запуск: {platform.system()} {platform.release()}, Python {platform.python_version()}; "
                  + ", ".join(packages))
        if self.diagnostics.path is None:
            self._log("Не удалось создать файл логов: журнал доступен только в окне.")

    def _log(self, message: str):
        # Do not include API keys or the full source in shared diagnostics.
        secrets = (self.api_key, self.source.text().strip())
        self.journal.appendPlainText(self.diagnostics.append(message, secrets=secrets))

    def focus_journal(self):
        self.journal.setFocus()
        self.journal.moveCursor(QTextCursor.MoveOperation.End)
        self.journal.moveCursor(QTextCursor.MoveOperation.StartOfBlock)

    def copy_log(self):
        QApplication.clipboard().setText(self.journal.toPlainText())
        self._status("Журнал скопирован.", log=False)

    def open_logs(self):
        if self.diagnostics.path is not None:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.diagnostics.path.parent))):
                self._status("Не удалось открыть папку логов. Используйте «Скопировать журнал».", urgent=True)

    def _status(self, message: str, *, urgent: bool = False, log: bool = True):
        if log:
            self._log(message)
        self.status.setText(message)
        self.status.setAccessibleName(f"Состояние: {message}")
        announce(self.status, message, urgent)

    def _refresh_key_button(self):
        descriptions = {
            "stored": "Ключ сохранён. Изменить ключ Deepgram",
            "environment": "Ключ из переменной среды. Изменить ключ Deepgram",
            "session": "Ключ только на этот сеанс. Изменить ключ Deepgram",
            "": "Ключ не задан. Настроить ключ Deepgram",
        }
        description = descriptions[self.key_source]
        self.key_button.setText(description.split(". ")[0] + " — " + (
            "&Настроить…" if not self.api_key else "&Изменить…"
        ))
        self.key_button.setAccessibleName(description)

    def ensure_api_key(self) -> bool:
        if self.api_key:
            return True
        return self.configure_api_key()

    def configure_api_key(self) -> bool:
        if self.worker is not None:
            return False
        while True:
            key, accepted = QInputDialog.getText(
                self, "Настройка Deepgram", "Введите API-ключ Deepgram:",
                QLineEdit.EchoMode.Password,
            )
            if not accepted:
                self.key_button.setFocus()
                return False
            key = key.strip()
            if key and not any(char.isspace() for char in key):
                break
            QMessageBox.warning(self, "Ключ не указан", "Введите непустой API-ключ без пробелов.")

        if save_api_key(key):
            self.api_key, self.key_source = key, "stored"
            self._refresh_key_button()
            self._status("API-ключ Deepgram сохранён в системном хранилище.")
        else:
            answer = QMessageBox.question(
                self, "Не удалось сохранить API-ключ",
                "Системное хранилище учётных данных недоступно. "
                "Ключ можно использовать только до закрытия приложения. Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.key_button.setFocus()
                return False
            self.api_key, self.key_source = key, "session"
            self._refresh_key_button()
            self._status("API-ключ задан только на текущий сеанс.")
        self.source.setFocus()
        return True

    def _remember_youtube_browser(self):
        # Persist only the browser name, never the authorization or the cookies.
        self.settings.setValue("youtube_browser", self.youtube_browser.currentData() or "")
        self.settings.sync()

    def open_youtube_login(self):
        if not QDesktopServices.openUrl(QUrl("https://www.youtube.com/")):
            self._status("Не удалось открыть YouTube. Откройте youtube.com в своём браузере.", urgent=True)

    def _authorize_youtube_browser(self, browser: str) -> bool:
        if not browser or browser in self.approved_browsers:
            return True
        answer = QMessageBox.question(
            self, "Разрешить вход через браузер?",
            f"Программа прочитает локальные cookies браузера {self.youtube_browser.currentText()} "
            "и оставит только cookies YouTube. Они не сохраняются в настройки или файл "
            "и не передаются в Deepgram. Используйте свой аккаунт и разрешённые материалы. "
            "Разрешить использование сессии до закрытия приложения?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.youtube_browser.setFocus()
            return False
        self.approved_browsers.add(browser)
        return True

    def choose_source(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Выберите аудио или видео", "",
            "Медиа (*.mp3 *.wav *.ogg *.opus *.flac *.m4a *.aac *.wma *.mp4 *.mkv *.webm *.mov *.avi *.m4v);;Все файлы (*)",
        )
        if path:
            self.source.setText(path)
            self.source.setFocus()

    def choose_destination(self):
        path = QFileDialog.getExistingDirectory(self, "Папка для текста", self.destination.text())
        if path:
            self.destination.setText(path)
            self._remember_destination()
            self.destination.setFocus()

    def _remember_destination(self, path: str | None = None):
        value = (self.destination.text() if path is None else path).strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if not value:
            return
        self.settings.setValue("destination", value)
        self.settings.sync()
        if self.settings.status() != self.settings.Status.NoError:
            self._log("Не удалось сохранить выбранную папку в настройках.")

    def _set_running(self, running: bool):
        for widget in (self.source, self.browse_source, self.key_button, self.youtube_browser,
                       self.youtube_login, self.language,
                       self.destination, self.browse_destination, self.start_button):
            widget.setEnabled(not running)
        self.cancel_button.setEnabled(running)
        self.save_as_button.setEnabled(not running and self.result is not None)
        self.open_directory_button.setEnabled(not running and self.result is not None)

    def _validation_error(self, message: str, widget: QWidget):
        self._log(f"Ошибка проверки данных: {message}")
        self._status("Ошибка проверки данных. Подробности в журнале.", urgent=True, log=False)
        QMessageBox.warning(self, "Проверьте данные", message)
        widget.setFocus()

    def _confirm_create_destination(self, destination: Path) -> bool:
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle("Папка не существует")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"Папка не существует:\n{destination}\nСоздать её?")
        create = dialog.addButton("&Создать", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton("&Отмена", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(create)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is create

    def _prepare_destination(self) -> Path | None:
        value = self.destination.text().strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if not value:
            self._validation_error("Укажите папку для результата.", self.destination)
            return None
        try:
            destination = Path(value).expanduser().resolve()
            if destination.is_dir():
                self.destination.setText(str(destination))
                return destination
            if destination.exists():
                self._validation_error("Указанный путь ведёт к файлу, а не к папке.", self.destination)
                return None
            if not self._confirm_create_destination(destination):
                self.destination.setFocus()
                return None
            destination.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError, RuntimeError) as exc:
            self._validation_error(f"Не удалось открыть или создать папку.\n{exc}", self.destination)
            return None
        self.destination.setText(str(destination))
        return destination

    def start(self):
        if self.worker is not None:
            return
        try:
            kind, source = source_kind(self.source.text())
        except Exception as exc:
            self._validation_error(str(exc), self.source)
            return
        if not self.ensure_api_key():
            return
        key = self.api_key
        destination = self._prepare_destination()
        if destination is None:
            return

        browser = (self.youtube_browser.currentData() or "") if (
            kind == "url" and is_youtube_url(str(source))
        ) else ""
        if not self._authorize_youtube_browser(browser):
            return
        job = Job(self.source.text(), key, self.language.currentData(), destination, browser)
        self.settings.setValue("language", job.language)
        self._remember_destination(str(destination))
        self.cancelling = False
        self.outcome = ""
        self.close_after = False
        self._set_running(True)
        # Keep the previous transcript until the new job succeeds.
        self.progress.setRange(0, 0)
        self._log(f"Новая задача: источник={kind}, язык={job.language}")
        self._status("Начинаю обработку…")
        self.cancel_button.setFocus()

        worker = Worker(job, self)
        self.worker = worker
        worker.phase.connect(self.on_phase)
        worker.diagnostic.connect(self._log)
        worker.progress.connect(self.on_progress)
        worker.success.connect(self.on_success)
        worker.failure.connect(self.on_failure)
        worker.cancelled.connect(self.on_cancelled)
        worker.finished.connect(self.on_finished)
        worker.start()

    def on_phase(self, message: str):
        if not self.cancelling:
            self.progress.setRange(0, 0)
            self._status(message)

    def on_progress(self, value: int):
        if not self.cancelling:
            self.progress.setRange(0, 100)
            self.progress.setValue(value)

    def on_success(self, result: Result):
        self.result = result
        self.outcome = "success"
        self.transcript.setPlainText(result.text)
        self.transcript.moveCursor(QTextCursor.MoveOperation.Start)
        self.saved_path.setText(str(result.file_path))
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self._log("Готово. Текст сохранён.")
        self._status(f"Готово. Текст сохранён: {result.file_path.name}", log=False)

    def on_failure(self, message: str):
        self.outcome = "failure"
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        message = redact(message, (self.api_key, self.source.text().strip()))
        self._log(f"Ошибка обработки: {message}")
        if "sign in to confirm you" in message.lower() and "bot" in message.lower():
            self._log("YouTube требует входа. Откройте YouTube в браузере, войдите в свой аккаунт "
                      "и выберите этот браузер в поле «Сессия YouTube». "
                      "Если вход уже настроен, проверьте его в браузере.")
        first_line = message.splitlines()[0] if message else "Неизвестная ошибка."
        self._status(f"Ошибка обработки: {first_line[:180]}. Подробности в журнале.",
                     urgent=True, log=False)

    def on_cancelled(self):
        self.outcome = "cancelled"
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._status("Обработка отменена.")

    def on_finished(self):
        finished = self.worker
        self.worker = None
        if finished is not None:
            finished.deleteLater()
        self.cancelling = False
        self._set_running(False)
        if self.close_after:
            self.close()
        elif self.outcome == "success":
            self.transcript.setFocus()
        elif self.outcome == "failure":
            self.focus_journal()
        else:
            self.start_button.setFocus()

    def cancel(self):
        if self.worker is not None and not self.cancelling and not self.outcome:
            self.cancelling = True
            self.cancel_button.setEnabled(False)
            self.worker.request_cancel()
            self._status("Отмена запрошена…")

    def save_as(self):
        if self.result is None or self.worker is not None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Сохранить TXT", str(self.result.file_path), "Текст (*.txt)"
        )
        if not path:
            return
        data = (self.result.text.rstrip() + "\n").encode("utf-8")
        file = QSaveFile(path)
        if (not file.open(QIODevice.OpenModeFlag.WriteOnly)
                or file.write(data) != len(data) or not file.commit()):
            self._log(f"Ошибка сохранения: {file.errorString()}")
            QMessageBox.critical(self, "Ошибка сохранения", file.errorString())
            return
        self._log("Копия TXT сохранена.")
        self._status(f"Копия сохранена: {path}", log=False)

    def open_directory(self):
        if self.result is not None:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.result.file_path.parent))):
                QMessageBox.warning(self, "Не удалось открыть папку", str(self.result.file_path.parent))

    def closeEvent(self, event):
        if self.worker is not None:
            self.close_after = True
            self.cancel()
            event.ignore()
        else:
            self._remember_destination()
            self.diagnostics.close()
            event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("YT Transcriber")
    window = Window()
    window.show()
    QTimer.singleShot(0, window.ensure_api_key)
    return app.exec()
