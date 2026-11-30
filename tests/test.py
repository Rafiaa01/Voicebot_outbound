import asyncio

from src.chat.chat_services import stream_chat_with_history


async def main():
    session_id = "7dca5666-07c2-45b8-9c08-d384710ba0b4"
    message = "What is the annual leave policy?"

    async for item in stream_chat_with_history(session_id, message):

        if item["type"] == "text":
            print(item["content"], end="", flush=True)

        elif item["type"] == "metadata":
            print("\n\n--- FINAL METADATA ---")
            print("Complete answer:", item["answer"])
            print("End call:", item["end_call"])


if __name__ == "__main__":
    asyncio.run(main())