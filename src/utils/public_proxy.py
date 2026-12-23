"""A local HTTP proxy that only connects to public addresses, for tools that fetch on their own.

yt-dlp (and the ffmpeg it starts) follows redirects and reads playlists itself, so checking the
link it's given says nothing about where it ends up: a public page can redirect to
``127.0.0.1`` or name a private address as its video. Each download runs with
:func:`public_only_proxy` as its proxy, which checks every connection with the SSRF guard and
connects to the address it checked, as ``src.utils.http_client`` does for the bot's own fetches.

With ``upstream`` (``TRANSCRIPT_PROXY``) the connections that pass are made through that proxy.
It does its own DNS lookup, so there the check before each connection is all there is.
"""

import asyncio
import base64
import logging
import ssl
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from src.utils.ssrf_guard import public_addresses

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 20.0
MAX_HEADER_BYTES = 128 * 1024
_CHUNK_BYTES = 64 * 1024
_HOP_HEADERS = {b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"}

# How yt-dlp may download a format. The others (rtmp, rtsp, mms, ...) don't go through an HTTP proxy.
_PROXIED_PROTOCOLS = {
    "http", "https", "m3u8", "m3u8_native", "http_dash_segments", "http_dash_segments_generator", "ism", "f4m",
}

Streams = Tuple[asyncio.StreamReader, asyncio.StreamWriter]


class _BadRequest(Exception):
    """The client sent something this proxy doesn't handle."""


class PublicOnlyProxy:
    """The running proxy: its ``url``, and the hosts it ``refused`` to connect to."""

    def __init__(self, upstream: Optional[str] = None):
        self.url = ""
        self.refused: List[str] = []
        self._upstream = urlsplit(upstream) if upstream else None
        if self._upstream and (self._upstream.scheme not in ("http", "https") or not self._upstream.hostname):
            raise ValueError("The upstream proxy has to be an http:// or https:// URL")
        self._tasks: set = set()

    def ydl_opts(self) -> Dict[str, Any]:
        """The yt-dlp options that keep a download inside this proxy."""
        return {"proxy": self.url, "match_filter": _proxied_formats_only}

    def _upstream_auth(self) -> bytes:
        if not self._upstream or not self._upstream.username:
            return b""
        login = f"{unquote(self._upstream.username)}:{unquote(self._upstream.password or '')}"
        return b"Proxy-Authorization: Basic " + base64.b64encode(login.encode()) + b"\r\n"

    async def _open_upstream(self) -> Streams:
        assert self._upstream is not None
        secure = self._upstream.scheme == "https"
        return await asyncio.open_connection(
            self._upstream.hostname, self._upstream.port or (443 if secure else 80),
            ssl=ssl.create_default_context() if secure else None, limit=MAX_HEADER_BYTES)

    async def _connect(self, host: str, port: int, *, tunnel: bool) -> Streams:
        """A connection to ``host``, or to the upstream proxy. Raises ValueError for a non-public host."""
        addresses = await public_addresses(host)
        if self._upstream:
            reader, writer = await self._open_upstream()
            if tunnel:
                target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n".encode("latin-1")
                             + self._upstream_auth() + b"\r\n")
                await writer.drain()
                status = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0]
                if status.split(b" ")[1:2] != [b"200"]:
                    writer.close()
                    raise OSError(f"the upstream proxy answered {status.decode('latin-1')}")
            return reader, writer
        error: Optional[OSError] = None
        for address in addresses:
            try:
                return await asyncio.open_connection(address, port, limit=MAX_HEADER_BYTES)
            except OSError as e:
                error = e  # e.g. an IPv6 address on a machine without IPv6
        raise error or OSError(f"{host} has no addresses")

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        remote: Optional[asyncio.StreamWriter] = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head[:-4].split(b"\r\n")
            method, target, version = lines[0].split(b" ")
            tunnel = method == b"CONNECT"
            url = urlsplit(("//" if tunnel else "") + target.decode("latin-1"))
            if not url.hostname or (not tunnel and url.scheme != "http"):
                raise _BadRequest("not a proxy request")
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    remote_reader, remote = await self._connect(
                        url.hostname, url.port or (443 if tunnel else 80), tunnel=tunnel)
            except ValueError as e:
                self.refused.append(url.hostname)
                logger.warning("Refused a download's connection: %s", e)
                await _answer(writer, b"403 Forbidden")
                return
            except (OSError, asyncio.IncompleteReadError) as e:  # TimeoutError and DNS failures too
                logger.debug("Couldn't connect to %s for a download: %s", url.hostname, e)
                await _answer(writer, b"502 Bad Gateway")
                return

            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                sending = asyncio.create_task(_copy(reader, remote))
            else:
                headers = _without_hop_headers(lines[1:])
                path = target if self._upstream else (
                    (url.path or "/") + (f"?{url.query}" if url.query else "")).encode("latin-1")
                remote.write(b"\r\n".join([b" ".join((method, path, version)), *headers, b"Connection: close"])
                             + b"\r\n" + self._upstream_auth() + b"\r\n")
                # One request per connection, and only its own body: a second request could name
                # another host, which nothing would have checked.
                sending = asyncio.create_task(_copy(reader, remote, _body_length(headers)))
            try:
                if not tunnel:
                    await _copy_response_head(remote_reader, writer)
                await _copy(remote_reader, writer)
            finally:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
        except (_BadRequest, ValueError, asyncio.LimitOverrunError) as e:
            logger.debug("Bad request to the download proxy: %s", e)
            await _answer(writer, b"400 Bad Request")
        except (OSError, asyncio.IncompleteReadError):
            pass  # one side hung up
        finally:
            self._tasks.discard(task)
            for stream in (remote, writer):
                if stream is not None:
                    stream.close()


