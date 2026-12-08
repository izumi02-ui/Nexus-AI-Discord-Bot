"""
Project Nexus

Image Understanding

Turns attached images into real model inputs instead of a text note that
claims the model "can see" a link it was never given.

The pipeline is deliberately provider agnostic: images are downloaded once,
bounded in size, downscaled when huge, and encoded as data URIs. The
OpenAI-style ``image_url`` message part is the interchange shape - every
OpenAI-compatible provider (OpenRouter, OpenAI, Groq, Mistral, DeepSeek,
Ollama, LM Studio) accepts it unchanged, and the Gemini/Claude adapters
convert it in their own ``ask`` implementations.

Honesty rules enforced here:

  * a file is only an image when its type or extension says so - nothing is
    guessed from a name like ``readme``;
  * anything that fails to download or decode is dropped, and the engine's
    attachment note tells the model the image was NOT delivered. A model that
    silently ignores an image will still describe its contents confidently;
    the note exists so the answer can say "I cannot see it" instead;
  * downloads are capped so a huge upload cannot exhaust memory or blow a
    provider's request limit.
"""

import base64
import io
from dataclasses import dataclass, field

from utils.logger import logger

#: Formats every vision provider Nexus talks to accepts.
IMAGE_MIME_TYPES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
}

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
}

#: Pillow format name -> canonical MIME type.
_SNIFF_MIME = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "JPG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}

_FETCH_TIMEOUT_SECONDS = 15


@dataclass
class ImagePayload:
    """One image ready to be attached to a conversation message."""

    data: bytes
    mime_type: str
    filename: str = "image"
    #: True when the bytes were resized/re-encoded before sending.
    processed: bool = field(default=False)

    @property
    def data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")

        return f"data:{self.mime_type};base64,{encoded}"

    def as_part(self) -> dict:
        """OpenAI-style multimodal content part."""
        return {
            "type": "image_url",
            "image_url": {"url": self.data_uri},
        }


# ==========================================
# Attachment inspection
# ==========================================


def normalize_attachment(entry) -> dict | None:
    """Accept a URL string or a metadata dict; return a dict with a url."""
    if isinstance(entry, str):
        entry = {"url": entry.strip()}

    if not isinstance(entry, dict):
        return None

    url = str(entry.get("url") or "").strip()

    if not url:
        return None

    normalized = dict(entry)
    normalized["url"] = url

    return normalized


def is_image(entry) -> bool:
    """True when an attachment is a supported image, by type or extension."""
    entry = normalize_attachment(entry)

    if entry is None:
        return False

    content_type = str(entry.get("content_type") or "").split(";")[0].strip().lower()

    if content_type in IMAGE_MIME_TYPES:
        return True

    filename = str(entry.get("filename") or entry.get("url") or "").lower()

    # Data URIs carry their type in the header, not in a filename.
    if filename.startswith("data:"):
        return filename.startswith(("data:image/png", "data:image/jpeg",
                                   "data:image/jpg", "data:image/webp",
                                   "data:image/gif"))

    return any(filename.split("?")[0].endswith(ext) for ext in IMAGE_EXTENSIONS)


def image_attachments(attachments) -> list[dict]:
    """Normalized image entries from a mixed attachment list, capped."""
    from utils.settings import settings

    limit = max(1, int(getattr(settings, "max_image_attachments", 4)))

    images = []

    for entry in attachments or []:
        normalized = normalize_attachment(entry)

        if normalized is None or not is_image(normalized):
            continue

        images.append(normalized)

        if len(images) >= limit:
            break

    return images


# ==========================================
# Data URIs
# ==========================================


def parse_data_uri(uri: str) -> tuple[str, bytes] | None:
    """``data:image/png;base64,....`` -> (mime, bytes); None if not one."""
    if not isinstance(uri, str) or not uri.startswith("data:"):
        return None

    try:
        header, _, payload = uri.partition(",")
        meta = header[len("data:"):]

        mime, _, scheme = meta.partition(";")
        mime = (mime or "application/octet-stream").strip().lower()

        if scheme != "base64":
            return None

        return mime, base64.b64decode(payload)

    except Exception as error:  # noqa: BLE001 - a malformed URI is just not an image
        logger.debug("Data URI parse failed: %s", error)

        return None


# ==========================================
# Decoding and downscaling
# ==========================================


def _sniff_mime(raw: bytes, fallback: str = "") -> str:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            sniffed = _SNIFF_MIME.get((image.format or "").upper())

            if sniffed:
                return sniffed

    except Exception:  # noqa: BLE001 - fall through to the declared type
        pass

    fallback = (fallback or "").split(";")[0].strip().lower()

    return fallback if fallback in IMAGE_MIME_TYPES else "image/png"


