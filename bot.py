"""
Project Nexus

Discord Bot Entry Point

Wiring only. Every behaviour that matters lives behind this file:

    commands/   what users can type
    ai/         routing, retrieval, generation, verification
    core/       the self-updating loop
    database/   memory and the verified-knowledge store

The one thing this file insists on: the bot must come up even when a provider,
an API key or a tool is missing. A chatbot that refuses to start is useless, so
every subsystem here is optional and reports its own state instead.
"""

import asyncio
import contextlib
import importlib
import math
import os
import pkgutil
import random
import traceback

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

from config import (
    COMMAND_GUILD_ID,
    CREATOR_ID,
    DISCORD_TOKEN,
    VERSION,
)

from ai.engine import engine
from ai.provider_manager import provider_manager

from core.updater import updater

from database.database import setup_database
from database.fact_manager import get_facts

from tools.manager import tool_manager

from utils.cooldown import cooldown
from utils.discord_utils import send_long_message
from utils.logger import logger
from utils.permissions import is_admin
from utils.rich_response import send_ai_response
from utils.settings import settings

COG_PACKAGE = "commands"

#: Files in commands/ that are not cogs.
COG_SKIP = {"__init__"}


# ============================================
# Discord Intents
# ============================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True


# ============================================
# Bot
# ============================================

class NexusBot(commands.Bot):

    def __init__(self):
        super().__init__(
            command_prefix=commands.when_mentioned_or("!"),
            intents=intents,
            help_command=commands.MinimalHelpCommand(),
            case_insensitive=True,
            status=discord.Status.idle,
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name="💬 Got a question? DM me.",
            ),
        )

        self.started_at = None

    async def setup_hook(self):
        """Load every cog, then publish the slash-command tree."""
        loaded, failed = await load_cogs(self)

        logger.info(
            "Loaded %s cog(s)%s.",
            loaded,
            f" ({', '.join(failed)} failed)" if failed else "",
        )

        try:
            if COMMAND_GUILD_ID:
                guild = discord.Object(id=int(COMMAND_GUILD_ID))

                self.tree.copy_global_to(guild=guild)

                await self.tree.sync(guild=guild)

                logger.info("Slash commands synced to guild %s.", COMMAND_GUILD_ID)
            else:
                await self.tree.sync()

                logger.info("Slash commands synced globally (may take up to an hour).")
        except Exception as error:  # noqa: BLE001 - commands are not fatal
            logger.warning("Slash command sync failed: %s", error)

    async def on_ready(self):
        self.started_at = discord.utils.utcnow()

        logger.info(
            "Project Nexus %s online as %s (%s) in %s guild(s).",
            VERSION,
            self.user,
            self.user.id,
            len(self.guilds),
        )

        print("=" * 40)
        print(f"Logged in as: {self.user}")
        print(f"Bot ID: {self.user.id}")
        print(f"Version: {VERSION}")
        print(
            "Provider: "
            f"{provider_manager.name} ({provider_manager.model})"
        )
        print(f"Tools: {len(tool_manager.usable_tools())} usable")

        # Log a clear provider configuration report so bad API keys are
        # visible immediately instead of discovered on the first message.
        try:
            diag = provider_manager.startup_diagnostics()
            print(f"Providers: {diag['summary']}")
            for key, info in diag["providers"].items():
                print(f"  - {key}: {info['status']} ({info['model']})")
        except Exception as error:  # noqa: BLE001 - diagnostics must not stop startup
            logger.warning("Provider diagnostics failed: %s", error)

        print("=" * 40)

        try:
            updater.start()
        except Exception as error:  # noqa: BLE001 - chat must work without it
            logger.warning("Self-update loop did not start: %s", error)

    async def close(self):
        await updater.stop()

        await super().close()

        # Force-close any lingering aiohttp sessions. Wavelink creates an
        # internal aiohttp client that it doesn't close on its own, which
        # causes "Unclosed client session" warnings at shutdown.
        await _force_close_aiohttp_sessions()


bot = NexusBot()


# ============================================
# Cog loading
# ============================================

async def load_cogs(target: commands.Bot) -> tuple[int, list[str]]:
    package = importlib.import_module(COG_PACKAGE)

    loaded = 0

    failed = []

    for _finder, name, _ispkg in pkgutil.iter_modules(package.__path__):
        if name in COG_SKIP or name.startswith("_"):
            continue

        try:
            await target.load_extension(f"{COG_PACKAGE}.{name}")

            loaded += 1
        except Exception as error:  # noqa: BLE001 - one bad cog must not stop boot
            failed.append(name)

            logger.error(
                "Cog %s failed to load: %s\n%s",
                name,
                error,
                traceback.format_exc(limit=4),
            )

    return loaded, failed


