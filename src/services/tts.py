import inspect
import os
from collections.abc import AsyncIterator

from dotenv import load_dotenv
from elevenlabs import VoiceSettings
from elevenlabs.client import AsyncElevenLabs, ElevenLabs

load_dotenv()

api_key = os.getenv("ELEVENLABS_API_KEY")

if not api_key:
    raise ValueError("ELEVENLABS_API_KEY not found in .env")

VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")

# Flash is ElevenLabs' low-latency model for real-time calls; much faster
# first audio than eleven_multilingual_v2. Override in .env if needed.
MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")

OUTPUT_FORMAT = "ulaw_8000"  # exactly what Twilio Media Streams expects

# Stability: lower = more expressive but can add glitches/wobble on phone
# audio; 0.5 is ElevenLabs' balanced default. Speaker boost off: adds latency.
VOICE_SETTINGS = VoiceSettings(
    stability=float(os.getenv("ELEVENLABS_STABILITY", "0.5")),
    similarity_boost=0.75,
    style=0.0,
    use_speaker_boost=False,
)

TTS_OPTIONS = {
    "voice_id": VOICE_ID,
    "model_id": MODEL_ID,
    "output_format": OUTPUT_FORMAT,
    "voice_settings": VOICE_SETTINGS,
}

# One client per process, created once, so HTTP connections are reused
# instead of doing a new TLS handshake for every sentence.
client = ElevenLabs(api_key=api_key)
async_client = AsyncElevenLabs(api_key=api_key)


def generate_speech(text: str) -> bytes:
    """Convert text into speech (blocking, whole clip at once)."""
    audio = client.text_to_speech.convert(text=text, **TTS_OPTIONS)
    return b"".join(audio)


def generate_speech_stream(text: str):
    """Blocking streaming version, kept for any existing callers."""
    audio_stream = client.text_to_speech.stream(text=text, **TTS_OPTIONS)
    for chunk in audio_stream:
        if isinstance(chunk, bytes):
            yield chunk


async def agenerate_speech_stream(text: str) -> AsyncIterator[bytes]:
    """Async streaming TTS: yields audio chunks without using threads."""
    audio_stream = async_client.text_to_speech.stream(text=text, **TTS_OPTIONS)
    # Some SDK versions return the iterator directly, others a coroutine.
    if inspect.isawaitable(audio_stream):
        audio_stream = await audio_stream

    async for chunk in audio_stream:
        if isinstance(chunk, bytes) and chunk:
            yield chunk