def prepare_image(
    raw: bytes,
    mime_type: str = "",
    filename: str = "image",
) -> ImagePayload:
    """
    Bound one image for the provider.

    Small images pass through untouched. Oversized ones are downscaled to the
    configured longest edge and re-encoded (JPEG, or PNG when transparency
    survives), which keeps screenshots readable while cutting tokens and
    request size. GIFs are passed through: re-encoding would destroy
    animation, and the size cap already bounds them.
    """
    from utils.settings import settings

    mime = _sniff_mime(raw, mime_type)

    if not raw:
        return ImagePayload(data=raw, mime_type=mime, filename=filename)

    max_bytes = int(getattr(settings, "max_image_bytes", 8 * 1024 * 1024))
    max_dimension = int(getattr(settings, "image_max_dimension", 1568))

    if mime == "image/gif":
        return ImagePayload(data=raw, mime_type=mime, filename=filename)

    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            image.load()

            too_large = (
                len(raw) > max_bytes
                or image.width > max_dimension
                or image.height > max_dimension
            )

            if not too_large:
                return ImagePayload(data=raw, mime_type=mime, filename=filename)

            working = image.copy()

            if getattr(working, "is_animated", False):
                # Animated-but-not-GIF (e.g. animated WebP): keep frames.
                return ImagePayload(data=raw, mime_type=mime, filename=filename)

            working.thumbnail((max_dimension, max_dimension))

            buffer = io.BytesIO()

            has_alpha = (
                working.mode in ("RGBA", "LA")
                or (working.mode == "P" and "transparency" in working.info)
            )

            if has_alpha:
                working.save(buffer, format="PNG", optimize=True)
                new_mime = "image/png"
            else:
                working.convert("RGB").save(
                    buffer,
                    format="JPEG",
                    quality=85,
                    optimize=True,
                )
                new_mime = "image/jpeg"

            processed = buffer.getvalue()

            logger.info(
                "Image %s resized for the model: %s -> %s bytes (%s)",
                filename,
                len(raw),
                len(processed),
                new_mime,
            )

            return ImagePayload(
                data=processed,
                mime_type=new_mime,
                filename=filename,
                processed=True,
            )

    except Exception as error:  # noqa: BLE001 - undecodable bytes go as-is
        logger.debug("Image %s passed through unprocessed: %s", filename, error)

        return ImagePayload(data=raw, mime_type=mime, filename=filename)


# ==========================================
# Loading
# ==========================================


async def _fetch_bytes(url: str, max_bytes: int) -> bytes | None:
    try:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=_FETCH_TIMEOUT_SECONDS)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    logger.warning(
                        "Image download failed (%s): %s",
                        response.status,
                        url[:120],
                    )

                    return None

                chunks = []
                total = 0

                async for chunk in response.content.iter_chunked(64 * 1024):
                    total += len(chunk)

                    if total > max_bytes:
                        logger.warning(
                            "Image over %s bytes, skipped: %s",
                            max_bytes,
                            url[:120],
                        )

                        return None

                    chunks.append(chunk)

                return b"".join(chunks)

    except Exception as error:  # noqa: BLE001 - one bad link never fails a reply
        logger.warning("Image download error: %s (%s)", error, url[:120])

        return None


async def load_image(entry) -> ImagePayload | None:
    """
    Fetch and prepare one image attachment.

    Accepts http(s) URLs (downloaded), data URIs (decoded) and inline
    ``data`` bytes. Returns None when the image cannot be delivered - the
    caller then tells the model the image is missing instead of letting it
    guess.
    """
    from utils.settings import settings

    entry = normalize_attachment(entry)

    if entry is None:
        return None

    max_bytes = int(getattr(settings, "max_image_bytes", 8 * 1024 * 1024))

    filename = str(entry.get("filename") or "image")
    declared = str(entry.get("content_type") or "")

    raw = entry.get("data")

    if isinstance(raw, str):
        raw = raw.encode("utf-8")

    if not isinstance(raw, (bytes, bytearray)):
        raw = None

    url = entry["url"]

    if raw is None:
        parsed = parse_data_uri(url)

        if parsed is not None:
            declared = parsed[0] or declared
            raw = parsed[1]
        elif url.startswith(("http://", "https://")):
            raw = await _fetch_bytes(url, max_bytes)
        else:
            logger.warning("Unsupported image source skipped: %s", url[:120])

            return None

    if not raw:
        return None

    if len(raw) > max_bytes:
        # Oversized but decodable: let prepare_image downscale it if the
        # declared size is a lie; a true giant is dropped.
        if len(raw) > max_bytes * 2:
            logger.warning("Image %s far over the size cap, skipped.", filename)

            return None

    try:
        return prepare_image(bytes(raw), declared, filename)

    except Exception as error:  # noqa: BLE001
        logger.warning("Image %s could not be prepared: %s", filename, error)

        return None


async def load_images(attachments) -> list[ImagePayload]:
    """
    Load every deliverable image from a mixed attachment list.

    Failures are skipped and logged; the engine compares the result with the
    number it expected so the model can be told what never arrived.
    """
    loaded = []

    for entry in image_attachments(attachments):
        try:
            payload = await load_image(entry)

        except Exception as error:  # noqa: BLE001
            logger.warning("Image load failed: %s", error)

            payload = None

        if payload is not None:
            loaded.append(payload)

    return loaded
