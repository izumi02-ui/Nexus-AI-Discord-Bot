"""Speech recognition and expressive speech synthesis for Nexy.

Supports a fully Groq-free stack: local Whisper for listening (STT) and
Microsoft Edge neural TTS for the female spoken voice (TTS). Groq remains an
optional provider for both directions when configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import shutil
import wave
from functools import lru_cache

from groq import AsyncGroq

from utils.settings import settings


VOICE_CONTEXT = """
You are speaking aloud in a Discord voice channel. Project Nexus may also be
called Nexy. Nexy is a woman, and your spoken persona stays consistent with
that. Lead with the answer and keep the spoken reply natural, friendly,
and under 180 characters. Do not read Markdown syntax, raw URLs, citations,
code, or long lists aloud. Put additional detail in the text response.
""".strip()


class SpeechModelAccessError(RuntimeError):
    """Groq denied access to a configured speech model."""

    def __init__(
        self,
        model: str,
        *,
        code: str = "model_access_denied",
        operation: str = "speech",
    ):
        self.model = model
        self.code = code
        self.operation = operation
        super().__init__(f"Groq denied {operation} access to {model} ({code}).")


class SpeechModelTermsRequired(SpeechModelAccessError):
    """The configured Groq speech model is blocked pending terms acceptance."""

    def __init__(self, model: str, *, operation: str = "speech"):
        super().__init__(
            model,
            code="model_terms_required",
            operation=operation,
        )


def _speech_error_text(error: Exception) -> str:
    """Collect Groq's message/body without exposing it to Discord users."""
    body = getattr(error, "body", None)
    response = getattr(error, "response", None)
    return f"{error!s} {body!r} {response!r}".casefold()


def _speech_error_code(error: Exception) -> str:
    """Extract a stable provider code without returning the raw response body."""
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        detail = body.get("error", body)
        if isinstance(detail, dict) and detail.get("code"):
            return str(detail["code"]).strip().casefold()

    detail = _speech_error_text(error)
    for candidate in (
        "model_terms_required",
        "permission_denied",
        "access_denied",
        "unauthorized",
        "forbidden",
    ):
        if candidate in detail:
            return candidate

    match = re.search(r"['\"]code['\"]\s*:\s*['\"]([^'\"]+)", detail)
    return match.group(1).casefold() if match else "model_access_denied"


def classify_speech_access_error(
    error: Exception,
    model: str,
    *,
    operation: str = "speech",
) -> SpeechModelAccessError | None:
    """Translate only provider permission/terms failures into safe exceptions."""
    detail = _speech_error_text(error)
    if "model_terms_required" in detail or "requires terms acceptance" in detail:
        return SpeechModelTermsRequired(model, operation=operation)

    status = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    status = status or getattr(response, "status_code", None)
    permission_markers = (
        "permission_denied",
        "permission denied",
        "access_denied",
        "access denied",
        "does not have access",
        "not authorized",
        "unauthorized",
        "forbidden",
        "model permission",
    )
    if status in {401, 403} or any(marker in detail for marker in permission_markers):
        return SpeechModelAccessError(
            model,
            code=_speech_error_code(error),
            operation=operation,
        )

    return None


def _raise_if_speech_access_denied(
    error: Exception,
    model: str,
    *,
    operation: str,
) -> None:
    classified = classify_speech_access_error(
        error,
        model,
        operation=operation,
    )
    if classified is not None:
        raise classified from error


def _raise_if_model_terms_required(error: Exception, model: str) -> None:
    """Backward-compatible helper retained for callers and regression tests."""
    classified = classify_speech_access_error(error, model)
    if isinstance(classified, SpeechModelTermsRequired):
        raise classified from error


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap Discord's decoded 48 kHz stereo PCM in a WAV container."""
    destination = io.BytesIO()

    with wave.open(destination, "wb") as output:
        output.setnchannels(2)
        output.setsampwidth(2)
        output.setframerate(48_000)
        output.writeframes(pcm)

    return destination.getvalue()


