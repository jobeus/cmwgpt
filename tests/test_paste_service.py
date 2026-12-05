"""Tests for PasteService using injected client factories and cache hooks."""

import unittest
from unittest.mock import AsyncMock

import httpx

from src.services.paste_service import PasteService, readable_timestamp, with_times


class FakeResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


class FakeClientContext:
    def __init__(self, client):
        self._client = client

    async def __aenter__(self):
        return self._client

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestPasteService(unittest.IsolatedAsyncioTestCase):
    async def test_upload_markdown_returns_markdown_url_and_injects_cache(self):
        injected = []

        class FakeClient:
            async def post(self, url, content):
                self.last_url = url
                self.last_content = content
                return FakeResponse(201, "https://paste.jobe.wtf/abc123")

        fake_client = FakeClient()
        service = PasteService(
            cache_injector=AsyncMock(side_effect=lambda url, text: injected.append((url, text))),
            client_factory=lambda timeout: FakeClientContext(fake_client),
        )

        result = await service.upload_markdown("hello world")

        self.assertEqual(result, "https://paste.jobe.wtf/abc123.md")
        self.assertEqual(fake_client.last_url, "https://paste.jobe.wtf")
        self.assertEqual(fake_client.last_content, b"hello world")
        self.assertEqual(injected, [("https://paste.jobe.wtf/abc123.md", "hello world")])

    async def test_user_mentions_are_written_as_names(self):
        """A paste is read outside Discord, where ``<@id>`` is just a number."""
        injected = []

        class FakeClient:
            async def post(self, url, content):
                self.last_content = content
                return FakeResponse(201, "https://paste.jobe.wtf/abc123")

        fake_client = FakeClient()
        service = PasteService(
            cache_injector=AsyncMock(side_effect=lambda url, text: injected.append(text)),
            client_factory=lambda timeout: FakeClientContext(fake_client),
        )
        names = {111: "Arthur", 222: "Ford Prefect"}
        service.set_name_resolver(lambda user_id, guild_id: names.get(user_id))

        await service.upload_markdown("<@111> owes <@!222> a towel; <@333> and the <@&444> role don't.")

        expected = "@Arthur owes @Ford Prefect a towel; <@333> and the <@&444> role don't."
        self.assertEqual(fake_client.last_content, expected.encode("utf-8"))
        self.assertEqual(injected, [expected])

    def test_names_are_looked_up_in_the_paste_s_server(self):
        service = PasteService()
        seen = []
        service.set_name_resolver(lambda user_id, guild_id: seen.append(guild_id) or "Memout")
        self.assertEqual(service.with_names("hi <@111>", 42), "hi @Memout")
        self.assertEqual(seen, [42])

    def test_names_are_left_alone_without_a_resolver_or_when_it_fails(self):
        service = PasteService()
        self.assertEqual(service.with_names("hi <@111>"), "hi <@111>")
        service.set_name_resolver(lambda user_id, guild_id: 1 / 0)
        with self.assertLogs("src.services.paste_service", "WARNING"):
            self.assertEqual(service.with_names("hi <@111>"), "hi <@111>")

    def test_discord_timestamps_are_written_in_every_style(self):
        """2026-12-05 22:04:05 UTC is 3:04:05 PM MST; 2026-07-04 18:00 UTC is noon MDT."""
        winter, summer = 1796508245, 1783188000
        self.assertEqual(readable_timestamp(winter, "t"), "3:04 PM MST")
        self.assertEqual(readable_timestamp(winter, "T"), "3:04:05 PM MST")
        self.assertEqual(readable_timestamp(winter, "d"), "12/05/2026")
        self.assertEqual(readable_timestamp(winter, "D"), "December 5, 2026")
        self.assertEqual(readable_timestamp(winter, "f"), "December 5, 2026 3:04 PM MST")
        self.assertEqual(readable_timestamp(winter), "December 5, 2026 3:04 PM MST")
        self.assertEqual(readable_timestamp(winter, "F"), "Saturday, December 5, 2026 3:04 PM MST")
        self.assertEqual(readable_timestamp(winter, "R"), "Saturday, December 5, 2026 3:04 PM MST")
        self.assertEqual(readable_timestamp(winter, "q"), "December 5, 2026 3:04 PM MST")
        self.assertEqual(readable_timestamp(summer, "t"), "12:00 PM MDT")

    def test_with_times_rewrites_timestamps_and_leaves_the_rest(self):
        self.assertEqual(
            with_times("lunch <t:1796508245:t>, not <t:abc> or <t:9999999999999:F>"),
            "lunch 3:04 PM MST, not <t:abc> or <t:9999999999999:F>",
        )

    async def test_uploads_write_timestamps_out(self):
        class FakeClient:
            async def post(self, url, content):
                self.last_content = content
                return FakeResponse(201, "https://paste.jobe.wtf/abc123")

        fake_client = FakeClient()
        service = PasteService(client_factory=lambda timeout: FakeClientContext(fake_client))
        await service.upload_markdown("due <t:1796508245:D>")
        self.assertEqual(fake_client.last_content, b"due December 5, 2026")

    async def test_upload_markdown_raises_on_non_201_status(self):
        class FakeClient:
            async def post(self, url, content):
                return FakeResponse(500, "nope")

        service = PasteService(client_factory=lambda timeout: FakeClientContext(FakeClient()))

        with self.assertRaises(Exception) as ctx:
            await service.upload_markdown("bad")

        self.assertIn("Paste service error: 500 - nope", str(ctx.exception))

    async def test_upload_markdown_wraps_request_errors(self):
        request = httpx.Request("POST", "https://paste.jobe.wtf")

        class FakeClient:
            async def post(self, url, content):
                raise httpx.RequestError("network down", request=request)

        service = PasteService(client_factory=lambda timeout: FakeClientContext(FakeClient()))

        with self.assertRaises(Exception) as ctx:
            await service.upload_markdown("boom")

        self.assertIn("Failed to upload to paste service", str(ctx.exception))

    async def test_default_client_factory_is_httpx_async_client(self):
        service = PasteService()
        self.assertIs(service._client_factory, httpx.AsyncClient)

        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["body"] = request.content
            return httpx.Response(201, text="https://paste.jobe.wtf/real\n")

        transport = httpx.MockTransport(handler)
        service = PasteService(
            client_factory=lambda timeout: httpx.AsyncClient(timeout=timeout, transport=transport)
        )

        self.assertEqual(await service.upload_markdown("hi"), "https://paste.jobe.wtf/real.md")
        self.assertEqual(seen, {"url": "https://paste.jobe.wtf", "body": b"hi"})
