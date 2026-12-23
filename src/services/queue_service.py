"""
Per-channel FIFO message queue service for the Discord bot.

This service provides a queue-based message processing system to ensure:
- Messages are processed one at a time *per channel* (FIFO order)
- Different channels process concurrently (not blocked by each other)
- No race conditions between concurrent requests in the same channel
- Proper error handling and logging
- Graceful shutdown capabilities
"""

import asyncio
import contextvars
import logging
from typing import Dict, Any, Callable, Awaitable, List, Optional
from dataclasses import dataclass, field
from enum import Enum
import discord

from src.utils.discord_error_utils import concise_error, is_discord_server_error

logger = logging.getLogger(__name__)

# How long stop() waits for workers to finish everything already queued (a mention
# reply can take a minute with search) before cancelling them.
STOP_TIMEOUT_SECONDS = 25.0
# How long stop() then spends telling channels about the messages it didn't get to. Together
# with closing the clients, both must fit in the 35s grizzly gives the bot after SIGTERM before
# hanging it up (jobepanel, servers/grizzly/deployd/tmux-stop).
STOP_NOTICE_TIMEOUT_SECONDS = 5.0


class MessageType(Enum):
    """Types of messages that can be queued."""

    MENTION = "mention"
    COMMAND = "command"
    SHUTDOWN = "shutdown"
    RESTART = "restart"


async def _shutdown_handler() -> None:
    """Placeholder for shutdown messages; the worker stops before calling it."""


@dataclass
class QueuedMessage:
    """Represents a message in the processing queue."""

    message_type: MessageType
    handler: Callable[..., Awaitable[None]]
    channel_id: int = 0
    discord_message: Optional[discord.Message] = None
    bot_user: Optional[discord.User] = None
    model: Optional[str] = None
    interaction: Optional[discord.Interaction] = None
    args: tuple = ()
    kwargs: dict = field(default_factory=dict)