@lru_cache(maxsize=1)
def ffmpeg_executable() -> str:
    """Use an explicit/system FFmpeg, then the wheel-bundled binary."""
    if settings.ffmpeg_path:
        return settings.ffmpeg_path

    system = shutil.which("ffmpeg")

    if system:
        return system

    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as error:  # noqa: BLE001
        raise RuntimeError(
            "FFmpeg is unavailable. Set FFMPEG_PATH or install imageio-ffmpeg."
        ) from error


async def _groq_transcribe(client, pcm: bytes) -> str:
    """Transcribe decoded PCM with the configured Groq Whisper model.

    Shared by every speech backend so STT behaviour stays identical no matter
    which TTS provider is selected for the spoken reply.
    """
    arguments = {
        "model": settings.voice_stt_model,
        "file": ("nexy-turn.wav", pcm_to_wav(pcm)),
        "response_format": "json",
        "temperature": 0.0,
    }

    if settings.voice_language:
        arguments["language"] = settings.voice_language

    try:
        response = await client.audio.transcriptions.create(**arguments)
    except Exception as error:  # noqa: BLE001 - translate provider configuration errors
        _raise_if_speech_access_denied(
            error,
            settings.voice_stt_model,
            operation="stt",
        )
        raise

    return (getattr(response, "text", "") or "").strip()


class GroqSTT:
    """Speech-to-text via Groq Whisper. Requires GROQ_API_KEY."""

    def __init__(self):
        if not settings.groq_api_key:
            raise RuntimeError("GROQ_API_KEY is required for Groq speech recognition.")
        self.client = AsyncGroq(api_key=settings.groq_api_key)

    async def transcribe(self, pcm: bytes) -> str:
        return await _groq_transcribe(self.client, pcm)


class LocalWhisperSTT:
    """Free, local, fully Groq-free speech recognition via faster-whisper.

    Runs Whisper entirely on the host (CPU by default, GPU if available). No
    API key, no credits, no model entitlement. The model is downloaded once on
    first use and cached. Transcription is blocking, so it runs in a worker
    thread to keep the Discord event loop free.
    """

    def __init__(self):
        self._model = None

    def _ensure_model(self):
        if self._model is not None:
            return
        try:
            from faster_whisper import WhisperModel  # noqa: PLC0415
        except Exception as error:  # noqa: BLE001 - surface a clear runtime error
            raise RuntimeError(
                "faster-whisper is not installed. Run: pip install faster-whisper"
            ) from error
        device = settings.voice_local_whisper_device
        compute = settings.voice_local_whisper_compute_type
        self._model = WhisperModel(
            settings.voice_local_whisper_model, device=device, compute_type=compute
        )

    async def transcribe(self, pcm: bytes) -> str:
        self._ensure_model()
        wav_path = _write_temp_wav(pcm)
        try:
            def _run():
                language = settings.voice_language or None
                segments, _info = self._model.transcribe(
                    wav_path, language=language, beam_size=1
                )
                return "".join(seg.text for seg in segments).strip()

            return await asyncio.to_thread(_run)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(wav_path)


