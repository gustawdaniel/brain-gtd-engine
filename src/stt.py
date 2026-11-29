import logging
from io import BytesIO
from typing import Optional, Tuple
import httpx
from .config import GROQ_API_KEY

logger = logging.getLogger(__name__)

GROQ_AUDIO_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


async def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "recording.wav",
    mime_type: str = "audio/wav",
    language: Optional[str] = None
) -> Tuple[str, Optional[float]]:
    """Transcribes an audio buffer using Groq's whisper-large-v3-turbo model.

    Returns (text, audio duration in seconds).
    """
    if not GROQ_API_KEY:
        raise ValueError("GROQ_API_KEY is not set.")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "User-Agent": "BrainGTD/1.0",
    }

    files = {
        "file": (filename, BytesIO(audio_bytes), mime_type)
    }

    data = {
        "model": "whisper-large-v3-turbo",
        "response_format": "verbose_json"
    }
    if language:
        data["language"] = language

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(GROQ_AUDIO_URL, headers=headers, files=files, data=data)
        if resp.status_code != 200:
            logger.error(f"Groq Whisper error {resp.status_code}: {resp.text}")
            resp.raise_for_status()
        
        result = resp.json()
        return result.get("text", "").strip(), result.get("duration")
