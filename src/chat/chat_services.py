import asyncio
import logging
import re
import time

from src.chat.intent_classifier import classify_intent
from src.chat.session_manager import get_session, update_session
from src.prompt.system_prompt import BOT_NAME
from src.rag.answer_retrieval import create_rag_chain, format_docs
from src.rag.vector_store import create_vector_store

logger = logging.getLogger(__name__)


# Initialize vector store
start = time.perf_counter()
# Initialize RAG components once
retriever = create_vector_store()

logger.info(
    "Vector store initialization: %.2f seconds",
    time.perf_counter() - start
)

# Initialize RAG chain
start = time.perf_counter()

rag_chain = create_rag_chain()


logger.info(
    "RAG chain initialization: %.2f seconds",
    time.perf_counter() - start
)

GREETING_REPLY = f"Yes, I can hear you! This is {BOT_NAME} from HR. How can I help you today?"
GOODBYE_REPLY = "Alright, it was nice talking to you. Take care, bye!"

# How many previous exchanges (user + bot) the LLM sees, so it understands
# answers to its own follow-up questions.
HISTORY_TURNS = 3


def build_search_query(message: str, history: list[dict]) -> str:
    """Short replies ("sick leave", "for interns") get the previous question
    added so retrieval still finds the right policy section."""
    if len(message.split()) <= 6:
        last_user = next(
            (m["content"] for m in reversed(history) if m["role"] == "user"), None
        )
        if last_user:
            return f"{last_user} {message}"
    return message

# ---------------------------------------------------------------------------
# Fast path: obvious greetings / goodbyes are answered with zero API calls.
# Only messages made up *entirely* of these words count, so
# "Hi, how many sick leaves do I get?" still goes to the LLM.
# ---------------------------------------------------------------------------
# A greeting must contain at least one trigger word; filler words like
# "you" or "me" alone never count.
_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "hii", "salam", "assalam", "assalamualaikum",
    "aoa", "hear", "morning", "afternoon", "evening",
}
_GREETING_WORDS = _GREETING_TRIGGERS | {
    "alaikum", "good", "can", "you", "me", "are", "there", "is", "anyone",
}
_GOODBYE_TRIGGERS = {"bye", "goodbye", "hafiz"}
_GOODBYE_WORDS = _GOODBYE_TRIGGERS | {
    "ok", "okay", "thanks", "thank", "you", "that", "s", "all", "allah",
    "khuda", "good", "see", "ya", "later",
}


def quick_intent(message: str) -> str | None:
    words = re.sub(r"[^a-z\s]", " ", message.lower()).split()
    if not words or len(words) > 8:
        return None
    word_set = set(words)
    if word_set & _GOODBYE_TRIGGERS and word_set <= _GOODBYE_WORDS:
        return "goodbye"
    if word_set & _GREETING_TRIGGERS and word_set <= _GREETING_WORDS:
        return "greeting"
    return None


def _swallow(task: asyncio.Task) -> None:
    """Retrieve a background task's exception so asyncio doesn't warn about it."""
    if not task.cancelled():
        task.exception()


async def stream_chat_with_history(session_id: str, message: str):

    # 1. Session lookup is local and fast; we need the history for context.
    session = await asyncio.to_thread(get_session, session_id)

    if session is None:
        raise ValueError("Session not found. Create a session first.")

    history = session["history"]

    # 2. Fast path first, otherwise run intent + retrieval concurrently.
    intent = quick_intent(message)
    intent_task = None
    retrieval_task = None

    if intent is None:
        intent_task = asyncio.create_task(classify_intent(message))
        # Speculatively embed + search while the intent call is in flight.
        retrieval_task = asyncio.create_task(
            retriever.ainvoke(build_search_query(message, history))
        )
        retrieval_task.add_done_callback(_swallow)
        intent = await intent_task

    logger.info("[INTENT] Message: %s | Intent: %s", message, intent)

    retrieved_chunks = []

    # 3. Greeting / goodbye: canned replies, discard the speculative retrieval
    if intent in ("greeting", "goodbye"):
        if retrieval_task is not None:
            retrieval_task.cancel()

        answer = GREETING_REPLY if intent == "greeting" else GOODBYE_REPLY
        yield {"type": "text", "content": answer}

    # 4. Everything else goes to the LLM, including "unrelated": the prompt
    #  decides whether to answer, ask a follow-up question, or redirect.
    else:
        if retrieval_task is None:
            retrieved_chunks = await retriever.ainvoke(build_search_query(message, history))
        else:
            retrieved_chunks = await retrieval_task

        context = format_docs(retrieved_chunks)
        recent_history = [(m["role"], m["content"]) for m in history[-HISTORY_TURNS * 2 :]]

        answer = ""
        async for chunk in rag_chain.astream(
            {"context": context, "question": message, "history": recent_history}
        ):
            answer += chunk
            yield {"type": "text", "content": chunk}

    # 4. Update history without blocking the caller
    history.append({"role": "user", "content": message})
    history.append({"role": "assistant", "content": answer})

    asyncio.create_task(asyncio.to_thread(update_session, session_id, history))

    # 5. Format retrieved chunks
    chunks = [
        {
            "content": doc.page_content,
            "source": doc.metadata.get("source", "Unknown"),
            "page": doc.metadata.get("page_number", doc.metadata.get("page", 0) + 1),
        }
        for doc in retrieved_chunks
    ]

    # 6. Send final metadata
    yield {
        "type": "metadata",
        "session_id": session_id,
        "answer": answer,
        "history": history,
        "retrieved_chunks": chunks,
        "end_call": intent == "goodbye",
    }   
    
    
    