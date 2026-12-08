"""
Project Nexus

Conversation Message Helpers

A message's content is either plain text or, when the user attached images,
a list of content parts (OpenAI multimodal shape: text plus image_url). The
helpers here keep every other module from having to care which one it is.
"""

from typing import List


def system(content: str) -> dict:

    return {
        "role": "system",
        "content": content
    }


def user(content: str, images: List | None = None) -> dict:
    """
    A user turn. ``images`` are ImagePayload-like objects exposing as_part().
    """
    if not images:
        return {
            "role": "user",
            "content": content
        }

    parts = [{"type": "text", "text": content}]

    parts += [
        image.as_part() if hasattr(image, "as_part") else image
        for image in images
    ]

    return {
        "role": "user",
        "content": parts
    }


def assistant(content: str) -> dict:

    return {
        "role": "assistant",
        "content": content
    }


# ==========================================
# Content introspection
# ==========================================


def text_of(content) -> str:
    """Text of a message content, whether plain or a list of parts."""
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )

    return str(content or "")


def has_images(content) -> bool:
    """True when a message content carries image parts."""
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for part in content
    )


def conversation_has_images(conversation: List) -> bool:
    return any(
        has_images(message.get("content"))
        for message in conversation
        if isinstance(message, dict)
    )


def strip_images(conversation: List) -> list:
    """
    Copy a conversation with every image removed.

    Used when a vision request fails: the model must be told the image is
    missing rather than shown a request it cannot fulfil, so the removed
    parts leave an explicit marker instead of vanishing silently.
    """
    stripped = []

    for message in conversation:
        if not isinstance(message, dict):
            stripped.append(message)

            continue

        content = message.get("content")

        if not has_images(content):
            stripped.append(dict(message))

            continue

        copy = dict(message)
        text = text_of(content)

        copy["content"] = (
            f"{text}\n[image: the image data could not be delivered]"
            if text
            else "[image: the image data could not be delivered]"
        )

        stripped.append(copy)

    return stripped
