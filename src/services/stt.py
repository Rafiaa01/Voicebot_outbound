
import asyncio
import base64
import logging
import os
import re
import time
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

# Collect this much audio before starting to play each sentence.
PREBUFFER_BYTES = int(os.getenv("TTS_PREBUFFER_BYTES", "800"))

# Set TTS_DEBUG_DIR in .env to save every spoken sentence as a raw μ-law file.
TTS_DEBUG_DIR = os.getenv("TTS_DEBUG_DIR")

# Interim transcript with at least this many words while the bot is talking
# counts as the caller interrupting.
BARGE_IN_MIN_WORDS = 3

# Recently spoken sentences are replayed from memory instead of calling ElevenLabs.
TTS_CACHE_SIZE = 100
_tts_cache: OrderedDict[str, bytes] = OrderedDict()

_twilio_client: Client | None = None

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_END_CALL_MARKER = re.compile(r"\[\s*END_CALL\s*\]", re.IGNORECASE)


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


async def send_audio_to_twilio(
    audio: bytes,
    websocket,
    stream_info,
    timing: dict | None = None,
) -> None:
    """Send μ-law audio to Twilio in 20 ms frames."""
    stream_sid = stream_info["stream_sid"]

    if len(audio) % FRAME_BYTES:
        audio = bytes(audio) + ULAW_SILENCE * (
            FRAME_BYTES - len(audio) % FRAME_BYTES
        )

    for i in range(0, len(audio), FRAME_BYTES):
        await websocket.send_json(
            {
                "event": "media",
                "streamSid": stream_sid,
                "media": {
                    "payload": base64.b64encode(
                        audio[i : i + FRAME_BYTES]
                    ).decode("ascii")
                },
            }
        )

        if timing is not None and not timing.get("first_audio_frame_sent"):
            timing["first_audio_frame_sent"] = True
            sent_at = time.perf_counter()

            logger.info(
                "[TIMING] First Twilio audio frame sent: %.3f ms "
                "after transcript finalization",
                (sent_at - timing["finalized_at"]) * 1000,
            )

    start = max(
        _now(),
        stream_info.get("playback_end", 0.0),
    )

    stream_info["playback_end"] = (
        start + len(audio) / ULAW_BYTES_PER_SECOND
    )


async def clear_twilio_audio(websocket, stream_info) -> None:
    """Stop whatever the bot is currently saying."""
    stream_sid = stream_info.get("stream_sid")
    stream_info["playback_end"] = 0.0

    if stream_sid:
        await websocket.send_json(
            {
                "event": "clear",
                "streamSid": stream_sid,
            }
        )


async def stream_tts_to_twilio(
    text: str,
    websocket,
    stream_info,
    timing: dict | None = None,
) -> None:
    """Speak one sentence without allowing concurrent audio streams."""

    audio_lock = stream_info.get("audio_lock")

    if audio_lock is None:
        audio_lock = asyncio.Lock()
        stream_info["audio_lock"] = audio_lock

    async with audio_lock:
        await _stream_tts_locked(
            text,
            websocket,
            stream_info,
            timing,
        )


