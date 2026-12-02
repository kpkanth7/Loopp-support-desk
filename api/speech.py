"""Render verified replies with explicitly assigned Azure Speech voices."""

import asyncio
import logging
import os
import re
from uuid import UUID
from xml.sax.saxutils import escape

import httpx

from .provider import Unavailable


GREETING = "Hi, you’ve reached Loopp Support. How can I help today?"
VOICES = {
    "jenny": {"name": "Jenny", "accent": "American English", "locale": "en-US", "azure": "en-US-JennyNeural"},
    "ryan": {"name": "Ryan", "accent": "British English", "locale": "en-GB", "azure": "en-GB-RyanNeural"},
}
AUDIO_ERROR = "Speech playback is temporarily unavailable. Your answer is available in chat."
logger = logging.getLogger(__name__)


class AzureSpeech:
    def __init__(self, key=None, region=None, *, tenant_id=None, client_id=None, resource=None):
        self.key = os.getenv("AZURE_SPEECH_KEY", "") if key is None else key
        self.region = (os.getenv("AZURE_SPEECH_REGION", "") if region is None else region).strip().lower()
        self.tenant_id = os.getenv("AZURE_TENANT_ID", "") if tenant_id is None else tenant_id
        self.client_id = os.getenv("AZURE_CLIENT_ID", "") if client_id is None else client_id
        self.resource = os.getenv("AZURE_SPEECH_RESOURCE", "") if resource is None else resource
        self.federated = any((self.tenant_id, self.client_id, self.resource))

    @property
    def configured(self):
        if self.federated:
            try:
                UUID(self.tenant_id)
                UUID(self.client_id)
            except ValueError:
                return False
            return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", self.resource))
        return bool(self.key and re.fullmatch(r"[a-z0-9]+", self.region))

    async def _access_token(self, client, assertion):
        if not assertion:
            logger.warning("Azure Speech workload identity token is missing")
            raise Unavailable(AUDIO_ERROR)
        try:
            response = await client.post(
                f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
                data={
                    "client_id": self.client_id,
                    "scope": "https://cognitiveservices.azure.com/.default",
                    "grant_type": "client_credentials",
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": assertion,
                },
            )
            response.raise_for_status()
            token = response.json()["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError("Missing access token")
        except httpx.HTTPStatusError as exc:
            logger.warning("Azure Speech identity exchange returned HTTP %s", exc.response.status_code)
            raise Unavailable(AUDIO_ERROR) from exc
        except (httpx.RequestError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Azure Speech identity exchange failed: %s", type(exc).__name__)
            raise Unavailable(AUDIO_ERROR) from exc
        return token

    async def render(self, store, pool, trace, voice_id, text, *, assertion=None):
        if not self.configured:
            raise Unavailable(AUDIO_ERROR)
        voice = VOICES[voice_id]
        escaped = escape(text)
        ssml = (
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{voice["locale"]}">'
            f'<voice name="{voice["azure"]}">{escaped}</voice></speak>'
        )
        headers = {
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
            "User-Agent": "Loopp-Support-Desk",
        }
        async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
            if self.federated:
                token = await self._access_token(client, assertion)
                headers["Authorization"] = f"Bearer {token}"
                endpoint = f"https://{self.resource}.cognitiveservices.azure.com/tts/cognitiveservices/v1"
            else:
                headers["Ocp-Apim-Subscription-Key"] = self.key
                endpoint = f"https://{self.region}.tts.speech.microsoft.com/cognitiveservices/v1"
            # Escaped UTF-8 bytes conservatively cover Azure's Unicode billing, including doubled CJK.
            reservation = await asyncio.to_thread(store.reserve_speech, pool, len(escaped.encode("utf-8")), trace)
            try:
                response = await client.post(
                    endpoint,
                    content=ssml.encode("utf-8"),
                    headers=headers,
                )
                if response.status_code in {401, 403, 429}:
                    await asyncio.to_thread(store.settle_speech, reservation, False)
                response.raise_for_status()
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                await asyncio.to_thread(store.settle_speech, reservation, False)
                raise Unavailable(AUDIO_ERROR) from exc
            except httpx.HTTPError as exc:
                # Uncertain provider charges stay reserved, including read timeouts.
                failure = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                logger.warning("Azure Speech synthesis failed: %s", failure)
                raise Unavailable(AUDIO_ERROR) from exc

        await asyncio.to_thread(store.settle_speech, reservation, True)
        if not response.content or not response.headers.get("content-type", "").startswith("audio/"):
            raise Unavailable(AUDIO_ERROR)
        return response.content