class QueueService:
    """Per-channel FIFO message queue service for processing bot messages."""

    def __init__(self, max_queue_size: int = 100):
        """
        Initialize the queue service.

        Args:
            max_queue_size: Maximum number of messages to queue per channel
        """
        self._max_queue_size = max_queue_size
        self._channel_queues: Dict[int, asyncio.Queue[QueuedMessage]] = {}
        self._channel_workers: Dict[int, asyncio.Task] = {}
        # The message each channel's worker is on; still here after a worker was cancelled mid-message.
        self._in_flight: Dict[int, QueuedMessage] = {}
        self._is_running = False
        self._stats = {
            "messages_processed": 0,
            "messages_failed": 0,
            "queue_overflows": 0}

        logger.info(
            "QueueService initialized with max queue size per channel: %s", max_queue_size)

    async def start(self) -> None:
        """Start the queue service (enables accepting messages)."""
        if self._is_running:
            logger.warning("QueueService is already running")
            return

        self._is_running = True
        logger.info("QueueService started")

    async def stop(self) -> None:
        """Stop taking messages, finish the ones already queued, then stop the workers.

        Whatever isn't done after ``STOP_TIMEOUT_SECONDS`` is cancelled, and whoever
        asked is told it won't be answered.
        """
        if not self._is_running:
            logger.warning("QueueService is not running")
            return

        logger.info("Stopping QueueService...")
        self._is_running = False

        for channel_id, queue in self._channel_queues.items():
            try:
                shutdown_msg = QueuedMessage(
                    message_type=MessageType.SHUTDOWN,
                    handler=_shutdown_handler,
                    channel_id=channel_id,
                )
                queue.put_nowait(shutdown_msg)
            except asyncio.QueueFull:
                # No room for the signal, and no need: the worker isn't waiting for a
                # message, and it stops by itself once the queue is empty.
                logger.debug("Queue full for channel %s; its worker stops once it's empty", channel_id)

        if self._channel_workers:
            workers = list(self._channel_workers.values())
            try:
                await asyncio.wait_for(
                    asyncio.gather(*workers, return_exceptions=True),
                    timeout=STOP_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Channel workers did not complete within timeout, cancelling")
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await self._report_unfinished()

        self._channel_queues.clear()
        self._channel_workers.clear()
        self._in_flight.clear()
        logger.info("QueueService stopped")

    async def _report_unfinished(self) -> None:
        """Log and tell people about the messages a timed-out ``stop`` leaves undone."""
        notices: List[Awaitable[None]] = []
        for channel_id, queue in self._channel_queues.items():
            unfinished = [self._in_flight[channel_id]] if channel_id in self._in_flight else []
            while not queue.empty():
                unfinished.append(queue.get_nowait())
            # A reaction turn is queued as a mention of the bot's own message: nobody is waiting for it.
            mentions = [
                m.discord_message for m in unfinished
                if m.message_type == MessageType.MENTION and m.discord_message is not None
                and m.discord_message.author != m.bot_user
            ]
            interactions = [
                m.interaction for m in unfinished
                if m.message_type == MessageType.COMMAND and m.interaction is not None
            ]
            if not mentions and not interactions:
                continue
            logger.warning("Stopping with %s mentions and %s commands unanswered in channel %s",
                           len(mentions), len(interactions), channel_id)
            if mentions:
                what = "your last message" if len(mentions) == 1 else f"the last {len(mentions)} messages"
                notices.append(mentions[0].channel.send(
                    f"I'm restarting and didn't get to {what} here. Mention me again in a minute."))
            notices += [
                interaction.followup.send("I'm restarting and didn't get to this. Try again in a minute.",
                                          ephemeral=True)
                for interaction in interactions
            ]
        if not notices:
            return
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*notices, return_exceptions=True), timeout=STOP_NOTICE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Ran out of time telling channels about unanswered messages")
            return
        for result in results:
            if isinstance(result, Exception):
                logger.warning("Couldn't tell a channel about its unanswered messages: %s", concise_error(result))

    def _ensure_channel_worker(self, channel_id: int) -> asyncio.Queue:
        """
        Ensure a queue and worker exist for the given channel.

        Args:
            channel_id: The Discord channel ID

        Returns:
            The asyncio.Queue for the channel
        """
        if channel_id not in self._channel_queues:
            self._channel_queues[channel_id] = asyncio.Queue(
                maxsize=self._max_queue_size)

        worker = self._channel_workers.get(channel_id)
        if worker is None or worker.done():
            if worker is not None and worker.done():
                logger.warning(
                    "Worker for channel %s died, respawning", channel_id)
            # In an empty context: the worker outlives whatever queued its first item, and would
            # otherwise file every later mention in the channel under that command's trace.
            self._channel_workers[channel_id] = asyncio.create_task(
                self._process_channel_messages(channel_id), context=contextvars.Context())
            logger.debug(
                "Created queue and worker for channel %s", channel_id)

        return self._channel_queues[channel_id]

    async def queue_mention(
        self,
        message: discord.Message,
        bot_user: discord.User,
        model: str,
        handler: Callable[[discord.Message, discord.User, str], Awaitable[None]],
    ) -> bool:
        """
        Queue a mention message for per-channel processing.

        Args:
            message: Discord message containing the mention
            bot_user: Bot user object
            model: Model to use for response
            handler: Async handler function to process the mention

        Returns:
            True if message was queued successfully, False if queue is full
        """
        if not self._is_running:
            logger.error("Cannot queue message: QueueService is not running")
            return False

        channel_id = message.channel.id
        queue = self._ensure_channel_worker(channel_id)

        queued_msg = QueuedMessage(
            message_type=MessageType.MENTION,
            handler=handler,
            channel_id=channel_id,
            discord_message=message,
            bot_user=bot_user,
            model=model,
        )

        try:
            queue.put_nowait(queued_msg)
            logger.debug(
                "Queued mention from %s in #%s (channel queue %s)", message.author, message.channel, channel_id
            )
            return True
        except asyncio.QueueFull:
            self._stats["queue_overflows"] += 1
            logger.warning(
                "Channel %s queue full, dropping message from %s", channel_id, message.author
            )
            return False

    async def queue_command(self,
                            interaction: discord.Interaction,
                            handler: Callable[...,
                                              Awaitable[None]],
                            *args,
                            **kwargs) -> bool:
        """
        Queue a command for per-channel processing.

        Args:
            interaction: Discord interaction object
            handler: Async handler function to process the command
            *args: Positional arguments for the handler
            **kwargs: Keyword arguments for the handler

        Returns:
            True if command was queued successfully, False if queue is full
        """
        if not self._is_running:
            logger.error("Cannot queue command: QueueService is not running")
            return False

        channel_id = interaction.channel.id
        queue = self._ensure_channel_worker(channel_id)

        queued_msg = QueuedMessage(
            message_type=MessageType.COMMAND,
            handler=handler,
            channel_id=channel_id,
            interaction=interaction,
            args=args,
            kwargs=kwargs,
        )

        try:
            queue.put_nowait(queued_msg)
            logger.debug(
                "Queued command from %s in #%s (channel queue %s)", interaction.user, interaction.channel, channel_id
            )
            return True
        except asyncio.QueueFull:
            self._stats["queue_overflows"] += 1
            logger.warning(
                "Channel %s queue full, dropping command from %s", channel_id, interaction.user
            )
            return False

    async def queue_restart(
        self,
        handler: Callable[[],
                          Awaitable[None]]) -> bool:
        """
        Queue a restart on the system (channel 0) worker.

        The handler only prepares the restart and schedules shutdown; the
        other channels' workers finish their current message during shutdown.

        Args:
            handler: Async handler function to process the restart

        Returns:
            True if restart was queued successfully, False if queue is full
        """
        if not self._is_running:
            logger.error("Cannot queue restart: QueueService is not running")
            return False

        # Use channel_id 0 for system-level operations
        queue = self._ensure_channel_worker(0)

        queued_msg = QueuedMessage(
            message_type=MessageType.RESTART,
            handler=handler,
            channel_id=0,
        )

        try:
            queue.put_nowait(queued_msg)
            logger.info("Queued restart signal")
            return True
        except asyncio.QueueFull:
            self._stats["queue_overflows"] += 1
            logger.warning("Queue full, dropping restart signal")
            return False

    async def _process_channel_messages(self, channel_id: int) -> None:
        """
        Message processing loop for a single channel.

        Args:
            channel_id: The channel ID this worker processes
        """
        logger.debug("Channel %s processing loop started", channel_id)
        queue = self._channel_queues[channel_id]

        # After stop() clears _is_running the worker still finishes what was already queued.
        while self._is_running or not queue.empty():
            try:
                queued_msg = await queue.get()

                if queued_msg.message_type == MessageType.SHUTDOWN:
                    logger.debug(
                        "Channel %s received shutdown signal", channel_id)
                    queue.task_done()
                    break

                # A restart runs here, not through _handle_queued_message: it isn't a
                # message to count or to blame on a user.
                if queued_msg.message_type == MessageType.RESTART:
                    logger.info("Received restart signal")
                    await queued_msg.handler()
                    queue.task_done()
                    continue

                self._in_flight[channel_id] = queued_msg
                await self._handle_queued_message(queued_msg)
                self._in_flight.pop(channel_id, None)
                queue.task_done()

            except asyncio.CancelledError:
                logger.debug(
                    "Channel %s processing loop cancelled", channel_id)
                break
            except Exception as e:
                # Catch *everything* else (discord.HTTPException, KeyError, ...)
                # so an unexpected error can never kill the channel worker.
                if is_discord_server_error(e):
                    logger.error(
                        "Discord API server error in channel %s processing loop: %s. This is a Discord-side outage; the worker is still running and will keep processing new messages.", channel_id, concise_error(e)
                    )
                else:
                    logger.error(
                        "Error in channel %s processing loop: %s", channel_id, e,
                        exc_info=True)
                self._stats["messages_failed"] += 1

        logger.debug("Channel %s processing loop ended", channel_id)

    async def _handle_queued_message(self, queued_msg: QueuedMessage) -> None:
        """
        Handle a single queued message.

        Args:
            queued_msg: The queued message to process
        """
        start_time = asyncio.get_event_loop().time()

        try:
            if queued_msg.message_type == MessageType.MENTION:
                logger.debug(
                    "Processing %s message from %s", queued_msg.message_type.value, getattr(queued_msg.discord_message, "author", None)
                )
            elif queued_msg.message_type == MessageType.COMMAND:
                logger.debug(
                    "Processing %s from %s", queued_msg.message_type.value, getattr(queued_msg.interaction, "user", None)
                )

            if queued_msg.message_type == MessageType.MENTION:
                await queued_msg.handler(queued_msg.discord_message, queued_msg.bot_user, queued_msg.model)
            elif queued_msg.message_type == MessageType.COMMAND:
                await queued_msg.handler(queued_msg.interaction, *queued_msg.args, **queued_msg.kwargs)

            processing_time = asyncio.get_event_loop().time() - start_time
            self._stats["messages_processed"] += 1

            logger.debug("Processed message in %.2fs", processing_time)

        except Exception as e:
            # Catch *everything* (discord.HTTPException, KeyError, ...) so a
            # misbehaving handler can never propagate up and kill the worker.
            self._stats["messages_failed"] += 1
            if queued_msg.message_type == MessageType.MENTION:
                user_info = f"{getattr(queued_msg.discord_message, "author", None)}"
            elif queued_msg.message_type == MessageType.COMMAND:
                user_info = f"{getattr(queued_msg.interaction, "user", None)}"
            else:
                user_info = "unknown"

            if is_discord_server_error(e):
                logger.error(
                    "Discord API server error while processing %s from %s: %s. This is a Discord-side outage; the bot is still running and will handle new messages normally.", queued_msg.message_type.value, user_info, concise_error(e)
                )
            else:
                logger.error(
                    "Error processing %s from %s: %s", queued_msg.message_type.value, user_info, e,
                    exc_info=True,
                )

    def get_queue_size(self) -> int:
        """Get total queue size across all channels."""
        return sum(q.qsize() for q in self._channel_queues.values())

    def get_stats(self) -> Dict[str, Any]:
        """
        Get queue processing statistics.

        Returns:
            Dictionary with processing statistics
        """
        return {
            "is_running": self._is_running,
            "total_queue_size": self.get_queue_size(),
            "active_channels": len(self._channel_queues),
            "max_queue_size_per_channel": self._max_queue_size,
            **self._stats,
        }

    def is_running(self) -> bool:
        """Check if the queue service is running."""
        return self._is_running