async def _stream_tts_locked(
    text: str,
    websocket,
    stream_info,
    timing: dict | None = None,
) -> None:
    """Stream audio while the caller's outgoing-audio lock is held."""
    tts_start = time.perf_counter()

    cached = _tts_cache.get(text)

    if cached is not None:
        _tts_cache.move_to_end(text)

        logger.info("[TTS] Cache hit: %s", text[:100])

        await send_audio_to_twilio(
            cached,
            websocket,
            stream_info,
            timing,
        )
        return

    logger.info("[TTS] ElevenLabs request started: %s", text[:100])

    collected = bytearray()
    pending = bytearray()
    started = False
    first_tts_chunk = True

    async for chunk in agenerate_speech_stream(text):
        if first_tts_chunk:
            logger.info(
                "[TIMING] First ElevenLabs audio chunk: %.3f ms",
                (time.perf_counter() - tts_start) * 1000,
            )
            first_tts_chunk = False

        collected += chunk
        pending += chunk

        if not started and len(pending) < PREBUFFER_BYTES:
            continue

        started = True

        whole = len(pending) - len(pending) % FRAME_BYTES

        if whole:
            await send_audio_to_twilio(
                bytes(pending[:whole]),
                websocket,
                stream_info,
                timing,
            )
            del pending[:whole]

    if pending:
        await send_audio_to_twilio(
            bytes(pending),
            websocket,
            stream_info,
            timing,
        )

    audio = bytes(collected)

    _remember(text, audio)
    _debug_dump(text, audio)

    logger.info(
        "[TIMING] ElevenLabs TTS completed: %.3f ms | Audio bytes: %d",
        (time.perf_counter() - tts_start) * 1000,
        len(audio),
    )


def _debug_dump(text: str, audio: bytes) -> None:
    if not TTS_DEBUG_DIR or not audio:
        return

    try:
        os.makedirs(TTS_DEBUG_DIR, exist_ok=True)

        name = (
            re.sub(r"[^a-zA-Z0-9]+", "_", text)[:40].strip("_")
            or "audio"
        )

        path = os.path.join(
            TTS_DEBUG_DIR,
            f"{uuid.uuid4().hex[:6]}_{name}.ulaw",
        )

        with open(path, "wb") as f:
            f.write(audio)

        logger.info("[TTS DEBUG] Saved %s", path)

    except OSError:
        logger.warning(
            "[TTS DEBUG] Could not save audio",
            exc_info=True,
        )


def _remember(text: str, audio: bytes) -> None:
    if not audio:
        return

    _tts_cache[text] = audio

    if len(_tts_cache) > TTS_CACHE_SIZE:
        _tts_cache.popitem(last=False)


# ---------------------------------------------------------------------------
# TTS cache warm-up
# ---------------------------------------------------------------------------

COMMON_PHRASES = [
    GREETING_REPLY,
    GOODBYE_REPLY,
]

_warm_task: asyncio.Task | None = None


async def _warm() -> None:
    # Warm both the complete phrases and their individual sentences.
    sentences = {
        phrase.strip()
        for phrase in COMMON_PHRASES
        if phrase.strip()
    }

    sentences.update(
        sentence.strip()
        for phrase in COMMON_PHRASES
        for sentence in _SENTENCE_END.split(phrase)
        if sentence.strip()
    )

    async def one(sentence: str) -> None:
        if sentence in _tts_cache:
            return

        try:
            audio = bytearray()

            async for chunk in agenerate_speech_stream(sentence):
                audio += chunk

            _remember(sentence, bytes(audio))

        except Exception:
            logger.warning(
                "[TTS] Could not pre-generate: %s",
                sentence,
                exc_info=True,
            )

    for sentence in sentences:
        await one(sentence)

    logger.info(
        "[TTS] Cache warmed with %d phrases",
        len(_tts_cache),
    )


def warm_tts_cache() -> asyncio.Task:
    """Start pre-generating common phrases (safe to call more than once)."""
    global _warm_task

    if _warm_task is None:
        _warm_task = asyncio.create_task(_warm())

    return _warm_task


# ---------------------------------------------------------------------------
# Splitting LLM output into speakable pieces
# ---------------------------------------------------------------------------


def pop_speakable(
    buffer: str,
    first_piece: bool,
) -> tuple[list[str], str]:
    """Return (pieces ready to speak, leftover text)."""
    parts = _SENTENCE_END.split(buffer)

    ready, rest = parts[:-1], parts[-1]

    if first_piece and not ready and len(rest) >= 50:
        idx = rest.rfind(", ")

        if idx >= 25:
            ready, rest = [rest[: idx + 1]], rest[idx + 2 :]

    return (
        [piece.strip() for piece in ready if piece.strip()],
        rest,
    )


