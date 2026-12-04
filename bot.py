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
import importlib
import math
import os
import pkgutil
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
        print("=" * 40)

        try:
            updater.start()
        except Exception as error:  # noqa: BLE001 - chat must work without it
            logger.warning("Self-update loop did not start: %s", error)

    async def close(self):
        await updater.stop()

        await super().close()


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

    Fetches the target user's avatar as an inline image and supplies profile
    metadata so the vision-capable model can actually see and describe the
    profile picture. Returns True when handled (so the caller skips the
    normal AI reply), False otherwise.
    """
    if not _looks_like_profile_request(text):
        return False

    target_id = _profile_target_id(message)

    if target_id is None:
        return False

    # Find the member/user object to pull avatar + profile metadata from.
    member = None
    if message.guild is not None:
        member = message.guild.get_member(target_id)

    user = member if member is not None else message.author

    avatar_url = None
    try:
        avatar_url = user.display_avatar.url
    except Exception:  # noqa: BLE001 - avatar URL may be unavailable
        avatar_url = None

    # Build profile metadata text.
    meta_lines = [
        f"Profile metadata for user {user.id}:",
        f"- username: {getattr(user, 'name', 'unknown')}",
    ]

    discriminator = getattr(user, "discriminator", None)

    if discriminator and discriminator != "0":
        meta_lines.append(f"- discriminator: {discriminator}")

    meta_lines.append(f"- display name: {getattr(user, 'display_name', 'unknown')}")

    joined = getattr(member, "joined_at", None) if member is not None else None

    if joined is not None:
        meta_lines.append(f"- joined this server: {joined.strftime('%Y-%m-%d')}")

    banner_url = getattr(user, "banner_url", None)

    if banner_url:
        meta_lines.append(f"- banner url: {banner_url}")

    meta_lines.append(
        "Describe what you can see in the profile picture and summarize the "
        "profile details. Be honest about what the image actually shows."
    )

    profile_context = "\n".join(meta_lines)

    extra_attachments: list[dict] = []

    if avatar_url:
        extra_attachments.append({
            "url": avatar_url,
            "filename": "profile_picture.png",
            "content_type": "image/png",
        })

    # No avatar to show: still answer from the metadata alone.
    if not extra_attachments:
        profile_context += "\n\n(No profile picture was available to display.)"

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

    await send_ai_response(message.channel, outcome, message.author)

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

        if not cooldown.allow("ask", message.author.id):
            await message.reply(
                cooldown.message("ask", message.author.id),
                mention_author=False,
            )

            return

        try:
            async with message.channel.typing():
                outcome = await answer_for(message, user_message)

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

    async with ctx.typing():
        try:
            outcome = await answer_for(ctx.message, message)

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


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Project Nexus stopped by signal.")
