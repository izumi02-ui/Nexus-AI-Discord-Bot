"""
Project Nexus

Attachment Parser

Downloads and decodes Discord attachments so the vision-capable AI provider
can actually *see* images, read PDFs, and read text documents. Without this
layer, attachments are only ever mentioned by URL in a text note and the
model is expected to work from the filename alone.

Supported inputs:
  - raster images (png/jpg/jpeg/gif/webp/bmp)  -> sent as inline image content
  - PDFs                                        -> text extracted, sent as text
  - plain-text documents                        -> sent as text
  - user profile pictures / avatars             -> fetched, sent as inline image

Every fetch is size-capped and bounded in count so a hostile or accidental
attachment storm cannot exhaust memory or tokens.
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

from utils.logger import logger

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

MAX_ATTACHMENTS = 4          # how many attachments we will process per message
MAX_IMAGE_BYTES = 8_000_000  # 8 MB per image before we skip it
MAX_PDF_BYTES = 15_000_000   # 15 MB per PDF
MAX_TEXT_BYTES = 200_000     # mirror the file-reader cap
MAX_PDF_PAGES = 50           # never parse a runaway document
PDF_TEXT_CHARS = 12_000     # truncate extracted PDF text
TEXT_CHARS = 12_000          # truncate extracted text
IMAGE_MEDIA_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}
TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl",
    ".xml", ".yaml", ".yml", ".ini", ".toml", ".cfg", ".log",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".kt", ".c", ".h",
    ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift",
    ".sh", ".bash", ".zsh", ".sql", ".html", ".css", ".scss", ".tex",
    ".srt", ".vtt",
}


@dataclass
class ParsedAttachment:
    """A single attachment, decoded into something the model can use."""

    filename: str
    kind: str                      # "image" | "pdf" | "text" | "skipped"
    content: str | None = None     # text content (pdf/text)
    image_data_url: str | None = None  # base64 data URL (image)
    note: str | None = None        # human-readable status
    truncated: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class AttachmentResult:
    """The full parse result for one message."""

    attachments: list[ParsedAttachment] = field(default_factory=list)
    images: list[str] = field(default_factory=list)   # data URLs
    texts: list[str] = field(default_factory=list)    # extracted text blocks
    notes: list[str] = field(default_factory=list)

    @property
    def has_images(self) -> bool:
        return bool(self.images)

    @property
    def has_text(self) -> bool:
        return bool(self.texts)

    @property
    def count(self) -> int:
        return len(self.attachments)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=30.0,
            follow_redirects=True,
            headers={"User-Agent": "Nexus-AI-Discord-Bot/1.0 (attachment reader)"},
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


async def _download(url: str, max_bytes: int) -> bytes | None:
    """Download a URL, capped at max_bytes. Returns None on failure."""
    try:
        async with _get_client().stream("GET", url) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    logger.info(
                        "Attachment exceeded size cap (%s bytes): %s",
                        max_bytes, url,
                    )
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except (httpx.HTTPError, OSError) as error:
        logger.warning("Attachment download failed for %s: %s", url, error)
        return None


# ---------------------------------------------------------------------------
# Decoders
# ---------------------------------------------------------------------------

def _decode_image(data: bytes, content_type: str | None, filename: str) -> ParsedAttachment:
    """Encode raw image bytes into a base64 data URL the model can see."""
    ext = IMAGE_MEDIA_TYPES.get(
        (content_type or "").split(";")[0].strip().lower(),
    )
    if ext is None:
        # Sniff from the filename suffix as a fallback.
        for suffix, e in {
            ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg",
            ".gif": "gif", ".webp": "webp", ".bmp": "bmp",
        }.items():
            if filename.lower().endswith(suffix):
                ext = e
                break

    if ext is None:
        return ParsedAttachment(
            filename=filename, kind="skipped",
            note="Unsupported image type; could not display it.",
        )

    data_url = f"data:image/{ext};base64,{base64.b64encode(data).decode('ascii')}"
    return ParsedAttachment(
        filename=filename,
        kind="image",
        image_data_url=data_url,
        note=f"{filename} ({len(data)} bytes)",
        meta={"media_type": f"image/{ext}", "size": len(data)},
    )


def _decode_pdf(data: bytes, filename: str) -> ParsedAttachment:
    """Extract text from PDF bytes using pypdf."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        total_pages = len(reader.pages)
        if total_pages > MAX_PDF_PAGES:
            logger.info(
                "PDF %s has %s pages; reading first %s",
                filename, total_pages, MAX_PDF_PAGES,
            )

        parts: list[str] = []
        truncated = False
        for index in range(min(total_pages, MAX_PDF_PAGES)):
            page_text = reader.pages[index].extract_text() or ""
            if page_text.strip():
                parts.append(f"--- page {index + 1} ---\n{page_text.strip()}")
            if sum(len(p) for p in parts) > PDF_TEXT_CHARS:
                truncated = True
                break

        text = "\n\n".join(parts)[:PDF_TEXT_CHARS]
        if not text.strip():
            return ParsedAttachment(
                filename=filename, kind="pdf",
                note=f"{filename}: no extractable text (may be scanned/image-only).",
                meta={"pages": total_pages},
            )

        return ParsedAttachment(
            filename=filename, kind="pdf", content=text,
            note=f"{filename} ({total_pages} page(s), {len(text)} chars)",
            truncated=truncated, meta={"pages": total_pages},
        )
    except Exception as error:  # noqa: BLE001 - never fail the whole parse on one doc
        logger.warning("PDF parse failed for %s: %s", filename, error)
        return ParsedAttachment(
            filename=filename, kind="pdf",
            note=f"{filename}: could not extract text from the PDF.",
        )


