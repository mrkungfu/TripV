"""Filesystem blob storage for raw .eml emails and attachments (content-addressed by SHA-256)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from server.config import Settings


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save_raw_email(settings: Settings, email_id: str, raw_bytes: bytes) -> tuple[str, str]:
    """Save raw RFC 822 bytes under ``data/emails/``. Returns ``(relative_path, sha256)``."""
    settings.ensure_dirs()
    digest = sha256_bytes(raw_bytes)
    subdir = settings.emails_dir / digest[:2]
    subdir.mkdir(parents=True, exist_ok=True)
    target = subdir / f"{email_id}.eml"
    target.write_bytes(raw_bytes)
    rel = str(target.relative_to(settings.data_dir))
    return rel, digest


def read_data_file(settings: Settings, rel_path: str) -> bytes:
    """Safely read a stored file inside ``settings.data_dir``."""
    base = settings.data_dir.resolve()
    full = (base / rel_path).resolve()
    if not str(full).startswith(str(base)):
        raise ValueError("Invalid storage path.")
    return full.read_bytes()


def save_blob(settings: Settings, data: bytes, ext: str = "") -> tuple[str, str]:
    """Save content-addressed attachment blob under ``data/blobs/``. Returns ``(relative_path, sha256)``."""
    settings.ensure_dirs()
    digest = sha256_bytes(data)
    safe_ext = "".join(ch for ch in ext.lower() if ch.isalnum() or ch == ".")
    if safe_ext and not safe_ext.startswith("."):
        safe_ext = "." + safe_ext
    if len(safe_ext) > 12:
        safe_ext = ""
    subdir = settings.blobs_dir / digest[:2]
    subdir.mkdir(parents=True, exist_ok=True)
    target = subdir / f"{digest}{safe_ext}"
    if not target.exists():
        target.write_bytes(data)
    rel = str(target.relative_to(settings.data_dir))
    return rel, digest