# ---------------------------------------------------------------------------
# One conversational turn
# ---------------------------------------------------------------------------


async def process_transcript(
    transcript: str,
    websocket,
    stream_info,
    finalized_at: float,
) -> None:
    try:
        logger.info(
            "[TIMING] Transcript finalized -> processing started: %.3f ms",
            (time.perf_counter() - finalized_at) * 1000,
        )

        logger.info("[USER]: %s", transcript)

        session_id = stream_info.get("session_id")
        stream_sid = stream_info.get("stream_sid")

        if not session_id or not stream_sid:
            logger.error("[VOICE] Session ID or Stream SID missing")
            return

        turn_timing = {
            "finalized_at": finalized_at,
            "first_audio_frame_sent": False,
        }

        text_buffer = ""
        final_metadata = None
        first_piece = True
        marker_requested_end = False

        async for item in stream_chat_with_history(
            session_id,
            transcript,
        ):
            if item["type"] == "text":
                text_buffer += item["content"]

                # Detect the control marker, but never send it to TTS.
                if _END_CALL_MARKER.search(text_buffer):
                    marker_requested_end = True
                    text_buffer = _END_CALL_MARKER.sub(
                        "",
                        text_buffer,
                    )

                ready, text_buffer = pop_speakable(
                    text_buffer,
                    first_piece,
                )

                for piece in ready:
                    piece = _END_CALL_MARKER.sub("", piece).strip()

                    if not piece:
                        continue

                    logger.info("[BOT]: %s", piece)

                    await stream_tts_to_twilio(
                        piece,
                        websocket,
                        stream_info,
                        turn_timing,
                    )

                    first_piece = False

            elif item["type"] == "metadata":
                final_metadata = item

        # Check the final remaining text for a marker as well.
        if _END_CALL_MARKER.search(text_buffer):
            marker_requested_end = True
            text_buffer = _END_CALL_MARKER.sub(
                "",
                text_buffer,
            )

        remaining_text = text_buffer.strip()

        if remaining_text:
            logger.info("[BOT]: %s", remaining_text)

            await stream_tts_to_twilio(
                remaining_text,
                websocket,
                stream_info,
                turn_timing,
            )

        logger.info("[TWILIO] Response audio queued")

        should_end_call = (
            marker_requested_end
            or bool(final_metadata and final_metadata.get("end_call"))
        )

        if should_end_call:
            await end_call_after_playback(
                websocket,
                stream_info,
            )

    except asyncio.CancelledError:
        logger.info("[VOICE PIPELINE] Turn cancelled")
        raise

    except Exception:
        logger.exception(
            "[VOICE PIPELINE] Error processing transcript"
        )


# ---------------------------------------------------------------------------
# Hang up after farewell playback
# ---------------------------------------------------------------------------


async def end_call_after_playback(
    websocket,
    stream_info,
) -> None:
    """Hang up after playback acknowledgment, with a timeout fallback."""

    if stream_info.get("hangup_started"):
        return

    stream_info["ending"] = True
    stream_info["hangup_started"] = True

    call_sid = stream_info.get("call_sid")
    stream_sid = stream_info.get("stream_sid")
    client = get_twilio_client()

    if not call_sid or client is None:
        logger.error(
            "[TWILIO] Cannot hang up: Call SID or credentials missing"
        )
        return

    mark_name = f"goodbye-{uuid.uuid4().hex}"
    mark_future = asyncio.get_running_loop().create_future()

    stream_info["pending_mark"] = {
        "name": mark_name,
        "future": mark_future,
    }

    try:
        await websocket.send_json(
            {
                "event": "mark",
                "streamSid": stream_sid,
                "mark": {"name": mark_name},
            }
        )

        logger.info(
            "[TWILIO] Waiting for goodbye playback acknowledgment..."
        )

        await asyncio.wait_for(
            asyncio.shield(mark_future),
            timeout=15,
        )

        logger.info(
            "[TWILIO] Goodbye playback acknowledged"
        )

    except asyncio.TimeoutError:  # noqa: UP041
        logger.warning(
            "[TWILIO] Playback acknowledgment timed out; "
            "attempting to end the call anyway"
        )

    except Exception:
        logger.exception(
            "[TWILIO] Could not complete playback acknowledgment"
        )

    finally:
        pending_mark = stream_info.get("pending_mark")

        if (
            pending_mark
            and pending_mark.get("name") == mark_name
        ):
            stream_info.pop("pending_mark", None)

        # Always attempt the REST hang-up, even if the mark times out.
        try:
            await asyncio.to_thread(
                client.calls(call_sid).update,
                status="completed",
            )

            logger.info("[TWILIO] Call ended successfully!")

        except Exception:
            logger.exception(
                "[TWILIO] Failed to end call through Twilio REST API"
            )