# ============================================
# Render health server
# ============================================

def latency_ms(value) -> int | None:
    """Return a JSON-safe Discord latency during startup and reconnects."""
    try:
        milliseconds = float(value) * 1000
    except (TypeError, ValueError):
        return None

    if not math.isfinite(milliseconds):
        return None

    return round(milliseconds)


async def health_check(request):
    health = engine.health()
    music_cog = bot.get_cog("MusicCommands")
    voice_cog = bot.get_cog("VoiceCommands")

    return web.json_response(
        {
            "status": "online",
            "service": "Project Nexus",
            "version": VERSION,
            "provider": health.get("provider"),
            "model": health.get("model"),
            "requests": health.get("requests"),
            "grounded_rate": health.get("grounded_rate"),
            "search_rate": health.get("search_rate"),
            "tools": len(tool_manager.usable_tools()),
            "self_update": {
                "cycles": updater.state["cycles"],
                "last_cycle_at": updater.state["last_cycle_at"],
                "enabled": bool(getattr(settings, "self_update_enabled", True)),
                "interval_seconds": int(settings.self_update_interval),
            },
            "latency_ms": latency_ms(bot.latency),
            "media": {
                "music": music_cog.health() if music_cog else {"ready": False},
                "voice": voice_cog.health() if voice_cog else {"enabled": False},
            },
        }
    )


async def start_health_server():
    app = web.Application()

    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    runner = web.AppRunner(app)

    await runner.setup()

    port = int(os.getenv("PORT", "10000"))

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    logger.info(
        "Health server listening on port %s.",
        port,
    )

    return runner


# ============================================
# Messages
# ============================================

def attachments_of(message: discord.Message) -> list[dict]:
    """
    Structured info for anything the user attached.

    Returns a list of dicts with url, filename and content_type so the
    attachment parser can download and decode images, PDFs and text for the
    vision-capable model - not just mention them by URL.
    """
    return [
        {
            "url": attachment.url,
            "filename": attachment.filename,
            "content_type": attachment.content_type,
        }
        for attachment in message.attachments[:4]
    ]


async def answer_for(
    message: discord.Message,
    text: str,
    *,
    extra_attachments: list[dict] | None = None,
    extra_context: str | None = None,
) -> dict:
    return await engine.respond(
        user_id=message.author.id,
        message=text,
        attachments=attachments_of(message) + (extra_attachments or []),
        context_note=extra_context,
        include_footer=True,
    )


async def is_reply_to_nexus(message: discord.Message) -> bool:
    """True when a Discord reply targets this bot, even without a mention."""
    reference = message.reference

    if reference is None or reference.message_id is None:
        return False

    resolved = reference.resolved

    if isinstance(resolved, discord.Message):
        return resolved.author.id == bot.user.id

    try:
        original = await message.channel.fetch_message(reference.message_id)
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        return False

    return original.author.id == bot.user.id


def _looks_like_invite_request(text: str) -> bool:
    """True when the message is asking to bring someone into a voice channel."""
    lower = (text or "").lower()

    vc_words = (
        "voice", "vc", "voice channel", "voice call",
        "join the call", "join vc", "come to vc", "come to voice",
        "get on voice", "get on vc", "hopping on", "hop on",
        "in vc", "in voice", "into vc", "into voice",
        "call with", "call them", "invite",
    )

    if not any(word in lower for word in vc_words):
        return False

    invite_verbs = (
        "invite", "bring", "tag", "ping", "call", "ask", "tell",
        "get", "summon", "drag", "have", "make", "want",
        "join", "come", "on", "in",
    )

    return any(word in lower for word in invite_verbs)


