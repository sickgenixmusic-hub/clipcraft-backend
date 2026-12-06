"""Audio downloading, English transcription, and highlight analysis.

Drop-in replacement for app/services/ai_service.py. Existing public function
names and return types are preserved.
"""
import json
import logging
import os
import re
from functools import lru_cache
from pathlib import Path

from yt_dlp import YoutubeDL
from google import generativeai as genai
from faster_whisper import WhisperModel

logger = logging.getLogger(__name__)


from app.services.transcription import _detect_whisper_backend


@lru_cache(maxsize=2)
def _whisper_model(model_size: str) -> WhisperModel:
    device, compute_type = _detect_whisper_backend()
    cpu_threads = int(os.environ.get("WHISPER_THREADS", min(16, max(4, os.cpu_count() or 8))))
    return WhisperModel(
        model_size,
        device=device,
        compute_type=compute_type,
        cpu_threads=cpu_threads if device == "cpu" else 4,
        num_workers=2 if device == "cpu" else 1,
    )


def download_audio_from_youtube(url: str, output_path: str = "downloads") -> str:
    """Download a video's audio as MP3 and return its path."""
    if not url or not url.strip():
        raise ValueError("A YouTube URL is required")
    directory = Path(output_path)
    directory.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(directory / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("YouTube returned no video information")
        filename = ydl.prepare_filename(info)
    audio_path = str(Path(filename).with_suffix(".mp3"))
    if not Path(audio_path).is_file():
        raise FileNotFoundError(f"Downloaded MP3 not found: {audio_path}")
    return audio_path


def transcribe_audio(audio_path: str) -> str:
    """Transcribe English speech; return timestamped text (legacy format)."""
    if not Path(audio_path).is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")
    model_size = os.getenv("WHISPER_MODEL_SIZE", "base")
    model = _whisper_model(model_size)
    segments, _info = model.transcribe(
        str(audio_path),
        language="en",
        task="transcribe",
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    lines = []
    last_text = None
    for segment in segments:
        text = " ".join(segment.text.split()).strip()
        if not text or text.casefold() == last_text:
            continue
        lines.append(f"[{segment.start:.2f}s - {segment.end:.2f}s] {text}")
        last_text = text.casefold()
    logger.info("English transcription produced %s segments", len(lines))
    return "\n".join(lines) + ("\n" if lines else "")


def analyze_transcript_with_gemini(transcript_text: str):
    """Find three engaging clips, returning a list or a legacy error dict."""
    if not transcript_text.strip():
        return {"error": "Transcript is empty", "raw_response": ""}
    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        genai.configure(api_key=api_key)
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    model = genai.GenerativeModel(model_name)
    prompt = (
        "Analyze this English video transcript. Identify the top 3 engaging moments "
        "for short clips. Return ONLY a JSON list of objects with keys "
        '"start_time", "end_time", "title", "reason". '
        "Keep timestamps within the transcript and do not invent dialogue.\n\n"
        f"Transcript:\n{transcript_text}"
    )
    raw = ""
    try:
        response = model.generate_content(prompt)
        raw = response.text.strip()
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
        result = json.loads(cleaned)
        if not isinstance(result, list):
            raise ValueError("Expected a JSON list of clips")
        return result
    except Exception as exc:
        logger.exception("Gemini highlight analysis failed")
        return {"error": str(exc), "raw_response": raw}
