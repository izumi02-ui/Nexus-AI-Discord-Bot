"""
Image understanding: attachments become real image parts on the user's
message, delivered only to providers that can see - and when delivery is
impossible the model is told the image is missing instead of guessing.
"""

import asyncio
import io

import pytest


# ==========================================
# Helpers and payloads
# ==========================================


def png_bytes(width=32, height=32, color=(200, 40, 40, 255)):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buffer, format="PNG")

    return buffer.getvalue()


def data_uri(raw: bytes, mime: str = "image/png") -> str:
    import base64

    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def payload(raw: bytes, mime: str = "image/png", name: str = "shot.png"):
    from ai.images import ImagePayload

    return ImagePayload(data=raw, mime_type=mime, filename=name)


# ==========================================
# ai.images: inspection
# ==========================================


def test_is_image_detects_by_type_and_extension():
    from ai.images import is_image

    assert is_image({"url": "https://x/1", "content_type": "image/png"})
    assert is_image({"url": "https://x/2", "content_type": "image/jpeg; charset=binary"})
    assert is_image({"url": "https://x/photo.JPEG?ex=abc", "content_type": None})
    assert is_image("https://cdn.example/pic.webp")
    assert is_image({"url": data_uri(png_bytes())})

    assert not is_image({"url": "https://x/doc.pdf", "content_type": "application/pdf"})
    assert not is_image("https://example.com/readme")
    assert not is_image({"url": "https://x/vector.svg", "content_type": "image/svg+xml"})
    assert not is_image(None)


def test_image_attachments_filters_and_caps(monkeypatch):
    from ai.images import image_attachments
    from utils.settings import settings

    monkeypatch.setattr(settings, "max_image_attachments", 2)

    mixed = [
        "https://example.com/notes.txt",
        {"url": "https://cdn.example/a.png", "content_type": "image/png"},
        {"url": "https://cdn.example/b.jpg", "filename": "b.jpg"},
        {"url": "https://cdn.example/c.webp", "filename": "c.webp"},
        {"url": "https://cdn.example/d.png", "filename": "d.png"},
    ]

    picked = image_attachments(mixed)

    assert [entry["url"] for entry in picked] == [
        "https://cdn.example/a.png",
        "https://cdn.example/b.jpg",
    ]


def test_parse_data_uri_roundtrip_and_rejects():
    from ai.images import parse_data_uri

    raw = b"\x89PNG fake image bytes"
    mime, data = parse_data_uri(data_uri(raw, "image/png"))

    assert mime == "image/png"
    assert data == raw

    assert parse_data_uri("https://example.com/a.png") is None
    assert parse_data_uri("data:image/png,not-base64") is None
    assert parse_data_uri("data:image/png;base64,!!!not base64!!!") is None


# ==========================================
# ai.images: preparation
# ==========================================


def test_prepare_image_passes_small_images_through():
    from ai.images import prepare_image

    raw = png_bytes(32, 32)
    prepared = prepare_image(raw, "image/png", "small.png")

    assert prepared.data == raw
    assert prepared.mime_type == "image/png"
    assert prepared.processed is False


def test_prepare_image_downscales_large_images(monkeypatch):
    from PIL import Image

    from ai.images import prepare_image
    from utils.settings import settings

    monkeypatch.setattr(settings, "image_max_dimension", 256)

    raw = png_bytes(1200, 800)
    prepared = prepare_image(raw, "image/png", "huge.png")

    assert prepared.processed is True
    assert len(prepared.data) < len(raw)

    with Image.open(io.BytesIO(prepared.data)) as image:
        assert max(image.size) <= 256


def test_prepare_image_keeps_animated_gif_as_is():
    from ai.images import prepare_image

    gif = b"GIF89a" + b"\x00" * 32
    prepared = prepare_image(gif, "image/gif", "anim.gif")

    assert prepared.data == gif
    assert prepared.mime_type == "image/gif"