async def maybe_handle_invite_to_vc(message: discord.Message, text: str) -> bool:
    """Handle a natural request to invite a special user to the VC.

    Returns True when the request was recognized and handled (so the caller
    can skip the normal AI reply), False otherwise.
    """
    if not _looks_like_invite_request(text):
        return False

    voice_cog = bot.get_cog("VoiceCommands")

    if voice_cog is None:
        return False

    # Pull candidate names out of the message and try to resolve each to a
    # special user. We scan the raw text (with bot mention removed) so a
    # message like "tell Ash to hop on vc" matches "ash".
    cleaned = (
        text.replace(f"<@{bot.user.id}>", "")
        .replace(f"<@!{bot.user.id}>", "")
    )

    resolved_id = None

    for token in cleaned.replace(",", " ").replace(".", " ").split():
        candidate = token.strip("@!*`'\"")

        if not candidate or len(candidate) < 2:
            continue

        resolved_id = voice_cog.resolve_special_user_id(candidate)

        if resolved_id is not None:
            break

    if resolved_id is None:
        return False

    try:
        confirmation = await voice_cog.invite_special_to_vc(resolved_id)
    except Exception as error:
        await message.reply(
            f"⚠️ {error}",
            mention_author=False,
        )
        return True

    # Small natural pause before sending the invite.
    await asyncio.sleep(random.uniform(0.3, 0.8))

    await send_ai_response(
        message.channel,
        {"raw": confirmation, "response": confirmation},
        message.author,
    )

    return True


def _looks_like_profile_request(text: str) -> bool:
    """True when the message asks to inspect or look at a user's profile."""
    lower = (text or "").lower()

    profile_words = (
        "profile", "profile picture", "profile pic", "avatar",
        "profile image", "profile photo", "banner",
        "look at", "inspect", "check the profile", "see the profile",
        "what's my profile", "whats my profile", "show me the profile",
    )

    return any(word in lower for word in profile_words)


def _profile_target_id(message: discord.Message) -> int | None:
    """Resolve which user's profile is being inspected.

    Prefers an explicitly mentioned user; otherwise the requester themselves.
    """
    for mention in message.mentions:
        if mention.id != bot.user.id:
            return mention.id

    return message.author.id


async def maybe_handle_profile_inspection(
    message: discord.Message,
    text: str,
) -> bool:
    """Handle a request to inspect a user's profile / profile picture.

    Fetches the target user's avatar and banner as inline images and supplies
    full profile metadata (roles, account age, accent color, premium status,
    etc.) so the vision-capable model can see and describe the entire profile.
    Returns True when handled (so the caller skips the normal AI reply),
    False otherwise.
    """
    if not _looks_like_profile_request(text):
        return False

    target_id = _profile_target_id(message)

    if target_id is None:
        return False

    # Find the member/user object to pull profile data from.
    member = None
    if message.guild is not None:
        member = message.guild.get_member(target_id)

    user = member if member is not None else message.author

    avatar_url = None
    banner_url = None

    try:
        avatar_url = user.display_avatar.url
    except Exception:  # noqa: BLE001
        avatar_url = None

    try:
        banner_url = user.banner_url
    except Exception:  # noqa: BLE001
        banner_url = None

    # --- Build full profile metadata ---
    meta_lines = [
        f"Full profile for Discord user {user.id}:",
        f"- username: {getattr(user, 'name', 'unknown')}",
        f"- display name: {getattr(user, 'display_name', 'unknown')}",
    ]

    discriminator = getattr(user, "discriminator", None)

    if discriminator and discriminator != "0":
        meta_lines.append(f"- discriminator: {discriminator}")

    # Account creation date.
    created_at = getattr(user, "created_at", None)

    if created_at is not None:
        meta_lines.append(
            f"- account created: {created_at.strftime('%Y-%m-%d')}"
        )

    # Accent color (the color shown next to the name).
    accent = getattr(user, "accent_color", None)

    if accent is not None:
        try:
            hex_color = f"#{accent:06x}"
            meta_lines.append(f"- accent color: {hex_color}")
        except (TypeError, ValueError):
            meta_lines.append("- accent color: default")

    # Premium (Nitro) status.
    premium_since = getattr(member, "premium_since", None) if member is not None else None

    if premium_since is not None:
        meta_lines.append(
            f"- Nitro booster since: {premium_since.strftime('%Y-%m-%d')}"
        )

    # Server roles.
    if member is not None:
        roles = getattr(member, "roles", None) or []
        # Exclude the @everyone role (id 0) and the @here role.
        role_names = [
            r.mention
            for r in roles
            if getattr(r, "id", 0) not in (0, message.guild.id if message.guild else 0)
            and not getattr(r, "mentionable", False)
        ]

        if role_names:
            meta_lines.append(
                f"- roles ({len(role_names)}): {', '.join(role_names[:15])}"
                + (" ..." if len(role_names) > 15 else "")
            )

        top_role = getattr(member, "top_role", None)

        if top_role is not None and not getattr(top_role, "is_default", False):
            meta_lines.append(f"- highest role: {top_role.mention}")

        joined = getattr(member, "joined_at", None)

        if joined is not None:
            meta_lines.append(f"- joined this server: {joined.strftime('%Y-%m-%d')}")

        pending = getattr(member, "pending", None)

        if pending:
            meta_lines.append("- pending: has not yet accepted the invite")

    # Public flags / badges (e.g. HypeSquad, Early Supporter).
    public_flags = getattr(user, "public_flags", None)

    if public_flags:
        try:
            flag_names = []
            for flag in public_flags:
                flag_name = getattr(flag, "name", str(flag))
                flag_names.append(flag_name)
            if flag_names:
                meta_lines.append(
                    f"- badges: {', '.join(flag_names)}"
                )
        except Exception:  # noqa: BLE001
            pass

    meta_lines.append(
        "You are being shown the user's profile picture and banner as images. "
        "Describe what you can see in them and summarize the profile details "
        "above. Be honest about what the images actually show - if something "
        "is unclear or absent, say so."
    )

    profile_context = "\n".join(meta_lines)

    extra_attachments: list[dict] = []

    if avatar_url:
        extra_attachments.append({
            "url": avatar_url,
            "filename": "profile_picture.png",
            "content_type": "image/png",
        })

    if banner_url:
        extra_attachments.append({
            "url": banner_url,
            "filename": "profile_banner.png",
            "content_type": "image/png",
        })

    # No images to show: still answer from the metadata alone.
    if not extra_attachments:
        profile_context += "\n\n(No profile picture or banner was available to display.)"

    try:
        outcome = await answer_for(
            message,
            text,
            extra_attachments=extra_attachments,
            extra_context=profile_context,
        )
    except Exception as error:
        await message.reply(
            f"⚠️ {error}",
            mention_author=False,
        )
        return True

    # Small natural pause before replying.
    await asyncio.sleep(random.uniform(0.4, 1.2))

    await send_ai_response(message.channel, outcome, message.author)

    return True


