
import logging
import os
import time
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request

from src.services.stt import warm_tts_cache

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    start = time.perf_counter()

    log.info("Application startup beginning")

    # Check environment configuration
    check_start = time.perf_counter()

    log.info(
        "Server starting. PUBLIC_HOST=%s",
        os.getenv("PUBLIC_HOST", "(not set)")
    )

    for key in (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "DEEPGRAM_API_KEY",
    ):
        log.info(
            "%s is %s",
            key,
            "set" if os.getenv(key) else "MISSING"
        )

    log.info(
        "Startup checks completed in %.4f seconds",
        time.perf_counter() - check_start
    )

    log.info(
        "Total application startup operations: %.4f seconds",
        time.perf_counter() - start
    )
    # Pre-generate common TTS phrases once during server startup
    cache_start = time.perf_counter()

    log.info("[TTS] Starting phrase cache warm-up")

    warm_task = warm_tts_cache()
    await warm_task
    
    log.info(
        "[TTS] Phrase cache warm-up completed in %.3f ms",
        (time.perf_counter() - cache_start) * 1000,
    )
    yield

    log.info("Application shutting down")


application = FastAPI(
    title="Twilio Audio Streaming",
    description="Receive live phone call audio chunks from Twilio",
    version="1.0.0",
    lifespan=lifespan,
)


from src.routes.twilio_setup import router as twilio_router

application.include_router(
    twilio_router,
    prefix="/twilio",
    tags=["Twilio"],
)


@application.middleware("http")
async def log_requests(request: Request, call_next):
    started = time.perf_counter()

    response = await call_next(request)

    log.info(
        "HTTP %s %s -> %s (%.0f ms)",
        request.method,
        request.url.path,
        response.status_code,
        (time.perf_counter() - started) * 1000,
    )

    return response


@application.get("/")
async def root():
    return {"message": "Twilio Audio Streaming Server is running"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "src.application:application",
        host=os.getenv("APP_HOST", "0.0.0.0"),
        port=int(os.getenv("APP_PORT", "8000")),
        reload=True,
    )
