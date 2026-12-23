"""Tests for the proxy that keeps yt-dlp downloads on public addresses."""

import asyncio
import base64
import http.server
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from src.services.video_service import VideoError, _ytdlp_video, download_video
from src.utils.public_proxy import _proxied_formats_only, public_only_proxy
from src.utils.ssrf_guard import public_addresses_sync
from tests.config_helpers import cfg


class Server:
    """A local web server. ``/video.mp4`` is a video, ``/to?<url>`` redirects to ``<url>``."""

    def __init__(self):
        self.paths = []
        self.bodies = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _serve(self):
                outer.paths.append(self.path)
                outer.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                if self.path.startswith("/to?"):
                    self.send_response(302)
                    self.send_header("Location", self.path[4:])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", "4")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(b"abcd")

            do_GET = do_HEAD = do_POST = _serve

            def log_message(self, *args):
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_port
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


async def fake_addresses(host):
    """``*.example`` is public (and served by this machine); everything else gets the real check."""
    return ["127.0.0.1"] if host.endswith(".example") else public_addresses_sync(host)


class TestPublicOnlyProxy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)
        self.site = f"http://site.example:{self.server.port}"
        self.private = f"http://127.0.0.1:{self.server.port}/video.mp4"
        patcher = patch("src.utils.public_proxy.public_addresses", side_effect=fake_addresses)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_passes_public_requests_along(self):
        async with public_only_proxy() as proxy, httpx.AsyncClient(proxy=proxy.url) as client:
            got = await client.get(f"{self.site}/video.mp4?a=1")
            posted = await client.post(f"{self.site}/form", content=b"x" * 200_000)
        self.assertEqual((got.content, posted.status_code), (b"abcd", 200))
        self.assertEqual(self.server.paths, ["/video.mp4?a=1", "/form"])
        self.assertEqual(self.server.bodies[1], b"x" * 200_000)
        self.assertEqual(proxy.refused, [])

    async def test_refuses_private_addresses_plain_and_tunnelled(self):
        async with public_only_proxy() as proxy, httpx.AsyncClient(proxy=proxy.url) as client:
            for host in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
                self.assertEqual((await client.get(f"http://{host}:{self.server.port}/")).status_code, 403)
                with self.assertRaises(httpx.ProxyError):
                    await client.get(f"https://{host}:{self.server.port}/")
            reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
            writer.write(f"CONNECT [::1]:{self.server.port} HTTP/1.1\r\n\r\n".encode())
            self.assertIn(b" 403 ", await asyncio.wait_for(reader.read(), 5))
            writer.close()
        self.assertEqual(len(proxy.refused), 7)
        self.assertEqual(self.server.paths, [])

    async def test_a_second_request_on_a_connection_never_reaches_a_server(self):
        async with public_only_proxy() as proxy:
            reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
            request = f"GET {self.site}/one HTTP/1.1\r\nHost: site.example\r\n\r\n"
            writer.write((request + f"GET {self.private} HTTP/1.1\r\nHost: x\r\n\r\n").encode())
            await asyncio.wait_for(reader.read(), 5)
            writer.close()
        self.assertEqual(self.server.paths, ["/one"])

    async def test_upstream_proxy_gets_the_login_and_only_public_hosts(self):
        heads = []

        async def upstream(reader, writer):
            heads.append((await reader.readuntil(b"\r\n\r\n")).decode())
            if heads[-1].startswith("CONNECT"):
                writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
                writer.write(await reader.readexactly(4))  # echo what comes through the tunnel
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, public_only_proxy(f"http://me:p%40ss@127.0.0.1:{port}") as proxy:
            async with httpx.AsyncClient(proxy=proxy.url) as client:
                self.assertEqual((await client.get("http://a.example/x")).text, "ok")
                self.assertEqual((await client.get("http://10.0.0.1/x")).status_code, 403)
            reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
            writer.write(b"CONNECT b.example:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200", await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"ping")
            self.assertEqual(await asyncio.wait_for(reader.read(), 5), b"ping")
            writer.close()
        login = "Proxy-Authorization: Basic " + base64.b64encode(b"me:p@ss").decode()
        self.assertEqual([h.split("\r\n")[0] for h in heads],
                         ["GET http://a.example/x HTTP/1.1", "CONNECT b.example:443 HTTP/1.1"])
        for head in heads:
            self.assertIn(login, head)

    async def test_unusable_upstream_is_an_error(self):
        with self.assertRaises(ValueError):
            async with public_only_proxy("socks5://127.0.0.1:1080"):
                pass

    async def test_yt_dlp_follows_public_redirects_but_not_private_ones(self):
        """The real yt-dlp, whose redirects the check on the first link never saw."""
        with tempfile.TemporaryDirectory() as temp_dir:
            async with public_only_proxy() as proxy:
                path = await asyncio.to_thread(
                    _ytdlp_video, f"{self.site}/to?http://cdn.example:{self.server.port}/video.mp4", temp_dir, proxy)
            with open(path or "", "rb") as f:
                self.assertEqual(f.read(), b"abcd")

            self.server.paths.clear()
            with patch("src.services.video_service.assert_public_url"), patch(
                "src.services.video_service.get_config", return_value=cfg(transcript_proxy="http://unused.example")
            ), self.assertRaisesRegex(VideoError, "public address"):
                await download_video(f"{self.site}/to?{self.private}", temp_dir)
        self.assertTrue(self.server.paths)
        self.assertNotIn("/video.mp4", self.server.paths)


class TestProxiedFormatsOnly(unittest.TestCase):
    def test_skips_formats_that_would_go_around_the_proxy(self):
        ok = {"url": "https://a.example/v.mp4", "protocol": "https"}
        rtmp = {"url": "rtmp://10.0.0.1/live", "protocol": "rtmp"}
        self.assertIsNone(_proxied_formats_only(ok))
        self.assertIsNone(_proxied_formats_only({"requested_formats": [ok, ok]}))
        self.assertIsNone(_proxied_formats_only({"title": "still being looked up"}, incomplete=True))
        self.assertIn("rtmp", _proxied_formats_only(rtmp) or "")
        self.assertTrue(_proxied_formats_only({"requested_formats": [ok, rtmp]}))
        self.assertTrue(_proxied_formats_only({"url": "rtsp://10.0.0.1/x", "protocol": "https"}))


if __name__ == "__main__":
    unittest.main()
