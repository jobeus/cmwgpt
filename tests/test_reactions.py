"""Tests for reaction turns: a reaction to one of the bot's messages while the prompt cache is warm."""

import asyncio
import io
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import fakeredis
from PIL import Image

from src.bot.client import DiscordBotClient
from src.bot.handlers import mention
from src.bot.handlers.mention import (
    NO_REPLY, MentionHandler, Reaction, emoji_label, is_no_reply,
)
from src.services.cost_service import CLAUDE_DIRECT, CostStore, cost_day, record_cost, set_cost_store
from src.utils.discord_helper import EMOJI_BACKGROUND, flatten_emoji

BOT_ID = 999
CUSTOM = discord.PartialEmoji(name="kekw", id=111222333)
JOY = discord.PartialEmoji(name="😂")


def make_handler(**kwargs):
    queue_service = MagicMock()
    queue_service.queue_mention = AsyncMock(return_value=True)
    state_service = MagicMock()
    state_service.get_system_prompt.return_value = None
    anthropic_service = MagicMock()
    message_service = MagicMock()
    message_service.send_channel_reply = AsyncMock()
    handler = MentionHandler(
        state_service=state_service,
        message_service=message_service,
        queue_service=queue_service,
        system_prompt_loader=lambda: "base system prompt",
        include_num_chatlines=10,
        mention_legend_provider=AsyncMock(return_value="legend text"),
        attachment_converter=AsyncMock(return_value="data:image/jpeg;base64,AAA"),
        url_converter=AsyncMock(return_value="data:image/jpeg;base64,BBB"),
        url_content_fetcher=AsyncMock(return_value=("", [])),
        anthropic_service=anthropic_service,
        emoji_converter=kwargs.pop("emoji_converter", AsyncMock(return_value="data:image/png;base64,EMOJI")),
        **kwargs,
    )
    return handler, queue_service, anthropic_service, message_service


def make_channel(messages):
    channel = MagicMock()
    channel.id = 1
    channel.name = "general"

    async def history(limit=None, after=None, oldest_first=False):
        # Like Discord: oldest first after a message, else newest first.
        if after is not None:
            for msg in messages:
                if msg.id > after.id:
                    yield msg
        else:
            for msg in (messages if oldest_first else reversed(messages)):
                yield msg

    channel.history = history
    return channel


def make_message(msg_id, author_id, content, channel):
    return SimpleNamespace(
        id=msg_id, author=SimpleNamespace(id=author_id, name=f"user{author_id}", bot=author_id == BOT_ID),
        content=content, channel=channel, guild=None, reference=None, attachments=[], embeds=[],
        mentions=[], created_at=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
    )


def open_window(handler, channel_id, oldest):
    handler._history_cache[channel_id] = {"timestamp": time.time(), "oldest_message": oldest}