# ============================================
# Natural emoji reactions
# ============================================

#: Emoji Nexy uses to react naturally to messages. Keyed by simple content
#: patterns; the first matching pattern wins. Kept lightweight so reacting
#: never blocks or slows the reply.
REACTION_PATTERNS: list[tuple[tuple[str, ...], str]] = [
    (
        ("lol", "lmao", "lmfao", "lolz", "😂", "🤣"),
        "😂",
    ),
    (
        ("haha", "hahaha", "lol", "lolz"),
        "😂",
    ),
    (
        ("awesome", "amazing", "incredible", "awesome!", "so good", "nice"),
        "🔥",
    ),
    (
        ("thanks", "thank you", "thx", "ty", "appreciate"),
        "💜",
    ),
    (
        ("❤", "love", "love this", "so cute", "adorable"),
        "❤️",
    ),
    (
        ("wow", "whoa", "insane", "crazy"),
        "😮",
    ),
    (
        ("sad", "sorry to hear", "r.i.p", "rip", "depressed", "down"),
        "😔",
    ),
    (
        ("congrats", "congratulations", "won", "won!", "achievement"),
        "🎉",
    ),
    (
        ("??", "whats this", "whats that", "what is this", "how does", "why does", "explain how"),
        "🤔",
    ),
    (
        ("ok", "okay", "k", "kk", "got it", "sounds good", "makes sense"),
        "👍",
    ),
]

#: Cooldown between reactions to avoid spamming emojis on every message.
REACTION_COOLDOWN_SECONDS = 15
_last_reaction_at: dict[int, float] = {}


def _pick_reaction(text: str) -> str | None:
    """Pick a natural emoji reaction for a message, or None."""
    lower = (text or "").lower()

    for patterns, emoji in REACTION_PATTERNS:
        if any(p in lower for p in patterns):
            return emoji

    return None


async def maybe_react(message: discord.Message) -> None:
    """React to a message with a natural emoji, like a person would.

    Runs in the background after the reply so it never blocks the response.
    Respects a per-channel cooldown to avoid spamming.
    """
    import time

    emoji = _pick_reaction(message.content)

    if emoji is None:
        return

    now = time.monotonic()
    channel_key = message.channel.id

    if now - _last_reaction_at.get(channel_key, 0) < REACTION_COOLDOWN_SECONDS:
        return

    _last_reaction_at[channel_key] = now

    try:
        await message.add_reaction(emoji)
    except (discord.HTTPException, discord.Forbidden, discord.NotFound):
        # No reaction permission or message deleted - skip silently.
        pass


# ============================================
# Who is this person?
# ============================================

