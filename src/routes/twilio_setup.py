
import asyncio
import base64
import json
import logging
import os

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from src.chat.chat_services import GREETING_REPLY
from src.chat.session_manager import create_session
from src.services.stt import (
    dg_client,
    register_transcription_events,
    stream_tts_to_twilio,
)

router = APIRouter()
log = logging.getLogger("twilio")

PUBLIC_HOST = os.getenv(
    "PUBLIC_HOST",
    "0zmgw9cz-8000.inc1.devtunnels.ms",
)

DEEPGRAM_OPTIONS = {
    "model": "nova-3",
    "language": "en-IN",
    "encoding": "mulaw",
    "sample_rate": 8000,
    "channels": 1,
    "interim_results": True,
    "smart_format": True,
    "punctuate": True,
    "endpointing": 300,
    "utterance_end_ms": "1000",
    "keyterm": [
        "annual leave",
        "sick leave",
        "casual leave",
        "leave balance",
        "maternity leave",
        "paternity leave",
        "employee handbook",
        "probation period",
        "notice period",
        "working hours",
        "public holiday",
        "payroll",
        "leaves",
        "leave",
    ],
}


@router.post("/voice")
async def voice(request: Request):
    form = await request.form()

    log.info(
        "[voice] CallSid=%s From=%s AnsweredBy=%s",
        form.get("CallSid"),
        form.get("From"),
        form.get("AnsweredBy"),
    )

    twiml = f"""<Response>
        <Connect>
            <Stream url="wss://{PUBLIC_HOST}/twilio/media" />
        </Connect>
    </Response>"""

    return Response(
        content=twiml,
        media_type="application/xml",
    )


@router.post("/call-status")
async def call_status(request: Request):
    form = await request.form()

    log.info(
        "[status] call=%s status=%s to=%s duration=%s",
        form.get("CallSid"),
        form.get("CallStatus"),
        form.get("To"),
        form.get("CallDuration"),
    )

    return Response(status_code=204)


async def send_greeting(
    websocket: WebSocket,
    stream_info: dict,
) -> None:
    """Play the pre-generated greeting as soon as the stream starts."""
    try:
        await stream_tts_to_twilio(
            GREETING_REPLY,
            websocket,
            stream_info,
        )

        log.info("[media] Automatic greeting sent")

    except asyncio.CancelledError:
        log.info("[media] Automatic greeting cancelled")
        raise

    except Exception:
        log.exception("[media] Failed to send automatic greeting")


@router.websocket("/media")
async def media_stream(websocket: WebSocket):

    await websocket.accept()
    log.info("[media] WebSocket accepted")

    chunks = 0
    stream_sid = None

    stream_info = {
        "stream_sid": None,
        "call_sid": None,
        "session_id": None,
        "pending_mark": None,
        "ending": False,
        "audio_lock": asyncio.Lock(),
        "greeting_task": None,
    }

    # Deepgram connects in the background.
    dg = {"conn": None}
    dg_ready = asyncio.Event()
    pending_audio: list[bytes] = []

    async def run_deepgram():
        try:
            async with dg_client.listen.v1.connect(
                **DEEPGRAM_OPTIONS
            ) as dg_connection:

                log.info("[DEEPGRAM] Connection created")

                register_transcription_events(
                    dg_connection,
                    websocket,
                    stream_info,
                )

                listen = asyncio.create_task(
                    dg_connection.start_listening()
                )

                # Forward audio received while Deepgram connects.
                while pending_audio:
                    await dg_connection.send_media(
                        pending_audio.pop(0)
                    )

                dg["conn"] = dg_connection
                dg_ready.set()

                log.info("[DEEPGRAM] Listening started")

                await listen

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception("[DEEPGRAM] Connection failed")

    dg_task = asyncio.create_task(run_deepgram())

    try:
        while True:
            data = json.loads(
                await websocket.receive_text()
            )

            event = data.get("event")

            # Handle Twilio playback acknowledgment.
            if event == "mark":
                mark_name = data.get("mark", {}).get("name")
                pending_mark = stream_info.get("pending_mark")

                if (
                    pending_mark
                    and pending_mark["name"] == mark_name
                    and not pending_mark["future"].done()
                ):
                    pending_mark["future"].set_result(True)

                    log.info(
                        "[TWILIO] Playback mark acknowledged: %s",
                        mark_name,
                    )

                continue

            if event == "connected":
                log.info("[media] Twilio connected")

            elif event == "start":
                start = data["start"]

                stream_sid = start["streamSid"]
                call_sid = start.get("callSid")

                stream_info["stream_sid"] = stream_sid
                stream_info["call_sid"] = call_sid

                # Create the session before processing caller speech.
                session = await asyncio.to_thread(create_session)

                stream_info["session_id"] = session["session_id"]

                log.info("[media] Stream started")
                log.info("[media] Call SID: %s", call_sid)
                log.info("[media] Stream SID: %s", stream_sid)

                log.info(
                    "[RAG] Session created: %s",
                    session["session_id"],
                )

                log.info(
                    "[media] Audio format: %s",
                    start.get("mediaFormat"),
                )

                # Start the automatic greeting.
                stream_info["greeting_task"] = asyncio.create_task(
                    send_greeting(
                        websocket,
                        stream_info,
                    )
                )

            elif event == "media":
                chunks += 1

                audio_bytes = base64.b64decode(
                    data["media"]["payload"]
                )

                if dg_ready.is_set():
                    await dg["conn"].send_media(audio_bytes)
                else:
                    pending_audio.append(audio_bytes)

                if chunks == 1:
                    log.info("[media] First audio chunk received")

                elif chunks % 500 == 0:
                    log.debug(
                        "[media] %s chunks forwarded",
                        chunks,
                    )

            elif event == "stop":
                log.info(
                    "[media] Stream stopped after %s chunks",
                    chunks,
                )

                if dg["conn"] is not None:
                    await dg["conn"].send_finalize()

                break

    except WebSocketDisconnect:
        log.warning(
            "[media] Twilio disconnected after %s chunks",
            chunks,
        )

    except Exception:
        log.exception(
            "[media] Streaming error (streamSid=%s)",
            stream_sid,
        )

    finally:
        # Cancel the greeting if the stream ends while it is playing.
        greeting_task = stream_info.get("greeting_task")

        if greeting_task and not greeting_task.done():
            greeting_task.cancel()

            try:
                await greeting_task
            except asyncio.CancelledError:
                pass

        if not dg_task.done():
            dg_task.cancel()

            try:
                await dg_task
            except asyncio.CancelledError:
                pass

        log.info("[media] Stream handler finished")
