"""Streaming citation validation and marker sanitization."""

from __future__ import annotations

import re

from hermes_ai.chat.citations.registry import CitationRegistry
from hermes_ai.chat.citations.types import CitationValidation


MARKER_TOKEN_RE = re.compile(r"(?:BG|[EATW]\d+)", re.IGNORECASE | re.ASCII)
# Bare IDs echo the evidence tags (<W1>), so models often omit the brackets.
# Only registered IDs are wrapped, and code spans are left untouched.
BARE_MARKER_RE = re.compile(
    r"(\[(?:BG|[EATW]\d+)(?:\s*,\s*(?:BG|[EATW]\d+))*\])"
    r"|(?<![\w\[/=&?])(BG|[EATW]\d+)(?![\w\]/=&?])",
    re.IGNORECASE | re.ASCII,
)
CODE_SPAN_RE = re.compile(r"```[\s\S]*?(?:```|$)|`[^`\n]*`")
# Buffer long enough for split multi-token groups like "[E1, A2, T12, W3]"
# without stalling unclosed prose brackets indefinitely.
MAX_MARKER_HOLD_CHARS = 17


class CitationStreamFilter:
    """Removes invalid markers while holding split markers across chunks."""

    def __init__(self, registry: CitationRegistry) -> None:
        self._registry = registry
        self._buffer = ""
        self._cited: list[str] = []
        self._seen: set[str] = set()
        self._removed = 0

    @property
    def cited_markers(self) -> tuple[str, ...]:
        """Unique valid evidence markers seen so far in first-citation order."""
        return tuple(self._cited)

    @property
    def removed_count(self) -> int:
        """Number of unknown citation tokens stripped from the stream."""
        return self._removed

    def feed(self, text: str) -> str:
        """Process one streamed chunk and emit validated text."""
        self._buffer += text
        output: list[str] = []
        while self._buffer:
            start = self._buffer.find("[")
            if start == -1:
                output.append(self._buffer)
                self._buffer = ""
                break
            output.append(self._buffer[:start])
            remainder = self._buffer[start:]
            end = remainder.find("]")
            if end == -1:
                if len(remainder) <= MAX_MARKER_HOLD_CHARS:
                    self._buffer = remainder
                    break
                # Release only "[" so a subsequent "[" inside remainder can still hold.
                output.append("[")
                self._buffer = remainder[1:]
                continue
            candidate = remainder[: end + 1]
            output.append(self._render_candidate(candidate))
            self._buffer = remainder[end + 1 :]
        return "".join(output)

    def flush(self) -> str:
        """Drain remaining buffered text and drop any truncated trailing marker."""
        remainder, self._buffer = self._buffer, ""
        if not remainder:
            return ""
        if "[" in remainder and "]" not in remainder:
            remainder = remainder.split("[", 1)[0]
        return remainder

    def _render_candidate(self, candidate: str) -> str:
        content = candidate[1:-1]
        tokens = [token.strip() for token in content.split(",")]
        if not tokens or not any(MARKER_TOKEN_RE.fullmatch(token) for token in tokens):
            return candidate

        rendered: list[str] = []
        for token in tokens:
            normalized = token.upper()
            if normalized == "BG":
                rendered.append("[BG]")
                continue
            if self._registry.resolve(normalized) is None:
                self._removed += 1
                continue
            if normalized not in self._seen:
                self._seen.add(normalized)
                self._cited.append(normalized)
            rendered.append(f"[{normalized}]")
        return "".join(rendered)


def _wrap_bare_segment(segment: str, registry: CitationRegistry) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(1)
        token = (match.group(2) or "").upper()
        if token == "BG" or registry.resolve(token) is None:
            return match.group(0)
        return f"[{token}]"

    return BARE_MARKER_RE.sub(replace, segment)


def normalize_bare_markers(text: str, registry: CitationRegistry) -> str:
    """Wrap registered bare evidence IDs in brackets, outside code spans.

    Models frequently echo evidence tags as ``W1`` instead of ``[W1]``, which
    would otherwise leave the answer uncited and the source list empty.
    """
    pieces: list[str] = []
    cursor = 0
    for match in CODE_SPAN_RE.finditer(text):
        pieces.append(_wrap_bare_segment(text[cursor : match.start()], registry))
        pieces.append(match.group(0))
        cursor = match.end()
    pieces.append(_wrap_bare_segment(text[cursor:], registry))
    return "".join(pieces)


def finalize_answer(text: str, registry: CitationRegistry) -> CitationValidation:
    """Validate a complete answer string and summarize citation coverage."""
    stream = CitationStreamFilter(registry)
    normalized = normalize_bare_markers(text, registry)
    cleaned = stream.feed(normalized) + stream.flush()
    return CitationValidation(
        cleaned_text=cleaned,
        cited_markers=stream.cited_markers,
        removed_count=stream.removed_count,
        has_background="[BG]" in cleaned,
        has_citation=bool(stream.cited_markers),
    )


__all__ = [
    "BARE_MARKER_RE",
    "CitationStreamFilter",
    "MARKER_TOKEN_RE",
    "MAX_MARKER_HOLD_CHARS",
    "finalize_answer",
    "normalize_bare_markers",
]
