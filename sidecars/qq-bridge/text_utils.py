"""Text sanitization, mention stripping, and chunking utilities for QQ Bot."""

from __future__ import annotations

import re

_ALLOWED_SPLIT_RE = re.compile(r"[,;\s]+")
_QQ_MENTION_RE = re.compile(r"<@!?[^>]+>")
_URL_SCHEME_RE = re.compile(r"(https?)://", re.IGNORECASE)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{4,}")

EMPTY_REPLY_PLACEHOLDER = "(空回复)"


_PLACEHOLDER_OPENIDS = {"none", "null", "empty", "-", "待填写"}


def parse_allowed_openids(raw: str) -> set[str]:
    """Parse an allowlist string separated by commas, semicolons, or whitespace."""
    if not raw:
        return set()
    return {
        token.strip()
        for token in _ALLOWED_SPLIT_RE.split(raw)
        if token.strip() and token.strip().lower() not in _PLACEHOLDER_OPENIDS
    }


def strip_qq_mention(content: str) -> str:
    """Remove leading or inline QQ mention tags (e.g. ``<@!123>``) and trim."""
    if not content:
        return ""
    cleaned = _QQ_MENTION_RE.sub("", content)
    return cleaned.strip()


def sanitize_for_qq(text: str) -> str:
    """Neutralize bare HTTP(S) URLs and collapse excessive blank lines for QQ."""
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _URL_SCHEME_RE.sub(r"\1[:]//", normalized)
    normalized = _EXCESS_BLANK_LINES_RE.sub("\n\n\n", normalized)
    return normalized


def _hard_split(segment: str, max_len: int) -> list[str]:
    return [segment[i : i + max_len] for i in range(0, len(segment), max_len)]


def _split_oversized_paragraph(paragraph: str, max_len: int) -> list[str]:
    chunks: list[str] = []
    current = ""

    for line in paragraph.split("\n"):
        if len(line) > max_len:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(line, max_len))
            continue

        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) <= max_len:
            current = candidate
        else:
            chunks.append(current)
            current = line

    if current:
        chunks.append(current)
    return chunks


def chunk_message(text: str, max_len: int = 1500) -> list[str]:
    """Split a reply into non-empty chunks <= ``max_len`` characters.

    Prefers paragraph and line boundaries, falling back to hard splits when a
    single line exceeds ``max_len``. Always returns at least one chunk.
    """
    if max_len <= 0:
        raise ValueError("max_len must be positive")

    stripped = (text or "").strip()
    if not stripped:
        return [EMPTY_REPLY_PLACEHOLDER]
    if len(stripped) <= max_len:
        return [stripped]

    chunks: list[str] = []
    current = ""

    for paragraph in stripped.split("\n\n"):
        if not paragraph:
            continue

        if len(paragraph) > max_len:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_oversized_paragraph(paragraph, max_len))
            continue

        candidate = paragraph if not current else f"{current}\n\n{paragraph}"
        if len(candidate) <= max_len:
            current = candidate
        else:
            chunks.append(current)
            current = paragraph

    if current:
        chunks.append(current)

    return chunks or [EMPTY_REPLY_PLACEHOLDER]