def _write_temp_wav(pcm: bytes) -> str:
    """Write decoded PCM to a temp WAV file for local Whisper to read."""
    import tempfile

    fd, path = tempfile.mkstemp(prefix="nexy-stt-", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(pcm_to_wav(pcm))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


class GroqTTS:
    """Text-to-speech via Groq Orpheus. Requires GROQ_API_KEY + entitlement."""

    def __init__(self):
        if not settings.groq_api_key:
            raise RuntimeError("GROQ_API_KEY is required for Groq TTS.")
        self.client = AsyncGroq(api_key=settings.groq_api_key)

    async def synthesize(self, text: str) -> bytes:
        if not text or len(text) > 200:
            raise ValueError("Groq Orpheus speech input must contain 1-200 characters.")
        if settings.voice_tts_provider != "groq":
            raise RuntimeError(
                f"Unsupported VOICE_TTS_PROVIDER: {settings.voice_tts_provider}"
            )
        try:
            response = await self.client.audio.speech.create(
                model=settings.voice_tts_model,
                voice=settings.voice_tts_voice,
                input=text,
                response_format="wav",
                sample_rate=48_000,
                speed=settings.voice_tts_speed,
            )
        except Exception as error:  # noqa: BLE001 - translate provider configuration errors
            _raise_if_speech_access_denied(
                error,
                settings.voice_tts_model,
                operation="tts",
            )
            raise
        return await response.read()


class EdgeTTS:
    """Free, human-like Nexy voice via Microsoft Edge neural TTS.

    No API key, no credits, no entitlement. Output is 48 kHz MP3, which FFmpeg
    decodes through the same playback path as Groq Orpheus.
    """

    def __init__(self):
        self._edge = None

    def _ensure_edge(self):
        if self._edge is not None:
            return
        try:
            import edge_tts  # noqa: PLC0415
        except Exception as error:  # noqa: BLE001 - surface a clear runtime error
            raise RuntimeError(
                "edge-tts is not installed. Run: pip install edge-tts"
            ) from error
        self._edge = edge_tts

    async def synthesize(self, text: str) -> bytes:
        if not text or len(text) > 200:
            raise ValueError("Edge speech input must contain 1-200 characters.")
        if settings.voice_tts_provider != "edge":
            raise RuntimeError(
                f"Unsupported VOICE_TTS_PROVIDER: {settings.voice_tts_provider}"
            )

        self._ensure_edge()
        edge_tts = self._edge

        # VOICE_TTS_SPEED is a multiplier (1.0 = normal). Edge-TTS expects a
        # percentage change string like "+0%" / "+50%" / "-25%".
        percent = round((settings.voice_tts_speed - 1.0) * 100)
        rate = f"{percent:+d}%"
        try:
            communicate = edge_tts.Communicate(
                text, settings.voice_tts_voice, rate=rate
            )
            chunks: list[bytes] = []
            async for chunk in communicate.stream():
                chunk_type = getattr(chunk, "type", None)
                data = getattr(chunk, "data", None)
                if chunk_type == "audio" and data:
                    chunks.append(data)
            audio = b"".join(chunks)
        except Exception as error:  # noqa: BLE001 - surface a clear runtime error
            raise RuntimeError(f"Edge TTS synthesis failed: {error}") from error

        if not audio:
            raise RuntimeError("Edge TTS returned no audio.")

        return audio


class Speech:
    """Combined STT + TTS engine for one live voice session.

    STT (listening) and TTS (speaking) are chosen independently, so Nexy can
    run completely without Groq: local Whisper for listening + Edge-TTS for
    speaking. Both directions are exposed through the same transcribe/synthesize
    interface the voice session already uses.
    """

    def __init__(self, stt, tts):
        self.stt = stt
        self.tts = tts

    async def transcribe(self, pcm: bytes) -> str:
        return await self.stt.transcribe(pcm)

    async def synthesize(self, text: str) -> bytes:
        return await self.tts.synthesize(text)


# Backward-compatible aliases: old callers/tests referencing these names still
# get a working combined engine built from the configured providers.
class GroqSpeech(Speech):
    def __init__(self):
        super().__init__(GroqSTT(), GroqTTS())


class EdgeSpeech(Speech):
    def __init__(self):
        super().__init__(build_stt(), EdgeTTS())


def build_stt():
    """Build the configured speech-to-text backend.

    Returns LocalWhisperSTT (free, local, no Groq) by default, or GroqSTT when
    VOICE_STT_PROVIDER=groq. Falls back to GroqSTT only if local Whisper is
    explicitly unavailable and Groq is configured.
    """
    provider = (settings.voice_stt_provider or "local").strip().casefold()
    if provider == "groq":
        return GroqSTT()
    return LocalWhisperSTT()


def build_tts():
    """Build the configured text-to-speech backend."""
    provider = (settings.voice_tts_provider or "edge").strip().casefold()
    if provider == "groq":
        return GroqTTS()
    return EdgeTTS()


def make_speech():
    """Build the combined STT + TTS engine for the configured providers.

    Defaults to a fully Groq-free stack: local Whisper for listening and
    Edge-TTS for the female spoken voice.
    """
    return Speech(build_stt(), build_tts())
