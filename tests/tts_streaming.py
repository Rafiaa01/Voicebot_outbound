import time

from src.services.tts import generate_speech_stream


def main():
    text = "Hello! This is a test of streaming text to speech."

    start_time = time.time()
    first_chunk = True
    total_bytes = 0

    for chunk in generate_speech_stream(text):
        if first_chunk:
            print(
                f"First audio chunk received in {time.time() - start_time:.2f} seconds"
            )
            first_chunk = False

        total_bytes += len(chunk)

    print(f"Total audio bytes: {total_bytes}")
    print(f"Total time: {time.time() - start_time:.2f} seconds")


if __name__ == "__main__":
    main()
