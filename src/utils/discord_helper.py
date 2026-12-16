import asyncio
import base64
import io
import logging
import os
import tempfile
import wave
from typing import Optional

import discord
from PIL import Image

from src.telemetry import start_image_upload
from src.utils.cache_utils import PersistentCache
from src.utils.http_client import fetch_public
from src.utils.media_transcribe import GROQ_MAX_UPLOAD_BYTES, transcribe_audio, transcribe_audio_file

logger = logging.getLogger(__name__)

# Refuse to decode images bigger than this (Pillow's own default is ~89M px and
# only a warning); a decompression bomb would otherwise stall a worker thread
# and eat hundreds of MB.
Image.MAX_IMAGE_PIXELS = 40_000_000

MAX_IMAGE_DOWNLOAD_BYTES = 20 * 1024 * 1024

# Redis caches, so a restart doesn't re-download every image in the history window
# or pay Groq again for voice notes. Images only matter while they're in recent chat.
IMAGE_CACHE_TTL_SECONDS = 7 * 24 * 3600
_url_base64_cache = PersistentCache("image_urls", ttl_seconds=IMAGE_CACHE_TTL_SECONDS)
_attachment_base64_cache = PersistentCache("attachments", ttl_seconds=IMAGE_CACHE_TTL_SECONDS)
_audio_transcript_cache = PersistentCache("audio_transcripts")

_IMAGE_FETCH_HEADERS = {
    # Strict servers like Wikimedia 403 requests without a descriptive UA.
    "User-Agent": "cmwgpt-bot/1.0 (jobeus@gmail.com)",
    "Api-User-Agent": "cmwgpt-bot/1.0 (jobeus@gmail.com)",
}

GROQ_AUDIO_EXTENSIONS = {'.flac', '.mp3', '.mp4', '.mpeg', '.mpga', '.m4a', '.ogg', '.wav', '.webm'}
_MIME_TO_EXTENSION = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mp3": ".mp3",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/mp4": ".mp4",
    "audio/webm": ".webm",
}


def is_voice_message(attachment: discord.Attachment) -> bool:
    """True if Discord flags the attachment as a voice message."""
    attr = getattr(attachment, "is_voice_message", None)
    if callable(attr):
        attr = attr()
    return attr is True


def compress_image(
        image_bytes: bytes,
        max_size: int = 1024,
        quality: int = 75) -> bytes:
    """Compress and resize image bytes to a JPEG using Pillow (CPU-bound; run in a thread).

    Raises when Pillow can't decode the image (SVG, HEIC, over the pixel limit). The callers
    label the result ``image/jpeg``, so handing back the original bytes would send the model
    something it rejects, and from the cache it would fail every request with that image.
    """
    img = Image.open(io.BytesIO(image_bytes))
    # For JPEGs, let the decoder downscale while decoding (much cheaper).
    img.draft('RGB', (max_size, max_size))

    if img.mode != 'RGB':
        img = img.convert('RGB')

    if img.width > max_size or img.height > max_size:
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

    out_bytes = io.BytesIO()
    img.save(out_bytes, format='JPEG', quality=quality)
    return out_bytes.getvalue()


async def _image_bytes_to_data_url(image_bytes: bytes) -> str:
    compressed = await asyncio.to_thread(compress_image, image_bytes)
    # Gets the trace link uploading now, so the model call doesn't wait for it.
    start_image_upload(compressed, "image/jpeg")
    return f"data:image/jpeg;base64,{base64.b64encode(compressed).decode('ascii')}"


def pcm_to_wav(
    pcm_bytes: bytes,
    sample_rate: int = 48000,
    channels: int = 2,
    sampwidth: int = 2
) -> bytes:
    """Prepend a standard RIFF/WAV header to raw PCM bytes."""
    wav_io = io.BytesIO()
    try:
        with wave.open(wav_io, 'wb') as wav_file:
            wav_file.setnchannels(channels)
            wav_file.setsampwidth(sampwidth)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm_bytes)
        return wav_io.getvalue()
    except Exception as e:
        logger.warning("PCM to WAV conversion failed: %s. Returning original bytes.", e)
        return pcm_bytes


def _audio_content_type(attachment: discord.Attachment) -> Optional[str]:
    """The attachment's audio MIME type, or ``None`` if it isn't audio."""
    content_type = attachment.content_type
    if isinstance(content_type, str):
        cleaned = content_type.split(";")[0].strip().lower()
        if cleaned.startswith("audio/"):
            return cleaned
        return None
    return "audio/ogg" if is_voice_message(attachment) else None


async def attachment_to_base64_data_url(attachment: discord.Attachment) -> str:
    """
    Convert a Discord attachment to a base64 data URL (images are compressed to JPEG).
    Results are cached in Redis to avoid repetitive downloads.

    Raises:
        Exception: If download or encoding fails
    """
    cached = await _attachment_base64_cache.get(attachment.id)
    if cached is not None:
        return cached

    try:
        data_url = await _image_bytes_to_data_url(await attachment.read())

        await _attachment_base64_cache.set(attachment.id, data_url)
        return data_url

    except Exception as e:
        logger.error(
            "Failed to convert attachment %s to base64: %s", attachment.filename, e, exc_info=True)
        raise


