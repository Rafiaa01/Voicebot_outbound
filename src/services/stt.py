import asyncio
import base64
import logging
import os
import re
import uuid
from collections import OrderedDict

from deepgram import AsyncDeepgramClient
from deepgram.core.events import EventType
from deepgram.listen.v1.types import (
    ListenV1Results,
    ListenV1UtteranceEnd,
)
from dotenv import load_dotenv
from twilio.rest import Client  # pyright: ignore[reportMissingTypeStubs]

from src.chat.chat_services import (
    GOODBYE_REPLY,
    GREETING_REPLY,
    stream_chat_with_history,
)
from src.services.tts import agenerate_speech_stream

load_dotenv()

logger = logging.getLogger(__name__)

api_key = os.getenv("DEEPGRAM_API_KEY")

if not api_key:
    raise ValueError("DEEPGRAM_API_KEY not found in .env")

dg_client = AsyncDeepgramClient(api_key=api_key)

# μ-law 8 kHz mono = 8000 bytes per second of audio
ULAW_BYTES_PER_SECOND = 8000
FRAME_BYTES = 160  # 20 ms
ULAW_SILENCE = b"\xff"

# Collect this much audio before starting to play each sentence, so small
# network hiccups between ElevenLabs and us don't leave gaps mid-word.
# 2400 bytes = 300 ms. Raise to 4000 (500 ms) if you still hear breaks.
PREBUFFER_BYTES = int(os.getenv("TTS_PREBUFFER_BYTES", "2400"))

# Set TTS_DEBUG_DIR in .env to save every spoken sentence as a raw μ-law file
# (open in Audacity: File > Import > Raw Data, U-Law, 8000 Hz, mono).
TTS_DEBUG_DIR = os.getenv("TTS_DEBUG_DIR")

# Interim transcript with at least this many words while the bot is talking
# counts as the caller interrupting.
BARGE_IN_MIN_WORDS = 2

# Recently spoken sentences (canned replies, "could not find..." etc.) are
# replayed from memory instead of calling ElevenLabs again.
TTS_CACHE_SIZE = 100
_tts_cache: OrderedDict[str, bytes] = OrderedDict()

_twilio_client: Client | None = None


def get_twilio_client() -> Client | None:
    global _twilio_client
    if _twilio_client is None:
        account_sid = os.getenv("TWILIO_ACCOUNT_SID")
        auth_token = os.getenv("TWILIO_AUTH_TOKEN")
        if not account_sid or not auth_token:
            return None
        _twilio_client = Client(account_sid, auth_token)
    return _twilio_client


# ---------------------------------------------------------------------------
# Audio out
# ---------------------------------------------------------------------------
def _now() -> float:
    return asyncio.get_running_loop().time()


def bot_is_speaking(stream_info) -> bool:
    """True while audio we sent is still playing on the caller's phone."""
    return _now() < stream_info.get("playback_end", 0.0)


async def send_audio_to_twilio(audio: bytes, websocket, stream_info) -> None:
    """Send μ-law audio to Twilio in 20 ms frames.

    No sleep between frames: Twilio buffers outbound audio and plays it in
    order, so we send as fast as possible and keep generating the next
    sentence while this one plays. Interruptions use the "clear" event.
    """
    stream_sid = stream_info["stream_sid"]

    # Every frame exactly 20 ms: pad a short last frame with μ-law silence.
    # Short/uneven frames are a common cause of clicks and crackling.
    if len(audio) % FRAME_BYTES:
        audio = bytes(audio) + ULAW_SILENCE * (FRAME_BYTES - len(audio) % FRAME_BYTES)

    for i in range(0, len(audio), FRAME_BYTES):
        await websocket.send_json(
            {
                "event": "media",
                "streamSid": stream_sid,
                "media": {
                    "payload": base64.b64encode(audio[i : i + FRAME_BYTES]).decode(
                        "ascii"
                    )
                },
            }
        )

    # Track roughly when playback will finish (for barge-in detection).
    start = max(_now(), stream_info.get("playback_end", 0.0))
    stream_info["playback_end"] = start + len(audio) / ULAW_BYTES_PER_SECOND


async def clear_twilio_audio(websocket, stream_info) -> None:
    """Stop whatever the bot is currently saying."""
    stream_sid = stream_info.get("stream_sid")
    stream_info["playback_end"] = 0.0
    if stream_sid:
        await websocket.send_json({"event": "clear", "streamSid": stream_sid})


