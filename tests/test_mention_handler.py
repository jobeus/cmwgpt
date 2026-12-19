"""Tests for MentionHandler context building and queue delegation."""

import asyncio
import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from src.services.anthropic_service import AnthropicServiceError
from src.bot.handlers.mention import MAX_HISTORY_WINDOW, RESET_HISTORY_MESSAGES, MentionHandler
from src.services.cost_service import CLAUDE_DIRECT, record_cost


class AsyncTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _without_now(content):
    """A turn's parts minus the ``<now>`` block every mention ends with."""
    return [part for part in content if not part.get("text", "").startswith("<now>")]


class TestMentionHandler(unittest.IsolatedAsyncioTestCase):
    def make_handler(self, *, attachment_converter=None, url_converter=None, url_content_fetcher=None,
                     gemini_service=None, anthropic_service=None, context_store=None):
        queue_service = MagicMock()
        queue_service.queue_mention = AsyncMock(return_value=True)
        state_service = MagicMock()
        state_service.get_system_prompt.return_value = None
        anthropic_service = anthropic_service or MagicMock()
        message_service = MagicMock()
        message_service.send_channel_reply = AsyncMock()
        message_service.send_channel_reply = AsyncMock()
        handler = MentionHandler(
            state_service=state_service,
            message_service=message_service,
            queue_service=queue_service,
            system_prompt_loader=lambda: "base system prompt",
            include_num_chatlines=10,
            mention_legend_provider=AsyncMock(return_value=("legend text", 0.0)),
            attachment_converter=attachment_converter or AsyncMock(return_value="data:file/plain;base64,AAA"),
            url_converter=url_converter or AsyncMock(return_value="data:image/png;base64,BBB"),
            url_content_fetcher=url_content_fetcher or AsyncMock(return_value=("", [])),
            gemini_service=gemini_service,
            anthropic_service=anthropic_service,
            context_store=context_store,
        )
        return handler, state_service, queue_service, anthropic_service, message_service

    async def test_queue_mention_delegates_to_queue_service(self):
        handler, _, queue_service, _, _ = self.make_handler()
        message = MagicMock()
        bot_user = SimpleNamespace(id=999)

        result = await handler.queue_mention(message, bot_user, "gpt-test")

        self.assertTrue(result)
        queue_service.queue_mention.assert_awaited_once_with(
            message=message,
            bot_user=bot_user,
            model="gpt-test",
            handler=handler.handle_mention,
        )

    async def test_prepare_context_handles_reply_urls_and_assistant_image_split(self):
        async def url_content_fetcher(text, *, cache_only):
            return ("[fetched-url]\n", []) if "https://site.example" in text else ("", [])

        url_converter = AsyncMock(return_value="data:image/png;base64,IMG")
        handler, _, _, _, _ = self.make_handler(
            url_converter=url_converter,
            url_content_fetcher=AsyncMock(side_effect=url_content_fetcher),
        )

        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 123
        channel.name = "general"

        replied_msg = SimpleNamespace(
            author=SimpleNamespace(id=111),
            id=1,
            content="earlier text",
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[],
            created_at=created_at,
        )
        assistant_embed = SimpleNamespace(
            title="preview",
            description=None,
            url=None,
            image=SimpleNamespace(url="https://img.example/preview.png", proxy_url=None),
            thumbnail=None,
        )
        bot_user = SimpleNamespace(id=999)
        assistant_msg = SimpleNamespace(
            author=SimpleNamespace(id=999),
            id=2,
            content="[$0.010 @ qwen] image reply",
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[assistant_embed],
            created_at=created_at,
        )
        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=222),
            id=3,
            content="look at https://site.example",
            channel=channel,
            reference=SimpleNamespace(message_id=1, resolved=None, cached_message=None),
            attachments=[],
            embeds=[],
            created_at=created_at,
        )

        async def history(limit=None, after=None):
            for msg in [mention_msg, assistant_msg, replied_msg]:
                yield msg

        channel.history = history

        with patch.dict("os.environ", {"TZ": "America/Denver"}, clear=False):
            context, system_prompt = await handler._prepare_mention_context(mention_msg, bot_user)

        self.assertEqual(len(context), 4)
        self.assertEqual(context[1]["role"], "assistant")
        self.assertEqual(context[2]["role"], "user")
        self.assertEqual(context[2]["content"][1]["type"], "image_url")
        self.assertIn("[2024-01-01 05:00:00] [3] <@222>:", context[-1]["content"][0]["text"])
        self.assertIn(
            '[Replying to message: "[2024-01-01 05:00:00] [1] <@111>: earlier text"]',
            context[-1]["content"][0]["text"],
        )
        self.assertIn("earlier text", context[-1]["content"][0]["text"])
        self.assertIn("[fetched-url]", context[-1]["content"][0]["text"])
        self.assertIn("legend text", system_prompt)
        url_converter.assert_awaited_once_with("https://img.example/preview.png")

    async def test_prepare_context_swallow_attachment_conversion_failures(self):
        handler, _, _, _, _ = self.make_handler(
            attachment_converter=AsyncMock(side_effect=Exception("bad attachment")),
        )
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 555
        channel.name = "uploads"
        bot_user = SimpleNamespace(id=999)
        attachment = SimpleNamespace(content_type="image/png")
        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=10,
            content="here is a file",
            channel=channel,
            reference=None,
            attachments=[attachment],
            embeds=[],
            created_at=created_at,
        )

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        context, _ = await handler._prepare_mention_context(mention_msg, bot_user)

        self.assertEqual(len(context), 1)
        self.assertEqual(context[0]["role"], "user")
        self.assertEqual(len(_without_now(context[0]["content"])), 1)

    async def test_prepare_context_marks_empty_messages_and_non_image_files(self):
        handler, _, _, _, _ = self.make_handler(
            attachment_converter=AsyncMock(return_value="data:file/plain;base64,FILE"),
            url_converter=AsyncMock(return_value="data:image/png;base64,THUMB"),
        )
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 777
        channel.name = "mixed"
        bot_user = SimpleNamespace(id=999)
        attachment = SimpleNamespace(content_type="text/plain", filename="test.txt")
        embed = SimpleNamespace(
            title="embed title",
            description="embed desc",
            url="https://embed.example",
            image=None,
            thumbnail=SimpleNamespace(url="https://img.example/thumb.png", proxy_url=None),
        )
        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=10,
            content="",
            channel=channel,
            reference=None,
            attachments=[attachment],
            embeds=[embed],
            created_at=created_at,
        )

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        context, _ = await handler._prepare_mention_context(mention_msg, bot_user)

        self.assertIn("[Embeds:", context[0]["content"][0]["text"])
        self.assertIn("[Attached file:", context[0]["content"][0]["text"])
        self.assertEqual(context[0]["content"][1]["type"], "image_url")

    async def test_prepare_context_uses_cached_history_custom_prompt_and_image_attachments(self):
        handler, state_service, _, _, _ = self.make_handler(
            attachment_converter=AsyncMock(return_value="data:image/png;base64,IMG")
        )
        state_service.get_system_prompt.return_value = "channel prompt"
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 888
        channel.name = "cached"
        bot_user = SimpleNamespace(id=999)
        image_attachment = SimpleNamespace(content_type="image/png")
        older_msg = SimpleNamespace(
            author=SimpleNamespace(id=111),
            id=1,
            content="older",
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[],
            created_at=created_at,
        )
        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=2,
            content="newer",
            channel=channel,
            reference=None,
            attachments=[image_attachment],
            embeds=[],
            created_at=created_at,
        )
        history_calls = []

        async def first_history(limit=None, after=None):
            history_calls.append((limit, after))
            for msg in [mention_msg, older_msg]:
                yield msg

        async def second_history(limit=None, after=None):
            history_calls.append((limit, after))
            yield mention_msg

        channel.history = first_history

        # Patch the mention module's reference to the time module (not
        # time.time globally, which logging handlers may also call).
        with patch("src.bot.handlers.mention.time", MagicMock(time=MagicMock(side_effect=[1000, 1005]))):
            context, system_prompt = await handler._prepare_mention_context(mention_msg, bot_user)
            channel.history = second_history
            cached_context, _ = await handler._prepare_mention_context(mention_msg, bot_user)

        self.assertTrue(system_prompt.startswith("channel prompt\n\n## How this chat reaches you\nYou are <@"))
        self.assertIn("## How you work (your own architecture)", system_prompt)
        self.assertEqual(context[-1]["content"][1]["type"], "image_url")
        self.assertEqual(history_calls[0], (10, None))
        self.assertEqual(history_calls[1], (MAX_HISTORY_WINDOW, older_msg))
        self.assertEqual(handler._history_cache[channel.id]["timestamp"], 1005)
        self.assertIn("newer", cached_context[-1]["content"][0]["text"])

    async def test_prepare_context_with_audio_attachments(self):
        handler, _, _, _, _ = self.make_handler(
            attachment_converter=AsyncMock(return_value="data:audio/ogg;base64,AUDIO")
        )
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 890
        channel.name = "audio-channel"
        bot_user = SimpleNamespace(id=999)
        
        audio_attachment = MagicMock()
        audio_attachment.content_type = "audio/ogg"
        audio_attachment.filename = "voice.ogg"
        audio_attachment.duration = 4.5
        audio_attachment.is_voice_message = MagicMock(return_value=True)

        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=12,
            content="here is a voice message",
            channel=channel,
            reference=None,
            attachments=[audio_attachment],
            embeds=[],
            created_at=created_at,
        )

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        with patch("src.bot.handlers.mention.transcribe_audio_attachment", AsyncMock(return_value="Mocked Groq Transcript")):
            context, _ = await handler._prepare_mention_context(mention_msg, bot_user)

        self.assertEqual(len(context), 1)
        self.assertEqual(context[0]["role"], "user")
        
        # Checking that the content has only the text payload, no audio_url payload
        payload = _without_now(context[0]["content"])
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["type"], "text")
        
        # Checking that the text payload has the placeholder text for the audio message and the transcript
        self.assertIn("[Sent an audio message/voice clip (4.5s): voice.ogg\nTranscript: Mocked Groq Transcript]", payload[0]["text"])

    async def test_prepare_context_marks_truly_empty_messages_and_swallow_embed_preview_failures(self):
        handler, _, _, _, _ = self.make_handler(
            url_converter=AsyncMock(side_effect=RuntimeError("preview failed")),
        )
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        channel = MagicMock()
        channel.id = 889
        channel.name = "empty"
        bot_user = SimpleNamespace(id=999)
        embed = SimpleNamespace(
            title="preview",
            description=None,
            url=None,
            image=SimpleNamespace(url="https://img.example/preview.png", proxy_url=None),
            thumbnail=None,
        )
        empty_msg = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=10,
            content="",
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[embed],
            created_at=created_at,
        )

        async def history(limit=None, after=None):
            yield empty_msg

        channel.history = history

        with patch("src.utils.chat_context.logger.warning") as mock_warning:
            context, _ = await handler._prepare_mention_context(empty_msg, bot_user)

        self.assertIn("[Embeds:", context[0]["content"][0]["text"])
        self.assertEqual(len(_without_now(context[0]["content"])), 1)
        mock_warning.assert_called_once()

        truly_empty = SimpleNamespace(
            author=SimpleNamespace(id=123),
            id=11,
            content="",
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[],
            created_at=created_at,
        )

        async def empty_history(limit=None, after=None):
            yield truly_empty

        handler._history_cache = {}
        channel.history = empty_history
        context, _ = await handler._prepare_mention_context(truly_empty, bot_user)
        self.assertIn("[Empty Message]", context[0]["content"][0]["text"])

    async def test_handle_mention_sends_plain_text_reply(self):
        handler, state_service, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(return_value=("hello there", 0.0))
        channel = MagicMock()
        channel.id = 1
        channel.typing.return_value = AsyncTyping()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)
        bot_user = SimpleNamespace(id=999)

        await handler.handle_mention(message, bot_user, "gpt-test")

        state_service.mark_channel_active.assert_called_once_with(1)
        message_service.send_channel_reply.assert_awaited_once_with(channel, "hello there", None)

    async def test_a_reminder_task_answers_the_asking_message_with_the_task_added(self):
        handler, _, queue_service, claude_service, _ = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=(
            [{"role": "user", "content": [{"type": "text", "text": "remind us after the game"}]}], "system"))
        claude_service.get_chat_completion = AsyncMock(return_value=("Broncos won 24-17", 0.0))
        channel = MagicMock()
        channel.id = 1
        channel.typing.return_value = AsyncTyping()
        request = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)
        reminder = SimpleNamespace(id=7, task="look up the final score and post it")

        self.assertTrue(await handler.queue_reminder_task(reminder, request, SimpleNamespace(id=999), "gpt-test"))
        kwargs = queue_service.queue_mention.await_args.kwargs
        self.assertIs(kwargs["message"], request)
        await kwargs["handler"](request, SimpleNamespace(id=999), "gpt-test")

        sent = claude_service.get_chat_completion.await_args.kwargs["messages"]
        texts = [block["text"] for block in sent[-1]["content"]]
        self.assertEqual(texts[0], "remind us after the game")
        self.assertIn("Reminder #7", texts[1])
        self.assertIn("look up the final score and post it", texts[1])

    def make_streaming_channel(self):
        preview = MagicMock()
        preview.edit = AsyncMock()
        preview.delete = AsyncMock()
        channel = MagicMock()
        channel.id = 1
        channel.typing.return_value = AsyncTyping()
        channel.send = AsyncMock(return_value=preview)
        return channel, preview

    async def test_handle_mention_streams_then_edits_in_final_reply(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        message_service.DISCORD_MESSAGE_LIMIT = 2000
        message_service.fit_to_discord = AsyncMock(side_effect=lambda text, guild_id=None: text)
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))

        async def streamed_completion(**kwargs):
            kwargs["on_text"]("hello")
            await asyncio.sleep(0)
            # The prefix is what was recorded while answering, not what the call returns.
            await record_cost(CLAUDE_DIRECT, 0.01)
            return "hello there", 999.0

        claude_service.get_chat_completion = streamed_completion
        channel, preview = self.make_streaming_channel()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        channel.send.assert_awaited_once()
        preview.edit.assert_awaited_once_with(content="[$0.010] hello there", suppress=True)
        message_service.send_channel_reply.assert_not_awaited()

    async def test_handle_mention_deletes_partial_reply_when_stream_fails(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        message_service.DISCORD_MESSAGE_LIMIT = 2000
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))

        async def failing_completion(**kwargs):
            kwargs["on_text"]("half an ans")
            await asyncio.sleep(0)
            raise AnthropicServiceError("stream broke")

        claude_service.get_chat_completion = failing_completion
        channel, preview = self.make_streaming_channel()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        preview.delete.assert_awaited_once()
        self.assertIn("stream broke", message_service.send_channel_reply.await_args.args[1])

    async def test_handle_mention_sends_files_when_response_contains_them(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(
            return_value=({"text": "here you go", "files": ["file-a"]}, 0.0)
        )
        channel = MagicMock()
        channel.id = 2
        channel.typing.return_value = AsyncTyping()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        message_service.send_channel_reply.assert_awaited_once_with(channel, "here you go", ["file-a"])

    async def test_handle_mention_sends_text_reply_when_response_dict_has_no_files(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(return_value=({"text": "just text", "files": []}, 0.0))
        channel = MagicMock()
        channel.id = 6
        channel.typing.return_value = AsyncTyping()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        message_service.send_channel_reply.assert_awaited_once_with(channel, "just text", None)

    async def test_handle_mention_handles_none_response(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(return_value=(None, 0.0))
        channel = MagicMock()
        channel.id = 3
        channel.typing.return_value = AsyncTyping()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        sent_message = message_service.send_channel_reply.await_args.args[1]
        self.assertIn("failed to get a response", sent_message.lower())

    async def test_handle_mention_handles_api_errors_with_fallback_send(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(side_effect=AnthropicServiceError("bad upstream"))
        message_service.send_channel_reply = AsyncMock(side_effect=RuntimeError("discord fail"))
        channel = MagicMock()
        channel.id = 4
        channel.typing.return_value = AsyncTyping()
        channel.send = AsyncMock()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        channel.send.assert_awaited_once()
        self.assertIn("couldn't respond", channel.send.await_args.args[0].lower())

    async def test_handle_mention_logs_when_api_error_fallback_send_also_fails(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        claude_service.get_chat_completion = AsyncMock(side_effect=AnthropicServiceError("bad upstream"))
        message_service.send_channel_reply = AsyncMock(side_effect=RuntimeError("discord fail"))
        channel = MagicMock()
        channel.id = 7
        channel.typing.return_value = AsyncTyping()
        channel.send = AsyncMock(side_effect=RuntimeError("fallback fail"))
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        with patch("src.bot.handlers.mention.logger.error") as mock_error:
            await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        self.assertTrue(any("Couldn't post the fallback error message" in call.args[0] for call in mock_error.call_args_list))

    async def test_handle_mention_handles_unexpected_errors_with_fallback_send(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(side_effect=RuntimeError("boom"))
        claude_service.get_chat_completion = AsyncMock()
        message_service.send_channel_reply = AsyncMock(side_effect=RuntimeError("discord fail"))
        channel = MagicMock()
        channel.id = 5
        channel.typing.return_value = AsyncTyping()
        channel.send = AsyncMock()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        channel.send.assert_awaited_once()
        self.assertIn("couldn't respond", channel.send.await_args.args[0].lower())

    async def test_handle_mention_logs_when_unexpected_fallback_send_also_fails(self):
        handler, _, _, claude_service, message_service = self.make_handler()
        handler._prepare_mention_context = AsyncMock(side_effect=RuntimeError("boom"))
        claude_service.get_chat_completion = AsyncMock()
        message_service.send_channel_reply = AsyncMock(side_effect=RuntimeError("discord fail"))
        channel = MagicMock()
        channel.id = 8
        channel.typing.return_value = AsyncTyping()
        channel.send = AsyncMock(side_effect=RuntimeError("fallback fail"))
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel)

        with patch("src.bot.handlers.mention.logger.error") as mock_error:
            await handler.handle_mention(message, SimpleNamespace(id=999), "gpt-test")

        self.assertTrue(any("Couldn't post the fallback error message" in call.args[0] for call in mock_error.call_args_list))

    def _simple_msg(self, msg_id, channel, content="hi", author_id=111):
        return SimpleNamespace(
            author=SimpleNamespace(id=author_id),
            id=msg_id,
            content=content,
            channel=channel,
            reference=None,
            attachments=[],
            embeds=[],
            created_at=datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        )

    async def test_history_window_survives_a_restart(self):
        """A restarted bot sends the same history as before, so the prompt cache still reads."""
        import fakeredis
        from src.db.state_store import StateStore

        redis = fakeredis.FakeRedis(decode_responses=True)
        channel = MagicMock()
        channel.id = 90
        channel.name = "general"
        oldest = self._simple_msg(10, channel)
        first_mention = self._simple_msg(20, channel)
        second_mention = self._simple_msg(30, channel)
        history_calls = []

        async def history(limit=None, after=None):
            history_calls.append((limit, after))
            if after is None:
                for msg in (first_mention, oldest):
                    yield msg
            else:
                yield second_mention

        channel.history = history
        channel.fetch_message = AsyncMock(return_value=oldest)
        anthropic_service = MagicMock()
        before, *_ = self.make_handler(anthropic_service=anthropic_service, context_store=StateStore(lambda: redis))
        await before._prepare_mention_context(first_mention, SimpleNamespace(id=999))
        anthropic_service.clear_channel_cache.reset_mock()

        after, *_ = self.make_handler(anthropic_service=anthropic_service, context_store=StateStore(lambda: redis))
        self.assertEqual(after._history_cache[90]["oldest_message_id"], 10)
        context, _ = await after._prepare_mention_context(second_mention, SimpleNamespace(id=999))

        channel.fetch_message.assert_awaited_once_with(10)
        self.assertEqual(history_calls[-1], (MAX_HISTORY_WINDOW, oldest))
        anthropic_service.clear_channel_cache.assert_not_called()
        self.assertEqual(len(context), 2)

    async def test_restored_history_window_resets_when_its_first_message_is_gone(self):
        import discord
        import fakeredis
        from src.db.state_store import StateStore

        redis = fakeredis.FakeRedis(decode_responses=True)
        redis.hset("cmwgpt:context:history_window", "91", json.dumps({"timestamp": time.time(), "oldest_message_id": 5}))
        # Too old to extend, and unreadable: both are dropped.
        redis.hset("cmwgpt:context:history_window", "92", json.dumps({"timestamp": 1, "oldest_message_id": 6}))
        redis.hset("cmwgpt:context:history_window", "93", json.dumps({"nope": 1}))
        anthropic_service = MagicMock()
        with self.assertLogs("src.bot.handlers.mention", "WARNING"):
            handler, *_ = self.make_handler(anthropic_service=anthropic_service, context_store=StateStore(lambda: redis))
        self.assertEqual(set(handler._history_cache), {91})

        channel = MagicMock()
        channel.id = 91
        channel.name = "general"
        mention = self._simple_msg(20, channel)

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        channel.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
        await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        anthropic_service.clear_channel_cache.assert_called_once_with(91)
        self.assertIs(handler._history_cache[91]["oldest_message"], mention)
        self.assertEqual(json.loads(redis.hget("cmwgpt:context:history_window", "91"))["oldest_message_id"], 20)

    async def test_mention_replying_to_an_old_thread_gets_its_earlier_messages(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 44
        channel.name = "threads"
        root = self._simple_msg(40, channel, content="anyone tried the new Zelda?", author_id=222)
        bot_reply = self._simple_msg(50, channel, content="[$0.010] I hear it's great", author_id=999)
        bot_reply.reference = SimpleNamespace(message_id=40, resolved=None)
        mention = self._simple_msg(60, channel, content="<@999> why great?")
        mention.reference = SimpleNamespace(message_id=50, resolved=None)
        channel.fetch_message = AsyncMock(side_effect=lambda mid: {40: root, 50: bot_reply}[mid])

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        context, _ = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        block = context[-1]["content"][-1]["text"]
        self.assertTrue(block.startswith("<reply_thread>"))
        self.assertLess(block.index("[40] <@222>: anyone tried"), block.index("[50] <@999>: I hear it's great"))
        self.assertNotIn("$0.010", block)

    async def test_reply_threads_stop_at_the_history_window(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 45
        channel.name = "threads"
        parent = self._simple_msg(50, channel, content="in the window")
        mention = self._simple_msg(60, channel, content="<@999> right")
        mention.reference = SimpleNamespace(message_id=50, resolved=None)
        channel.fetch_message = AsyncMock()

        async def history(limit=None, after=None):
            for msg in (mention, parent):
                yield msg

        channel.history = history
        context, _ = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        channel.fetch_message.assert_not_awaited()
        self.assertFalse(any("<reply_thread>" in p.get("text", "") for p in context[-1]["content"]))

    async def test_mention_carries_its_unix_time_for_discord_timestamps(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 47
        channel.name = "now"
        mention = self._simple_msg(61, channel, content="<@999> when is kickoff?")
        mention.mentions = []
        mention.author.bot = False

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        with patch.dict("os.environ", {"TZ": "America/Denver"}):
            context, system_prompt = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        now_blocks = [p["text"] for p in context[-1]["content"] if p.get("text", "").startswith("<now>")]
        self.assertEqual(len(now_blocks), 1)
        self.assertIn(f"Unix time {int(mention.created_at.timestamp())}", now_blocks[0])
        self.assertIn("(UTC-0700)", now_blocks[0])
        self.assertIn("<t:UNIX:STYLE>", system_prompt)

    async def test_a_bots_mention_says_it_is_only_here_for_the_game(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 49
        channel.name = "market"
        mention = self._simple_msg(62, channel, content="<@999> buy 10 AAPL", author_id=1370108449643561081)
        mention.mentions = []
        mention.author.bot = True

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        context, system_prompt = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        blocks = [p["text"] for p in context[-1]["content"] if p.get("text", "").startswith("<bot_player>")]
        self.assertEqual(len(blocks), 1)
        self.assertIn("<@1370108449643561081>", blocks[0])
        self.assertIn("paper_trade", blocks[0])
        self.assertNotIn("<bot_player>", system_prompt)

        person = self._simple_msg(63, channel, content="<@999> hi")
        person.mentions = []

        async def person_history(limit=None, after=None):
            yield person

        channel.history = person_history
        context, _ = await handler._prepare_mention_context(person, SimpleNamespace(id=999))
        self.assertFalse(any(p.get("text", "").startswith("<bot_player>") for p in context[-1]["content"]))

    async def test_owner_notes_are_in_the_system_prompt_and_never_on_the_mention(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 48
        channel.name = "notes"
        mention = self._simple_msg(62, channel, content="<@999> hi")
        mention.mentions = []
        mention.author.bot = False

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        # A note about someone else: the section is the same whoever sent the mention.
        notes = {"4242": "be short with him"}
        with patch("src.bot.handlers.mention.get_owner_notes", side_effect=lambda: dict(notes)):
            context, system_prompt = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))
            self.assertIn("## How you are with particular people", system_prompt)
            self.assertIn("<@4242>:\nbe short with him", system_prompt)
            self.assertFalse(any("be short with him" in p.get("text", "") for p in context[-1]["content"]))
            self.assertFalse(any("owner" in p.get("text", "") for p in context[-1]["content"]))

            notes.clear()
            _, system_prompt = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))
            self.assertNotIn("How you are with particular people", system_prompt)

    async def test_saved_time_zones_ride_on_the_mention(self):
        handler, _, _, _, _ = self.make_handler()
        handler._timezone_store = MagicMock()
        handler._timezone_store.time_zones_block = AsyncMock(return_value="<time_zones>\n<@111>: America/Denver")
        channel = MagicMock()
        channel.id = 46
        channel.name = "tz"
        mention = self._simple_msg(60, channel, content="<@999> remind me at 8pm")
        mention.guild = SimpleNamespace(id=10)
        mention.mentions = []
        mention.author.bot = False

        async def history(limit=None, after=None):
            yield mention

        channel.history = history
        context, _ = await handler._prepare_mention_context(mention, SimpleNamespace(id=999))

        handler._timezone_store.time_zones_block.assert_awaited_once_with(10, [111])
        self.assertIn("America/Denver", context[-1]["content"][-1]["text"])

    async def test_prepare_context_calls_url_fetcher_with_cache_only_flag(self):
        fetcher = AsyncMock(return_value=("", []))
        handler, _, _, _, _ = self.make_handler(url_content_fetcher=fetcher)
        channel = MagicMock()
        channel.id = 42
        channel.name = "links"
        mention_msg = self._simple_msg(1, channel, content="see https://site.example")

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999))

        fetcher.assert_awaited_once()
        self.assertIn("see https://site.example", fetcher.await_args.args[0])
        self.assertEqual(fetcher.await_args.kwargs, {"cache_only": False})

    async def test_advisor_addon_only_on_models_with_an_advisor(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 44
        channel.name = "advise"
        mention_msg = self._simple_msg(1, channel)
        mention_msg.guild = None

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        for model, expected in (("sonnet", True), ("haiku", True), ("opus", False), (None, False)):
            _, system_prompt = await handler._prepare_mention_context(
                mention_msg, SimpleNamespace(id=999), model=model)
            self.assertEqual("## Advisor" in system_prompt, expected, model)
            if expected:
                self.assertIn("`advisor`", system_prompt)

    async def test_direct_models_get_tools_instead_of_injected_memory(self):
        handler, _, _, _, _ = self.make_handler(anthropic_service=MagicMock())
        handler._user_notes_provider = AsyncMock(return_value="<user_notes>n</user_notes>")
        handler._memory_index_provider = AsyncMock(return_value="People you have memory notes on: <@111>.")
        channel = MagicMock()
        channel.id = 45
        channel.name = "tools"
        mention_msg = self._simple_msg(1, channel)
        mention_msg.author.bot = False
        mention_msg.guild = SimpleNamespace(id=5)
        mention_msg.mentions = []

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        with patch("src.bot.handlers.mention._load_how_i_work", return_value="## How you work"):
            context, system_prompt = await handler._prepare_mention_context(
                mention_msg, SimpleNamespace(id=999), model="sonnet")
            self.assertIn("## Your tools", system_prompt)
            self.assertIn("same turn", system_prompt)
            # Only the models that can react are nudged to.
            self.assertIn("- Reactions:", system_prompt)
            # Tools are described only in their definitions, not again in the system prompt.
            self.assertNotIn("`recall_users(", system_prompt)
            self.assertIn("People you have memory notes on: <@111>.", system_prompt)
            handler._memory_index_provider.assert_awaited_once_with(5)
            self.assertNotIn("## How you work", system_prompt)
            self.assertNotIn("user_notes", str(context))
            handler._user_notes_provider.assert_not_awaited()

            context, system_prompt = await handler._prepare_mention_context(
                mention_msg, SimpleNamespace(id=999), model="gpt-test")
            self.assertNotIn("## Your tools", system_prompt)
            self.assertIn("## How you work", system_prompt)
            self.assertIn("<user_notes>n</user_notes>", str(context))

    async def test_direct_models_get_raw_links_instead_of_fetched_content(self):
        fetcher = AsyncMock(return_value=("FETCHED", []))
        handler, _, _, _, _ = self.make_handler(url_content_fetcher=fetcher, anthropic_service=MagicMock())
        channel = MagicMock()
        channel.id = 48
        channel.name = "links"
        mention_msg = self._simple_msg(1, channel, content="see https://youtu.be/abc")
        mention_msg.guild = None

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        context, system_prompt = await handler._prepare_mention_context(
            mention_msg, SimpleNamespace(id=999), model="sonnet")
        fetcher.assert_not_awaited()
        self.assertIn("https://youtu.be/abc", str(context))
        self.assertNotIn("FETCHED", str(context))
        self.assertIn("read with `read_urls`", system_prompt)

        context, _ = await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999), model="gpt-test")
        fetcher.assert_awaited()
        self.assertIn("FETCHED", str(context))

    async def test_prepare_context_reports_what_it_is_doing(self):
        fetcher = AsyncMock(return_value=("", []))
        handler, _, _, _, _ = self.make_handler(url_content_fetcher=fetcher)
        channel = MagicMock()
        channel.id = 50
        channel.name = "status"
        plain = self._simple_msg(1, channel, content="hi")
        linked = self._simple_msg(2, channel, content="see https://youtu.be/abc")

        async def history(limit=None, after=None):
            yield linked
            yield plain

        channel.history = history
        statuses = []

        await handler._prepare_mention_context(linked, SimpleNamespace(id=999), model="gpt-test",
                                               on_status=statuses.append)

        self.assertEqual(statuses, ["reading the chat...", "reading the chat...", "reading links..."])

    async def test_history_ranges_end_the_irc_log_where_discord_starts(self):
        handler, _, _, _, _ = self.make_handler()
        handler._irc_log = MagicMock()
        handler._irc_log.first_day.return_value = datetime(2014, 1, 3).date()
        handler._irc_log.speakers.return_value = [("Cyc66", 600999, 2014, 2022), ("td", 5, 2015, 2015)]
        first = SimpleNamespace(created_at=datetime(2023, 6, 19, 21, 22, tzinfo=timezone.utc))
        calls = []

        async def history(limit=None, oldest_first=None):
            calls.append((limit, oldest_first))
            yield first

        channel = SimpleNamespace(id=46, history=history)
        note = await handler._history_ranges(channel)
        self.assertIn("the IRC log covers 2014-01-03 to 2023-06-19", note)
        self.assertIn("Discord history starts 2023-06-19", note)
        self.assertIn("before 2023-06-19, search the IRC log", note)
        self.assertIn("line count and years active: Cyc66 600,999 2014-2022; td 5 2015.", note)
        # Found once per channel, so the system prompt stays cacheable.
        self.assertEqual(await handler._history_ranges(channel), note)
        self.assertEqual(calls, [(1, True)])
        handler._irc_log.first_day.assert_called_once()
        handler._irc_log.speakers.assert_called_once_with(60)

    async def test_warm_up_reads_the_irc_log_once_before_any_mention(self):
        handler, _, _, _, _ = self.make_handler()
        handler._irc_log = MagicMock()
        handler._irc_log.first_day.return_value = datetime(2014, 1, 3).date()
        handler._irc_log.speakers.return_value = [("Cyc66", 10, 2014, 2022)]

        handler.warm_up()
        handler.warm_up()
        await handler._irc_facts
        channel = MagicMock(id=7, created_at=datetime(2023, 5, 1, tzinfo=timezone.utc))

        async def history(limit=None, oldest_first=False):
            if False:
                yield None

        channel.history = history
        note = await handler._history_ranges(channel)

        self.assertIn("2014-01-03", note)
        self.assertIn("Cyc66 10 2014-2022", note)
        handler._irc_log.speakers.assert_called_once_with(60)

    async def test_history_ranges_fall_back_to_channel_creation(self):
        handler, _, _, _, _ = self.make_handler()

        async def history(limit=None, oldest_first=None):
            raise discord.HTTPException(MagicMock(status=500), "boom")
            yield

        channel = SimpleNamespace(id=47, history=history, created_at=datetime(2023, 6, 1, tzinfo=timezone.utc))
        self.assertEqual(await handler._history_ranges(channel),
                         "Dates covered: this channel's Discord history starts 2023-06-01.\n")

    async def test_handle_mention_passes_tools_to_both_providers(self):
        anthropic_service = MagicMock()
        anthropic_service.get_chat_completion = AsyncMock(return_value=("hi", 0.0))
        gemini_service = MagicMock()
        gemini_service.get_chat_completion = AsyncMock(return_value=("hi", 0.0))
        handler, _, _, _, _ = self.make_handler(anthropic_service=anthropic_service, gemini_service=gemini_service)
        handler._prepare_mention_context = AsyncMock(return_value=([{"role": "user", "content": "hi"}], "system"))
        channel, _ = self.make_streaming_channel()
        message = SimpleNamespace(author=SimpleNamespace(id=123), channel=channel, guild=None)

        await handler.handle_mention(message, SimpleNamespace(id=999), "sonnet")
        await handler.handle_mention(message, SimpleNamespace(id=999), "hydrogen")

        tools = anthropic_service.get_chat_completion.await_args.kwargs["tools"]
        self.assertEqual([t.definition["name"] for t in tools], ["read_urls", "transcribe_youtube", "prediction_markets", "election_results", "how_i_work"])
        gemini_kwargs = gemini_service.get_chat_completion.await_args.kwargs
        self.assertEqual([t.definition["name"] for t in gemini_kwargs["tools"]],
                         [t.definition["name"] for t in tools])
        self.assertTrue(callable(gemini_kwargs["on_status"]) and callable(gemini_kwargs["on_text"]))

    async def test_prepare_context_puts_queued_mention_after_replies_posted_while_waiting(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 43
        channel.name = "queue"
        first_q = self._simple_msg(1, channel, content="q1")
        second_q = self._simple_msg(2, channel, content="q2", author_id=222)
        first_a = self._simple_msg(3, channel, content="a1", author_id=999)

        async def history(limit=None, after=None):
            for msg in [first_a, second_q, first_q]:
                yield msg

        channel.history = history

        context, _ = await handler._prepare_mention_context(second_q, SimpleNamespace(id=999))

        self.assertEqual([c["role"] for c in context], ["user", "assistant", "user"])
        self.assertEqual([c["message_id"] for c in context], [1, 3, 2])
        self.assertIn("a1", context[1]["content"][0]["text"])
        self.assertIn("q2", context[-1]["content"][0]["text"])

    async def test_history_window_reset_clears_gemini_and_anthropic_caches(self):
        gemini_service = MagicMock()
        anthropic_service = MagicMock()
        handler, _, _, _, _ = self.make_handler(
            gemini_service=gemini_service, anthropic_service=anthropic_service
        )
        channel = MagicMock()
        channel.id = 77
        channel.name = "fresh"
        mention_msg = self._simple_msg(1, channel)

        async def history(limit=None, after=None):
            yield mention_msg

        channel.history = history

        await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999))

        gemini_service.clear_channel_cache.assert_called_once_with(77)
        anthropic_service.clear_channel_cache.assert_called_once_with(77)

    async def test_the_bots_status_preview_stays_out_of_the_history(self):
        handler, _, _, _, _ = self.make_handler()
        channel = MagicMock()
        channel.id = 79
        mention_msg = self._simple_msg(4, channel, content="<@999> who won?")
        fetched = [
            self._simple_msg(5, channel, content="-# reading the chat...", author_id=999),
            mention_msg,
            self._simple_msg(3, channel, content="an earlier reply", author_id=999),
            self._simple_msg(2, channel, content="-# someone's own note..."),
        ]

        async def history(limit=None, after=None):
            for msg in fetched:
                yield msg

        channel.history = history
        messages, _ = await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999))

        text = str(messages)
        self.assertNotIn("reading the chat", text)
        self.assertIn("an earlier reply", text)
        self.assertIn("someone's own note", text)
        self.assertIn("who won?", str(messages[-1]))

    async def test_a_full_history_window_clears_gemini_and_anthropic_caches(self):
        gemini_service = MagicMock()
        anthropic_service = MagicMock()
        handler, _, _, _, _ = self.make_handler(
            gemini_service=gemini_service, anthropic_service=anthropic_service
        )
        channel = MagicMock()
        channel.id = 78
        channel.name = "busy"
        oldest = self._simple_msg(1, channel)
        mention_msg = self._simple_msg(2, channel)
        gap_msgs = [self._simple_msg(100 + i, channel) for i in range(MAX_HISTORY_WINDOW)]

        async def history(limit=None, after=None):
            for msg in (gap_msgs if after is not None else [mention_msg]):
                yield msg

        channel.history = history
        handler._history_cache[78] = {"timestamp": 1000, "oldest_message": oldest}

        with patch("src.bot.handlers.mention.time", MagicMock(time=MagicMock(return_value=1001))), \
                self.assertLogs("src.bot.handlers.mention", "INFO") as logs:
            await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999))

        self.assertTrue(any(f"#busy reached {MAX_HISTORY_WINDOW} messages" in line for line in logs.output))
        gemini_service.clear_channel_cache.assert_called_once_with(78)
        anthropic_service.clear_channel_cache.assert_called_once_with(78)
        self.assertIs(handler._history_cache[78]["oldest_message"], mention_msg)

    async def _mention_in_a_window(self, prompt_tokens, model):
        """A mention in a small, still-warm window whose last Claude reply began with ``prompt_tokens``."""
        anthropic_service = MagicMock()
        anthropic_service.history_tokens.return_value = prompt_tokens
        handler, _, _, _, _ = self.make_handler(anthropic_service=anthropic_service)
        channel = MagicMock()
        channel.id = 79
        channel.name = "wordy"
        oldest = self._simple_msg(1, channel)
        mention_msg = self._simple_msg(3, channel)
        limits = []

        async def history(limit=None, after=None, **_kwargs):
            limits.append((limit, after))
            for msg in ([self._simple_msg(2, channel), mention_msg] if after is not None else [mention_msg]):
                yield msg

        channel.history = history
        handler._history_cache[79] = {"timestamp": 1000, "oldest_message": oldest}
        with patch("src.bot.handlers.mention.time", MagicMock(time=MagicMock(return_value=1001))), \
                patch.object(handler, "_tools_addon", MagicMock(return_value="")):
            context, _ = await handler._prepare_mention_context(mention_msg, SimpleNamespace(id=999), model=model)
        return handler, anthropic_service, limits, str(context[-1]["content"]), oldest

    async def test_a_window_over_the_token_budget_starts_over_and_tells_the_model(self):
        handler, anthropic_service, limits, mention_text, _ = await self._mention_in_a_window(
            150_000, "sonnet")
        anthropic_service.clear_channel_cache.assert_called_once_with(79)
        self.assertIn((RESET_HISTORY_MESSAGES, None), limits)
        self.assertIn("<context_reset>", mention_text)
        self.assertIn(f"last {RESET_HISTORY_MESSAGES} messages", mention_text)

    async def test_a_window_under_the_token_budget_keeps_growing(self):
        handler, anthropic_service, _, mention_text, oldest = await self._mention_in_a_window(
            90_000, "sonnet")
        anthropic_service.clear_channel_cache.assert_not_called()
        self.assertNotIn("<context_reset>", mention_text)
        self.assertIs(handler._history_cache[79]["oldest_message"], oldest)

    async def test_haiku_starts_over_before_its_long_prompt_surcharge(self):
        _, anthropic_service, _, mention_text, _ = await self._mention_in_a_window(90_000, "haiku")
        anthropic_service.clear_channel_cache.assert_called_once_with(79)
        self.assertIn("<context_reset>", mention_text)
