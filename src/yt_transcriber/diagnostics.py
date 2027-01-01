"""Bounded, shareable diagnostic logs. Do not record media contents or credentials."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path


def redact(message: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            message = message.replace(secret, "[скрыто]")
    # Remove terminal color escapes from extractor errors.
    message = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message)
    # URLs may contain signed query strings, tokens, or private media identifiers.
    message = re.sub(r"https?://[^\s<>\"']+", "[URL скрыт]", message, flags=re.I)
    message = re.sub(r"(Authorization:\s*(?:Token|Bearer)\s+)\S+", r"\1[скрыто]", message, flags=re.I)
    message = re.sub(r"((?:Set-Cookie|Cookie):\s*)[^\r\n]+", r"\1[скрыто]", message, flags=re.I)
    home = str(Path.home())
    if len(home) > 3:
        message = re.sub(re.escape(home), "~", message, flags=re.I)
    return message


class DiagnosticLog:
    """A 512 KiB rotating UTF-8 log, with two previous files."""

    def __init__(self, directory: Path | None):
        self.path: Path | None = None
        self.handler: RotatingFileHandler | None = None
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / "yt-transcriber.log"
                self.handler = RotatingFileHandler(
                    path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
                )
                self.path = path
            except OSError:
                pass

    def append(self, message: str, *, secrets: tuple[str, ...] = ()) -> str:
        line = f"{datetime.now().astimezone().isoformat(timespec='seconds')}  {redact(message, secrets)}"
        if self.handler is not None:
            record = logging.LogRecord("yt-transcriber", logging.INFO, "", 0, "%s", (line,), None)
            self.handler.handle(record)
        return line

    def close(self):
        if self.handler is not None:
            self.handler.close()
            self.handler = None
