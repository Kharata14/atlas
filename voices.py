#!/usr/bin/env python3
"""Hear Atlas's voice options before picking one.

    python voices.py                 # plays all male-sounding voices, one after another
    python voices.py Charon Orus     # plays only these

Then put your favourite in .env:   GEMINI_VOICE=Orus
"""

import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().with_name(".env"))

import sounddevice as sd  # noqa: E402
from google import genai  # noqa: E402
from google.genai import types  # noqa: E402

MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
MALE_VOICES = {
    "Charon": "informative, deep and calm",
    "Orus": "firm",
    "Fenrir": "excitable, energetic",
    "Puck": "upbeat",
    "Iapetus": "clear",
    "Algenib": "gravelly",
    "Alnilam": "firm",
    "Sadaltager": "knowledgeable",
    "Rasalgethi": "informative",
    "Schedar": "even",
    "Umbriel": "easy-going",
    "Achird": "friendly",
    "Zubenelgenubi": "casual",
    "Enceladus": "breathy, soft",
}
LINE = "გამარჯობა, მე ვარ ატლასი. რით შემიძლია დაგეხმარო?"


async def play_voice(client: genai.Client, speaker: sd.RawOutputStream, voice: str) -> None:
    config = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=types.Content(parts=[types.Part(
            text="Repeat the user's text out loud exactly as written, in Georgian. Say nothing else.")]),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))),
    )
    async with client.aio.live.connect(model=MODEL, config=config) as session:
        await session.send_realtime_input(text=LINE)
        async for msg in session.receive():  # ends after one model turn
            content = msg.server_content
            if content and content.model_turn:
                for part in content.model_turn.parts or []:
                    if part.inline_data and part.inline_data.data:
                        await asyncio.to_thread(speaker.write, part.inline_data.data)


async def main() -> None:
    voices = sys.argv[1:] or list(MALE_VOICES)
    client = genai.Client()
    with sd.RawOutputStream(samplerate=24_000, channels=1, dtype="int16") as speaker:
        for voice in voices:
            print(f"▶ {voice:<14} {MALE_VOICES.get(voice, '')}", flush=True)
            try:
                await play_voice(client, speaker, voice)
            except Exception as exc:
                print(f"   couldn't play {voice}: {exc}", flush=True)
            await asyncio.sleep(0.8)
    print("\nPick one and put it in .env, e.g.  GEMINI_VOICE=Orus")


if __name__ == "__main__":
    asyncio.run(main())
