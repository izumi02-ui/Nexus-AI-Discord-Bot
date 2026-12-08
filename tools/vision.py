"""
Project Nexus

Vision Tool (not implemented - by design)

Image understanding is NOT a tool: it lives in the conversation path, where
the user's actual attached images are delivered as image data to providers
with the ``vision`` capability (see ai/images.py and ai/engine.py). A
standalone "vision" tool would have to invent a second way to reference an
image that is already in front of the model - the previous version of this
file did exactly that and only ever produced fake captions.

This stub stays registered so health reporting keeps showing the tool as
unavailable instead of someone re-adding the fake one.
"""

from typing import List

from tools.base import BaseTool


class VisionTool(BaseTool):

    keywords = ("image", "picture", "photo", "what is in this")

    implemented = False
    searchable = False

    @property
    def name(self) -> str:
        return "vision"

    @property
    def description(self) -> str:
        return (
            "Image understanding runs in the conversation pipeline "
            "(provider capabilities.vision), not as a tool"
        )

    async def execute(self, query: str) -> List:
        raise NotImplementedError(
            "Image understanding is handled in the conversation path: "
            "attached images are sent to providers that support "
            "capabilities.vision. This tool is a stub on purpose."
        )


vision = VisionTool()
