"""Helpers for isolated per-project conversation history, slugs, and workspace scoping."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_VALID_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def normalize_project_slug(name_or_slug: str) -> str:
    """Convert any human project title into a safe, stable URL/filesystem slug."""
    ascii_ish = (
        unicodedata.normalize("NFKD", (name_or_slug or "").strip().lower())
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_ish).strip("-")
    if len(slug) > 64:
        slug = slug[:64].strip("-")
    if not slug or not _VALID_SLUG_RE.fullmatch(slug):
        raise ValueError(
            "Invalid project slug/name; use letters, numbers, spaces, or hyphens."
        )
    return slug


def project_history_session(project: dict[str, Any]) -> str:
    """Return the isolated chat_history session identifier dedicated to one project."""
    slug = str(project.get("slug") or "").strip()
    if not slug:
        raise ValueError("Project record is missing a slug.")
    return f"project:{slug}"
