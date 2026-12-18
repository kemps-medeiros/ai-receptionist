"""Make one call to a running server (`receptionist serve`) and log when each answer arrives.

uv run python scripts/voice_client.py --phone +13125550111 --say "Do you have anything on Thursday?"

The caller's voice is synthetic: Kokoro, with a voice other than the receptionist's. Times are in
seconds from when the last byte of the caller's WAV was sent. --out keeps the WAVs received.
"""

import argparse
import asyncio
import io
import json
import time
import wave
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
from faster_whisper.audio import decode_audio
from websockets.asyncio.client import connect

from receptionist.voice.tts import Speaker

CALLER_VOICE = "am_puck"
RATE = 16_000


def caller_wav(text: str, speaker: Speaker | None = None) -> bytes:
    """What the browser sends: 16 kHz, mono, 16-bit. speaker has the caller's voice; pass one to reuse it."""
    speaker = speaker or Speaker(CALLER_VOICE)
    audio = decode_audio(io.BytesIO(speaker.synthesize(text)), sampling_rate=RATE)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


def seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as file:
        return file.getnframes() / file.getframerate()


async def call(url: str, phone: str, say: str, out: Path | None) -> None:
    wav = caller_wav(say)
    print(f"Caller says ({seconds(wav):.1f} s of speech): {say}")
    async with connect(f"{url}/ws/voice?{urlencode({'phone': phone})}", origin="http://localhost:8000", max_size=None) as ws:
        await ws.send(wav)
        start = time.perf_counter()

        def log(text: str) -> None:
            print(f"+{time.perf_counter() - start:6.2f} s  {text}")

        answer, first_audio, last_text, count = "", None, None, 0
        while True:
            message = json.loads(await ws.recv())
            if message["type"] == "text":
                if not answer.strip():
                    log("first text")
                answer += message["text"]
                last_text = time.perf_counter() - start
            elif message["type"] == "audio":
                audio = await ws.recv()  # The WAV comes next, in a binary message.
                if message["kind"] == "answer" and first_audio is None:
                    first_audio = time.perf_counter() - start
                log(f"audio, {message['kind']}, {seconds(audio):.1f} s: {message['text']}")
                if out:
                    count += 1
                    (out / f"{count:02}-{message['kind']}.wav").write_bytes(audio)
            elif message["type"] == "timings":
                timings = {k: v for k, v in message.items() if k != "type" and v is not None}
                log(f"server timings: {timings}")
            else:
                log(message["type"] + (f": {message['text']}" if "text" in message else ""))
                if message["type"] in ("done", "error"):
                    break
        print(f"Answer: {answer.strip()}")
        if first_audio is not None and last_text is not None:
            print(f"First answer audio at +{first_audio:.2f} s, last text at +{last_text:.2f} s:",
                  "audio first" if first_audio < last_text else "text first")
        await ws.send(json.dumps({"type": "end"}))  # The server saves the summary, then closes.
        await ws.wait_closed()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--phone", required=True, help="caller ID, as in +13125550111")
    parser.add_argument("--say", required=True, help="what the caller says")
    parser.add_argument("--url", default="ws://localhost:8000")
    parser.add_argument("--out", type=Path, help="a folder for the WAVs received")
    args = parser.parse_args()
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    asyncio.run(call(args.url, args.phone, args.say, args.out))


if __name__ == "__main__":
    main()