def test_load_image_from_data_uri_without_network():
    from ai.images import load_image

    raw = png_bytes(16, 16)
    entry = {"url": data_uri(raw), "filename": "inline.png"}

    prepared = asyncio.run(load_image(entry))

    assert prepared is not None
    assert prepared.data == raw
    assert prepared.mime_type == "image/png"


def test_load_images_skips_undeliverable_entries():
    from ai.images import load_images

    entries = [
        {"url": "file:///etc/passwd", "filename": "passwd.png"},
        {"url": data_uri(png_bytes(8, 8)), "filename": "ok.png"},
    ]

    loaded = asyncio.run(load_images(entries))

    assert len(loaded) == 1
    assert loaded[0].filename == "ok.png"


# ==========================================
# ai.message: multimodal content
# ==========================================


def test_user_message_with_images_becomes_parts():
    from ai.message import has_images, user

    message = user("what is in this?", images=[payload(png_bytes())])

    assert message["role"] == "user"
    assert isinstance(message["content"], list)
    assert message["content"][0] == {"type": "text", "text": "what is in this?"}
    assert message["content"][1]["type"] == "image_url"
    assert message["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert has_images(message["content"])

    plain = user("hello")
    assert plain["content"] == "hello"


def test_text_of_and_strip_images():
    from ai.message import conversation_has_images, strip_images, text_of

    conversation = [
        {"role": "system", "content": "persona"},
        {"role": "user", "content": [
            {"type": "text", "text": "read this"},
            {"type": "image_url", "image_url": {"url": data_uri(png_bytes())}},
        ]},
        {"role": "assistant", "content": "a red square"},
    ]

    assert conversation_has_images(conversation)
    assert text_of(conversation[1]["content"]) == "read this"

    stripped = strip_images(conversation)

    assert not conversation_has_images(stripped)
    assert "could not be delivered" in stripped[1]["content"]
    assert "read this" in stripped[1]["content"]
    # original untouched
    assert conversation_has_images(conversation)


# ==========================================
# Conversation manager
# ==========================================


def build_conversation(**kwargs):
    from ai.conversation_manager import conversation_manager

    return asyncio.run(conversation_manager.build(**kwargs))


def test_images_ride_on_the_user_message():
    conversation = build_conversation(
        user_id=424_201,
        message="what colour is this?",
        images=[payload(png_bytes())],
    )

    last = conversation[-1]

    assert last["role"] == "user"
    assert isinstance(last["content"], list)
    assert last["content"][0]["text"] == "what colour is this?"
    assert last["content"][1]["type"] == "image_url"


def make_report(result, *extra):
    from search.ranking import ranking
    from search.report import SearchReport

    rows = [result, *extra]

    return SearchReport(
        query="summarise this",
        results=rows,
        cross=ranking.cross_check(rows),
    )


def test_prompt_budget_counts_text_not_image_bytes(result):
    from ai.conversation_manager import CHAR_BUDGET

    huge = result(
        content=("a very long passage " * 400)[:12000],
        url="https://example.com/huge",
    )
    report = make_report(*[huge] * 6)

    conversation = build_conversation(
        user_id=424_202,
        message="summarise this and describe the screenshot",
        report=report,
        images=[payload(png_bytes(600, 600))],
    )

    from ai.message import text_of

    total = sum(len(text_of(m.get("content"))) for m in conversation)

    assert total <= CHAR_BUDGET + 500

    last = conversation[-1]

    assert isinstance(last["content"], list)
    assert any(p.get("type") == "image_url" for p in last["content"])


# ==========================================
# Engine: the attachment note and delivery
# ==========================================


def note_for(attachments, **kwargs):
    from ai.engine import engine

    return engine._attachment_note(None, attachments, **kwargs)


def test_attachment_note_is_silent_when_all_images_delivered():
    """Delivered images speak for themselves - no meta commentary."""
    assert (
        note_for(
            [{"url": "https://cdn.example/a.png", "filename": "a.png"}],
            images_delivered=1,
            images_expected=1,
        )
        is None
    )

    assert (
        note_for(
            [
                {"url": "https://cdn.example/a.png", "filename": "a.png"},
                {"url": "https://cdn.example/b.png", "filename": "b.png"},
            ],
            images_delivered=2,
            images_expected=2,
        )
        is None
    )


def test_attachment_note_partial_delivery_stays_honest():
    note = note_for(
        [
            {"url": "https://cdn.example/a.png", "filename": "a.png"},
            {"url": "https://cdn.example/b.png", "filename": "b.png"},
        ],
        images_delivered=1,
        images_expected=2,
    )

    assert "1 of 2" in note
    assert "NOT be shown" in note
    assert "never guess at what they show" in note


def test_attachment_note_is_honest_when_image_not_delivered():
    note = note_for(
        [{"url": "https://cdn.example/a.png", "filename": "a.png"}],
        images_delivered=0,
        images_expected=1,
    )

    assert "could NOT be delivered" in note
    assert "never guess at the contents" in note
    assert "attached to this message as image data" not in note


def test_attachment_note_for_plain_files():
    note = note_for(
        [{"url": "https://example.com/notes.txt", "filename": "notes.txt"}],
        images_delivered=0,
        images_expected=0,
    )

    assert "cannot view it" in note


def test_load_images_delivers_data_uri_attachments(monkeypatch):
    from ai import engine as engine_module

    monkeypatch.setattr(
        engine_module.provider_manager,
        "provider_supporting",
        lambda capability: object(),
    )

    attachments = [
        {"url": data_uri(png_bytes(10, 10)), "filename": "inline.png"},
    ]

    images, expected = asyncio.run(engine_module.engine._load_images(attachments))

    assert expected == 1
    assert len(images) == 1
    assert images[0].mime_type == "image/png"


def test_load_images_skips_download_when_no_provider_can_see(monkeypatch):
    from ai import engine as engine_module

    monkeypatch.setattr(
        engine_module.provider_manager,
        "provider_supporting",
        lambda capability: None,
    )

    # A URL that would need the network: it must never be fetched because no
    # provider could receive the bytes anyway.
    attachments = [
        {"url": "https://cdn.example/a.png", "filename": "a.png"},
    ]

    images, expected = asyncio.run(engine_module.engine._load_images(attachments))

    assert images == []
    assert expected == 1


def test_engine_retries_without_images_when_vision_fails(monkeypatch):
    from ai import engine as engine_module
    from ai.message import conversation_has_images

    calls = []

    async def fake_ask(user_id, conversation, capability=None):
        calls.append((conversation, capability))

        if conversation_has_images(conversation):
            raise RuntimeError("this model does not support image input")

        return "I could not see the image, please describe it."

    monkeypatch.setattr(engine_module.provider_manager, "ask", fake_ask)

    conversation = [
        {"role": "system", "content": "persona"},
        {"role": "user", "content": [
            {"type": "text", "text": "what is in this?"},
            {"type": "image_url", "image_url": {"url": data_uri(png_bytes())}},
        ]},
    ]

    answer = asyncio.run(
        engine_module.engine._answer(1, conversation, vision=True)
    )

    assert "could not see" in answer

    # First attempt carried the image and required vision; the retry was
    # text-only and free to use any provider.
    assert calls[0][1] == "vision"
    assert conversation_has_images(calls[0][0])

    assert calls[1][1] is None
    assert not conversation_has_images(calls[1][0])


def test_memory_note_marks_attached_images():
    from ai.engine import engine

    note = engine._memory_note(
        "what is in this picture",
        [{"url": "https://cdn.example/pic.png", "filename": "pic.png"}],
    )

    assert note.startswith("what is in this picture")
    assert "pic.png" in note


def test_respond_delivers_image_end_to_end(monkeypatch):
    """Full pipeline: attachment in, image parts on the user turn, out."""
    from ai import engine as engine_module
    from ai.message import conversation_has_images

    monkeypatch.setattr(
        engine_module.provider_manager,
        "provider_supporting",
        lambda capability: object(),
    )

    seen = {}

    async def fake_ask(user_id, conversation, capability=None):
        seen["conversation"] = conversation
        seen["capability"] = capability

        return "The image shows a red square on a transparent background."

    monkeypatch.setattr(engine_module.provider_manager, "ask", fake_ask)

    outcome = asyncio.run(
        engine_module.engine.respond(
            user_id=424_209,
            message="what is in this image?",
            attachments=[{"url": data_uri(png_bytes(10, 10)), "filename": "square.png"}],
            include_footer=False,
        )
    )

    assert "red square" in outcome["response"]

    conversation = seen["conversation"]

    assert seen["capability"] == "vision"
    assert conversation_has_images(conversation)
    assert conversation[-1]["role"] == "user"

    # Natural chat: the image question goes straight to the model, with no
    # meta attachment note - the persona already knows images are visible.
    assert outcome["type"] == "chat"
    assert "attached image" in outcome["route"]["reason"]

    system_text = "\n".join(
        m["content"] for m in conversation if m["role"] == "system"
    )
    assert "could NOT be delivered" not in system_text
    assert "arrive as image data you can see" in system_text


# ==========================================
# Provider manager: capability is required
# ==========================================


class FakeProvider:
    def __init__(self, name, can_see):
        self.name = name
        self.model = f"{name}-1"
        self.available = True
        self.can_see = can_see
        self.calls = []

    def supports(self, capability):
        return capability == "vision" and self.can_see

    async def ask(self, user_id, conversation):
        self.calls.append(conversation)

        return f"answer from {self.name}"


def bare_manager(providers, default):
    from ai.provider_manager import ProviderManager

    manager = ProviderManager.__new__(ProviderManager)
    manager.providers = providers
    manager.breakers = {}
    manager.provider = default
    manager.last = None

    return manager


def test_vision_requests_skip_providers_that_cannot_see():
    blind = FakeProvider("Blind", can_see=False)
    seer = FakeProvider("Seer", can_see=True)

    manager = bare_manager({"blind": blind, "seer": seer}, blind)

    result = asyncio.run(
        manager.ask_with_info(
            user_id=1,
            conversation=[{"role": "user", "content": "hi"}],
            capability="vision",
        )
    )

    assert result["response"] == "answer from Seer"
    assert blind.calls == []
    assert len(seer.calls) == 1


def test_vision_request_with_no_capable_provider_raises():
    blind = FakeProvider("Blind", can_see=False)

    manager = bare_manager({"blind": blind}, blind)

    with pytest.raises(RuntimeError, match="supports 'vision'"):
        asyncio.run(
            manager.ask_with_info(
                user_id=1,
                conversation=[{"role": "user", "content": "hi"}],
                capability="vision",
            )
        )


# ==========================================
# Provider adapters
# ==========================================


def test_claude_content_blocks_convert_images():
    from ai.providers.claude import content_blocks

    content = [
        {"type": "text", "text": "describe this"},
        {"type": "image_url", "image_url": {"url": data_uri(b"fake-png-bytes")}},
        {"type": "image_url", "image_url": {"url": "https://example.com/remote.png"}},
    ]

    blocks = content_blocks(content)

    assert blocks[0] == {"type": "text", "text": "describe this"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["media_type"] == "image/png"

    import base64

    assert base64.b64decode(blocks[1]["source"]["data"]) == b"fake-png-bytes"

    # A remote URL the API cannot read is dropped, not faked.
    assert len(blocks) == 2

    assert content_blocks("plain text") == "plain text"


def test_openrouter_passes_multimodal_messages_unchanged():
    """
    OpenRouter is OpenAI-compatible: the image_url parts must reach the API
    exactly as built - this is the user's primary path (e.g. a Gemma chain
    like google/gemma-*-it:free,openrouter/free).
    """
    from types import SimpleNamespace

    from ai.providers.openrouter import OpenRouterProvider

    captured = {}

    class Completions:
        async def create(self, **kwargs):
            captured.update(kwargs)

            message = SimpleNamespace(content="A red square.", annotations=[])

            return SimpleNamespace(
                choices=[SimpleNamespace(message=message)],
                model="google/gemma-4-31b-it:free",
            )

    provider = OpenRouterProvider.__new__(OpenRouterProvider)
    provider.models = ["google/gemma-4-31b-it:free", "openrouter/free"]
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )

    conversation = [
        {"role": "system", "content": "persona"},
        {"role": "user", "content": [
            {"type": "text", "text": "what is in this?"},
            {"type": "image_url", "image_url": {"url": data_uri(png_bytes())}},
        ]},
    ]

    answer = asyncio.run(provider.ask(user_id=1, conversation=conversation))

    assert answer == "A red square."

    sent = captured["messages"][1]["content"]

    assert sent[0] == {"type": "text", "text": "what is in this?"}
    assert sent[1]["type"] == "image_url"
    assert sent[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_gemini_build_contents_convert_images():
    from google.genai import types

    from ai.providers.gemini import GeminiProvider

    conversation = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [
            {"type": "text", "text": "what colour?"},
            {"type": "image_url", "image_url": {"url": data_uri(b"png-bytes")}},
        ]},
        {"role": "assistant", "content": "red"},
        {"role": "user", "content": "thanks"},
    ]

    system, contents = GeminiProvider._build_contents(None, conversation)

    assert system == "be brief"
    assert [c.role for c in contents] == ["user", "model", "user"]

    first_parts = contents[0].parts

    assert first_parts[0].text == "what colour?"
    assert first_parts[1].inline_data.data == b"png-bytes"
    assert first_parts[1].inline_data.mime_type == "image/png"

    assert isinstance(contents[-1].parts[0], types.Part)
    assert contents[-1].parts[0].text == "thanks"