async def stream_tts_to_twilio(text: str, websocket, stream_info) -> None:
    """Speak one sentence: from cache if we've said it before, else ElevenLabs."""
    cached = _tts_cache.get(text)
    if cached is not None:
        _tts_cache.move_to_end(text)
        await send_audio_to_twilio(cached, websocket, stream_info)
        return

    collected = bytearray()
    pending = bytearray()
    started = False

    async for chunk in agenerate_speech_stream(text):
        collected += chunk
        pending += chunk

        # Hold back the start until there's a small cushion of audio.
        if not started and len(pending) < PREBUFFER_BYTES:
            continue
        started = True

        # Send only whole 20 ms frames; keep the remainder for the next chunk
        # instead of sending a short frame mid-sentence.
        whole = len(pending) - len(pending) % FRAME_BYTES
        if whole:
            await send_audio_to_twilio(bytes(pending[:whole]), websocket, stream_info)
            del pending[:whole]

    if pending:
        await send_audio_to_twilio(bytes(pending), websocket, stream_info)

    _remember(text, bytes(collected))
    _debug_dump(text, bytes(collected))


def _debug_dump(text: str, audio: bytes) -> None:
    if not TTS_DEBUG_DIR or not audio:
        return
    try:
        os.makedirs(TTS_DEBUG_DIR, exist_ok=True)
        name = re.sub(r"[^a-zA-Z0-9]+", "_", text)[:40].strip("_") or "audio"
        path = os.path.join(TTS_DEBUG_DIR, f"{uuid.uuid4().hex[:6]}_{name}.ulaw")
        with open(path, "wb") as f:
            f.write(audio)
        logger.info("[TTS DEBUG] Saved %s", path)
    except OSError:
        logger.warning("[TTS DEBUG] Could not save audio", exc_info=True)


def _remember(text: str, audio: bytes) -> None:
    if not audio:
        return
    _tts_cache[text] = audio
    if len(_tts_cache) > TTS_CACHE_SIZE:
        _tts_cache.popitem(last=False)


# Phrases the bot says often. Generated once so even the first call plays
# them instantly. Keys must match how pop_speakable splits the reply, so the
# canned replies are split into sentences the same way.
COMMON_PHRASES = [
    GREETING_REPLY,
    GOODBYE_REPLY,
]

_warm_task: asyncio.Task | None = None


async def _warm() -> None:
    sentences = {
        s.strip()
        for phrase in COMMON_PHRASES
        for s in _SENTENCE_END.split(phrase)
        if s.strip()
    }

    async def one(sentence: str) -> None:
        if sentence in _tts_cache:
            return
        try:
            audio = bytearray()
            async for chunk in agenerate_speech_stream(sentence):
                audio += chunk
            _remember(sentence, bytes(audio))
        except Exception:
            logger.warning("[TTS] Could not pre-generate: %s", sentence, exc_info=True)

    for s in sentences:  # one at a time: plan allows max 4 concurrent requests
        await one(s)
    logger.info("[TTS] Cache warmed with %d phrases", len(_tts_cache))


def warm_tts_cache() -> asyncio.Task:
    """Start pre-generating common phrases (safe to call more than once)."""
    global _warm_task
    if _warm_task is None:
        _warm_task = asyncio.create_task(_warm())
    return _warm_task


# ---------------------------------------------------------------------------
# Splitting LLM output into speakable pieces
# ---------------------------------------------------------------------------
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def pop_speakable(buffer: str, first_piece: bool) -> tuple[list[str], str]:
    """Return (pieces ready to speak, leftover text).

    A sentence is ready once whitespace follows its ., ! or ? (so "1.5 days"
    is never cut). For the very first piece we also cut at a comma once
    there's enough text, so the caller hears the bot sooner.
    """
    parts = _SENTENCE_END.split(buffer)
    ready, rest = parts[:-1], parts[-1]

    if first_piece and not ready and len(rest) >= 50:
        idx = rest.rfind(", ")
        if idx >= 25:
            ready, rest = [rest[: idx + 1]], rest[idx + 2 :]

    return [p.strip() for p in ready if p.strip()], rest


