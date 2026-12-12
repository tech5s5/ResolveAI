from __future__ import annotations

import base64
import json
import logging
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from resolveai.config import EnvironmentSettings
from resolveai.db.models import Conversation, Message, UsageRecord, VoiceSession
from resolveai.db.session import set_tenant_context

logger = logging.getLogger(__name__)


class SpeechProvider(ABC):
    """Provider abstraction for Speech-to-Text (STT) and Text-to-Speech (TTS)."""

    @abstractmethod
    def transcribe(self, audio_bytes: bytes, *, filename: str = "audio.wav") -> str:
        ...

    @abstractmethod
    def synthesize(self, text: str) -> dict[str, Any]:
        ...


class MockSpeechProvider(SpeechProvider):
    """Deterministic offline/dev speech provider when external STT/TTS API keys are unconfigured."""

    def transcribe(self, audio_bytes: bytes, *, filename: str = "audio.wav") -> str:
        if not audio_bytes:
            return ""
        try:
            decoded = audio_bytes.decode("utf-8")
            if decoded.isprintable() and len(decoded) < 500:
                return decoded.strip()
        except UnicodeDecodeError:
            pass
        return f"[Transcribed audio clip ({len(audio_bytes)} bytes) from {filename}]"

    def synthesize(self, text: str) -> dict[str, Any]:
        # Minimal silent WAV header + metadata for safe client playback/testing
        payload_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        return {
            "provider": "mock",
            "mime_type": "text/plain;charset=utf-8",
            "audio_base64": payload_b64,
            "text": text,
        }


class OpenAISpeechProvider(SpeechProvider):
    """OpenAI Whisper STT + TTS speech provider when OPENAI_API_KEY is configured."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    def transcribe(self, audio_bytes: bytes, *, filename: str = "audio.wav") -> str:
        resp = httpx.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            files={"file": (filename, audio_bytes, "audio/wav")},
            data={"model": "whisper-1"},
            timeout=30.0,
        )
        resp.raise_for_status()
        return str(resp.json().get("text", "")).strip()

    def synthesize(self, text: str) -> dict[str, Any]:
        resp = httpx.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            json={"model": "gpt-4o-mini-tts", "voice": "alloy", "input": text[:4096]},
            timeout=30.0,
        )
        resp.raise_for_status()
        return {
            "provider": "openai",
            "mime_type": "audio/mpeg",
            "audio_base64": base64.b64encode(resp.content).decode("ascii"),
            "text": text,
        }


def build_speech_provider(settings: EnvironmentSettings) -> SpeechProvider:
    if settings.speech_provider == "openai" and settings.openai_api_key:
        return OpenAISpeechProvider(settings.openai_api_key)
    return MockSpeechProvider()


class VoiceSupportService:
    """Manages tenant-isolated voice sessions routed through the ResolveAI agent pipeline."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: EnvironmentSettings,
        agent_runner: Any = None,
    ):
        self.session_factory = session_factory
        self.settings = settings
        self.speech_provider = build_speech_provider(settings)
        self.agent_runner = agent_runner

    def process_voice_turn(
        self,
        *,
        organization_id: str,
        session_id: str | None = None,
        transcript_text: str | None = None,
        audio_base64: str | None = None,
        customer_id: int | None = None,
        escalate: bool = False,
    ) -> dict[str, Any]:
        spoken_input = (transcript_text or "").strip()
        if not spoken_input and audio_base64:
            audio_bytes = base64.b64decode(audio_base64)
            spoken_input = self.speech_provider.transcribe(audio_bytes)
        if not spoken_input:
            raise ValueError("Either transcript_text or valid audio_base64 must be provided")

        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            vs = session.get(VoiceSession, session_id) if session_id else None
            if vs is not None and vs.organization_id != organization_id:
                raise ValueError("Voice session not found in organization")

            if vs is None:
                thread_id = f"voice-{uuid.uuid4().hex[:12]}"
                conv = Conversation(
                    organization_id=organization_id,
                    customer_id=customer_id,
                    thread_id=thread_id,
                    channel="voice",
                    status="active",
                    subject=f"Voice Support: {spoken_input[:60]}",
                    last_message_at=now,
                )
                session.add(conv)
                session.flush()
                vs = VoiceSession(
                    organization_id=organization_id,
                    conversation_id=conv.id,
                    customer_id=customer_id,
                    thread_id=thread_id,
                    provider=self.settings.speech_provider,
                    status="active",
                    transcript_json="[]",
                )
                session.add(vs)
                session.flush()
            else:
                conv = session.get(Conversation, vs.conversation_id)
                if conv:
                    conv.last_message_at = now

            vs_id = vs.id
            conv_id = vs.conversation_id
            thread_id = vs.thread_id
            transcript = json.loads(vs.transcript_json or "[]")
            transcript.append({"role": "customer", "text": spoken_input, "timestamp": now.isoformat()})
            session.add(
                Message(
                    organization_id=organization_id,
                    conversation_id=conv_id,
                    sender_type="customer",
                    content=spoken_input,
                )
            )
            session.commit()

        if escalate:
            reply_text = "Connecting you to a human support specialist now. Your voice transcript has been shared."
            escalated = True
            pending_approval = None
        elif self.agent_runner is not None:
            agent_out = self.agent_runner(
                organization_id=organization_id,
                thread_id=thread_id,
                customer_id=customer_id,
                message=spoken_input,
                channel="voice",
            )
            reply_text = agent_out.get("reply") or "I've updated your support case."
            escalated = bool(agent_out.get("escalated", False))
            pending_approval = agent_out.get("pending_approval")
        else:
            reply_text = f"Received your voice request: {spoken_input}"
            escalated = False
            pending_approval = None

        tts_output = self.speech_provider.synthesize(reply_text)
        transcript.append({"role": "assistant", "text": reply_text, "timestamp": datetime.now(timezone.utc).isoformat()})

        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            vs = session.get(VoiceSession, vs_id)
            if vs:
                vs.transcript_json = json.dumps(transcript)
                vs.duration_seconds += max(3.0, len(spoken_input.split()) * 0.45)
                if escalated:
                    vs.escalated = True
                    vs.status = "escalated"
            if conv_id:
                session.add(
                    Message(
                        organization_id=organization_id,
                        conversation_id=conv_id,
                        sender_type="ai",
                        content=reply_text,
                    )
                )
                conv = session.get(Conversation, conv_id)
                if conv and escalated:
                    conv.status = "escalated"
            session.add(
                UsageRecord(
                    organization_id=organization_id,
                    period_month=now.strftime("%Y-%m"),
                    metric_type="voice_minutes",
                    quantity=0.25,
                    estimated_cost_usd=0.004,
                )
            )
            session.commit()

        return {
            "session_id": vs_id,
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "customer_transcript": spoken_input,
            "reply_text": reply_text,
            "tts": tts_output,
            "escalated": escalated,
            "pending_approval": pending_approval,
            "transcript": transcript,
        }
