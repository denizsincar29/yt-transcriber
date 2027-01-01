"""Independent download, audio preparation, Deepgram and storage functions."""
from __future__ import annotations

import http.client
import json
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlsplit

# A half-hour segment is about 25–45 MB for typical speech in mono FLAC.
SEGMENT_SECONDS = 1800
UPLOAD_BLOCK = 256 * 1024
MAX_UPLOAD = 2_000_000_000
YOUTUBE_BROWSERS = ("firefox", "chrome", "edge")
Phase = Callable[[str], None]
Progress = Callable[[int], None]


class Cancelled(Exception):
    pass


class TranscriptionError(Exception):
    pass


class Cancellation:
    """Cooperative cancellation; shut down a connected upload socket on request."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self.cancelled:
            raise Cancelled("Операция отменена.")

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def attach_socket(self, sock: socket.socket | None) -> None:
        with self._lock:
            self._socket = sock
        self.check()

    def detach_socket(self) -> None:
        with self._lock:
            self._socket = None


@dataclass(frozen=True)
class Job:
    source: str
    api_key: str
    language: str
    destination: Path
    youtube_browser: str = ""


@dataclass(frozen=True)
class Result:
    text: str
    file_path: Path


def source_kind(raw: str) -> tuple[str, str | Path]:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if not value:
        raise TranscriptionError("Введите ссылку или выберите локальный файл.")
    # Parse local paths first, including Windows paths.
    path = Path(value).expanduser()
    try:
        if path.is_file():
            return "file", path.resolve()
    except OSError:
        pass
    parsed = urlsplit(value)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return "url", value
    raise TranscriptionError("Файл не найден. Укажите существующий файл или ссылку HTTP(S).")


def is_youtube_host(hostname: str) -> bool:
    host = hostname.lower().lstrip(".").rstrip(".")
    return host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com")


def is_youtube_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme.lower() == "https" and is_youtube_host(parsed.hostname or "")
    except ValueError:
        return False


def _youtube_cookie_options(url: str, browser: str) -> dict:
    # Browser credentials are opt-in, and never used for other sites or HTTP.
    if not browser or not is_youtube_url(url):
        return {}
    if browser not in YOUTUBE_BROWSERS:
        raise TranscriptionError("Браузер для входа в YouTube не поддерживается.")
    return {"cookiesfrombrowser": (browser,)}


def _restrict_youtube_cookies(jar) -> None:
    """Discard unrelated website cookies before making any network request."""
    for cookie in list(jar):
        if not is_youtube_host(cookie.domain):
            jar.clear(cookie.domain, cookie.path, cookie.name)


def _valid_video(info: dict) -> None:
    if info.get("_type") in {"playlist", "multi_video"} or info.get("entries") is not None:
        raise TranscriptionError("В этой версии поддерживается один ролик, не плейлист.")
    if (info.get("age_limit") or 0) >= 18:
        raise TranscriptionError("Видео с возрастным ограничением не поддерживается.")
    if info.get("availability") in {"private", "premium_only", "subscriber_only"}:
        raise TranscriptionError("Закрытые, платные и доступные только подписчикам видео не поддерживаются.")
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
        raise TranscriptionError("Дождитесь окончания трансляции и используйте её запись.")


class _ExtractorLogger:
    """Report extractor warnings/errors, not verbose request logs."""

    def __init__(self, diagnostic: Phase):
        self.diagnostic = diagnostic

    def debug(self, message):
        pass

    def warning(self, message):
        self.diagnostic(f"yt-dlp: предупреждение: {message}")

    def error(self, message):
        self.diagnostic(f"yt-dlp: ошибка: {message}")


def download_audio(url: str, work: Path, cancel: Cancellation,
                   phase: Phase, progress: Progress,
                   diagnostic: Phase = lambda _: None,
                   youtube_browser: str = "") -> tuple[Path, str]:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    cancel.check()
    diagnostic("JS-рантаймы: " + ", ".join(
        f"{name}={'найден' if shutil.which(name) else 'не найден'}"
        for name in ("deno", "node")
    ))
    auth = _youtube_cookie_options(url, youtube_browser)
    if auth:
        diagnostic(f"YouTube: разрешена сессия браузера {youtube_browser}.")
    phase("Получение информации о видео…")
    common = {
        "quiet": True,
        "no_warnings": False,
        "logger": _ExtractorLogger(diagnostic),
        "noplaylist": True,
        "playlist_items": "1",
        "js_runtimes": {"deno": {}, "node": {}},
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 1,
        # Never export a cookie file, enable DRM workarounds or use remote scripts.
        "cachedir": False,
        **auth,
    }
    try:
        with YoutubeDL({**common, "extract_flat": "in_playlist"}) as ydl:
            if auth:
                phase("Чтение разрешённой сессии YouTube…")
                _restrict_youtube_cookies(ydl.cookiejar)
                cancel.check()
                phase("Получение информации о видео…")
            info = ydl.extract_info(url, download=False)
        cancel.check()
        if not info:
            raise TranscriptionError("Не удалось получить информацию о видео.")
        _valid_video(info)
        title = str(info.get("title") or "Транскрипция")
        phase("Загрузка звуковой дорожки…")
        last_time = 0.0
        last_percent = -1

        def hook(data: dict) -> None:
            nonlocal last_time, last_percent
            cancel.check()
            if data.get("status") != "downloading":
                return
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            if total and total > 0:
                value = min(99, max(0, int(100 * data.get("downloaded_bytes", 0) / total)))
                now = time.monotonic()
                if value != last_percent and now - last_time >= 0.2:
                    progress(value)
                    last_percent, last_time = value, now

        def match_filter(item, *, incomplete=False):
            cancel.check()
            if (item.get("age_limit") or 0) >= 18:
                return "Видео с возрастным ограничением не поддерживается"
            if item.get("availability") in {"private", "premium_only", "subscriber_only"}:
                return "Закрытые и платные видео не поддерживаются"
            if item.get("is_live") or item.get("live_status") in {"is_live", "is_upcoming"}:
                return "Прямые трансляции не поддерживаются"
            return None

        options = {
            **common,
            "format": "bestaudio/best[height<=480]/best",
            "outtmpl": str(work / "source.%(ext)s"),
            "progress_hooks": [hook],
            "match_filter": match_filter,
            "playlist_items": "1",
            "overwrites": True,
        }
        with YoutubeDL(options) as ydl:
            if auth:
                _restrict_youtube_cookies(ydl.cookiejar)
                cancel.check()
            result = ydl.extract_info(url, download=True)
        cancel.check()
        if not result:
            raise TranscriptionError("Не удалось загрузить видеоролик.")
        _valid_video(result)
        files = [p for p in work.glob("source.*")
                 if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))]
        if len(files) != 1:
            raise TranscriptionError("yt-dlp не создал единственный медиафайл.")
        return files[0], title
    except DownloadError as exc:
        cancel.check()
        raise TranscriptionError(f"Ошибка yt-dlp: {exc}") from exc


def ffmpeg_executable() -> str:
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    # Common setup: ffmpeg.exe next to the repository or current project.
    for name in ("ffmpeg.exe", "ffmpeg"):
        candidate = Path.cwd() / name
        if candidate.is_file():
            return str(candidate.resolve())
    raise TranscriptionError("FFmpeg не найден. Установите его и добавьте в PATH.")


def prepare_audio(source: Path, work: Path, cancel: Cancellation,
                  phase: Phase, *, segment_seconds: int = SEGMENT_SECONDS) -> list[Path]:
    """Decode audio to mono 16 kHz FLAC, split long recordings on disk."""
    cancel.check()
    phase("Подготовка аудио (FFmpeg)…")
    args = [
        ffmpeg_executable(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,crypto,data", "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-ac", "1", "-ar", "16000", "-c:a", "flac", "-compression_level", "3",
        "-threads", "1", "-f", "segment", "-segment_time", str(segment_seconds),
        "-reset_timestamps", "1", "-segment_format", "flac",
        str(work / "audio-%05d.flac"),
    ]
    error_log = work / "ffmpeg.log"
    with error_log.open("wb") as errors:
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while process.poll() is None:
                cancel.check()
                time.sleep(0.1)
            cancel.check()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    if process.returncode:
        # Keep the error message bounded, even for broken input.
        with error_log.open("rb") as f:
            f.seek(max(0, error_log.stat().st_size - 4000))
            detail = f.read().decode("utf-8", errors="replace").strip()
        raise TranscriptionError(f"FFmpeg не смог извлечь аудио.\n{detail}")
    segments = sorted(work.glob("audio-*.flac"))
    if not segments:
        raise TranscriptionError("В файле нет доступной звуковой дорожки.")
    return segments


def deepgram_query(language: str) -> str:
    return "/v1/listen?" + urlencode({
        "model": "nova-3",
        "language": language,
        "smart_format": "true",
        "punctuate": "true",
        "paragraphs": "true",
    })


def response_text(payload: dict) -> str:
    try:
        alternative = payload["results"]["channels"][0]["alternatives"][0]
        if not isinstance(alternative, dict):
            raise TypeError("alternative")
        paragraphs = alternative.get("paragraphs", {})
        if isinstance(paragraphs, dict):
            pretty = paragraphs.get("transcript")
            if isinstance(pretty, str) and pretty.strip():
                return pretty.strip()
        transcript = alternative.get("transcript")
        if not isinstance(transcript, str):
            raise TypeError("transcript")
        return transcript.strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise TranscriptionError("Deepgram вернул неожиданный формат ответа.") from exc


def transcribe_segment(path: Path, api_key: str, language: str,
                       cancel: Cancellation, phase: Phase,
                       progress: Progress, number: int, total: int) -> str:
    cancel.check()
    size = path.stat().st_size
    if not size or size > MAX_UPLOAD:
        raise TranscriptionError("Размер подготовленного аудио вне допустимых пределов.")
    phase(f"Отправка аудио в Deepgram: часть {number} из {total}…")
    connection = http.client.HTTPSConnection(
        "api.deepgram.com", timeout=20, context=ssl.create_default_context()
    )
    try:
        connection.connect()
        cancel.attach_socket(connection.sock)
        if connection.sock is not None:
            connection.sock.settimeout(60)
        connection.putrequest("POST", deepgram_query(language))
        connection.putheader("Authorization", f"Token {api_key}")
        connection.putheader("Content-Type", "audio/flac")
        connection.putheader("Content-Length", str(size))
        connection.putheader("Accept", "application/json")
        connection.endheaders()
        sent = 0
        last_percent = -1
        last_report = 0.0
        with path.open("rb") as audio:
            while chunk := audio.read(UPLOAD_BLOCK):
                cancel.check()
                connection.send(chunk)
                sent += len(chunk)
                percent = min(99, int(sent * 100 / size))
                now = time.monotonic()
                if percent != last_percent and now - last_report >= 0.2:
                    progress(percent)
                    last_report, last_percent = now, percent
        cancel.check()
        progress(100)
        phase(f"Распознавание речи Deepgram: часть {number} из {total}…")
        if connection.sock is not None:
            connection.sock.settimeout(610)
        with connection.getresponse() as response:
            # Successful responses include word-level metadata, not just text.
            if response.status >= 400:
                raw = response.read(16 * 1024).decode("utf-8", errors="replace")
                try:
                    error = json.loads(raw)
                    message = error.get("err_msg") or error.get("message") or raw
                except (ValueError, AttributeError):
                    message = raw
                advice = {
                    401: "Проверьте API-ключ.",
                    402: "Проверьте баланс аккаунта.",
                    403: "Проверьте права API-ключа.",
                    429: "Превышен лимит запросов; повторите позже.",
                    504: "Истекло время обработки на стороне Deepgram.",
                }.get(response.status, "")
                raise TranscriptionError(
                    f"Deepgram HTTP {response.status}. {advice}\n{str(message)[:1000]}"
                )
            if response.status != 200:
                raise TranscriptionError(f"Неожиданный ответ Deepgram HTTP {response.status}.")
            try:
                payload = json.load(response)
            except ValueError as exc:
                raise TranscriptionError("Deepgram вернул некорректный JSON.") from exc
        cancel.check()
        return response_text(payload)
    except (OSError, http.client.HTTPException) as exc:
        cancel.check()
        raise TranscriptionError(f"Ошибка соединения с Deepgram: {exc}") from exc
    finally:
        cancel.detach_socket()
        connection.close()


def safe_title(title: str) -> str:
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    title = title[:140].rstrip(" .")
    if not title:
        title = "Транскрипция"
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", title, re.I):
        title = "_" + title
    # Keep UTF-8 filenames below the usual 255-byte component limit.
    while len(title.encode("utf-8")) > 220:
        title = title[:-1]
    return title.rstrip(" .") or "Транскрипция"


def save_unique(destination: Path, title: str, content: str) -> Path:
    title = safe_title(title)
    for i in range(1, 10001):
        name = f"{title}.txt" if i == 1 else f"{title} ({i}).txt"
        target = destination / name
        try:
            file = target.open("x", encoding="utf-8", newline="\n")
        except FileExistsError:
            continue
        try:
            with file:
                file.write(content.rstrip() + "\n")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target.resolve()
    raise TranscriptionError("Не удалось подобрать свободное имя TXT-файла.")


def run_job(job: Job, cancel: Cancellation, phase: Phase, progress: Progress,
            diagnostic: Phase = lambda _: None) -> Result:
    if not job.api_key.strip():
        raise TranscriptionError("Укажите API-ключ Deepgram.")
    kind, source = source_kind(job.source)
    destination = job.destination.expanduser().resolve()
    if not destination.is_dir():
        raise TranscriptionError("Папка для результата не существует.")
    ffmpeg_executable()  # Fail before downloading.
    diagnostic("FFmpeg найден.")
    with tempfile.TemporaryDirectory(prefix="yt-transcriber-") as directory:
        work = Path(directory)
        if kind == "url":
            media, title = download_audio(str(source), work, cancel, phase, progress,
                                          diagnostic, job.youtube_browser)
        else:
            assert isinstance(source, Path)
            media, title = source, source.stem
        segments = prepare_audio(media, work, cancel, phase)
        if kind == "url":
            media.unlink()  # Free downloaded data before sending.
        parts = []
        for i, segment in enumerate(segments, 1):
            cancel.check()
            text = transcribe_segment(segment, job.api_key.strip(), job.language,
                                      cancel, phase, progress, i, len(segments))
            if text:
                parts.append(text)
            segment.unlink()
        cancel.check()
        transcript = "\n\n".join(parts)
        if not transcript:
            raise TranscriptionError("Deepgram не обнаружил распознаваемой речи.")
        phase("Сохранение текста…")
        cancel.check()
        path = save_unique(destination, title, transcript)
        return Result(transcript, path)
