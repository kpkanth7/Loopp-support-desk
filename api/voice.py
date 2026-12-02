import asyncio
import base64
import json
import math
import time
from urllib.parse import urlsplit

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect

from .provider import TRANSCRIBE
from .store import Limit, session_id


VOICE_SECONDS = 90
VOICE_TIMEOUT = "Voice reached its 90-second limit. Select Voice mode to reconnect to this conversation."


def same_origin(ws):
    origin = urlsplit(ws.headers.get("origin", ""))
    if not origin.hostname:
        return False
    if origin.netloc == ws.headers.get("host") and origin.scheme == "https":
        return True
    return (
        origin.hostname in {"localhost", "127.0.0.1"}
        and ws.url.hostname == origin.hostname
    )


async def voice_session(ws: WebSocket, store, provider):
    sid = session_id(ws.cookies.get("loopp_session", ""))
    if not same_origin(ws) or not provider.key or not store.session(sid):
        await ws.close(code=1008)
        return
    try:
        store.rate("voice:" + sid, 3)
        with store.transaction(True) as tx:
            now = time.time()
            voice_lease = now + VOICE_SECONDS + 5
            if (
                tx.run(
                    "UPDATE sessions SET voice_until=? WHERE id=? AND voice_until<?",
                    (voice_lease, sid, now),
                ).rowcount
                != 1
            ):
                raise Limit("A microphone session is already open.")
    except Limit as exc:
        await ws.accept()
        await ws.send_json({"type": "error", "text": str(exc)})
        await ws.close(code=1008)
        return
    await ws.accept()
    started = time.monotonic()
    audio_bytes = 0
    reservation = None
    upstream_open = False
    deadline = asyncio.timeout(VOICE_SECONDS)
    try:
        # At most 90 seconds of audio; reserve two full minutes before opening the socket.
        reservation = store.reserve(provider.pool, 34_000, "transcription", sid[:12])
        async with (
            deadline,
            connect(
                "wss://api.openai.com/v1/realtime?intent=transcription",
                additional_headers={"Authorization": "Bearer " + provider.key},
                open_timeout=5,
                max_size=1_000_000,
            ) as upstream,
        ):
            upstream_open = True
            await upstream.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "transcription",
                            "audio": {
                                "input": {
                                    "format": {"type": "audio/pcm", "rate": 24000},
                                    "transcription": {
                                        "model": TRANSCRIBE,
                                        "languages": ["en"],
                                    },
                                    "turn_detection": None,
                                }
                            },
                        },
                    }
                )
            )

            async def from_browser():
                nonlocal audio_bytes
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    chunk = msg.get("bytes")
                    if chunk:
                        if len(chunk) > 16384 or len(chunk) % 2:
                            raise ValueError("Invalid audio frame.")
                        audio_bytes += len(chunk)
                        if audio_bytes > VOICE_SECONDS * 48000:
                            raise ValueError(VOICE_TIMEOUT)
                        await upstream.send(
                            json.dumps(
                                {
                                    "type": "input_audio_buffer.append",
                                    "audio": base64.b64encode(chunk).decode(),
                                }
                            )
                        )
                    elif msg.get("text") == "commit":
                        await upstream.send('{"type":"input_audio_buffer.commit"}')
                    else:
                        raise ValueError("Unsupported audio frame.")

            async def from_provider():
                async for raw in upstream:
                    item = json.loads(raw)
                    kind = item.get("type")
                    if kind == "session.updated":
                        await ws.send_json({"type": "ready"})
                    elif kind == "input_audio_buffer.committed":
                        await ws.send_json({"type": "committed", "id": item["item_id"]})
                    elif kind in (
                        "conversation.item.input_audio_transcription.delta",
                        "conversation.item.input_audio_transcription.completed",
                    ):
                        await ws.send_json(
                            {
                                "type": "final"
                                if kind.endswith("completed")
                                else "partial",
                                "id": item["item_id"],
                                "text": item.get("transcript", item.get("delta", "")),
                            }
                        )
                    elif (
                        kind == "error"
                        or kind == "conversation.item.input_audio_transcription.failed"
                    ):
                        raise ValueError(
                            "Transcription failed. You can continue in chat."
                        )

            tasks = [asyncio.create_task(f()) for f in (from_browser, from_provider)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (Exception, WebSocketDisconnect) as exc:
        if deadline.expired():
            message = VOICE_TIMEOUT
        elif isinstance(exc, (Limit, ValueError)):
            message = str(exc)
        else:
            message = "Voice disconnected. Select Voice mode to reconnect to this conversation."
        try:
            await ws.send_json({"type": "error", "text": message})
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
    finally:
        if reservation and upstream_open:
            # Conservative estimate: cover all connected seconds, even when the microphone is silent.
            seconds = max(time.monotonic() - started, audio_bytes / 48000)
            store.settle(reservation, math.ceil(min(120, seconds + 1) * 17000 / 60))
        with store.transaction(True) as tx:
            tx.run(
                "UPDATE sessions SET voice_until=0 WHERE id=? AND voice_until=?",
                (sid, voice_lease),
            )
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