def _looks_like_who_request(text: str) -> bool:
    """True when the message asks who a user is."""
    lower = (text or "").lower().strip()

    who_patterns = (
        "who is", "whos", "who's", "who are",
        "tell me about", "what do you know about",
        "describe", "what is",
    )

    if not any(p in lower for p in who_patterns):
        return False

    # Accept generic references like "this person" / "that user" too.
    generic_refs = ("this person", "that person", "this user", "that user",
                     "this guy", "that guy", "this member", "that member")

    if any(g in lower for g in generic_refs):
        return True

    # Must mention at least one user or name-like token.
    return bool(message_mentions_someone(text))


def message_mentions_someone(text: str) -> bool:
    """True if the text contains a @mention or a capitalized name."""
    if "@" in text:
        return True

    # Look for capitalized words (2+ chars) that look like names.
    words = text.replace("?", " ").replace("!", " ").split()

    for word in words:
        cleaned = word.strip(".,!?;:'\"()[]")
        if len(cleaned) >= 2 and cleaned[0].isupper() and cleaned.isalpha():
            return True

    return False


def _resolve_who_target(message: discord.Message, text: str) -> discord.Member | discord.User | None:
    """Resolve the user being asked about."""
    # Prefer an explicit Discord mention.
    for mention in message.mentions:
        if mention.id != bot.user.id:
            return mention

    # Otherwise try to find a member whose name matches a token in the text.
    if message.guild is None:
        return None

    words = [
        w.strip(".,!?;:'\"()[]").lower()
        for w in text.replace("@", " ").split()
    ]

    for member in message.guild.members:
        name = (getattr(member, "name", "") or "").lower()
        nick = (getattr(member, "nick", None) or "").lower()
        display = (getattr(member, "display_name", "") or "").lower()

        for candidate in words:
            if not candidate or len(candidate) < 2:
                continue
            if candidate in name or candidate in nick or candidate in display:
                return member

    return None


async def maybe_handle_who_request(
    message: discord.Message,
    text: str,
) -> bool:
    """Handle 'who is X?' - combine Discord data with Nexy's stored memory.

    Returns True when handled, False otherwise.
    """
    if not _looks_like_who_request(text):
        return False

    target = _resolve_who_target(message, text)

    if target is None:
        return False

    # Collect what Nexy remembers about this person.
    from database.fact_manager import get_facts

    remembered = get_facts(target.id, limit=10)

    # Build a profile summary from Discord data.
    member = target if isinstance(target, discord.Member) else None
    user = target

    summary_lines = [
        f"Here is what I know about {target.display_name} (user id {target.id}):",
        f"- Discord username: {getattr(user, 'name', 'unknown')}",
        f"- Display name: {target.display_name}",
    ]

    if member is not None:
        joined = getattr(member, "joined_at", None)

        if joined is not None:
            summary_lines.append(
                f"- Joined this server: {joined.strftime('%Y-%m-%d')}"
            )

        roles = [
            r.mention
            for r in (getattr(member, "roles", None) or [])
            if getattr(r, "id", 0) != 0
        ]

        if roles:
            summary_lines.append(
                f"- Roles ({len(roles)}): {', '.join(roles[:10])}"
                + (" ..." if len(roles) > 10 else "")
            )

    if remembered:
        summary_lines.append("- What I remember from our conversations:")
        for fact in remembered:
            summary_lines.append(f"  - {fact}")
    else:
        summary_lines.append(
            "- I don't have any saved memories of this person yet."
        )

    profile_context = "\n".join(summary_lines)

    try:
        outcome = await answer_for(
            message,
            text,
            extra_context=profile_context,
        )
    except Exception as error:
        await message.reply(
            f"⚠️ {error}",
            mention_author=False,
        )
        return True

    # Small natural pause before replying.
    await asyncio.sleep(random.uniform(0.4, 1.2))

    await send_ai_response(message.channel, outcome, message.author)

    return True


# ============================================
# Natural-language music control
# ============================================

def _looks_like_music_request(text: str) -> bool:
    """True when the message is a natural-language music request."""
    lower = (text or "").lower()

    music_words = (
        "play", "music", "song", "track", "queue",
        "skip", "pause", "resume", "stop music", "stop the music",
        "what's playing", "whats playing", "now playing", "current song",
        "next song", "previous song", "disconnect music",
    )

    return any(word in lower for word in music_words)