async def url_to_base64_data_url(url: str) -> str:
    """
    Download an image URL and convert it to a compressed JPEG data URL.
    Results are cached in Redis to avoid repetitive downloads.

    Raises:
        Exception: If the URL is non-public, too large, or the download fails
    """
    if url.startswith("data:"):
        return url
    cached = await _url_base64_cache.get(url)
    if cached is not None:
        return cached

    try:
        response = await fetch_public(
            url, headers=_IMAGE_FETCH_HEADERS, timeout=10.0, max_bytes=MAX_IMAGE_DOWNLOAD_BYTES)
        response.raise_for_status()
        data_url = await _image_bytes_to_data_url(response.content)
        await _url_base64_cache.set(url, data_url)
        return data_url
    except Exception as e:
        logger.warning("Failed to fetch image URL '%s': %s: %s", url, type(e).__name__, e)
        raise


# Custom emoji are fetched this big (Discord's CDN resizes them) for the model to look at.
EMOJI_IMAGE_SIZE = 128
# Transparent emoji go on Discord's dark-theme background, so they look as they do in the chat
# (a plain RGB conversion would put them on black, where a dark emoji disappears).
EMOJI_BACKGROUND = (49, 51, 56)


def flatten_emoji(image_bytes: bytes, size: int = EMOJI_IMAGE_SIZE) -> bytes:
    """An emoji image (first frame if animated) on an opaque background, as a PNG (CPU-bound)."""
    img = Image.open(io.BytesIO(image_bytes))
    img.seek(0)
    img = img.convert("RGBA")
    if img.width > size or img.height > size:
        img.thumbnail((size, size), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", img.size, EMOJI_BACKGROUND)
    flat.paste(img, mask=img.getchannel("A"))
    out = io.BytesIO()
    flat.save(out, format="PNG")
    return out.getvalue()


async def emoji_to_data_url(emoji: discord.PartialEmoji) -> Optional[str]:
    """A custom emoji's picture as a PNG data URL; None for a Unicode emoji or when it can't be fetched."""
    if not emoji.is_custom_emoji() or not emoji.id:
        return None
    url = f"https://cdn.discordapp.com/emojis/{emoji.id}.png?size={EMOJI_IMAGE_SIZE}"
    cache_key = f"emoji:{emoji.id}"
    cached = await _url_base64_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        response = await fetch_public(url, timeout=10.0, max_bytes=MAX_IMAGE_DOWNLOAD_BYTES)
        response.raise_for_status()
        png = await asyncio.to_thread(flatten_emoji, response.content)
    except Exception as e:
        logger.warning("Couldn't fetch the picture of emoji :%s: (%s): %s", emoji.name, emoji.id, e)
        return None
    data_url = f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"
    await _url_base64_cache.set(cache_key, data_url)
    return data_url


async def get_mention_legend(
        channel: discord.TextChannel,
        bot_user: discord.User) -> str:
    # channel.members is all members who can see this channel
    lines = [f"You are <@{bot_user.id}>!"]

    # Sorted by ID so the list (part of the cached system prompt) doesn't reorder between requests.
    for member in sorted(channel.members, key=lambda m: m.id):
        # use nickname if set, otherwise username
        name = member.display_name
        lines.append(f"@{name} = <@{member.id}>")

    return (
        f"Here are all the users in this channel:\n"
        f"{chr(10).join(lines)}\n"
        f"A <@discord_user_id> in the chat refers to the person with that handle above. To @mention someone, "
        f"write <@discord_user_id>; a plain @nickname is just text and won't ping them."
    )


async def transcribe_audio_attachment(attachment: discord.Attachment) -> Optional[str]:
    """
    Transcribe a Discord audio attachment using Groq Whisper.
    Results are cached in Redis to avoid repetitive API calls.
    """
    cached = await _audio_transcript_cache.get(attachment.id)
    if cached is not None:
        return cached

    try:
        file_bytes = await attachment.read()
        content_type = _audio_content_type(attachment) or "audio/ogg"
        filename = attachment.filename or "audio.ogg"

        if content_type == "audio/s16le":
            file_bytes = pcm_to_wav(file_bytes)
            content_type = "audio/wav"
            filename = os.path.splitext(filename)[0] + ".wav"

        # Groq picks the decoder from the file extension.
        if os.path.splitext(filename)[1].lower() not in GROQ_AUDIO_EXTENSIONS:
            filename = os.path.splitext(filename)[0] + _MIME_TO_EXTENSION.get(content_type, ".ogg")

        if len(file_bytes) <= GROQ_MAX_UPLOAD_BYTES:
            transcript = await transcribe_audio(file_bytes, filename, content_type)
        else:
            # Too big for one Groq upload: let the chunker split it.
            with tempfile.TemporaryDirectory(prefix="attachment_") as temp_dir:
                path = os.path.join(temp_dir, filename)
                with open(path, "wb") as f:
                    f.write(file_bytes)
                transcript = await transcribe_audio_file(path, content_type)
        if transcript:
            logger.info("Successfully transcribed audio attachment %s using Groq.", filename)
            await _audio_transcript_cache.set(attachment.id, transcript)
        return transcript

    except Exception as e:
        logger.error("Error transcribing audio attachment %s: %s", attachment.filename, e, exc_info=True)
        return None
