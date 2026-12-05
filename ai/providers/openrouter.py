"""
Project Nexus

OpenRouter Provider with automatic model fallbacks.
"""

from typing import Dict, List

from openai import AsyncOpenAI

from ai.provider_capabilities import ProviderCapabilities
from ai.providers.base import BaseProvider

from utils.logger import logger
from utils.settings import settings


class OpenRouterProvider(BaseProvider):
    @staticmethod
    def _web_search_options() -> dict:
        """Build the current OpenRouter server-tool request options."""
        requested = max(
            1,
            min(25, int(getattr(settings, "openrouter_search_results", 5))),
        )

        if requested <= 3:
            context_size = "low"
        elif requested >= 7:
            context_size = "high"
        else:
            context_size = "medium"

        return {
            "tools": [
                {
                    "type": "openrouter:web_search",
                    "parameters": {
                        "max_results": requested,
                        "max_total_results": requested,
                        "max_uses": 1,
                        "search_context_size": context_size,
                    },
                }
            ]
        }

    @property
    def name(self) -> str:
        return "OpenRouter"

    @property
    def model(self) -> str:
        return self.models[0]

    @property
    def capabilities(self):
        return ProviderCapabilities(
            vision=True,
            files=True,
            function_calling=True,
            reasoning=True,
            streaming=True,
            # OpenRouter's hosted server tool grounds supported model routes.
            web_search=bool(getattr(settings, "openrouter_web_search", False)),
        )

    @property
    def available(self) -> bool:
        return bool(settings.openrouter_api_key)

    def __init__(self):
        if not self.available:
            raise RuntimeError(
                "OPENROUTER_API_KEY is missing."
            )

        self.models = [
            model.strip()
            for model in settings.openrouter_models
            if model.strip()
        ]

        if not self.models:
            raise RuntimeError(
                "No OpenRouter models are configured."
            )

        logger.info(
            "Initializing OpenRouter with model chain: %s",
            " -> ".join(self.models),
        )

        self.client = AsyncOpenAI(
            api_key=settings.openrouter_api_key,
            base_url="https://openrouter.ai/api/v1",
            timeout=60.0,
            max_retries=1,
        )

        logger.info("OpenRouter ready.")

    #: Model-id fragments that indicate a model supports image (vision) input.
    #: Used to pick a vision-capable model from the chain when the request
    #: carries inline images. Keep this list current with OpenRouter's catalog.
    VISION_MODEL_FRAGMENTS = (
        "gemma-4", "gemma-3-nano", "gemma-3n",
        "nemotron-3.5-super-vl", "nemotron-3-nano-omni",
        "qwen3.8", "qwen2.5-vl", "qwen-vl",
        "dots-3", "inkling", "lyria-3",
        "vl", "omni", "vision",
    )

    def _vision_capable_models(self) -> list[str]:
        """Return the configured models that are known to accept image input."""
        capable = []
        for model in self.models:
            lowered = model.lower()
            if lowered == "openrouter/free":
                # The auto-router selects a free model matching the request's
                # needs, including image understanding when images are present.
                capable.append(model)
            elif any(frag in lowered for frag in self.VISION_MODEL_FRAGMENTS):
                capable.append(model)
        return capable

    def _select_model(self, capability: str | None) -> tuple[str, list[str]]:
        """Pick the primary model and fallback chain for a request.

        When a vision capability is requested and the first model cannot see
        images, choose the first vision-capable model from the chain instead -
        otherwise the multimodal content blocks would be sent to a text-only
        model and silently dropped.
        """
        if capability == "vision":
            vision_models = self._vision_capable_models()
            if vision_models:
                primary = vision_models[0]
                # Keep the remaining chain as fallbacks (vision models first,
                # then the rest of the configured models).
                rest = [m for m in self.models if m != primary]
                fallbacks = vision_models[1:] + [
                    m for m in rest if m not in vision_models
                ]
                return primary, fallbacks

        return self.models[0], self.models[1:]

    async def ask(
        self,
        user_id: int,
        conversation: List[Dict],
        *,
        grounded: bool | None = None,
        capability: str | None = None,
    ) -> str:
        primary_model, fallback_models = self._select_model(capability)

        extra_body = {}

        if fallback_models:
            extra_body["models"] = fallback_models

        # Provider-native search is exposed through WebSearchTool and is run
        # only for routes that need fresh evidence.  Do not charge for a
        # second search again while composing the final answer.
        if grounded is None:
            grounded = False

        if grounded:
            # Current OpenRouter server-tool protocol.  The older `web`
            # plugin still works on some routes but is deprecated.
            extra_body.update(self._web_search_options())

        request_options = {
            "model": primary_model,
            "messages": conversation,
        }

        if extra_body:
            request_options["extra_body"] = extra_body

        logger.info(
            "OpenRouter request for user %s. Chain: %s",
            user_id,
            " -> ".join(self.models),
        )

        try:
            response = await self.client.chat.completions.create(
                **request_options
            )
        except Exception as error:
            logger.exception(
                "Every configured OpenRouter model failed."
            )
            raise RuntimeError(
                "All OpenRouter models are currently unavailable "
                "or rate-limited."
            ) from error

        if not response.choices:
            raise RuntimeError(
                "OpenRouter returned no response choices."
            )

        message = response.choices[0].message
        content = message.content

        if not content or not content.strip():
            raise RuntimeError(
                "OpenRouter returned an empty response."
            )

        selected_model = getattr(
            response,
            "model",
            primary_model,
        )

        logger.info(
            "OpenRouter replied to user %s using %s",
            user_id,
            selected_model,
        )

        return content.strip()

    async def use_tool(
        self,
        tool: str,
        query: str,
    ):
        """
        Provider-side tools.

        "web_search" is implemented through OpenRouter's hosted server tool,
        so supported routes can answer current questions with real citations.
        """
        if tool != "web_search":
            raise NotImplementedError(
                f"{tool} is not implemented for OpenRouter."
            )

        extra_body = self._web_search_options()

        if len(self.models) > 1:
            extra_body["models"] = self.models[1:]

        response = await self.client.chat.completions.create(
            model=self.models[0],
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a search assistant. Answer the query using "
                        "live web results. Include the URLs you used, one per "
                        "line, prefixed with 'SOURCE:'. Do not speculate."
                    ),
                },
                {"role": "user", "content": query},
            ],
            extra_body=extra_body,
        )

        if not response.choices:
            raise RuntimeError("OpenRouter web search returned no choices.")

        message = response.choices[0].message
        content = (message.content or "").strip()

        # OpenRouter returns web citations as annotations.  Append their real
        # URLs to the evidence so the verifier can distinguish them from links
        # invented by the answering model.
        sources = []

        for annotation in (getattr(message, "annotations", None) or []):
            if hasattr(annotation, "model_dump"):
                annotation = annotation.model_dump()

            if not isinstance(annotation, dict):
                continue

            citation = annotation.get("url_citation") or annotation
            url = citation.get("url") if isinstance(citation, dict) else None

            if url and url not in sources:
                sources.append(url)

        if sources:
            content += "\n\n" + "\n".join(f"SOURCE: {url}" for url in sources)

        return content.strip()

    # =====================================
    # Model chain maintenance (self-healing)
    # =====================================

    def set_models(self, models: List[str]) -> List[str]:
        """Replace the runtime model chain (used by the model catalog refresh)."""
        cleaned = [model.strip() for model in models if model and model.strip()]

        if not cleaned:
            raise RuntimeError("Refusing to configure zero OpenRouter models.")

        previous = list(self.models)

        self.models = cleaned

        logger.info(
            "OpenRouter model chain updated: %s (was %s)",
            " -> ".join(cleaned),
            " -> ".join(previous),
        )

        return previous