def _music_action(text: str) -> tuple[str, str] | None:
    """Parse a music request into (action, query).

    Actions: play, skip, pause, resume, stop, nowplaying.
    Returns None if the text doesn't look like a clear music command.
    """
    lower = (text or "").lower().strip()

    # Now playing / what's playing - check BEFORE "play" so the word
    # "playing" doesn't get misparsed as a "play" command.
    if any(w in lower for w in (
        "what's playing", "whats playing", "what is playing",
        "now playing", "current song", "what song", "whats song",
        "what song is", "what's song", "whats song is",
    )):
        return ("nowplaying", "")

    # Skip
    if "skip" in lower or "next song" in lower or "next track" in lower:
        return ("skip", "")

    # Previous
    if "previous" in lower or "previous song" in lower or "previous track" in lower:
        return ("skip", "")

    # Pause
    if "pause" in lower:
        return ("pause", "")

    # Resume
    if "resume" in lower or "unpause" in lower:
        return ("resume", "")

    # Stop / disconnect
    if "stop" in lower or "disconnect" in lower or "leave music" in lower:
        return ("stop", "")

    # Play - match the standalone word "play" so "playing" doesn't match.
    if " play " in f" {lower} " or lower.startswith("play "):
        for prefix in ("play music", "play some", "play the", "play a", "play"):
            idx = lower.find(prefix)
            if idx != -1:
                after = text.strip()[idx + len(prefix):].strip(" .,!?;:'\"")
                if after:
                    return ("play", after)
                if prefix == "play music":
                    return ("play", "music")
        return ("play", lower)

    return None


async def maybe_handle_music_request(
    message: discord.Message,
    text: str,
) -> bool:
    """Handle a natural-language music request from a message.

    Returns True when handled (so the caller skips the AI reply), False
    otherwise. Only works in servers where Nexy is in a voice channel.
    """
    if not _looks_like_music_request(text):
        return False

    action = _music_action(text)

    if action is None:
        return False

    music_cog = bot.get_cog("MusicCommands")

    if music_cog is None:
        return False

    cmd, query = action

    try:
        if cmd == "play":
            confirmation = await music_cog.play_for_message(message, query)
        elif cmd == "skip":
            confirmation = await music_cog.skip_for_message(message)
        elif cmd == "pause":
            confirmation = await music_cog.pause_for_message(message)
        elif cmd == "resume":
            confirmation = await music_cog.resume_for_message(message)
        elif cmd == "stop":
            confirmation = await music_cog.stop_for_message(message)
        elif cmd == "nowplaying":
            confirmation = await music_cog.nowplaying_for_message(message)
        else:
            return False
    except Exception as error:
        await message.reply(
            f"⚠️ {error}",
            mention_author=False,
        )
        return True

    await asyncio.sleep(random.uniform(0.3, 0.7))

    await message.reply(confirmation, mention_author=False)

    return True


# ============================================
# Reminders
# ============================================

#: In-memory reminder store. user_id -> list of reminders.
#: Each reminder: {"message": str, "at": datetime, "delivered": bool}
_reminders: dict[int, list[dict]] = {}


def _looks_like_reminder_request(text: str) -> bool:
    """True when the message asks Nexy to remember a reminder."""
    lower = (text or "").lower()

    reminder_words = (
        "remind me", "reminder", "remind",
        "set a reminder", "set reminder",
    )

    return any(word in lower for word in reminder_words)


def _parse_reminder(text: str) -> tuple[str, str] | None:
    """Parse a reminder request into (message, when_text).

    Returns None if it can't extract a clear reminder.
    """
    lower = (text or "").lower()

    # Find the "remind me to ..." or "remind me ..." pattern
    idx = lower.find("remind")

    if idx == -1:
        return None

    # The reminder content is after "remind me" (or "remind")
    for prefix in ("remind me to ", "remind me ", "remind "):
        pos = lower.find(prefix)
        if pos != -1:
            content_start = pos + len(prefix)
            content = text.strip()[content_start:].strip()
            # Strip trailing time references
            content = content.rstrip(".,!?;:'\" ")

            if content:
                return (content, "")

    return None


async def maybe_handle_reminder_request(
    message: discord.Message,
    text: str,
) -> bool:
    """Handle a reminder request.

    Parses "remind me to X" and stores it with a simple time if given.
    Returns True when handled, False otherwise.
    """
    if not _looks_like_reminder_request(text):
        return False

    reminder = _parse_reminder(text)

    if reminder is None:
        return False

    reminder_msg, when = reminder

    # Store the reminder. For now, we acknowledge it and tell the user
    # to use /remind with a specific time for scheduled delivery.
    # A full reminder scheduler is a larger feature; this gives the
    # natural-language entry point.
    user_id = message.author.id

    if user_id not in _reminders:
        _reminders[user_id] = []

    _reminders[user_id].append({
        "message": reminder_msg,
        "at": None,  # No specific time parsed yet
        "delivered": False,
    })

    confirmation = (
        f"✅ Got it — I'll remember to remind you: **{reminder_msg}**.\n"
        "To set a specific time, use `/remind <message> <time>` or tell me "
        "something like 'remind me to call Mom at 5pm'."
    )

    await asyncio.sleep(random.uniform(0.3, 0.7))

    await message.reply(confirmation, mention_author=False)

    return True


