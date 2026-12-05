"""Paste Service - Handles uploading long content to paste services."""

import logging
import re
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

import httpx


logger = logging.getLogger(__name__)

# A Discord user mention, ``<@123>`` or the older ``<@!123>``. Discord shows it as a name; a
# paste is read outside Discord, where it would be a bare ID.
_USER_MENTION = re.compile(r"<@!?(\d+)>")

# A Discord timestamp, ``<t:1733420000>`` or ``<t:1733420000:F>``. Discord shows it in each
# reader's own time zone; a paste has no reader zone, so it's written out in the bot's home zone.
_TIMESTAMP = re.compile(r"<t:(-?\d{1,13})(?::([A-Za-z]))?>")
PASTE_TIMEZONE = ZoneInfo("America/Denver")


def _clock(moment: datetime, seconds: bool = False) -> str:
    hour = moment.hour % 12 or 12
    rest = f":{moment.second:02d}" if seconds else ""
    return f"{hour}:{moment.minute:02d}{rest} {'AM' if moment.hour < 12 else 'PM'} {moment.tzname()}"


def _date(moment: datetime, weekday: bool = False) -> str:
    day = f"{moment.strftime('%B')} {moment.day}, {moment.year}"
    return f"{moment.strftime('%A')}, {day}" if weekday else day


def readable_timestamp(unix: int, style: Optional[str] = None, tz: ZoneInfo = PASTE_TIMEZONE) -> str:
    """Discord's ``<t:unix:style>`` as text, in ``tz``. A style Discord adds later reads like the
    default (``f``); relative (``R``) is written as the full date, since a paste doesn't age."""
    moment = datetime.fromtimestamp(unix, timezone.utc).astimezone(tz)
    if style == "t":
        return _clock(moment)
    if style == "T":
        return _clock(moment, seconds=True)
    if style == "d":
        return f"{moment.month:02d}/{moment.day:02d}/{moment.year}"
    if style == "D":
        return _date(moment)
    if style in ("F", "R"):
        return f"{_date(moment, weekday=True)} {_clock(moment)}"
    return f"{_date(moment)} {_clock(moment)}"


def with_times(text: str, tz: ZoneInfo = PASTE_TIMEZONE) -> str:
    """``text`` with each Discord ``<t:...>`` timestamp written as a date and time; one out of
    range stays as it is."""

    def written(match: "re.Match[str]") -> str:
        try:
            return readable_timestamp(int(match.group(1)), match.group(2), tz)
        except (OverflowError, OSError, ValueError):
            return match.group(0)

    return _TIMESTAMP.sub(written, text)


class PasteService:
    """Service for handling paste operations."""

    def __init__(
        self,
        base_url: str = "https://paste.jobe.wtf",
        *,
        cache_injector: Optional[Callable[[str, str], Awaitable[None]]] = None,
        client_factory=httpx.AsyncClient,
    ):
        self.base_url = base_url
        self._cache_injector = cache_injector
        self._client_factory = client_factory
        self._name_resolver: Optional[Callable[[int, Optional[int]], Optional[str]]] = None

    def set_name_resolver(self, resolver: Callable[[int, Optional[int]], Optional[str]]) -> None:
        """Set what turns a Discord user ID, and the server the paste is for, into that person's
        name (None when it doesn't know them)."""
        self._name_resolver = resolver

    def with_names(self, text: str, guild_id: Optional[int] = None) -> str:
        """``text`` with each ``<@user id>`` written as ``@name``, their nickname in server ``guild_id``
        where they have one there; an ID nobody knows stays as it is."""
        resolver = self._name_resolver
        if resolver is None:
            return text

        def name(match: "re.Match[str]") -> str:
            try:
                found = resolver(int(match.group(1)), guild_id)
            except Exception as e:
                logger.warning("Couldn't look up the name of user %s for a paste: %s", match.group(1), e)
                found = None
            return f"@{found}" if found else match.group(0)

        return _USER_MENTION.sub(name, text)

    async def upload_markdown(self, text: str, guild_id: Optional[int] = None) -> str:
        """
        Upload text to paste service, with user mentions written as names and Discord
        timestamps as dates and times.

        Args:
            text: The text content to upload
            guild_id: The server it's posted in, whose nicknames the mentions are written with

        Returns:
            URL of the uploaded paste

        Raises:
            Exception: If upload fails
        """
        text = with_times(self.with_names(text, guild_id))
        try:
            async with self._client_factory(timeout=httpx.Timeout(10.0)) as client:
                response = await client.post(
                    self.base_url, content=text.encode("utf-8"))

                if response.status_code == 201:
                    paste_url = response.text.strip() + ".md"
                    if self._cache_injector:
                        await self._cache_injector(paste_url, text)
                    return paste_url
                else:
                    raise Exception(
                        f"Paste service error: {response.status_code} - {response.text}")
        except httpx.RequestError as e:
            logger.error("Network error uploading to paste service: %s", e)
            raise Exception(f"Failed to upload to paste service: {e}") from e

    async def upload_image(self, data: bytes, media_type: str = "image/png") -> str:
        """Upload a PNG or JPEG and return its URL, with an extension so it opens as an image.

        Raises:
            Exception: If the upload fails (anything but 201, e.g. 413 over 20 MiB)
        """
        extension = ".jpg" if media_type == "image/jpeg" else ".png"
        async with self._client_factory(timeout=httpx.Timeout(20.0)) as client:
            response = await client.post(self.base_url, content=data)
        if response.status_code != 201:
            raise Exception(f"Paste service error: {response.status_code} - {response.text[:200]}")
        url = response.text.strip()
        # The server adds the extension itself for images; older versions didn't.
        return url if "." in url.rsplit("/", 1)[-1] else url + extension