# ---------------------------------------------------------------------------
# Deepgram events -> turns
# ---------------------------------------------------------------------------


def register_transcription_events(
    connection,
    websocket,
    stream_info,
):

    transcript_buffer: list[str] = []

    turn = {
        "task": None,
        "text": "",
        "done": True,
        "finalized_at": 0.0,
    }

    def interrupt(reason: str) -> None:
        """Cancel current speech and stop outgoing audio."""

        # Cancel the automatic greeting if it is still running.
        greeting_task = stream_info.get("greeting_task")

        if greeting_task is not None and not greeting_task.done():
            logger.info("[BARGE-IN] Cancelling automatic greeting")
            greeting_task.cancel()
            stream_info["greeting_task"] = None

        # Cancel the current conversational response.
        task = turn["task"]

        if task is not None and not task.done():
            task.cancel()

        # Clear audio already queued at Twilio.
        if bot_is_speaking(stream_info):
            logger.info("[BARGE-IN] %s", reason)

            asyncio.create_task(
                clear_twilio_audio(
                    websocket,
                    stream_info,
                )
            )

    async def run_turn(
        text: str,
        finalized_at: float,
    ) -> None:
        current_task = asyncio.current_task()

        try:
            await process_transcript(
                text,
                websocket,
                stream_info,
                finalized_at,
            )

        finally:
            # A cancelled older turn must not overwrite the new turn's state.
            if turn["task"] is current_task:
                turn["done"] = True
                turn["text"] = ""

    def start_turn(
        text: str,
        finalized_at: float,
    ) -> None:
        if stream_info.get("ending"):
            return

        # Combine with the previous unfinished utterance.
        if not turn["done"]:
            text = f"{turn['text']} {text}"[-400:]

        interrupt("new utterance")

        logger.info("[COMPLETE TRANSCRIPT]: %s", text)

        turn["text"] = text
        turn["done"] = False
        turn["finalized_at"] = finalized_at

        turn["task"] = asyncio.create_task(
            run_turn(
                text,
                finalized_at,
            )
        )

    def flush_buffer() -> None:
        if transcript_buffer:
            text = " ".join(transcript_buffer)
            transcript_buffer.clear()

            finalized_at = time.perf_counter()

            start_turn(
                text,
                finalized_at,
            )

    def on_transcript(message):

        if isinstance(message, ListenV1UtteranceEnd):
            flush_buffer()
            return

        if not isinstance(message, ListenV1Results):
            return

        if not message.channel or not message.channel.alternatives:
            return

        transcript = (
            message.channel.alternatives[0].transcript.strip()
        )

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

    connection.on(
        EventType.MESSAGE,
        on_transcript,
    )

    connection.on(
        EventType.ERROR,
        lambda error: logger.error(
            "[DEEPGRAM ERROR]: %s",
            error,
        ),
    )

    connection.on(
        EventType.OPEN,
        lambda _: logger.info("[DEEPGRAM] Connected"),
    )

    connection.on(
        EventType.CLOSE,
        lambda _: logger.info("[DEEPGRAM] Disconnected"),
    )