def _decode_text(data: bytes, filename: str) -> ParsedAttachment:
    """Decode text-file bytes (utf-8 with replacement)."""
    text = data.decode("utf-8", errors="replace")
    truncated = len(text) > TEXT_CHARS
    return ParsedAttachment(
        filename=filename, kind="text",
        content=text[:TEXT_CHARS],
        note=f"{filename} ({len(text)} chars)",
        truncated=truncated,
    )


def _classify(filename: str, content_type: str | None) -> str:
    ctype = (content_type or "").split(";")[0].strip().lower()
    suffix = os.path.splitext(filename or "")[1].lower()

    if ctype.startswith("image/") or suffix in {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    }:
        return "image"
    if ctype == "application/pdf" or suffix == ".pdf":
        return "pdf"
    if suffix in TEXT_SUFFIXES:
        return "text"
    return "skipped"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def parse_attachment(
    url: str,
    filename: str,
    content_type: str | None = None,
) -> ParsedAttachment:
    """Download and decode a single attachment."""
    kind = _classify(filename, content_type)

    if kind == "skipped":
        return ParsedAttachment(
            filename=filename or "attachment",
            kind="skipped",
            note=(
                f"{filename or 'attachment'}: unsupported file type. "
                "Nexus can read images, PDFs, and text files."
            ),
        )

    max_bytes = (
        MAX_IMAGE_BYTES if kind == "image"
        else MAX_PDF_BYTES if kind == "pdf"
        else MAX_TEXT_BYTES
    )

    data = await _download(url, max_bytes)

    if data is None:
        return ParsedAttachment(
            filename=filename or "attachment",
            kind=kind,
            note=f"{filename or 'attachment'}: download failed or too large.",
        )

    if kind == "image":
        return _decode_image(data, content_type, filename or "image")
    if kind == "pdf":
        return _decode_pdf(data, filename or "document.pdf")
    return _decode_text(data, filename or "document.txt")


async def parse_attachments(
    attachments: list[dict],
) -> AttachmentResult:
    """Parse up to MAX_ATTACHMENTS attachments from Discord attachment dicts.

    Each dict should have ``url``, ``filename`` and optionally ``content_type``.
    """
    result = AttachmentResult()

    for item in attachments[:MAX_ATTACHMENTS]:
        url = item.get("url")
        if not url:
            continue

        parsed = await parse_attachment(
            url,
            item.get("filename") or "attachment",
            item.get("content_type"),
        )

        result.attachments.append(parsed)

        if parsed.kind == "image" and parsed.image_data_url:
            result.images.append(parsed.image_data_url)
            result.notes.append(parsed.note)
        elif parsed.kind in {"pdf", "text"} and parsed.content:
            result.texts.append(parsed.content)
            result.notes.append(parsed.note)
        else:
            result.notes.append(parsed.note or parsed.filename)

    return result


async def fetch_profile_picture(
    avatar_url: str,
    filename: str = "profile picture",
) -> ParsedAttachment | None:
    """Fetch a user's avatar/profile picture and encode it for the model."""
    if not avatar_url:
        return None

    data = await _download(avatar_url, MAX_IMAGE_BYTES)
    if data is None:
        return None

    return _decode_image(data, None, filename)


def build_user_content(
    text: str,
    result: AttachmentResult,
):
    """Build the user-message content for a multimodal request.

    When images are attached, returns a list of OpenAI-style content parts
    (text first, then image_url blocks). When only documents were attached,
    returns a plain string combining the message and the extracted text. When
    nothing was attached, returns the original text string.
    """
    if not result.has_images and not result.has_text:
        return text

    if result.has_images:
        parts: list[dict] = [{"type": "text", "text": text}]

        if result.has_text:
            doc_block = "\n\n---\n\n".join(result.texts)
            parts.append({
                "type": "text",
                "text": f"Extracted text from the attached documents:\n\n{doc_block}",
            })

        for data_url in result.images:
            parts.append({"type": "image_url", "image_url": {"url": data_url}})

        return parts

    # Documents only (no images): a plain string works on every provider.
    doc_block = "\n\n---\n\n".join(result.texts)
    return f"{text}\n\nExtracted text from the attached documents:\n\n{doc_block}"


def build_attachment_context(result: AttachmentResult) -> str:
    """Build a text context note describing what was attached."""
    if result.count == 0:
        return ""

    lines = [f"The user attached {result.count} file(s)."]

    for note in result.notes:
        lines.append(f"- {note}")

    if result.has_text:
        lines.append(
            "Text extracted from the documents is provided below; use it "
            "to answer questions about the files."
        )
    if result.has_images:
        lines.append(
            "The images are included in the message; look at them directly "
            "to answer questions about what they show."
        )

    return "\n".join(lines)
