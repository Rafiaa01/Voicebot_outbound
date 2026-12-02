import asyncio
import logging
import re
import time

from src.chat.session_manager import get_session, update_session
from src.prompt.system_prompt import BOT_NAME
from src.rag.answer_retrieval import create_rag_chain, format_docs
from src.rag.vector_store import create_vector_store

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Initialize RAG components once
# ---------------------------------------------------------------------------

start = time.perf_counter()
retriever = create_vector_store()

logger.info(
    "[STARTUP TIMING] Vector store initialization: %.3f ms",
    (time.perf_counter() - start) * 1000,
)

start = time.perf_counter()
rag_chain = create_rag_chain()

logger.info(
    "[STARTUP TIMING] RAG chain initialization: %.3f ms",
    (time.perf_counter() - start) * 1000,
)


GREETING_REPLY = f"Hi, my name is {BOT_NAME}. How may I assist you today?"

GOODBYE_REPLY = "Alright, it was nice talking to you. Take care, bye!"


# Number of previous exchanges (user + bot) the LLM sees.
HISTORY_TURNS = 3


def build_search_query(message: str, history: list[dict]) -> str:
    """Add the previous question to short follow-up messages."""
    if len(message.split()) <= 6:
        last_user = next(
            (m["content"] for m in reversed(history) if m["role"] == "user"),
            None,
        )
        if last_user:
            return f"{last_user} {message}"

    return message



# ---------------------------------------------------------------------------
# Fast local greeting / goodbye detection
# ---------------------------------------------------------------------------

_GREETING_PHRASES = {
    "hi",
    "hii",
    "hello",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "salam",
    "assalam",
    "assalamualaikum",
    "aoa",
    "can you hear me",
    "hello can you hear me",
}

_GOODBYE_PHRASES = {
    "bye",
    "goodbye",
    "bye bye",
    "see you",
    "see you later",
    "take care",
    "hafiz",

    "thanks",
    "thank you",
    "thank you so much",
    "thanks a lot",
    "many thanks",
    "no thanks",
    "no thank you",
    "okay thanks",
    "ok thanks",
    "okay thank you",
    "ok thank you",
    "okay thank you so much",

    "thats all",
    "thats enough",
    "its enough",
    "that is enough",
    "that is all",
    "its all",
    "thats it",
    "no thats all",
    "no thank you thats all",
    "thanks thats enough",
    "thank you thats enough",
}


def quick_intent(message: str) -> str | None:
    """Detect simple greetings and farewell phrases locally."""

    normalized = message.lower().replace("'", "")
    normalized = re.sub(r"[^a-z0-9\s]", " ", normalized)
    normalized = " ".join(normalized.split())

    if not normalized:
        return None

    if normalized in _GOODBYE_PHRASES:
        return "goodbye"

    if normalized in _GREETING_PHRASES:
        return "greeting"

    return None


def _swallow(task: asyncio.Task) -> None:
    """Retrieve a background task's exception so asyncio doesn't warn about it."""
    if not task.cancelled():
        task.exception()


# ---------------------------------------------------------------------------
# Stream chat response with conversation history and latency measurements
# ---------------------------------------------------------------------------


async def stream_chat_with_history(session_id: str, message: str):

    total_start = time.perf_counter()

    logger.info("[CHAT] Processing started")

    # Retrieve session
    session_start = time.perf_counter()

    session = await asyncio.to_thread(get_session, session_id)

    logger.info(
        "[TIMING] Session retrieval: %.3f ms",
        (time.perf_counter() - session_start) * 1000,
    )

    if session is None:
        raise ValueError("Session not found. Create a session first.")

    history = session["history"]

    # Fast local greeting / goodbye detection
    intent_start = time.perf_counter()

    intent = quick_intent(message)

    logger.info(
        "[INTENT] Message: %s | Intent: %s | Detection time: %.3f ms",
        message,
        intent,
        (time.perf_counter() - intent_start) * 1000,
    )

    retrieved_chunks = []

    # -----------------------------------------------------------------------
    # Handle greetings and goodbyes locally
    # -----------------------------------------------------------------------

    if intent in ("greeting", "goodbye"):
        answer = GREETING_REPLY if intent == "greeting" else GOODBYE_REPLY

        yield {"type": "text", "content": answer}

    else:
        # -------------------------------------------------------------------
        # RAG retrieval timing
        # -------------------------------------------------------------------

        retrieval_start = time.perf_counter()

        search_query = build_search_query(message, history)

        logger.info("[RAG] Retrieval started")

        retrieved_chunks = await retriever.ainvoke(search_query)

        retrieval_duration = (time.perf_counter() - retrieval_start) * 1000

        logger.info(
            "[TIMING] Retrieval completed: %.3f ms | Retrieved chunks: %d",
            retrieval_duration,
            len(retrieved_chunks),
        )

        context = format_docs(retrieved_chunks)

        recent_history = [
            (m["role"], m["content"]) for m in history[-HISTORY_TURNS * 2 :]
        ]

        answer = ""

        # -------------------------------------------------------------------
        # LLM first chunk timing
        # -------------------------------------------------------------------

        llm_start = time.perf_counter()
        first_chunk = True

        logger.info("[LLM] Streaming started")

        async for chunk in rag_chain.astream(
            {
                "context": context,
                "question": message,
                "history": recent_history,
            }
        ):
            if first_chunk:
                first_chunk_duration = (time.perf_counter() - llm_start) * 1000

                logger.info(
                    "[TIMING] First LLM chunk received: %.3f ms",
                    first_chunk_duration,
                )

                first_chunk = False

            answer += chunk

            yield {"type": "text", "content": chunk}

        logger.info("[LLM] Streaming completed")

    # -----------------------------------------------------------------------
    # Update conversation history
    # -----------------------------------------------------------------------

    history.append({"role": "user", "content": message})
    history.append({"role": "assistant", "content": answer})

    asyncio.create_task(asyncio.to_thread(update_session, session_id, history))

    # -----------------------------------------------------------------------
    # Format retrieved chunks
    # -----------------------------------------------------------------------

    chunks = [
        {
            "content": doc.page_content,
            "source": doc.metadata.get("source", "Unknown"),
            "page": doc.metadata.get(
                "page_number",
                doc.metadata.get("page", 0) + 1,
            ),
        }
        for doc in retrieved_chunks
    ]

    # -----------------------------------------------------------------------
    # Total chat processing time
    # -----------------------------------------------------------------------

    total_duration = (time.perf_counter() - total_start) * 1000

    logger.info(
        "[TIMING] Total chat processing: %.3f ms",
        total_duration,
    )

    yield {
        "type": "metadata",
        "session_id": session_id,
        "answer": answer,
        "history": history,
        "retrieved_chunks": chunks,
        "end_call": intent == "goodbye",
    }
