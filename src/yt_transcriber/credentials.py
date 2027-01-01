"""Store the Deepgram API key using the platform credential manager."""
from __future__ import annotations

import os

import keyring

SERVICE = "yt-transcriber"
ACCOUNT = "deepgram-api-key"


def load_api_key() -> tuple[str, str]:
    """Return (key, source). An environment variable overrides stored credentials."""
    if key := os.environ.get("DEEPGRAM_API_KEY", "").strip():
        return key, "environment"
    try:
        key = (keyring.get_password(SERVICE, ACCOUNT) or "").strip()
    except Exception:
        # A credential manager may be unavailable, locked, or not installed.
        return "", ""
    return (key, "stored") if key else ("", "")


def save_api_key(key: str) -> bool:
    """Never use a plaintext file as fallback; report whether persistence worked."""
    try:
        keyring.set_password(SERVICE, ACCOUNT, key)
        return keyring.get_password(SERVICE, ACCOUNT) == key
    except Exception:
        return False
