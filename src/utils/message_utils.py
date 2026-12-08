"""Message formatting utility functions."""

import logging
import os
import re
from datetime import datetime, tzinfo
from typing import Callable, List, Optional, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

# The most characters Discord takes in one message.
DISCORD_MESSAGE_LIMIT = 2000
# For replies that quote text which may contain mentions.
NO_PINGS = discord.AllowedMentions.none()


PROMPT_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def prompt_timezone() -> Optional[tzinfo]:
    """The timezone the prompt's timestamps are in: ``TZ`` if set and known, else the system's."""
    tz_name = os.environ.get("TZ", "").strip()
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            pass
    return datetime.now().astimezone().tzinfo


def format_discord_timestamp(timestamp: datetime) -> str:
    """Format a Discord timestamp in the timezone requested by the process."""
    return timestamp.astimezone(prompt_timezone()).strftime(PROMPT_TIMESTAMP_FORMAT)


def format_attachment_message(
        attachment: Union[discord.Attachment, List[discord.Attachment]],
        message: str) -> str:
    """Format a message with one or more attachment URLs."""
    if isinstance(attachment, list):
        urls = "\n".join(
            f"> {att.url}" for att in attachment if att is not None)
        return f"{urls}\n> {message}"
    return f"> {attachment.url}\n> {message}"


def format_prompt_message(message: str) -> str:
    """Format a prompt message."""
    return f"> {message}"


def clean_reply(response: str, bot_id: Optional[int] = None) -> str:
    """
    Clean a model reply by removing unwanted quote wrapping and fixing escaped characters.

    Args:
        response: Raw model reply
        bot_id: The ID of the bot user (to strip specific bot mentions)

    Returns:
        Cleaned response string
    """
    if not response:
        return response

    # Strip leading/trailing whitespace
    cleaned = response.strip()

    # Check if the entire response is wrapped in quotes
    # We need to be more careful about counting quotes to handle escaped quotes
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):

        # Count unescaped quotes to see if it's just outer wrapping
        quote_count = 0
        i = 0
        while i < len(cleaned):
            if cleaned[i] == '"':
                # Check if this quote is escaped
                if i == 0 or cleaned[i - 1] != "\\":
                    quote_count += 1
                # Handle the case where the backslash itself is escaped
                elif i >= 2 and cleaned[i - 2: i] == "\\\\":
                    quote_count += 1
            i += 1

        # If there are only 2 unescaped quotes (start and end), remove them
        if quote_count == 2:
            cleaned = cleaned[1:-1]

    # Fix broken mentions like <@1234: -> <@1234>:
    cleaned = re.sub(r"<@(\d+)([^0-9>])", r"<@\1>\2", cleaned)
    cleaned = re.sub(r"<@(\d+)$", r"<@\1>", cleaned)

    # Strip a header the model echoed back, like:
    # [2024-01-01 12:00:00] [123456] <@12345>:
    # [123456] <@12345>:
    # <@12345>:
    prefix_pattern = r"^(?:\[.*?\]\s*)*<@[0-9]+>:\s*"
    # Also catch cases where it just spits out the timestamp and ID
    fallback_pattern = r"^(?:\[.*?\]\s*)*\[[0-9]+\]\s*"

    no_prefix = re.sub(prefix_pattern, "", cleaned.strip())
    if no_prefix == cleaned.strip():
        no_prefix = re.sub(fallback_pattern, "", no_prefix)
    cleaned = no_prefix.strip()

    # Now strip the specific bot patterns aggressively if bot_id is provided
    bot_names = r"(?:cmwgpt|bot|assistant|ai|user|system)"
    
    if bot_id:
        specific_bot_pattern = re.compile(
            fr"^(?:"
            fr"<@{bot_id}>[:]?\s*|"       # <@bot_id> or <@bot_id>:
            fr"{bot_names}\s*:\s*|"       # cmwgpt: or bot:
            fr"\[.*?\]\s*"                # Bracketed prefixes (again, just in case)
            fr")+",
            re.IGNORECASE
        )
    else:
        # If no bot_id, just strip bot names
        specific_bot_pattern = re.compile(
            fr"^(?:"
            fr"{bot_names}\s*:\s*|"       # cmwgpt: or bot:
            fr"\[.*?\]\s*"                # Bracketed prefixes
            fr")+",
            re.IGNORECASE
        )

    original_cleaned = cleaned
    cleaned = specific_bot_pattern.sub("", cleaned).strip()
    
    if not cleaned:
        cleaned = original_cleaned.strip()

    # Handle escaped characters that should be unescaped
    # Only unescape common cases that models might escape unnecessarily
    cleaned = cleaned.replace("\\n", "\n")
    cleaned = cleaned.replace("\\t", "\t")
    cleaned = cleaned.replace('\\"', '"')
    cleaned = cleaned.replace("\\\\", "\\")

    return restore_ansi_escapes(cleaned)


# A ```ansi code block (Discord colours these), to its closing fence or, mid-stream, the end.
_ANSI_FENCE = re.compile(r"(```ansi[ \t]*\n)(.*?)(```|\Z)", re.DOTALL | re.IGNORECASE)
# A colour code with its ESC byte missing or written out as text: [1;31m, \u001b[0m, \033[32m, ...
_ANSI_CODE = re.compile(r"(?:\x1b|\\u001b|\\x1b|\\033|\\e|␛|\^\[)?\[([0-9;]*)m")


def restore_ansi_escapes(text: str) -> str:
    """Give the colour codes in ```ansi blocks a real ESC byte, so Discord colours them.

    Models write ``[1;31m`` without the (invisible) ESC in front, or spell it out as text, and
    Discord then shows the codes as plain text. Only ```ansi blocks are changed.
    """
    if "```ansi" not in text.lower():
        return text
    return _ANSI_FENCE.sub(
        lambda m: m.group(1) + _ANSI_CODE.sub(lambda c: f"\x1b[{c.group(1)}m", m.group(2)) + m.group(3),
        text,
    )


def resolve_bot_id(
    bot_id: Optional[int],
    bot_id_loader: Optional[Callable[[], Optional[int]]] = None,
) -> Optional[int]:
    """The bot's user ID for reply cleaning: explicit, else from the loader."""
    if bot_id:
        return bot_id
    try:
        if bot_id_loader:
            return bot_id_loader()
    except Exception as e:
        logging.getLogger(__name__).warning(f"Failed to get bot_id for cleaning: {e}")
    return None
