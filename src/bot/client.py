"""
Discord Bot Client - Main bot setup and event handling
"""

import asyncio
import logging
import time
from collections import deque
from typing import Any, Deque, Dict, Optional

import discord
from discord.ext import commands

from src.config import AppConfig, get_system_prompt, load_config
from src.bot.commands.image import ImageCommands
from src.bot.commands.market import MarketCommands
from src.bot.commands.system import SystemCommands
from src.bot.commands.cost import build_cost_commands
from src.bot.commands.death import DeathCommands
from src.bot.commands.memory import MemoryCommands
from src.bot.commands.wikicount import WikiCountCommands
from src.bot.handlers.mention import HISTORY_WINDOW_SECONDS, Reaction
from src.services.model_catalog import is_model_unavailable
from src.telemetry import instrument_command_tree
from src.utils.git_utils import get_current_commit_hash

logger = logging.getLogger(__name__)

# How many mentions one allowed bot (ALLOWED_BOT_IDS) gets answered in an hour. Bounds the cost of
# two bots answering each other in a loop; a bot playing the trading game needs far fewer.
BOT_MENTIONS_PER_HOUR = 20


class DiscordBotClient:
    """Main Discord bot client with event handling and command setup."""

    def __init__(self, *, config: Optional[AppConfig] = None, services: Any):
        self.config = config or load_config()
        self.services = services
        self.mention_handler = services.mention_handler

        # on_ready fires again on every gateway reconnect; this flag ensures
        # once-only work (command sync, service starts, announcements) only
        # runs on the first ready event.
        self._ready_once_completed = False
        # When each allowed bot's recent mentions were answered, for BOT_MENTIONS_PER_HOUR.
        self._bot_mention_times: Dict[int, Deque[float]] = {}

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        self.bot = commands.Bot(command_prefix="/", intents=intents)
        instrument_command_tree(self.bot.tree)
        self._shutdown_started = False
        for service in (self.services.gemini_service, self.services.anthropic_service):
            service.set_bot_id_loader(lambda: self.bot.user.id if self.bot.user else None)
        self.services.paste_service.set_name_resolver(self._user_name)
        self.services.restart_handler.set_shutdown_callback(self.shutdown)

        self._load_saved_state()
        self._set_current_git_sha()
        self.services.auto_update_service.set_restart_callback(self.services.restart_handler.perform_restart)
        self.services.announcement_service.set_bot(self.bot)
        self.services.death_service.set_bot(self.bot)

        # The nightly user-memory job
        if getattr(self.services, "memory_service", None) is not None:
            self.services.memory_service.set_bot(self.bot)

        # Reminders post themselves when due, then hand any task to the mention handler
        if getattr(self.services, "reminder_service", None) is not None:
            self.services.reminder_service.set_bot(self.bot)
            self.services.reminder_service.set_task_runner(self._run_reminder_task)

        self._setup_events()
        self._setup_commands()

    def _load_saved_state(self) -> None:
        """Load any saved state from previous restart."""
        try:
            if self.services.state_service.load_restart_state():
                logger.info("Restored the state saved before the last restart")
            else:
                logger.info("No saved state from a restart; starting fresh")
        except Exception as e:
            logger.error("Couldn't restore the saved state, starting fresh: %s", e, exc_info=True)

    def _set_current_git_sha(self) -> None:
        """Record the running commit, unless a SHA was restored from before the restart.

        A restored SHA is the previous process's: the announcement service compares it with
        the running commit to decide what to announce, then updates it.
        """
        try:
            current_sha = get_current_commit_hash()
            if current_sha:
                if not self.services.state_service.get_last_git_sha():
                    self.services.state_service.set_last_git_sha(current_sha)
                    logger.info("Set initial git SHA: %s", current_sha[:7])
                else:
                    logger.debug(
                        "Current git SHA: %s, preserving previous SHA for comparison", current_sha[:7])
            else:
                logger.warning("Could not determine current git SHA")
        except Exception as e:
            logger.error("Error setting current git SHA: %s", e, exc_info=True)

    async def _send_update_announcement_if_needed(self) -> None:
        """Send update announcement if this was a restart."""
        try:
            # Nothing to announce to if no channel is active.
            active_channels = self.services.state_service.get_active_channels()
            if not active_channels:
                logger.info(
                    "No active channels found, skipping update announcement")
                return

            # Give the bot a moment to finish connecting.
            await asyncio.sleep(2)

            was_manual = self._check_for_restart_info()
            await self.services.announcement_service.announce_update(was_manual=was_manual)
            logger.info(
                "Sent update announcements to active channels (manual: %s)", was_manual)

        except Exception as e:
            logger.error("Error sending update announcement: %s", e, exc_info=True)

    def _check_for_restart_info(self) -> bool:
        """True if the previous process was restarted manually (/restart)."""
        return bool(self.services.state_service.restart_info.get("manual_restart", False))

    def _setup_events(self) -> None:
        """Set up Discord event handlers."""

        @self.bot.event
        async def on_connect():
            logger.info("Connected to Discord")

        @self.bot.event
        async def on_ready():
            # on_ready re-fires on every gateway reconnect — skip the
            # once-only setup (command sync is a rate-limited API call, and
            # services must not be started twice).
            if self._ready_once_completed:
                logger.info(
                    "on_ready fired again (gateway reconnect), skipping one-time setup")
                return
            self._ready_once_completed = True

            # This runs once, so each step is on its own: a step that fails (Discord 5xx on the
            # sync, the webhook port in use) mustn't leave the ones after it never started.
            async def step(name: str, run: Any) -> None:
                try:
                    result = run()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    logger.exception("Startup step failed: %s", name)

            async def sync_commands() -> None:
                # Guild-specific if configured (instant), otherwise global (can take up to 1 hour)
                if self.config.discord_guild_id:
                    guild = discord.Object(id=int(self.config.discord_guild_id))
                    self.bot.tree.copy_global_to(guild=guild)
                    await self.bot.tree.sync(guild=guild)
                    logger.info("Commands synced instantly to guild %s", self.config.discord_guild_id)
                else:
                    await self.bot.tree.sync()
                    logger.info("Commands synced globally (may take up to 1 hour to propagate)")

            # The queue first: without it no mention is answered.
            await step("message queue", self.services.queue_service.start)
            await step("command sync", sync_commands)
            if getattr(self.services, "package_update_service", None) is not None:
                await step("package update checks", self.services.package_update_service.start)
            await step("death service", self.services.death_service.start)

            if getattr(self.services, "memory_service", None) is not None:
                await step("memory service", self.services.memory_service.start)

            if getattr(self.services, "reminder_service", None) is not None:
                await step("reminder service", self.services.reminder_service.start)

            if getattr(self.services, "paper_trading_service", None) is not None:
                await step("paper trading", self.services.paper_trading_service.start)

            # Read the IRC log's dates and top speakers now, not on the first mention.
            if hasattr(self.mention_handler, "warm_up"):
                await step("IRC log warm-up", self.mention_handler.warm_up)

            logger.info("Logged in to Discord as %s in %s guild(s)", self.bot.user, len(self.bot.guilds))

            # Send update announcement if this was a restart
            await self._send_update_announcement_if_needed()

            logger.info("Bot ready")

        @self.bot.event
        async def on_disconnect():
            logger.warning(
                "Disconnected from Discord, attempting to reconnect")

        @self.bot.event
        async def on_resumed():
            logger.info("Resumed the Discord gateway session")

        @self.bot.event
        async def on_message(message: discord.Message):
            await self._handle_message(message)

        @self.bot.event
        async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
            await self._handle_reaction(payload)

    def _setup_commands(self) -> None:
        """Set up Discord slash commands."""
        image_commands = ImageCommands(
            self.bot,
            state_service=self.services.state_service,
            message_service=self.services.message_service,
            gemini_service=self.services.gemini_service,
            default_image_model=self.config.default_image_model,
        )
        image_commands.setup_commands()

        system_commands = SystemCommands(
            self.bot,
            queue_service=self.services.queue_service,
            state_service=self.services.state_service,
            auto_update_service=self.services.auto_update_service,
            system_prompt_loader=lambda: get_system_prompt(self.config.system_prompt_path),
            default_model=self.config.default_model,
        )
        system_commands.setup_commands()

        death_commands = DeathCommands(
            self.bot,
            state_service=self.services.state_service,
            death_channel_id=self.config.death_channel_id,
            death_service=self.services.death_service,
        )
        death_commands.setup_commands()

        wikicount_commands = WikiCountCommands(
            self.bot,
            death_service=self.services.death_service,
            state_service=self.services.state_service,
        )
        wikicount_commands.setup_commands()

        cost_commands = build_cost_commands(self.bot, getattr(self.services, "cost_store", None))
        if cost_commands is not None:
            cost_commands.setup_commands()

        if getattr(self.services, "memory_service", None) is not None:
            memory_commands = MemoryCommands(
                self.bot,
                memory_service=self.services.memory_service,
                memory_store=self.services.memory_store,
                paste_service=self.services.paste_service,
            )
            memory_commands.setup_commands()

        if getattr(self.services, "paper_trading_service", None) is not None:
            MarketCommands(self.bot, paper_trading_service=self.services.paper_trading_service).setup_commands()

    def _user_name(self, user_id: int, guild_id: Optional[int] = None) -> Optional[str]:
        """What a Discord user is called: their nickname in server ``guild_id`` (where the paste is
        posted, so it matches the names the model was given), else in any server the bot shares
        with them, else their display name. None for someone the bot has never seen."""
        here = self.bot.get_guild(guild_id) if guild_id is not None else None
        guilds = [here, *(g for g in self.bot.guilds if g is not here)] if here is not None else self.bot.guilds
        for guild in guilds:
            member = guild.get_member(user_id)
            if member is not None:
                return member.display_name
        user = self.bot.get_user(user_id)
        return user.display_name if user is not None else None

    def _channel_model(self, channel: Any) -> str:
        """The model a channel answers with: its ``/model``, or the default if that's unset or unavailable."""
        model = self.services.state_service.get_model(channel.id) or self.config.default_model
        if is_model_unavailable(model, self.config):
            logger.info("Model %s for #%s is unavailable; using %s", model, channel, self.config.default_model)
            model = self.config.default_model
        return model

    async def _run_reminder_task(self, reminder: Any, request: discord.Message) -> None:
        """Answer a due reminder's task in its channel, queued like a mention."""
        if self.bot.user is None:
            return
        queued = await self.mention_handler.queue_reminder_task(
            reminder, request, self.bot.user, self._channel_model(request.channel))
        if not queued:
            logger.warning("[reminder] Couldn't queue the task of #%s: the channel's queue is full", reminder.id)

    async def _handle_message(self, message: discord.Message) -> None:
        """
        Handle incoming Discord messages.

        Args:
            message: The Discord message to handle
        """
        # Ignore DMs, and bots other than the ones ALLOWED_BOT_IDS lets in
        if not isinstance(message.channel, discord.TextChannel):
            return
        if message.author.bot and not self._allowed_bot_message(message):
            return

        if self.bot.user and self.bot.user in message.mentions and self.config.reply_to_mentions:
            model = self._channel_model(message.channel)

            queued = await self.mention_handler.queue_mention(message, self.bot.user, model)

            if not queued:
                logger.warning(
                    "Failed to queue mention from %s in #%s - queue may be full", message.author, message.channel
                )
                try:
                    await self.services.message_service.send_channel_reply(
                        message.channel,
                        "I'm too backed up in this channel to take that right now. Mention me again in a bit."
                    )
                except Exception as e:
                    logger.warning("Couldn't tell #%s the queue is full: %s", message.channel, e)

        # Ensure other commands are still processed
        await self.bot.process_commands(message)

    def _allowed_bot_message(self, message: discord.Message) -> bool:
        """Whether a bot's message is let through: the bot is in ALLOWED_BOT_IDS, it isn't this bot,
        and, when it mentions this bot, it's had fewer than BOT_MENTIONS_PER_HOUR answered this hour."""
        author_id = message.author.id
        if author_id not in getattr(self.config, "allowed_bot_ids", ()):
            return False
        if self.bot.user is None or author_id == self.bot.user.id:
            return False
        if self.bot.user not in message.mentions:
            return True
        times = self._bot_mention_times.setdefault(author_id, deque())
        now = time.monotonic()
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= BOT_MENTIONS_PER_HOUR:
            logger.warning("Ignoring a mention from bot %s in #%s: it's had %s answered this hour",
                           message.author, message.channel, BOT_MENTIONS_PER_HOUR)
            return False
        times.append(now)
        return True

    async def _handle_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        """Hand a reaction to one of the bot's recent messages to the mention handler.

        Only while the channel's history window is open (the prompt cache is warm), and only
        for people's reactions in a server's text channel. The model may then say something
        or nothing.
        """
        bot_user = self.bot.user
        if (bot_user is None or not self.config.reply_to_mentions or payload.guild_id is None
                or payload.user_id == bot_user.id or payload.message_author_id != bot_user.id
                or (payload.member is not None and payload.member.bot)):
            return
        if time.time() - discord.utils.snowflake_time(payload.message_id).timestamp() > HISTORY_WINDOW_SECONDS:
            return
        if not self.mention_handler.reaction_window_open(payload.channel_id):
            return
        channel = self.bot.get_channel(payload.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        user = payload.member or channel.guild.get_member(payload.user_id)
        if user is None:
            return
        message = discord.utils.get(self.bot.cached_messages, id=payload.message_id)
        if message is None:
            try:
                message = await channel.fetch_message(payload.message_id)
            except discord.HTTPException as e:
                logger.warning("Couldn't fetch message %s that %s reacted to: %s", payload.message_id, user, e)
                return
        logger.info("%s reacted %s to message %s in #%s", user, payload.emoji, payload.message_id, channel)
        self.mention_handler.add_reaction(
            message, Reaction(user=user, emoji=payload.emoji), bot_user, self._channel_model(channel))

    async def shutdown(self) -> None:
        """Shut down services, then the Discord connection (which ends ``run``). Idempotent."""
        if self._shutdown_started:
            return
        self._shutdown_started = True
        from src.startup import shutdown_services

        await shutdown_services(self.services)
        if not self.bot.is_closed():
            await self.bot.close()
        logger.info("Bot shutdown complete.")

    def run(self) -> None:
        """Start the Discord bot; returns once the bot has been closed."""
        logger.info("Starting the Discord bot")
        self.bot.run(self.config.discord_bot_token)