# ---------------------------------------------------------------------------
# One conversational turn
# ---------------------------------------------------------------------------
async def process_transcript(transcript: str, websocket, stream_info) -> None:
    try:
        logger.info("[USER]: %s", transcript)

        session_id = stream_info.get("session_id")
        stream_sid = stream_info.get("stream_sid")

        if not session_id or not stream_sid:
            logger.error("[VOICE] Session ID or Stream SID missing")
            return

        text_buffer = ""
        final_metadata = None
        first_piece = True

        async for item in stream_chat_with_history(session_id, transcript):
            if item["type"] == "text":
                text_buffer += item["content"]
                ready, text_buffer = pop_speakable(text_buffer, first_piece)

                for piece in ready:
                    logger.info("[BOT]: %s", piece)
                    await stream_tts_to_twilio(piece, websocket, stream_info)
                    first_piece = False

            elif item["type"] == "metadata":
                final_metadata = item

        if text_buffer.strip():
            logger.info("[BOT]: %s", text_buffer.strip())
            await stream_tts_to_twilio(text_buffer.strip(), websocket, stream_info)

        logger.info("[TWILIO] Response audio queued")

        if final_metadata and final_metadata.get("end_call"):
            await end_call_after_playback(websocket, stream_info)

    except Exception:
        logger.exception("[VOICE PIPELINE] Error processing transcript")


async def end_call_after_playback(websocket, stream_info) -> None:
    """Hang up once Twilio confirms the goodbye audio has finished playing."""
    stream_info["ending"] = True  # no barge-in during goodbye

    call_sid = stream_info.get("call_sid")
    client = get_twilio_client()

    if not call_sid or client is None:
        logger.error("[TWILIO] Call SID or credentials not available")
        return

    mark_name = f"goodbye-{uuid.uuid4().hex}"
    mark_future = asyncio.get_running_loop().create_future()
    stream_info["pending_mark"] = {"name": mark_name, "future": mark_future}

    try:
        await websocket.send_json(
            {
                "event": "mark",
                "streamSid": stream_info["stream_sid"],
                "mark": {"name": mark_name},
            }
        )
        logger.info("[TWILIO] Waiting for goodbye playback to finish...")

        await asyncio.wait_for(mark_future, timeout=60)

        await asyncio.to_thread(client.calls(call_sid).update, status="completed")
        logger.info("[TWILIO] Call ended successfully!")

    except asyncio.TimeoutError:  # noqa: UP041
        logger.error("[TWILIO] Playback acknowledgment timed out")

    finally:
        stream_info.pop("pending_mark", None)


# ---------------------------------------------------------------------------
# Deepgram events -> turns
# ---------------------------------------------------------------------------
def register_transcription_events(connection, websocket, stream_info):

    transcript_buffer: list[str] = []
    turn = {"task": None, "text": "", "done": True}

    def interrupt(reason: str) -> None:
        """Cancel the bot's current answer and stop its audio."""
        task = turn["task"]
        if task is not None and not task.done():
            task.cancel()
        if bot_is_speaking(stream_info):
            logger.info("[BARGE-IN] %s", reason)
            asyncio.create_task(clear_twilio_audio(websocket, stream_info))

    async def run_turn(text: str) -> None:
        await process_transcript(text, websocket, stream_info)
        turn["done"] = True  # not reached if this turn gets cancelled

    def start_turn(text: str) -> None:
        if stream_info.get("ending"):
            return

        # The previous answer never finished (still thinking, or the caller
        # cut it off): treat both utterances as one question so the caller
        # gets one reply instead of two.
        if not turn["done"]:
            text = f"{turn['text']} {text}"[-400:]

        interrupt("new utterance")

        logger.info("[COMPLETE TRANSCRIPT]: %s", text)
        turn["text"] = text
        turn["done"] = False
        turn["task"] = asyncio.create_task(run_turn(text))

    def flush_buffer() -> None:
        if transcript_buffer:
            text = " ".join(transcript_buffer)
            transcript_buffer.clear()
            start_turn(text)

    def on_transcript(message):

        if isinstance(message, ListenV1UtteranceEnd):
            flush_buffer()
            return

        if not isinstance(message, ListenV1Results):
            return

        if not message.channel or not message.channel.alternatives:
            return

        transcript = message.channel.alternatives[0].transcript.strip()

        if not transcript:
            return

        if message.is_final:
            transcript_buffer.append(transcript)
            if getattr(message, "speech_final", False):
                flush_buffer()
            return

        logger.debug("[INTERIM]: %s", transcript)

        # Caller talks over the bot -> stop talking immediately.
        if (
            not stream_info.get("ending")
            and bot_is_speaking(stream_info)
            and len(transcript.split()) >= BARGE_IN_MIN_WORDS
        ):
            interrupt("caller started speaking")

    connection.on(EventType.MESSAGE, on_transcript)

    connection.on(
        EventType.ERROR,
        lambda error: logger.error("[DEEPGRAM ERROR]: %s", error),
    )

    connection.on(
        EventType.OPEN,
        lambda _: logger.info("[DEEPGRAM] Connected"),
    )

    connection.on(
        EventType.CLOSE,
        lambda _: logger.info("[DEEPGRAM] Disconnected"),
    )
    