def _without_hop_headers(headers: List[bytes]) -> List[bytes]:
    return [line for line in headers if line.split(b":", 1)[0].strip().lower() not in _HOP_HEADERS]


async def _copy_response_head(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass a response's headers along, telling the client that the connection ends with it.

    Not every server says so itself, and the client would then reuse a connection that's closing.
    """
    while True:
        lines = (await reader.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
        interim = lines[0].split(b" ")[1:2] == [b"100"]
        if not interim:
            lines = [lines[0], *_without_hop_headers(lines[1:]), b"Connection: close"]
        writer.write(b"\r\n".join(lines) + b"\r\n\r\n")
        await writer.drain()
        if not interim:
            return


def _body_length(headers: List[bytes]) -> int:
    """How many body bytes a request has, from its headers."""
    length = 0
    for line in headers:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"transfer-encoding":
            raise _BadRequest("chunked request bodies aren't supported")
        if name.strip().lower() == b"content-length":
            length = int(value)
    return length


async def _answer(writer: asyncio.StreamWriter, status: bytes) -> None:
    try:
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
    except OSError:
        pass


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, limit: Optional[int] = None) -> None:
    """Pass bytes along until the sender is done, or ``limit`` of them were sent."""
    while limit is None or limit > 0:
        data = await reader.read(_CHUNK_BYTES if limit is None else min(limit, _CHUNK_BYTES))
        if not data:
            return
        writer.write(data)
        await writer.drain()
        if limit is not None:
            limit -= len(data)


def _proxied_formats_only(info: Dict[str, Any], *, incomplete: Any = False) -> Optional[str]:
    """yt-dlp's ``match_filter``: why a video is skipped, or None to download it."""
    if incomplete:
        return None
    for chosen in info.get("requested_formats") or [info]:
        scheme = urlsplit(str(chosen.get("url") or "")).scheme.lower()
        protocol = chosen.get("protocol") or scheme
        if protocol not in _PROXIED_PROTOCOLS or scheme not in ("", "http", "https"):
            return f"it can only be downloaded over {protocol}, which isn't allowed"
    return None


@asynccontextmanager
async def public_only_proxy(upstream: Optional[str] = None) -> AsyncIterator[PublicOnlyProxy]:
    """Run a :class:`PublicOnlyProxy` on a free local port for the length of the block."""
    proxy = PublicOnlyProxy(upstream)
    server = await asyncio.start_server(proxy._handle, "127.0.0.1", 0, limit=MAX_HEADER_BYTES)
    proxy.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        yield proxy
    finally:
        server.close()
        tasks = list(proxy._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
