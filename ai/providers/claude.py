"""
Project Nexus

Claude Provider
"""

from typing import Dict, List

from anthropic import AsyncAnthropic

from ai.message import text_of
from ai.provider_capabilities import ProviderCapabilities
from ai.providers.base import BaseProvider

from utils.logger import logger
from utils.settings import settings


def content_blocks(content):
    """
    Turn one message content into Anthropic content blocks.

    Plain strings pass through untouched. Multimodal parts (the OpenAI-style
    shape used across Nexus) become text blocks and base64 image blocks;
    image sources that are not self-contained data URIs are dropped - a block
    the API cannot read is worse than none, because the model would answer as
    if it had seen something.
    """
    if not isinstance(content, list):
        return content

    from ai.images import parse_data_uri

    blocks = []

    for part in content:
        if not isinstance(part, dict):
            continue

        if part.get("type") == "text":
            text = part.get("text") or ""

            if text:
                blocks.append({"type": "text", "text": text})

        elif part.get("type") == "image_url":
            uri = (part.get("image_url") or {}).get("url") or ""
            parsed = parse_data_uri(uri)

            if parsed is not None:
                import base64

                mime, data = parsed

                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime,
                            "data": base64.b64encode(data).decode("ascii"),
                        },
                    }
                )

    return blocks or ""


class ClaudeProvider(BaseProvider):

    @property
    def name(self) -> str:
        return "Claude"

    @property
    def model(self) -> str:
        return settings.claude_model

    @property
    def capabilities(self):

        return ProviderCapabilities(

            vision=True,

            files=True,

            function_calling=True,

            reasoning=True,

            streaming=True,

        )

    @property
    def available(self) -> bool:

        return bool(
            settings.claude_api_key
        )

    def __init__(self):

        if not self.available:

            raise RuntimeError(
                "Claude API key missing."
            )

        logger.info(
            "Initializing Claude..."
        )

        self.client = AsyncAnthropic(
            api_key=settings.claude_api_key
        )

        logger.info(
            "Claude Ready."
        )

    async def ask(
        self,
        user_id: int,
        conversation: List[Dict],
    ) -> str:

        system = ""

        messages = []

        for message in conversation:

            if message["role"] == "system":

                system += text_of(message["content"]) + "\n"

            else:

                messages.append({

                    "role": message["role"],

                    "content": content_blocks(message["content"]),

                })

        response = await self.client.messages.create(

            model=self.model,

            max_tokens=4096,

            system=system.strip(),

            messages=messages,

        )

        logger.info(
            f"{self.name} replied to {user_id}"
        )

        return response.content[0].text.strip()

    async def use_tool(
        self,
        tool: str,
        query: str,
    ):

        raise NotImplementedError(
            f"{tool} is not implemented for Claude."
        )
