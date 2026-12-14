"""Shared types for format readers: metadata, text preview blocks and pagination."""

import re
from dataclasses import dataclass, field

MAX_MEMBER_BYTES = 40 * 1024 * 1024
MAX_DOCUMENT_BYTES = 12 * 1024 * 1024
MAX_PREVIEW_ASSETS = 40
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")


class FormatError(Exception):
    """Raised when a file cannot be parsed."""


@dataclass
class BookMetadata:
    title: str | None = None
    subtitle: str | None = None
    authors: list[str] = field(default_factory=list)
    description: str | None = None
    publisher: str | None = None
    language: str | None = None
    published: str | None = None
    isbn: str | None = None
    series_name: str | None = None
    series_index: float | None = None
    tags: list[str] = field(default_factory=list)
    page_count: int | None = None
    contributors: dict[str, list[str]] = field(default_factory=dict)
    cover: bytes | None = None


@dataclass
class TextDocument:
    """Paginated text preview with safe image and embedded-font assets."""

    pages: list[list[dict]]
    assets: list[bytes]
    fonts: list[dict] = field(default_factory=list)


class Paginator:
    """Split flowing blocks into book-like pages of roughly ``page_chars`` characters.

    Every document (chapter) starts on a new page; long paragraphs continue on
    the next page with ``cont`` set so the viewer can skip the first-line indent.
    """

    IMAGE_WEIGHT = 0.7
    HEADING_EXTRA = 160

    def __init__(self, max_pages: int, page_chars: int) -> None:
        self.max_pages = max_pages
        self.page_chars = max(400, page_chars)
        self.pages: list[list[dict]] = []
        self._current: list[dict] = []
        self._used = 0
        self._break_pending = False

    @property
    def full(self) -> bool:
        return len(self.pages) >= self.max_pages

    def _flush(self) -> None:
        if self._current and not self.full:
            self.pages.append(self._current)
        self._current = []
        self._used = 0

    def add_document(self, blocks: list[dict]) -> None:
        if not blocks or self.full:
            return
        had_content = bool(self.pages or self._current)
        self._flush()
        if had_content:
            self._break_pending = True
        for block in blocks:
            if self.full:
                return
            self._add(block)

    def _add(self, block: dict) -> None:
        if block["type"] == "break":
            self._flush()
            self._break_pending = True
            return
        if self._break_pending:
            block = {**block, "break_before": True}
            self._break_pending = False
        if block["type"] in ("img", "hr"):
            weight = int(self.page_chars * self.IMAGE_WEIGHT) if block["type"] == "img" else 60
            if self._used and self._used + weight > self.page_chars:
                self._flush()
            self._current.append(block)
            self._used += weight
            return

        extra = self.HEADING_EXTRA if block["type"] == "h" else 0
        while block and not self.full:
            length = sum(len(run["t"]) for run in block["runs"]) + extra
            remaining = self.page_chars - self._used
            if length <= remaining:
                self._current.append(block)
                self._used += length
                return
            if block["type"] == "h" or remaining < 200:
                if not self._current:
                    self._current.append(block)
                    self._used += length
                    return
                self._flush()
                continue
            head, tail = _split_block(block, remaining, force=not self._current)
            if head is None:
                self._flush()
                continue
            self._current.append(head)
            self._flush()
            block = tail

    def finish(self) -> list[list[dict]]:
        self._flush()
        return self.pages[: self.max_pages]


def _split_block(block: dict, limit: int, force: bool) -> tuple[dict | None, dict | None]:
    """Split a text block at a sentence (or word) boundary before ``limit`` chars."""
    text = "".join(run["t"] for run in block["runs"])
    window = text[:limit]
    cut = max(window.rfind(marker) for marker in (". ", "? ", "! ", "» ", "。", "… "))
    if cut < limit * 0.5:
        cut = window.rfind(" ")
    if cut > 0:
        cut += 1
    elif force:
        cut = limit
    else:
        return None, block
    head_runs: list[dict] = []
    tail_runs: list[dict] = []
    position = 0
    for run in block["runs"]:
        start, end = position, position + len(run["t"])
        if end <= cut:
            head_runs.append(run)
        elif start >= cut:
            tail_runs.append(run)
        else:
            head_runs.append({**run, "t": run["t"][: cut - start]})
            tail_runs.append({**run, "t": run["t"][cut - start :]})
        position = end
    head_runs[-1] = {**head_runs[-1], "t": head_runs[-1]["t"].rstrip()}
    if tail_runs:
        tail_runs[0] = {**tail_runs[0], "t": tail_runs[0]["t"].lstrip()}
    head = {**block, "runs": [run for run in head_runs if run["t"]]}
    tail = {**block, "runs": [run for run in tail_runs if run["t"]], "cont": True}
    tail.pop("break_before", None)
    return head, tail if tail["runs"] else None


def text_blocks_from_plain(text: str) -> list[dict]:
    """Turn plain text into paragraph blocks (blank lines separate paragraphs)."""
    chunks = re.split(r"\n\s*\n", text.replace("\r\n", "\n"))
    if len(chunks) == 1:
        chunks = text.splitlines()
    blocks = []
    for chunk in chunks:
        line = re.sub(r"\s+", " ", chunk).strip()
        if line:
            blocks.append({"type": "p", "runs": [{"t": line}]})
    return blocks
