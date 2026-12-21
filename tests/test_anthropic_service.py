"""Tests for AnthropicService message conversion, cost, and response handling."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx

from src.services import anthropic_service
from src.services.anthropic_service import (
    ADVISOR_BETA,
    ADVISOR_STATUS,
    CACHE_DIAGNOSIS_BETA,
    CODE_EXECUTION_TOOL,
    CODE_STATUS,
    DIRECT_MODELS,
    CUT_OFF_NOTE,
    MAX_TOKENS,
    MAX_TOOL_ROUNDS,
    SEARCH_RESULTS_STATUS,
    THINKING_STATUS,
    WEB_SEARCH_STATUS,
    AnthropicService,
    AnthropicServiceError,
    build_anthropic_messages,
    is_direct_anthropic_model,
    _block_status,
    _usage_cost,
    apply_history_breakpoints,
)
from src.services.chat_tools import ChatTool, ToolResult, text_result
from src.services.completion_dispatch import dispatch_completion
from src.services.cost_service import cost_scope


def _usage(input_tokens=1000, output_tokens=500, searches=0):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
        server_tool_use=SimpleNamespace(web_search_requests=searches),
    )


def _response(text="hello", stop_reason="end_turn", usage=None, content=None, stop_details=None,
              id="msg_1", diagnostics=None, model="claude-sonnet-5-6"):
    return SimpleNamespace(
        id=id,
        diagnostics=diagnostics,
        content=content if content is not None else [SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=usage or _usage(),
        model=model,
    )


class TestHelpers(unittest.TestCase):
    def test_is_direct_anthropic_model(self):
        self.assertTrue(is_direct_anthropic_model("sonnet"))
        self.assertTrue(is_direct_anthropic_model("opus"))
        self.assertFalse(is_direct_anthropic_model("anthropic/claude-sonnet-5.5"))
        self.assertFalse(is_direct_anthropic_model("hydrogen"))

    def test_build_messages_converts_text_and_images(self):
        messages = [
            {"role": "system", "content": "ignored"},
            {"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "image_url", "image_url": {"url": "https://x.test/a.jpg"}},
                {"type": "image_url", "image_url": {"url": "data:image/bmp;base64,AAAA"}},
            ]},
        ]
        result = build_anthropic_messages(messages)
        self.assertEqual(len(result), 1)
        blocks = result[0]["content"]
        self.assertEqual(blocks[0], {"type": "text", "text": "look"})
        self.assertEqual(blocks[1]["source"], {"type": "base64", "media_type": "image/png", "data": "AAAA"})
        self.assertEqual(blocks[2]["source"], {"type": "url", "url": "https://x.test/a.jpg"})
        self.assertEqual(len(blocks), 3)  # bmp dropped

    def test_build_messages_drops_empty_and_leads_with_user(self):
        messages = [
            {"role": "assistant", "content": [{"type": "text", "text": "earlier reply"}]},
            {"role": "user", "content": [{"type": "text", "text": "   "}]},
            {"role": "user", "content": "plain string"},
        ]
        result = build_anthropic_messages(messages)
        self.assertEqual([m["role"] for m in result], ["user", "assistant", "user"])
        self.assertEqual(result[2]["content"][0]["text"], "plain string")

    def test_build_messages_passes_json_looking_string_through_as_text(self):
        raw = '[{"type": "text", "text": "json string"}]'
        result = build_anthropic_messages([{"role": "user", "content": raw}])
        self.assertEqual(result, [{"role": "user", "content": [{"type": "text", "text": raw}]}])

    def test_usage_cost(self):
        usage = _usage(input_tokens=1_000_000, output_tokens=100_000, searches=2)
        self.assertAlmostEqual(_usage_cost(usage, DIRECT_MODELS["sonnet"]), 2.00 + 1.00 + 0.02)
        self.assertAlmostEqual(_usage_cost(usage, DIRECT_MODELS["opus"]), 4.00 + 2.00 + 0.02)

    def test_haiku_costs_five_times_as_much_over_100k_prompt_tokens(self):
        haiku = DIRECT_MODELS["haiku"]
        short = _usage(input_tokens=60_000, output_tokens=1_000_000)
        short.cache_read_input_tokens = 40_000
        self.assertAlmostEqual(_usage_cost(short, haiku), 0.006 + 0.0004 + 0.50)
        long = _usage(input_tokens=60_000, output_tokens=1_000_000)
        long.cache_read_input_tokens = 40_001
        self.assertAlmostEqual(_usage_cost(long, haiku), 5 * (0.006 + 0.00040001 + 0.50))
        # The other models cost the same at any length.
        self.assertAlmostEqual(_usage_cost(long, DIRECT_MODELS["sonnet"]), 0.12 + 0.0040001 + 10.00)

    def test_usage_cost_prices_1h_cache_writes_at_twice_input(self):
        usage = _usage(input_tokens=0, output_tokens=0)
        usage.cache_creation_input_tokens = 3_000_000
        usage.cache_creation = SimpleNamespace(ephemeral_5m_input_tokens=1_000_000, ephemeral_1h_input_tokens=2_000_000)
        self.assertAlmostEqual(_usage_cost(usage, DIRECT_MODELS["sonnet"]), 2.50 + 2 * 4.00)


def _history(n):
    return [{"role": "user", "content": [{"type": "text", "text": f"m{i}"}]} for i in range(n)]


def _marked(messages):
    return [i for i, m in enumerate(messages) if "cache_control" in m["content"][-1]]


class TestHistoryBreakpoints(unittest.TestCase):
    def test_marks_message_before_mention(self):
        messages = _history(5)
        self.assertEqual(apply_history_breakpoints(messages, None), 3)
        self.assertEqual(_marked(messages), [3])

    def test_also_marks_previous_history_end(self):
        messages = _history(40)
        self.assertEqual(apply_history_breakpoints(messages, 10), 38)
        self.assertEqual(_marked(messages), [10, 38])

    def test_ignores_out_of_range_previous_index(self):
        messages = _history(5)
        apply_history_breakpoints(messages, 50)
        self.assertEqual(_marked(messages), [3])

    def test_skips_messages_posted_after_the_mention(self):
        # The mention (id 3) waited while the bot replied (ids 4 and 5) to an earlier mention.
        messages = _history(5)
        for message, message_id in zip(messages, [1, 2, 4, 5, 3], strict=True):
            message["message_id"] = message_id
        self.assertEqual(apply_history_breakpoints(messages, None), 1)
        self.assertEqual(_marked(messages), [1])
        self.assertFalse(any("message_id" in m for m in messages))

    def test_untagged_messages_keep_the_last_history_breakpoint(self):
        messages = _history(5)
        messages[-1]["message_id"] = 3
        self.assertEqual(apply_history_breakpoints(messages, None), 3)

    def test_single_message_gets_no_history_breakpoint(self):
        messages = _history(1)
        self.assertIsNone(apply_history_breakpoints(messages, None))
        self.assertEqual(_marked(messages), [])


class TestAnthropicService(unittest.IsolatedAsyncioTestCase):
    def make_service(self, *responses):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(side_effect=list(responses))
        service.set_client(client)
        return service, client

    async def test_returns_text_and_cost(self):
        service, client = self.make_service(_response("hi there"))
        text, cost = await service.get_chat_completion(
            model="sonnet",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            system_prompt="be nice",
        )
        self.assertEqual(text, "hi there")
        self.assertGreater(cost, 0)
        kwargs = client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "claude-sonnet-5-6")
        self.assertEqual(kwargs["system"][0]["text"], "be nice")
        self.assertEqual(kwargs["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(kwargs["tools"][0]["type"], "web_search_20260209")
        self.assertEqual(kwargs["fallbacks"], "default")

    async def test_mention_replies_cache_system_and_history_for_an_hour(self):
        service, client = self.make_service(_response("hi"))
        await service.get_chat_completion(
            model="sonnet",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "earlier"}]},
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            ],
            system_prompt="be nice",
            channel_id=42,
        )
        kwargs = client.beta.messages.create.call_args.kwargs
        one_hour = {"type": "ephemeral", "ttl": "1h"}
        self.assertEqual(kwargs["system"][0]["cache_control"], one_hour)
        marked = [b["cache_control"] for m in kwargs["messages"] for b in m["content"] if "cache_control" in b]
        self.assertEqual(marked, [one_hour])

    async def test_opus_uses_its_model_effort_and_price(self):
        usage = _usage(input_tokens=1_000_000, output_tokens=0)
        service, client = self.make_service(_response("deep", usage=usage, model="claude-opus-5-6"))
        _, cost = await service.get_chat_completion(
            model="opus", messages=[{"role": "user", "content": "q"}])
        kwargs = client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "claude-opus-5-6")
        self.assertEqual(kwargs["output_config"], {"effort": "low"})
        self.assertAlmostEqual(cost, 4.00)

    async def test_haiku_gets_the_same_tools_and_no_fallback(self):
        service, client = self.make_service(_response("duh", model="claude-haiku-5-5"))
        await service.get_chat_completion(
            model="haiku", messages=[{"role": "user", "content": "q"}])
        kwargs = client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "claude-haiku-5-5")
        self.assertEqual(kwargs["output_config"], {"effort": "medium"})
        self.assertEqual(kwargs["tools"][0]["type"], "web_search_20260209")
        self.assertNotIn("fallbacks", kwargs)
        self.assertNotIn("server-side-fallback-2026-07-01", kwargs["betas"])

    async def test_effort_override_replaces_model_effort(self):
        service, client = self.make_service(_response("deep"))
        await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}], effort="medium")
        kwargs = client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["output_config"], {"effort": "medium"})

    async def test_sonnet_and_haiku_get_a_stronger_advisor_and_opus_does_not(self):
        service, client = self.make_service(_response("a"), _response("b"), _response("c"), _response("d"))
        for model, channel_id, offered in (
            ("sonnet", 7, "claude-opus-5-6"),
            ("sonnet", None, None),  # a background job
            ("opus", 7, None),
            ("haiku", 7, "claude-sonnet-5-6"),
        ):
            await service.get_chat_completion(
                model=model, messages=[{"role": "user", "content": "q"}], channel_id=channel_id)
            kwargs = client.beta.messages.create.call_args.kwargs
            advisors = [t for t in kwargs["tools"] if t.get("name") == "advisor"]
            self.assertEqual(bool(advisors), bool(offered), (model, channel_id))
            self.assertEqual(ADVISOR_BETA in kwargs["betas"], bool(offered), (model, channel_id))
            self.assertNotIn("think_harder", [t.get("name") for t in kwargs["tools"]])
            if offered:
                self.assertEqual(advisors[0]["type"], "advisor_20260301")
                self.assertEqual(advisors[0]["model"], offered)

    async def test_advisor_runs_are_priced_at_the_advisors_rates(self):
        usage = _usage(input_tokens=1_000_000, output_tokens=0)
        usage.iterations = [
            SimpleNamespace(type="message", input_tokens=1_000_000, output_tokens=0),
            SimpleNamespace(type="advisor_message", model="claude-opus-5-6", input_tokens=1_000_000,
                            output_tokens=100_000, cache_read_input_tokens=0, cache_creation_input_tokens=0),
        ]
        service, _ = self.make_service(_response("advised", usage=usage))
        _, cost = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}])
        # Sonnet's own million input tokens, plus opus's million in and 100k out.
        self.assertAlmostEqual(cost, 2.00 + 4.00 + 2.00)

    async def test_advisor_blocks_go_back_unchanged_when_a_turn_resumes(self):
        call = SimpleNamespace(type="server_tool_use", id="srvtoolu_1", name="advisor", input={})
        advice = SimpleNamespace(type="advisor_tool_result", tool_use_id="srvtoolu_1",
                                 content=SimpleNamespace(type="advisor_redacted_result", encrypted_content="x"))
        service, client = self.make_service(
            _response(stop_reason="pause_turn", content=[call]),
            _response(content=[advice, SimpleNamespace(type="text", text="answer")]))

        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}])

        self.assertEqual(text, "answer")
        first_call, resumed = (c.kwargs for c in client.beta.messages.create.call_args_list)
        self.assertEqual(resumed["messages"][-1], {"role": "assistant", "content": [call]})
        self.assertEqual(resumed["tools"], first_call["tools"])

    async def test_fallback_turn_is_priced_at_the_serving_model(self):
        usage = _usage(input_tokens=1_000_000, output_tokens=0)
        service, _ = self.make_service(_response("rescued", usage=usage, model="claude-sonnet-5-6"))
        _, cost = await service.get_chat_completion(
            model="opus", messages=[{"role": "user", "content": "q"}])
        self.assertAlmostEqual(cost, 2.00)

    async def test_remembers_history_breakpoint_per_channel(self):
        service, client = self.make_service(_response("one"), _response("two"))
        await service.get_chat_completion(
            model="sonnet", messages=_history(3), channel_id=7)
        await service.get_chat_completion(
            model="sonnet", messages=_history(30), channel_id=7)
        second = client.beta.messages.create.call_args.kwargs["messages"]
        self.assertEqual(_marked(second), [1, 28])

    async def test_search_false_omits_tools(self):
        service, client = self.make_service(_response("ok"))
        await service.get_chat_completion(
            model="sonnet",
            messages=[{"role": "user", "content": "hello"}],
            search=False,
        )
        self.assertNotIn("tools", client.beta.messages.create.call_args.kwargs)

    async def test_resumes_pause_turn(self):
        paused = _response(stop_reason="pause_turn", content=[SimpleNamespace(type="server_tool_use")])
        service, client = self.make_service(paused, _response("done"))
        text, _ = await service.get_chat_completion(
            model="sonnet",
            messages=[{"role": "user", "content": "search something"}],
        )
        self.assertEqual(text, "done")
        self.assertEqual(client.beta.messages.create.await_count, 2)
        second_messages = client.beta.messages.create.call_args.kwargs["messages"]
        self.assertEqual(second_messages[-1]["role"], "assistant")

    async def test_keeps_text_written_before_a_pause(self):
        search = SimpleNamespace(type="server_tool_use")
        paused = _response(stop_reason="pause_turn", content=[SimpleNamespace(type="text", text="Looking. "), search])
        service, _ = self.make_service(paused, _response("Found it."))
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "search something"}])
        self.assertEqual(text, "Looking. Found it.")

    async def test_text_before_a_pause_counts_when_the_cap_is_hit(self):
        paused = _response(stop_reason="pause_turn", content=[SimpleNamespace(type="text", text="So far")])
        service, client = self.make_service(paused, _response(stop_reason="max_tokens", content=[]))
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}])
        # Not asked again as if nothing was written: there is text to post.
        self.assertEqual(client.beta.messages.create.await_count, 2)
        self.assertTrue(text.startswith("So far"))

    async def test_joins_multiple_text_blocks(self):
        content = [
            SimpleNamespace(type="server_tool_use"),
            SimpleNamespace(type="text", text="part one "),
            SimpleNamespace(type="text", text="part two"),
        ]
        service, _ = self.make_service(_response(content=content))
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}])
        self.assertEqual(text, "part one part two")

    async def test_refusal_raises(self):
        refusal = _response(content=[], stop_reason="refusal",
                            stop_details=SimpleNamespace(category="cyber"))
        service, _ = self.make_service(refusal)
        with self.assertRaises(AnthropicServiceError):
            await service.get_chat_completion(
                model="sonnet", messages=[{"role": "user", "content": "q"}])

    async def test_max_tokens_with_no_text_is_asked_again_with_a_higher_cap(self):
        service, client = self.make_service(_response(content=[], stop_reason="max_tokens"), _response("answer"))
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}], max_tokens=2000)
        self.assertEqual(text, "answer")
        caps = [c.kwargs["max_tokens"] for c in client.beta.messages.create.await_args_list]
        self.assertEqual(caps, [2000, MAX_TOKENS])

    async def test_max_tokens_mid_reply_is_marked_as_cut_off(self):
        service, client = self.make_service(_response("half an ans", stop_reason="max_tokens"))
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}], max_tokens=2000)
        self.assertEqual(text, "half an ans" + CUT_OFF_NOTE)
        self.assertEqual(client.beta.messages.create.await_count, 1)

    async def test_empty_response_raises(self):
        service, _ = self.make_service(_response(content=[]))
        with self.assertRaises(AnthropicServiceError):
            await service.get_chat_completion(
                model="sonnet", messages=[{"role": "user", "content": "q"}])

    async def test_clear_channel_cache_drops_history_breakpoint(self):
        service, client = self.make_service(_response("one"), _response("two"))
        await service.get_chat_completion(
            model="sonnet", messages=_history(3), channel_id=7)
        self.assertEqual(service._history_breakpoints, {(7, "sonnet"): 1})

        self.assertEqual(service.history_tokens(7, "sonnet"), anthropic_service._prompt_tokens(_usage()))
        self.assertEqual(service.history_tokens(7, "opus"), 0)
        self.assertEqual(anthropic_service.history_token_budget("sonnet"), 150_000)
        self.assertEqual(anthropic_service.history_token_budget("haiku"), 80_000)
        self.assertGreater(service.history_tokens(7, "sonnet"), 0)

        service.clear_channel_cache(7)
        service.clear_channel_cache(999)  # unknown channel is a no-op
        self.assertEqual(service._history_breakpoints, {})
        self.assertEqual(service.history_tokens(7, "sonnet"), 0)

        await service.get_chat_completion(
            model="sonnet", messages=_history(30), channel_id=7)
        second = client.beta.messages.create.call_args.kwargs["messages"]
        self.assertEqual(_marked(second), [28])

    async def test_cache_state_is_kept_per_model_so_switching_back_still_reads_the_cache(self):
        service, client = self.make_service(_response("one", id="msg_1"), _response("two", id="msg_2"),
                                            _response("three", id="msg_3"))
        await service.get_chat_completion(model="sonnet", messages=_history(3), channel_id=7)
        # One question to another model in between: it starts its own chain and leaves sonnet's alone.
        await service.get_chat_completion(model="opus", messages=_history(5), channel_id=7)
        opus = client.beta.messages.create.call_args.kwargs
        self.assertEqual(_marked(opus["messages"]), [3])
        self.assertEqual(opus["diagnostics"], {"previous_message_id": None})

        await service.get_chat_completion(model="sonnet", messages=_history(30), channel_id=7)
        back = client.beta.messages.create.call_args.kwargs
        # Sonnet's own earlier breakpoint is marked again, so what it cached before the switch reads.
        self.assertEqual(_marked(back["messages"]), [1, 28])
        self.assertEqual(back["diagnostics"], {"previous_message_id": "msg_1"})

        service.clear_channel_cache(7)
        self.assertEqual(service._history_breakpoints, {})

    async def test_cache_state_survives_a_restart(self):
        """A restarted service keeps the previous breakpoint and diagnostics chain for the channel."""
        import fakeredis
        from src.db.state_store import StateStore

        redis = fakeredis.FakeRedis(decode_responses=True)
        before = AnthropicService(api_key="test-key", context_store=StateStore(lambda: redis))
        client = MagicMock()
        client.beta.messages.create = AsyncMock(return_value=_response("one", id="msg_1"))
        before.set_client(client)
        await before.get_chat_completion(model="sonnet", messages=_history(3), channel_id=7)
        self.assertGreater(redis.ttl("cmwgpt:context:anthropic"), 0)

        after = AnthropicService(api_key="test-key", context_store=StateStore(lambda: redis))
        client.beta.messages.create = AsyncMock(return_value=_response("two", id="msg_2"))
        after.set_client(client)
        await after.get_chat_completion(model="sonnet", messages=_history(30), channel_id=7)
        kwargs = client.beta.messages.create.call_args.kwargs
        # The old history breakpoint is marked again, so the cache written before the restart reads.
        self.assertEqual(_marked(kwargs["messages"]), [1, 28])
        self.assertEqual(kwargs["diagnostics"], {"previous_message_id": "msg_1"})

        after.clear_channel_cache(7)
        self.assertEqual(redis.hgetall("cmwgpt:context:anthropic"), {})
        redis.hset("cmwgpt:context:anthropic", "8:sonnet", "[1]")
        with self.assertLogs("src.services.anthropic_service", "WARNING"):
            self.assertEqual(AnthropicService(context_store=StateStore(lambda: redis))._history_breakpoints, {})

    async def test_strips_bot_mention_using_resolved_bot_id(self):
        service, _ = self.make_service(_response("<@42> hello"), _response("<@42> hello"))
        service.set_bot_id_loader(lambda: 42)
        text, _ = await service.get_chat_completion(
            model="sonnet", messages=[{"role": "user", "content": "q"}])
        self.assertNotIn("<@42>", text)

        with patch("src.services.anthropic_service.resolve_bot_id", return_value=None) as mock_resolve:
            await service.get_chat_completion(
                model="sonnet", messages=[{"role": "user", "content": "q"}], bot_id=7)
        mock_resolve.assert_called_once_with(7, service._bot_id_loader)

    def test_get_client_uses_stock_sdk_with_retries_and_timeout(self):
        service = AnthropicService(api_key="test-key")
        with patch("src.services.anthropic_service.anthropic.AsyncAnthropic") as mock_cls:
            client = service.get_client()
            self.assertIs(service.get_client(), client)
        mock_cls.assert_called_once_with(api_key="test-key", max_retries=3, timeout=600.0)

    def test_get_client_requires_api_key(self):
        service = AnthropicService(api_key=None)
        with patch("src.services.anthropic_service.get_config",
                   return_value=SimpleNamespace(anthropic_api_key="")):
            with self.assertRaises(AnthropicServiceError):
                service.get_client()


class FakeMessageStream:
    """Stands in for ``client.beta.messages.stream(...)``: yields text events, then the final message."""

    def __init__(self, chunks, final, blocks=()):
        self._chunks = chunks
        self._final = final
        self._blocks = blocks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        yield SimpleNamespace(type="message_start")
        for block in self._blocks:
            yield SimpleNamespace(type="content_block_start", content_block=block)
        for chunk in self._chunks:
            yield SimpleNamespace(type="text", text=chunk)

    async def get_final_message(self):
        return self._final


class TestAnthropicStreaming(unittest.IsolatedAsyncioTestCase):
    async def test_streams_cleaned_text_so_far_and_returns_final(self):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.stream = MagicMock(
            return_value=FakeMessageStream(['"Hello', ', world"'], _response('"Hello, world"')))
        client.beta.messages.create = AsyncMock()
        service.set_client(client)
        seen = []

        text, cost = await service.get_chat_completion(
            model="sonnet",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            on_text=seen.append,
        )

        self.assertEqual(seen, ['"Hello', "Hello, world"])
        self.assertEqual(text, "Hello, world")
        self.assertGreater(cost, 0)
        client.beta.messages.create.assert_not_awaited()
        self.assertIn("diagnostics", client.beta.messages.stream.call_args.kwargs)


class ThinkingThenTextStream(FakeMessageStream):
    """A stream that thinks out loud before answering, like a medium-effort reply."""

    async def __aiter__(self):
        yield SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="thinking"))
        yield SimpleNamespace(type="thinking", thinking="Let me work out the secret plan")
        yield SimpleNamespace(type="content_block_delta",
                              delta=SimpleNamespace(type="thinking_delta", thinking=" in detail"))
        yield SimpleNamespace(type="content_block_stop")
        for chunk in self._chunks:
            yield SimpleNamespace(type="text", text=chunk)


class TestThinkingStaysOutOfTheReply(unittest.IsolatedAsyncioTestCase):
    async def test_only_text_is_streamed_and_returned(self):
        final = _response(content=[
            SimpleNamespace(type="thinking", thinking="Let me work out the secret plan in detail"),
            SimpleNamespace(type="text", text="Here's the answer."),
        ])
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.stream = MagicMock(return_value=ThinkingThenTextStream(["Here's ", "the answer."], final))
        service.set_client(client)
        seen = []

        text, _ = await service.get_chat_completion(model="sonnet", messages=USER, on_text=seen.append)

        self.assertEqual(text, "Here's the answer.")
        self.assertEqual(seen, ["Here's", "Here's the answer."])
        self.assertFalse(any("secret plan" in s for s in seen))
        self.assertEqual(client.beta.messages.stream.call_args.kwargs["output_config"], {"effort": "medium"})


class MarkupStream(FakeMessageStream):
    """A stream whose text turns into typed-out tool calls; notes whether it was read to the end."""

    def __init__(self, chunks):
        super().__init__(chunks, final=None)
        self.current_message_snapshot = SimpleNamespace(usage=SimpleNamespace(
            input_tokens=100, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1))
        self.finished = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield SimpleNamespace(type="text", text=chunk)
        self.finished = True

    async def get_final_message(self):
        raise AssertionError("a stopped stream has no final message")


MARKUP = ['Ha. ', '<invoke name="react">\n', '<parameter name="emoji">😂</parameter>\n', "</invoke>" * 50]


class TestToolMarkupInReplies(unittest.IsolatedAsyncioTestCase):
    def _service(self, *streams):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.stream = MagicMock(side_effect=list(streams))
        service.set_client(client)
        return service, client

    async def test_stops_the_stream_and_asks_again(self):
        bad = MarkupStream(MARKUP)
        service, client = self._service(bad, FakeMessageStream(["Back in 2005."], _response("Back in 2005.")))
        seen = []

        text, cost = await service.get_chat_completion(model="sonnet", messages=USER, on_text=seen.append)

        self.assertEqual(text, "Back in 2005.")
        self.assertFalse(bad.finished)
        self.assertEqual(client.beta.messages.stream.call_count, 2)
        # The markup never reaches the preview: the text before it does, then it's cleared.
        self.assertFalse(any("<invoke" in s or "<parameter" in s for s in seen))
        self.assertEqual(seen, ["Ha.", "", "Back in 2005."])
        self.assertGreater(cost, 0)

    async def test_gives_up_after_one_retry(self):
        service, client = self._service(MarkupStream(MARKUP), MarkupStream(MARKUP))

        with self.assertRaises(AnthropicServiceError) as ctx:
            await service.get_chat_completion(model="sonnet", messages=USER, on_text=lambda _: None)

        self.assertIn("tool calls out as text", str(ctx.exception))
        self.assertEqual(client.beta.messages.stream.call_count, 2)

    async def test_unstreamed_reply_with_markup_is_asked_again(self):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(side_effect=[
            _response('<function_calls>\n<invoke name="remember">'), _response("A verse")])
        service.set_client(client)

        text, _ = await service.get_chat_completion(model="sonnet", messages=USER)

        self.assertEqual(text, "A verse")
        self.assertEqual(client.beta.messages.create.await_count, 2)

    async def test_ordinary_angle_brackets_are_fine(self):
        reply = "Use <parameter> tags in XML, or <invoke> in docs."
        service, client = self._service(FakeMessageStream([reply], _response(reply)))

        text, _ = await service.get_chat_completion(model="sonnet", messages=USER, on_text=lambda _: None)

        self.assertEqual(text, reply)
        self.assertEqual(client.beta.messages.stream.call_count, 1)


class TestReplyMaxTokens(unittest.IsolatedAsyncioTestCase):
    async def test_max_tokens_is_passed(self):
        from src.services.anthropic_service import REPLY_MAX_TOKENS
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(return_value=_response("answer"))
        service.set_client(client)

        await service.get_chat_completion(model="sonnet", messages=USER, max_tokens=REPLY_MAX_TOKENS)

        self.assertEqual(client.beta.messages.create.call_args.kwargs["max_tokens"], REPLY_MAX_TOKENS)

    async def test_default_is_the_full_cap(self):
        from src.services.anthropic_service import MAX_TOKENS
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(return_value=_response("hi"))
        service.set_client(client)

        await service.get_chat_completion(model="sonnet", messages=USER)

        self.assertEqual(client.beta.messages.create.call_args.kwargs["max_tokens"], MAX_TOKENS)


class TestStreamingStatuses(unittest.IsolatedAsyncioTestCase):
    async def test_statuses_follow_what_the_model_starts(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        first = _response(stop_reason="tool_use", content=[call])
        second = _response("answer")
        blocks = [SimpleNamespace(type="thinking"), SimpleNamespace(type="server_tool_use", name="web_search"),
                  SimpleNamespace(type="web_search_tool_result"), SimpleNamespace(type="tool_use", name="recall_channel"),
                  SimpleNamespace(type="text")]
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.stream = MagicMock(
            side_effect=[FakeMessageStream([], first, blocks), FakeMessageStream(["answer"], second)])
        service.set_client(client)
        statuses = []
        tool = ChatTool({"name": "recall_channel", "input_schema": {"type": "object"}},
                        AsyncMock(return_value=text_result("lately")), "remembering...")

        await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[tool], on_text=lambda _: None,
            on_status=statuses.append)

        self.assertEqual(statuses, [
            THINKING_STATUS, THINKING_STATUS, WEB_SEARCH_STATUS, SEARCH_RESULTS_STATUS,
            "remembering...",  # as the call starts streaming
            "remembering...",  # while it runs
            THINKING_STATUS,   # the next request
        ])

    def test_advisor_call_has_its_own_status(self):
        block = SimpleNamespace(type="server_tool_use", name="advisor")
        self.assertEqual(_block_status(block, {}), ADVISOR_STATUS)


class TestDispatchRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_direct_model_uses_anthropic_service(self):
        gemini_service = MagicMock()
        gemini_service.get_chat_completion = AsyncMock()
        anthropic_service = MagicMock()
        anthropic_service.get_chat_completion = AsyncMock(return_value=("reply", 0.01))

        reply, cost = await dispatch_completion(
            model="sonnet",
            messages=[{"role": "user", "content": "hi"}],
            system_prompt="sys",
            gemini_service=gemini_service,
            anthropic_service=anthropic_service,
            identity={"channel_id": 1},
        )
        self.assertEqual((reply, cost), ("reply", 0.01))
        gemini_service.get_chat_completion.assert_not_awaited()
        anthropic_service.get_chat_completion.assert_awaited_once()

    async def test_gemini_model_uses_gemini_service(self):
        gemini_service = MagicMock()
        gemini_service.get_chat_completion = AsyncMock(return_value=("reply", 0.02))
        anthropic_service = MagicMock()
        anthropic_service.get_chat_completion = AsyncMock()

        reply, cost = await dispatch_completion(
            model="argon",
            messages=[{"role": "user", "content": "hi"}],
            system_prompt="sys",
            gemini_service=gemini_service,
            anthropic_service=anthropic_service,
            identity={"channel_id": 1},
            effort="high",
            tools=["a tool"],
        )
        self.assertEqual((reply, cost), ("reply", 0.02))
        kwargs = gemini_service.get_chat_completion.await_args.kwargs
        self.assertEqual((kwargs["effort"], kwargs["tools"], kwargs["search"]), ("high", ["a tool"], True))
        anthropic_service.get_chat_completion.assert_not_awaited()


USER = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]


class TestCacheDiagnostics(unittest.IsolatedAsyncioTestCase):
    def make_service(self, *responses):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(side_effect=list(responses))
        service.set_client(client)
        return service, client

    def previous_ids(self, client):
        return [c.kwargs["diagnostics"]["previous_message_id"] for c in client.beta.messages.create.call_args_list]

    async def test_opts_in_on_every_request_and_chains_ids_per_channel(self):
        service, client = self.make_service(
            _response(id="msg_a"), _response(id="msg_b"), _response(id="msg_other"))
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=2)

        self.assertEqual(self.previous_ids(client), [None, "msg_a", None])
        for call in client.beta.messages.create.call_args_list:
            self.assertIn(CACHE_DIAGNOSIS_BETA, call.kwargs["betas"])

    async def test_calls_without_a_channel_never_chain(self):
        service, client = self.make_service(_response(id="msg_a"), _response(id="msg_b"))
        await service.get_chat_completion(model="sonnet", messages=USER)
        await service.get_chat_completion(model="sonnet", messages=USER)
        self.assertEqual(self.previous_ids(client), [None, None])

    async def test_pause_turn_continuation_compares_against_the_paused_response(self):
        service, client = self.make_service(
            _response(id="msg_paused", stop_reason="pause_turn"), _response(id="msg_done"),
            _response(id="msg_next"))
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        self.assertEqual(self.previous_ids(client), [None, "msg_paused", "msg_done"])

    async def test_clear_channel_cache_restarts_the_chain(self):
        service, client = self.make_service(_response(id="msg_a"), _response(id="msg_b"))
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        service.clear_channel_cache(1)
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        self.assertEqual(self.previous_ids(client), [None, None])

    async def test_a_cache_miss_that_read_little_is_a_warning(self):
        reason = SimpleNamespace(type="system_changed", cache_missed_input_tokens=4200)
        service, _ = self.make_service(_response(
            diagnostics=SimpleNamespace(cache_miss_reason=reason),
            usage=SimpleNamespace(input_tokens=100, output_tokens=5, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=4100)))
        with self.assertLogs("src.services.anthropic_service", level="WARNING") as logs:
            await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        self.assertTrue(any("system_changed" in line and "4200" in line and "0%" in line for line in logs.output))

    async def test_a_cache_miss_that_still_read_most_of_the_prompt_is_info(self):
        # What 13:33:43 looked like: the previous request's tool round is gone, but the cache held.
        reason = SimpleNamespace(type="messages_changed", cache_missed_input_tokens=8700)
        service, _ = self.make_service(_response(
            diagnostics=SimpleNamespace(cache_miss_reason=reason),
            usage=SimpleNamespace(input_tokens=427, output_tokens=5, cache_read_input_tokens=36729,
                                  cache_creation_input_tokens=301)))
        with self.assertLogs("src.services.anthropic_service", level="INFO") as logs:
            await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        self.assertTrue(any("messages_changed" in line and "98%" in line for line in logs.output))
        self.assertFalse(any(line.startswith("WARNING") for line in logs.output))

    async def test_reasons_without_lost_tokens_are_info(self):
        reason = SimpleNamespace(type="previous_message_not_found")
        service, _ = self.make_service(
            _response(diagnostics=SimpleNamespace(cache_miss_reason=reason)))
        with self.assertLogs("src.services.anthropic_service", level="INFO") as logs:
            await service.get_chat_completion(model="sonnet", messages=USER, channel_id=1)
        self.assertTrue(any("previous_message_not_found" in line for line in logs.output))
        self.assertFalse(any(line.startswith("WARNING") for line in logs.output))


if __name__ == "__main__":
    unittest.main()


class TestClientTools(unittest.IsolatedAsyncioTestCase):
    def make_service(self, *responses):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(side_effect=list(responses))
        service.set_client(client)
        return service, client

    def tool(self, name="recall_channel", result=None, preview="-# remembering..."):
        definition = {"name": name, "input_schema": {"type": "object", "properties": {}}}
        run = AsyncMock(return_value=result or text_result("the summary"))
        return ChatTool(definition, run, preview)

    async def test_runs_the_call_and_sends_its_result_back(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        first = _response(stop_reason="tool_use", content=[call], id="msg_1")
        service, client = self.make_service(first, _response("answer", id="msg_2"))
        tool = self.tool()

        text, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[tool])

        self.assertEqual(text, "answer")
        tool.run.assert_awaited_once_with({})
        first_call, second_call = (c.kwargs for c in client.beta.messages.create.call_args_list)
        self.assertIn("recall_channel", [t.get("name") for t in first_call["tools"]])
        self.assertEqual(second_call["tools"], first_call["tools"])
        _, assistant, results = second_call["messages"]
        self.assertEqual(assistant, {"role": "assistant", "content": [call]})
        # The tool results carry a cache breakpoint, so the next round reads them from cache.
        self.assertEqual(results["content"], [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "the summary"}],
             "cache_control": {"type": "ephemeral"}},
        ])

    async def test_only_the_latest_tool_round_keeps_a_breakpoint(self):
        calls = [SimpleNamespace(type="tool_use", id=f"toolu_{i}", name="recall_channel", input={}) for i in (1, 2)]
        service, client = self.make_service(
            _response(stop_reason="tool_use", content=[calls[0]], id="msg_1"),
            _response(stop_reason="tool_use", content=[calls[1]], id="msg_2"),
            _response("answer", id="msg_3"),
        )

        await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()])

        third_call = client.beta.messages.create.call_args_list[2].kwargs
        marked = [b for m in third_call["messages"] if isinstance(m["content"], list)
                  for b in m["content"] if isinstance(b, dict) and "cache_control" in b]
        self.assertEqual([b.get("tool_use_id") for b in marked], ["toolu_2"])

    async def test_files_and_costs_from_tools_reach_the_reply(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="draw", input={"prompt": "a cat"})
        first = _response(stop_reason="tool_use", content=[SimpleNamespace(type="text", text="On it."), call])
        service, _ = self.make_service(first, _response("Came out great."))
        image = MagicMock()
        tool = self.tool("draw", ToolResult(content=[{"type": "text", "text": "drew"}], cost=0.5, files=[image]))

        reply, cost = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[tool])

        self.assertEqual(reply, {"text": "On it.\n\nCame out great.", "files": [image]})
        self.assertAlmostEqual(cost, 0.5 + 2 * _usage_cost(_usage(), DIRECT_MODELS["sonnet"]))

    def react_tool(self, result=None):
        definition = {"name": "react", "input_schema": {"type": "object", "properties": {}}}
        return ChatTool(definition, AsyncMock(return_value=result or text_result("Reacted.")),
                        "reacting...", ends_round=True)

    async def test_a_reaction_next_to_a_finished_reply_ends_it(self):
        # 2026-12-01: the reply plus a react call, then the model wrote the reply again after
        # "Reacted." and both were posted.
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="react", input={"emoji": "kekw"})
        first = _response(stop_reason="tool_use", content=[SimpleNamespace(type="text", text="Good one."), call])
        service, client = self.make_service(first, _response("Good one."))
        tool = self.react_tool()

        reply, _ = await service.get_chat_completion(model="sonnet", messages=USER, tools=[tool])

        self.assertEqual(reply, "Good one.")
        tool.run.assert_awaited_once()
        self.assertEqual(client.beta.messages.create.await_count, 1)

    async def test_a_reaction_with_no_reply_yet_asks_again(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="react", input={"emoji": "kekw"})
        service, client = self.make_service(_response(stop_reason="tool_use", content=[call]), _response("Ha."))

        reply, _ = await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.react_tool()])

        self.assertEqual(reply, "Ha.")
        self.assertEqual(client.beta.messages.create.await_count, 2)

    async def test_a_failed_reaction_or_another_tool_asks_again(self):
        for tools, names in (
            ([self.react_tool(text_result("Unknown emoji.", is_error=True))], ["react"]),
            ([self.react_tool(), self.tool()], ["react", "recall_channel"]),
        ):
            with self.subTest(names=names):
                calls = [SimpleNamespace(type="tool_use", id=f"toolu_{n}", name=n, input={}) for n in names]
                first = _response(stop_reason="tool_use", content=[SimpleNamespace(type="text", text="Hm."), *calls])
                service, client = self.make_service(first, _response("Right."))

                reply, _ = await service.get_chat_completion(model="sonnet", messages=USER, tools=tools)

                self.assertEqual(reply, "Hm.\n\nRight.")
                self.assertEqual(client.beta.messages.create.await_count, 2)

    async def test_a_rounds_tool_calls_run_side_by_side_in_order(self):
        calls = [
            SimpleNamespace(type="tool_use", id="toolu_1", name="slow", input={}),
            SimpleNamespace(type="tool_use", id="toolu_2", name="fast", input={}),
        ]
        first = _response(stop_reason="tool_use", content=calls)
        service, client = self.make_service(first, _response("answer"))
        fast_done = asyncio.Event()

        async def slow(_args):
            # Only finishes if "fast" runs while it waits, i.e. the calls run concurrently.
            await asyncio.wait_for(fast_done.wait(), timeout=1)
            return text_result("slow result")

        async def fast(_args):
            fast_done.set()
            return text_result("fast result")

        tools = [
            ChatTool({"name": "slow", "input_schema": {"type": "object"}}, slow, "-# slow..."),
            ChatTool({"name": "fast", "input_schema": {"type": "object"}}, fast, "-# fast..."),
        ]
        await service.get_chat_completion(model="sonnet", messages=USER, tools=tools)

        results = client.beta.messages.create.call_args_list[1].kwargs["messages"][-1]["content"]
        self.assertEqual([r["tool_use_id"] for r in results], ["toolu_1", "toolu_2"])
        self.assertEqual(results[0]["content"], [{"type": "text", "text": "slow result"}])

    async def test_every_request_is_recorded_as_claude_direct(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        first = _response(stop_reason="tool_use", content=[call])
        service, _ = self.make_service(first, _response("answer"))

        with cost_scope() as ledger:
            _, cost = await service.get_chat_completion(
                model="sonnet", messages=USER, tools=[self.tool()])

        self.assertAlmostEqual(ledger.by_provider["claude-direct"], cost)
        self.assertAlmostEqual(cost, 2 * _usage_cost(_usage(), DIRECT_MODELS["sonnet"]))

    async def test_a_too_large_strict_grammar_retries_without_strict(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        too_big = anthropic.BadRequestError(
            "The compiled grammar is too large, which would cause performance issues.",
            response=httpx.Response(400, request=request), body=None)
        service, client = self.make_service(too_big, _response("answer"))
        strict_tool = self.tool()
        strict_tool.definition["strict"] = True

        text, _ = await service.get_chat_completion(model="sonnet", messages=USER, tools=[strict_tool])

        self.assertEqual(text, "answer")
        first, retry = (c.kwargs for c in client.beta.messages.create.call_args_list)
        self.assertTrue(any(t.get("strict") for t in first["tools"]))
        self.assertFalse(any(t.get("strict") for t in retry["tools"]))

    async def test_other_bad_requests_still_fail(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        bad = anthropic.BadRequestError("messages: roles must alternate", response=httpx.Response(400, request=request),
                                        body=None)
        service, client = self.make_service(bad)
        with self.assertRaises(AnthropicServiceError):
            await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()])
        self.assertEqual(client.beta.messages.create.await_count, 1)

    async def test_mention_requests_get_the_neon_logs_read_only(self):
        service, client = self.make_service(_response("answer"))
        service._neon_read_token = "nnr_read"
        service._neon_mcp_url = "https://neon-edge.example/mcp"
        service._logs_channel_id = 42

        await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()], channel_id=42)

        sent = client.beta.messages.create.call_args.kwargs
        server = sent["mcp_servers"][0]
        self.assertEqual((server["name"], server["url"], server["authorization_token"]),
                         ("neon", "https://neon-edge.example/mcp", "nnr_read"))
        toolset = next(t for t in sent["tools"] if t.get("type") == "mcp_toolset")
        self.assertEqual(toolset["mcp_server_name"], "neon")
        for name in ("query_run", "issue_list", "search_logs", "get_trace", "llm_usage", "service_status"):
            self.assertIn(name, toolset["configs"])
        self.assertNotIn("metrics_query", toolset["configs"])
        self.assertEqual(toolset["default_config"], {"enabled": False})
        self.assertIn("mcp-client-2025-11-20", sent["betas"])
        self.assertTrue(service.logs_available(42))

    def test_logs_need_both_neon_settings(self):
        service, _ = self.make_service()
        service._logs_channel_id = 42
        self.assertFalse(service.logs_configured)
        service._neon_read_token = "nnr_read"  # without a URL there are no logs
        self.assertFalse(service.logs_configured)
        self.assertFalse(service.logs_available(42))
        service._neon_mcp_url = "https://neon-edge.example/mcp"
        self.assertTrue(service.logs_configured)
        self.assertTrue(service.logs_available(42))

    async def test_no_logs_without_a_key_outside_the_channel_or_without_client_tools(self):
        service, client = self.make_service(_response("answer"), _response("answer"), _response("answer"),
                                            _response("answer"))
        service._logs_channel_id = 42
        await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()],
                                          channel_id=42)
        service._neon_read_token = "nnr_read"
        service._neon_mcp_url = "https://neon-edge.example/mcp"
        # Another channel, or no channel set at all, doesn't get them.
        await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()],
                                          channel_id=7)
        service._logs_channel_id = None
        await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()],
                                          channel_id=42)
        service._logs_channel_id = 42
        # A background job (no client tools) doesn't get them either.
        await service.get_chat_completion(model="sonnet", messages=USER, channel_id=42)
        self.assertFalse(service.logs_available(7))
        for call in client.beta.messages.create.call_args_list:
            self.assertNotIn("mcp_servers", call.kwargs)

    async def test_a_logs_mcp_failure_retries_without_the_logs(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        auth = anthropic.BadRequestError(
            "mcp_servers[0] 'neon': Authentication error while communicating with MCP server.",
            response=httpx.Response(400, request=request), body=None)
        service, client = self.make_service(auth, _response("answer"))
        service._neon_read_token = "nnr_revoked"
        service._neon_mcp_url = "https://neon-edge.example/mcp"
        service._logs_channel_id = 42

        text, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()], channel_id=42)

        self.assertEqual(text, "answer")
        first, retry = (c.kwargs for c in client.beta.messages.create.call_args_list)
        self.assertIn("mcp_servers", first)
        self.assertNotIn("mcp_servers", retry)
        self.assertFalse(any(t.get("type") == "mcp_toolset" for t in retry["tools"]))
        self.assertNotIn("mcp-client-2025-11-20", retry["betas"])

    async def test_a_logs_mcp_failure_after_a_tool_round_drops_the_earlier_thinking(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        down = anthropic.BadRequestError(
            "mcp_servers[0] 'neon': Connection error while communicating with MCP server.",
            response=httpx.Response(400, request=request), body=None)
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        service, client = self.make_service(
            _response(stop_reason="tool_use", content=[call]), down, _response("answer"))
        service._neon_read_token = "nnr_read"
        service._neon_mcp_url = "https://neon-edge.example/mcp"
        service._logs_channel_id = 42

        text, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()], channel_id=42)

        self.assertEqual(text, "answer")
        first, _, retry = (c.kwargs for c in client.beta.messages.create.call_args_list)
        self.assertNotIn("thinking", first)
        self.assertEqual(retry["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", retry["betas"])

    async def test_a_schema_failure_is_discarded_and_asked_again_once(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        failed = _response(stop_reason="schema_enforcement_failed", content=[
            SimpleNamespace(type="text", text="let me che"), call])
        tool = self.tool()
        service, client = self.make_service(failed, _response("answer"))
        text, cost = await service.get_chat_completion(model="sonnet", messages=USER, tools=[tool])
        self.assertEqual(text, "answer")
        self.assertAlmostEqual(cost, 2 * _usage_cost(_usage(), DIRECT_MODELS["sonnet"]))
        tool.run.assert_not_awaited()

        service, client = self.make_service(failed, failed)
        with self.assertRaises(AnthropicServiceError):
            await service.get_chat_completion(model="sonnet", messages=USER, tools=[tool])
        self.assertEqual(client.beta.messages.create.await_count, 2)

    async def test_a_failing_tool_becomes_an_error_result(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        service, client = self.make_service(
            _response(stop_reason="tool_use", content=[call]), _response("sorry"))
        tool = self.tool()
        tool.run.side_effect = RuntimeError("redis down")

        await service.get_chat_completion(model="sonnet", messages=USER, tools=[tool])

        result = client.beta.messages.create.call_args.kwargs["messages"][-1]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("redis down", result["content"][0]["text"])

    async def test_stops_offering_tool_calls_after_the_round_limit(self):
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        rounds = [_response(stop_reason="tool_use", content=[call]) for _ in range(MAX_TOOL_ROUNDS)]
        service, client = self.make_service(*rounds, _response("done"))

        text, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()])

        self.assertEqual(text, "done")
        calls = client.beta.messages.create.call_args_list
        self.assertEqual(len(calls), MAX_TOOL_ROUNDS + 1)
        self.assertNotIn("tool_choice", calls[-2].kwargs)
        self.assertEqual(calls[-1].kwargs["tool_choice"], {"type": "none"})


class TestCodeExecution(unittest.IsolatedAsyncioTestCase):
    def make_service(self, *responses):
        service = AnthropicService(api_key="test-key")
        client = MagicMock()
        client.beta.messages.create = AsyncMock(side_effect=list(responses))
        client.files.retrieve_metadata = AsyncMock(
            return_value=SimpleNamespace(filename="../chart.png", size_bytes=3))
        client.files.download = AsyncMock(return_value=SimpleNamespace(read=AsyncMock(return_value=b"png")))
        service.set_client(client)
        return service, client

    def tool(self):
        definition = {"name": "recall_channel", "input_schema": {"type": "object", "properties": {}}}
        return ChatTool(definition, AsyncMock(return_value=text_result("x")), "remembering...")

    async def test_offered_only_with_client_tools(self):
        service, client = self.make_service(_response("a"), _response("b"))
        await service.get_chat_completion(model="sonnet", messages=USER)
        await service.get_chat_completion(model="sonnet", messages=USER, tools=[self.tool()])
        without, with_tools = (c.kwargs["tools"] for c in client.beta.messages.create.call_args_list)
        self.assertNotIn(CODE_EXECUTION_TOOL, without)
        self.assertIn(CODE_EXECUTION_TOOL, with_tools)

    async def test_saved_files_are_attached_and_the_container_is_reused(self):
        output = SimpleNamespace(type="bash_code_execution_output", file_id="file_1")
        result = SimpleNamespace(type="bash_code_execution_tool_result", content=SimpleNamespace(
            type="bash_code_execution_result", content=[output], stdout="", stderr="", return_code=0))
        call = SimpleNamespace(type="tool_use", id="toolu_1", name="recall_channel", input={})
        first = _response(stop_reason="tool_use", content=[result, call])
        first.container = SimpleNamespace(id="container_1")
        service, client = self.make_service(first, _response("Here's the chart."))

        reply, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()])

        self.assertEqual(reply["text"], "Here's the chart.")
        self.assertEqual([f.filename for f in reply["files"]], ["chart.png"])
        client.files.download.assert_awaited_once_with("file_1")
        second_call = client.beta.messages.create.call_args_list[1].kwargs
        self.assertEqual(second_call["container"], "container_1")

    async def test_python_code_files_are_attached_too(self):
        # code_execution_20260521 returns Python runs as code_execution_* blocks, not bash_*.
        output = SimpleNamespace(type="code_execution_output", file_id="file_1")
        result = SimpleNamespace(type="code_execution_tool_result", content=SimpleNamespace(
            type="code_execution_result", content=[output], stdout="", stderr="", return_code=0))
        service, client = self.make_service(_response("Here's the chart.", content=[
            SimpleNamespace(type="server_tool_use", id="srvtoolu_1", name="code_execution", input={}),
            result, SimpleNamespace(type="text", text="Here's the chart.")]))

        reply, _ = await service.get_chat_completion(
            model="sonnet", messages=USER, tools=[self.tool()])

        self.assertEqual([f.filename for f in reply["files"]], ["chart.png"])
        client.files.download.assert_awaited_once_with("file_1")

    def test_code_blocks_report_running_code(self):
        block = SimpleNamespace(type="server_tool_use", name="bash_code_execution")
        self.assertEqual(_block_status(block, {}), CODE_STATUS)
        self.assertEqual(_block_status(SimpleNamespace(type="server_tool_use", name="web_search"), {}),
                         WEB_SEARCH_STATUS)


def test_logs_note_teaches_neon_clickhouse():
    from src.bot.handlers.mention import _logs_note

    neon = _logs_note(42)
    assert "attributes['key']" in neon and "hasToken" in neon and "search_logs" in neon
    assert "->>" not in neon and "42" in neon


def test_neon_mcp_url_carries_the_current_traceparent():
    from opentelemetry.sdk.trace import TracerProvider
    from src.services.anthropic_service import with_traceparent

    tracer = TracerProvider().get_tracer("t")
    assert with_traceparent("https://n/mcp") == "https://n/mcp"  # no span: unchanged
    with tracer.start_as_current_span("mention") as span:
        ctx = span.get_span_context()
        url = with_traceparent("https://n/mcp")
    assert url.startswith(f"https://n/mcp?traceparent=00-{ctx.trace_id:032x}-{ctx.span_id:016x}-")
    with tracer.start_as_current_span("mention"):
        assert with_traceparent("https://n/mcp?a=1").startswith("https://n/mcp?a=1&traceparent=00-")