class TestEmojiHelpers(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(emoji_label(CUSTOM), ":kekw:")
        self.assertEqual(emoji_label(discord.PartialEmoji(name="party", id=5, animated=True)), ":party: (animated)")
        self.assertEqual(emoji_label(JOY), "😂 (face with tears of joy)")
        # The variation selector isn't named.
        self.assertEqual(emoji_label(discord.PartialEmoji(name="❤️")), "❤️ (heavy black heart)")

    def test_no_reply(self):
        self.assertTrue(is_no_reply(""))
        self.assertTrue(is_no_reply(f"  {NO_REPLY}\n"))
        self.assertTrue(is_no_reply("`no_reply`"))
        self.assertFalse(is_no_reply("ha, thanks"))

    def test_flatten_puts_transparency_on_discords_background(self):
        source = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        source.putpixel((0, 0), (255, 0, 0, 255))
        buf = io.BytesIO()
        source.save(buf, format="PNG")

        flat = Image.open(io.BytesIO(flatten_emoji(buf.getvalue())))
        self.assertEqual(flat.format, "PNG")
        self.assertEqual(flat.mode, "RGB")
        self.assertEqual(flat.size, (128, 128))
        self.assertEqual(flat.getpixel((127, 127)), EMOJI_BACKGROUND)


class TestReactionTurns(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        self.store = CostStore(redis_getter=lambda: self.redis)
        set_cost_store(self.store)
        self.addCleanup(set_cost_store, None)

    async def test_reactions_to_one_message_are_gathered_into_one_queued_turn(self):
        handler, queue_service, _, _ = make_handler()
        channel = make_channel([])
        bot_msg = make_message(10, BOT_ID, "a joke", channel)
        alice, bob = SimpleNamespace(id=1, name="alice"), SimpleNamespace(id=2, name="bob")

        with patch.object(mention, "REACTION_GATHER_SECONDS", 0.01):
            handler.add_reaction(bot_msg, Reaction(alice, CUSTOM), SimpleNamespace(id=BOT_ID), "opus")
            handler.add_reaction(bot_msg, Reaction(bob, JOY), SimpleNamespace(id=BOT_ID), "opus")
            # The same reaction again (taken off and put back) isn't taken twice.
            handler.add_reaction(bot_msg, Reaction(alice, CUSTOM), SimpleNamespace(id=BOT_ID), "opus")
            await asyncio.gather(*handler._reaction_tasks)

        queue_service.queue_mention.assert_awaited_once()
        kwargs = queue_service.queue_mention.await_args.kwargs
        self.assertIs(kwargs["message"], bot_msg)
        handler.handle_reactions = AsyncMock()
        await kwargs["handler"](bot_msg, SimpleNamespace(id=BOT_ID), "opus")
        reactions = handler.handle_reactions.await_args.args[3]
        self.assertEqual([(r.user.id, r.emoji) for r in reactions], [(1, CUSTOM), (2, JOY)])

    async def test_a_reaction_turn_ends_the_history_with_the_reaction_and_can_post_a_reply(self):
        emoji_converter = AsyncMock(return_value="data:image/png;base64,EMOJI")
        handler, _, claude, message_service = make_handler(emoji_converter=emoji_converter)
        channel = make_channel([])
        question = make_message(9, 1, "<@999> tell me a joke", channel)
        bot_msg = make_message(10, BOT_ID, "[$0.012] why did the chicken...", channel)
        later = make_message(11, 2, "lol", channel)
        channel.history = make_channel([question, bot_msg, later]).history
        open_window(handler, channel.id, question)

        async def reply(**kwargs):
            await record_cost(CLAUDE_DIRECT, 0.004)
            return "glad someone liked it", 0.004

        claude.get_chat_completion = AsyncMock(side_effect=reply)
        alice = SimpleNamespace(id=1, name="alice")

        await handler.handle_reactions(bot_msg, SimpleNamespace(id=BOT_ID), "opus", [Reaction(alice, CUSTOM)])

        sent = claude.get_chat_completion.await_args.kwargs["messages"]
        # History in its own order: the bot's message isn't moved to the end.
        self.assertIn("[10]", sent[1]["content"][0]["text"])
        self.assertIn("[11]", sent[2]["content"][0]["text"])
        turn = sent[-1]
        self.assertEqual(turn["role"], "user")
        self.assertNotIn("message_id", turn)
        block = turn["content"][0]["text"]
        self.assertTrue(block.startswith("<reaction>"))
        self.assertIn("<@1> reacted with :kekw:", block)
        self.assertIn("its picture is below", block)
        self.assertIn('"why did the chicken..."', block)
        self.assertNotIn("$0.012", block)
        self.assertEqual(turn["content"][1]["text"], "The :kekw: emoji:")
        self.assertEqual(turn["content"][2]["image_url"]["url"], "data:image/png;base64,EMOJI")
        self.assertTrue(turn["content"][-1]["text"].startswith("<now>\nThe reactions came in"))
        self.assertEqual(claude.get_chat_completion.await_args.kwargs["discord_user_id"], 1)
        emoji_converter.assert_awaited_once_with(CUSTOM)
        message_service.send_channel_reply.assert_awaited_once_with(channel, "[$0.004] glad someone liked it", None)

    async def test_no_reply_posts_nothing_but_still_counts_the_cost(self):
        handler, _, claude, message_service = make_handler()
        channel = make_channel([])
        bot_msg = make_message(10, BOT_ID, "a joke", channel)
        channel.history = make_channel([bot_msg]).history
        open_window(handler, channel.id, bot_msg)

        async def reply(**kwargs):
            await record_cost(CLAUDE_DIRECT, 0.003)
            return NO_REPLY, 0.003

        claude.get_chat_completion = AsyncMock(side_effect=reply)
        alice = SimpleNamespace(id=1, name="alice")

        with patch.object(mention, "log_mention") as log_mention:
            await handler.handle_reactions(bot_msg, SimpleNamespace(id=BOT_ID), "opus", [Reaction(alice, JOY)])

        message_service.send_channel_reply.assert_not_awaited()
        totals = await self.store.totals(cost_day(), cost_day())
        self.assertAlmostEqual(totals.users[1], 0.003)
        self.assertAlmostEqual(totals.channels[1], 0.003)
        record = log_mention.call_args.args[0]
        self.assertTrue(record["silent"])
        self.assertEqual(record["user_id"], 1)
        self.assertEqual(record["reactions"], ["1 😂 (face with tears of joy)"])
        self.assertAlmostEqual(record["cost"], 0.003)

    async def test_skips_when_the_window_closed_while_queued(self):
        handler, _, claude, _ = make_handler()
        channel = make_channel([])
        bot_msg = make_message(10, BOT_ID, "a joke", channel)
        handler._history_cache[channel.id] = {"timestamp": time.time() - 4000, "oldest_message": bot_msg}
        claude.get_chat_completion = AsyncMock()

        await handler.handle_reactions(bot_msg, SimpleNamespace(id=BOT_ID), "opus",
                                       [Reaction(SimpleNamespace(id=1, name="a"), JOY)])

        claude.get_chat_completion.assert_not_awaited()

    async def test_errors_stay_out_of_the_channel(self):
        handler, _, claude, message_service = make_handler()
        channel = make_channel([])
        bot_msg = make_message(10, BOT_ID, "a joke", channel)
        channel.history = make_channel([bot_msg]).history
        open_window(handler, channel.id, bot_msg)
        claude.get_chat_completion = AsyncMock(side_effect=RuntimeError("boom"))

        await handler.handle_reactions(bot_msg, SimpleNamespace(id=BOT_ID), "opus",
                                       [Reaction(SimpleNamespace(id=1, name="a"), JOY)])

        message_service.send_channel_reply.assert_not_awaited()


class FakeTextChannel:
    def __init__(self, channel_id=1):
        self.id = channel_id
        self.guild = MagicMock()
        self.fetch_message = AsyncMock()


class TestClientReactionFilter(unittest.IsolatedAsyncioTestCase):
    def make_client(self, *, window_open=True):
        client = object.__new__(DiscordBotClient)
        client.config = SimpleNamespace(reply_to_mentions=True, default_model="opus")
        client.services = SimpleNamespace(state_service=MagicMock())
        client.services.state_service.get_model.return_value = None
        client.mention_handler = MagicMock()
        client.mention_handler.reaction_window_open.return_value = window_open
        client.bot = MagicMock()
        client.bot.user = SimpleNamespace(id=BOT_ID)
        self.channel = FakeTextChannel()
        client.bot.get_channel.return_value = self.channel
        self.message = SimpleNamespace(id=0)
        client.bot.cached_messages = []
        self.channel.fetch_message.return_value = self.message
        return client

    def payload(self, *, user_id=1, author_id=BOT_ID, age=60, member_bot=False, guild_id=5):
        snowflake = discord.utils.time_snowflake(datetime.fromtimestamp(time.time() - age, timezone.utc))
        member = SimpleNamespace(id=user_id, bot=member_bot)
        return SimpleNamespace(message_id=snowflake, user_id=user_id, channel_id=1, guild_id=guild_id,
                               emoji=JOY, member=member, message_author_id=author_id)

    async def handle(self, client, payload):
        with patch("src.bot.client.discord.TextChannel", FakeTextChannel), patch(
                "src.bot.client.is_model_unavailable", return_value=False):
            await client._handle_reaction(payload)

    async def test_hands_a_reaction_on_a_recent_bot_message_to_the_handler(self):
        client = self.make_client()
        payload = self.payload()
        await self.handle(client, payload)
        client.mention_handler.add_reaction.assert_called_once()
        message, reaction, bot_user, model = client.mention_handler.add_reaction.call_args.args
        self.assertIs(message, self.message)
        self.assertEqual(reaction, Reaction(payload.member, JOY))
        self.assertEqual(model, "opus")

    async def test_ignores_reactions_it_should_not_answer(self):
        cases = {
            "someone else's message": self.payload(author_id=42),
            "the bot's own reaction": self.payload(user_id=BOT_ID),
            "another bot": self.payload(member_bot=True),
            "a message over an hour old": self.payload(age=4000),
            "a DM": self.payload(guild_id=None),
        }
        for name, payload in cases.items():
            with self.subTest(name):
                client = self.make_client()
                await self.handle(client, payload)
                client.mention_handler.add_reaction.assert_not_called()

        client = self.make_client(window_open=False)
        await self.handle(client, self.payload())
        client.mention_handler.add_reaction.assert_not_called()


if __name__ == "__main__":
    unittest.main()