# ==========================================
# Natural chat: image questions answer like ChatGPT
# ==========================================


def test_image_questions_answer_from_the_image_not_the_web():
    from ai.request_router import request_router

    for question in (
        "what is in this image?",
        "describe this screenshot",
        "how much is this?",
        "who won this match?",
        "translate this to French",
        "why is my code throwing this error?",
    ):
        decision = request_router.route(question, has_image=True)

        assert decision["type"] == "chat", question
        assert "attached image" in decision["reason"]


def test_explicit_search_with_an_image_still_searches():
    from ai.request_router import request_router

    decision = request_router.route(
        "search for the latest news about this",
        has_image=True,
    )

    assert decision["type"] == "search"


def test_search_mode_always_still_searches_with_images(monkeypatch):
    from ai.request_router import request_router
    from utils.settings import settings

    monkeypatch.setattr(settings, "search_mode", "always")

    decision = request_router.route("describe this screenshot", has_image=True)

    assert decision["type"] == "search"


def test_image_answer_numbers_are_not_audited():
    """$42.50 may have been read off the user's own receipt."""
    from ai.verifier import verifier

    verification = verifier.verify(
        query="how much is this?",
        answer="The receipt shows a total of $42.50 including tax.",
        freshness="instant",
        image_grounded=True,
    )

    assert verification.grounded
    assert verification.from_image
    assert not verification.needs_retry
    assert not verification.refused
    assert not verification.unverified_figures
    assert verification.footer() is None
    assert "from your image" in verification.summary


def test_image_answer_is_not_demoted_or_retried():
    from ai.verifier import verifier

    verification = verifier.verify(
        query="who won this match?",
        answer="The scoreboard shows Team Alpha won 3-1.",
        freshness="instant",
        image_grounded=True,
    )

    assert verification.grounded
    assert not verification.needs_retry
    assert not verification.refused
    assert verification.confidence >= 0.8


def test_image_answers_still_strip_fabricated_links():
    from ai.verifier import verifier

    verification = verifier.verify(
        query="what does this diagram show?",
        answer="A flowchart. See https://fake.example/doc for details.",
        image_grounded=True,
    )

    assert "https://fake.example/doc" not in verification.answer
    assert verification.removed_urls


def test_plain_answers_keep_the_old_verification_behaviour():
    """Without an image the accuracy pipeline is unchanged."""
    from ai.verifier import verifier

    verification = verifier.verify(
        query="who won this match?",
        answer="Team Alpha won 3-1.",
        freshness="instant",
        image_grounded=False,
    )

    assert not verification.grounded
    assert verification.needs_retry
