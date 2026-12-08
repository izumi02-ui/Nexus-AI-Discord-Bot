"""
Project Nexus

Gemini Provider
"""

import asyncio

from typing import Dict, List

from google import genai
from google.genai import types

from ai.provider_capabilities import ProviderCapabilities
from ai.providers.base import BaseProvider

from utils.logger import logger
from utils.settings import settings


class GeminiProvider(BaseProvider):

    @property
    def name(self) -> str:
        return "Gemini"

    @property
    def model(self) -> str:
        return settings.gemini_model

    @property
    def capabilities(self):

        return ProviderCapabilities(

            web_search=True,

            vision=True,

            files=True,

            function_calling=True,

            streaming=True,

            reasoning=True,

        )

    @property
    def available(self) -> bool:

        return bool(
            settings.gemini_api_key
        )

    def __init__(self):

        if not self.available:

            raise RuntimeError(
                "Gemini API key missing."
            )

        logger.info(
            "Initializing Gemini Provider..."
        )

        self.client = genai.Client(
            api_key=settings.gemini_api_key
        )

        logger.info(
            "Gemini Provider Ready."
        )

    async def ask(
        self,
        user_id: int,
        conversation: List[Dict],
    ) -> str:

        if any(isinstance(message.get("content"), list) for message in conversation):
            system, contents = self._build_contents(conversation)

            config = (
                types.GenerateContentConfig(system_instruction=system)
                if system
                else None
            )

            response = await asyncio.to_thread(
                self.client.models.generate_content,
                model=self.model,
                contents=contents,
                config=config,
            )
        else:
            prompt = self._build_prompt(
                conversation
            )

            response = await asyncio.to_thread(
                self.client.models.generate_content,
                model=self.model,
                contents=prompt,
            )

        logger.info(
            f"{self.name} replied to {user_id}"
        )

        if not response.text:
            return "I couldn't generate a response."

        return response.text.strip()

    async def use_tool(
        self,
        tool: str,
        query: str,
    ):

        if tool == "web_search":

            response = await asyncio.to_thread(
                self.client.models.generate_content,
                model=self.model,
                contents=query,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())]
                ),
            )

            return response.text

        raise NotImplementedError(
            f"{tool} is not implemented for Gemini."
        )

    def _build_prompt(
        self,
        conversation: List[Dict],
    ) -> str:

        return "\n\n".join(

            f"{message['role'].upper()}:\n{message['content']}"

            for message in conversation

        )

    def _build_contents(
        self,
        conversation: List[Dict],
    ):
        """
        Multimodal request: (system instruction, typed contents).

        Text parts become Part.from_text, image parts (OpenAI-style
        ``image_url`` data URIs) become inline bytes. System turns are lifted
        into the system instruction, which is how Gemini expects them.
        """
        from ai.images import parse_data_uri
        from ai.message import text_of

        system_parts = []
        contents = []

        for message in conversation:
            role = message.get("role")
            content = message.get("content")

            if role == "system":
                system_parts.append(text_of(content))

                continue

            parts = []

            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue

                    if part.get("type") == "text":
                        parts.append(
                            types.Part.from_text(text=part.get("text") or "")
                        )

                    elif part.get("type") == "image_url":
                        uri = (part.get("image_url") or {}).get("url") or ""
                        parsed = parse_data_uri(uri)

                        if parsed is not None:
                            mime, data = parsed

                            parts.append(
                                types.Part.from_bytes(
                                    data=data,
                                    mime_type=mime,
                                )
                            )
            else:
                parts.append(types.Part.from_text(text=content or ""))

            if not parts:
                parts.append(types.Part.from_text(text=""))

            contents.append(
                types.Content(
                    role="model" if role == "assistant" else "user",
                    parts=parts,
                )
            )

        system = "\n\n".join(part for part in system_parts if part) or None

        return system, contents