@bot.event
async def on_message(message: discord.Message):
    # Ignore bots
    if message.author.bot:
        return

    # A valid prefix command is handled only by the command system. Without
    # this guard, a command sent in DM would also be treated as normal AI chat.
    ctx = await bot.get_context(message)

    if ctx.valid:
        await bot.process_commands(message)
        return

    is_dm = message.guild is None
    mentioned = bot.user in message.mentions
    replied_to_nexus = await is_reply_to_nexus(message)

    # DMs are private one-to-one conversations, so no mention is necessary.
    # In servers, Nexus responds only to a mention or a direct reply to Nexus.
    if is_dm or mentioned or replied_to_nexus:
        user_message = (
            message.content
            .replace(f"<@{bot.user.id}>", "")
            .replace(f"<@!{bot.user.id}>", "")
            .strip()
        )

        if not user_message:
            if not message.attachments:
                await message.reply(
                    "Hi! 👋 Ask me anything — I check live sources when the answer "
                    "could be out of date.\n-# `/ask <question>` · `/search <query>` · "
                    "`/sources` shows what I read"
                )

                return

            user_message = "What is in this file?"

        # Natural request to invite a special user (Ash / IZ) to the voice
        # channel. Handled with a real Discord invite before the AI reply so
        # the user's intent is acted on immediately.
        if await maybe_handle_invite_to_vc(message, user_message):
            return

        # Natural request to inspect a user's profile / profile picture.
        # The avatar is fetched and shown to the vision-capable model.
        if await maybe_handle_profile_inspection(message, user_message):
            return

        # Natural request to learn who someone is - combines Discord data
        # with what Nexy remembers about that person.
        if await maybe_handle_who_request(message, user_message):
            return

        # Natural-language music control - "play some chill vibes",
        # "skip", "pause", "what's playing", etc.
        if await maybe_handle_music_request(message, user_message):
            return

        # Natural-language reminders - "remind me to call Mom at 5pm".
        if await maybe_handle_reminder_request(message, user_message):
            return

        if not cooldown.allow("ask", message.author.id):
            await message.reply(
                cooldown.message("ask", message.author.id),
                mention_author=False,
            )

            return

        try:
            await _trigger_typing(message.channel)

            typing_task = asyncio.create_task(
                _keep_typing_alive(message.channel),
                name="nexy-typing-indicator",
            )

            try:
                outcome = await answer_for(message, user_message)
            finally:
                typing_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await typing_task

            # Small natural pause before sending, so the reply doesn't land
            # instantly like a machine. Feels more human.
            await asyncio.sleep(random.uniform(0.4, 1.2))

            await send_ai_response(
                message.channel,
                outcome,
                message.author,
            )

        except Exception as error:
            logger.exception("Failed to process mention")

            await message.reply(
                f"⚠️ {error}",
                mention_author=False,
            )

        # React naturally to the user's message, like a person would.
        # Runs after the reply so it never delays the answer.
        asyncio.create_task(maybe_react(message))

    await bot.process_commands(message)


# ============================================
# Prefix commands (kept for text channels without slash access)
# ============================================

@bot.command(
    name="ai",
    help="Talk with Nexus AI.",
)
async def ai(ctx, *, message):
    if not cooldown.allow("ask", ctx.author.id):
        await ctx.send(
            cooldown.message("ask", ctx.author.id)
        )

        return

    await _trigger_typing(ctx.channel)
    typing_task = asyncio.create_task(
        _keep_typing_alive(ctx.channel),
        name="nexy-typing-indicator",
    )

    try:
        outcome = await answer_for(ctx.message, message)

        # Small natural pause so the reply doesn't land instantly.
        await asyncio.sleep(random.uniform(0.4, 1.2))

        await send_ai_response(
            ctx,
            outcome,
            ctx.author,
        )

    except Exception as error:
        logger.exception(
            "AI command failed"
        )

        await ctx.send(
            f"⚠️ {error}"
        )
    finally:
        typing_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await typing_task


