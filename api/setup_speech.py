"""Generate the bundled previews once using the private speech allowance."""

import asyncio
from pathlib import Path
from uuid import uuid4

from .speech import AzureSpeech, GREETING, VOICES
from .store import Store


async def setup():
    speech = AzureSpeech()
    if not speech.configured:
        raise SystemExit("Set AZURE_SPEECH_REGION and AZURE_SPEECH_KEY before generating previews.")
    store = Store()
    if not store.dsn:
        store.initialize()
    output = Path(__file__).resolve().parents[1] / "web/public/voice-previews"
    output.mkdir(parents=True, exist_ok=True)
    for voice in VOICES:
        path = output / f"{voice}.mp3"
        if not path.exists():
            audio = await speech.render(store, "development", "preview:" + str(uuid4()), voice, GREETING)
            pending = path.with_suffix(".tmp")
            pending.write_bytes(audio)
            pending.replace(path)
        print(f"Preview ready: {path.name}")


if __name__ == "__main__":
    asyncio.run(setup())