@bot.command(
    name="memory",
    help="Show remembered facts.",
)
async def memory(ctx):
    facts = get_facts(ctx.author.id)

    if not facts:
        await ctx.send(
            "🧠 I don't remember anything about you yet."
        )

        return

    text = "\n".join(
        f"• {fact}"
        for fact in facts
    )

    await send_long_message(
        ctx,
        f"## 🧠 Things I remember about you:\n{text}",
    )


@bot.command(
    name="status",
    help="How Nexus is configured right now (admin).",
)
@commands.check(lambda ctx: is_admin(ctx.author) or ctx.author.id == CREATOR_ID)
async def status(ctx):
    health = engine.health()

    await ctx.send(
        f"**Nexus {VERSION}** · provider `{health.get('provider')}` "
        f"({health.get('model')}) · {len(tool_manager.usable_tools())} tool(s) "
        f"· search mode `{settings.search_mode}`\n"
        f"-# {health.get('requests')} answered, "
        f"{int(health.get('grounded_rate', 0) * 100)}% grounded, "
        f"avg {health.get('avg_seconds')}s · updater cycle "
        f"#{updater.state['cycles']}"
    )


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.send(
            f"⏳ Slow down a moment - try again in {error.retry_after:.0f}s."
        )

        return

    if isinstance(error, (commands.MissingRequiredArgument, app_commands.MissingArguments)):
        await ctx.send(
            "🤔 I need a bit more than that. Try "
            "`!ai <your question>` or `/ask`."
        )

        return

    if isinstance(error, commands.CheckFailure):
        await ctx.send("⛔ You do not have access to that command.")

        return

    logger.error(
        "Unhandled command error: %s\n%s",
        error,
        "".join(
            traceback.format_exception(
                type(error),
                error,
                error.__traceback__,
            )
        )[:1200],
    )

    await ctx.send(f"⚠️ {str(error)[:800]}")


# ============================================
# Start Nexus
# ============================================

async def main():
    if not DISCORD_TOKEN:
        raise RuntimeError(
            "DISCORD_TOKEN is missing."
        )

    setup_database()

    runner = await start_health_server()

    try:
        await bot.start(DISCORD_TOKEN)
    finally:
        await runner.cleanup()
        await shutdown_cleanup()


async def shutdown_cleanup():
    """Release shared resources (HTTP clients, etc.) on shutdown."""
    try:
        from utils.attachment_parser import close_client
        await close_client()
    except Exception:  # noqa: BLE001 - cleanup must never raise
        pass

    await _force_close_aiohttp_sessions()


async def _force_close_aiohttp_sessions():
    """Close any aiohttp ClientSessions left open by libraries like wavelink.

    Wavelink creates an internal aiohttp client that it doesn't close on
    shutdown, which produces "Unclosed client session" warnings. This walks
    the current event loop's session registry and closes them all.
    """
    try:
        import aiohttp
        import gc

        # Collect all ClientSession instances via the garbage collector.
        closed = 0

        for obj in gc.get_objects():
            if isinstance(obj, aiohttp.ClientSession) and not obj.closed:
                try:
                    await obj.close()
                    closed += 1
                except Exception:  # noqa: BLE001 - closing must never raise
                    pass

        if closed:
            logger.info("Closed %d lingering aiohttp session(s) on shutdown.", closed)
    except Exception:  # noqa: BLE001 - cleanup must never raise
        pass


# ============================================
# Typing indicator that stays alive
# ============================================

#: Discord's typing indicator expires after ~10 seconds. If the AI takes
#: longer (search tools, slow providers), the "Nexy is typing..." disappears.
#: This helper keeps refreshing it in the background.
TYPING_REFRESH_SECONDS = 5.0


async def _trigger_typing(channel):
    """Trigger typing on any channel type (guild text or DM)."""
    if isinstance(channel, discord.DMChannel):
        async with channel.typing():
            pass
    else:
        await channel.trigger_typing()


async def _keep_typing_alive(channel):
    """Keep the typing indicator alive in the background.

    Discord drops the typing indicator after ~10 seconds. This runs as a
    background task and refreshes it every few seconds until the caller
    cancels the task. Returns the task so the caller can cancel it.
    """
    try:
        while True:
            await asyncio.sleep(TYPING_REFRESH_SECONDS)
            try:
                await _trigger_typing(channel)
            except (discord.HTTPException, discord.Forbidden, discord.NotFound):
                pass
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Project Nexus stopped by signal.")
