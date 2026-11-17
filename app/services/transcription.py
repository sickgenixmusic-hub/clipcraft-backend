
"""English transcription with word-level timestamps."""

import logging
from pathlib import Path
from faster_whisper import WhisperModel

logger = logging.getLogger(__name__)


class TranscriptionService:

    def __init__(self, model_size="medium", language=None):
        self.language = language

        logger.info("Loading Whisper model: %s", model_size)

        self.model = WhisperModel(
            model_size,
            device="cpu",
            compute_type="int8"
        )

        logger.info("Whisper model ready")

    def transcribe(self, audio_path, language=None):

        audio_path = Path(audio_path)

        if not audio_path.is_file():
            raise FileNotFoundError(
                f"Audio not found: {audio_path}"
            )

        selected_language = language or self.language

        try:
            segments, info = self.model.transcribe(
                str(audio_path),
                language=selected_language,
                task="transcribe",
                beam_size=5,
                vad_filter=True,
                word_timestamps=True,
                condition_on_previous_text=False
            )

            results = []
            all_words = []

            for segment in segments:

                text = " ".join(segment.text.split())

                if not text:
                    continue

                words = []

                if segment.words:
                    for word in segment.words:

                        word_text = word.word.strip()

                        if not word_text:
                            continue

                        if word.start is None or word.end is None:
                            continue

                        if word.end <= word.start:
                            continue

                        item = {
                            "start": round(float(word.start), 3),
                            "end": round(float(word.end), 3),
                            "word": word_text,
                            "probability": round(
                                float(word.probability), 3
                            ) if word.probability is not None else None
                        }

                        words.append(item)
                        all_words.append(item)

                results.append({
                    "start": round(segment.start, 3),
                    "end": round(segment.end, 3),
                    "text": text,
                    "words": words
                })

            return {
                "language": info.language,
                "segments": results,
                "words": all_words,
                "total_words": len(all_words)
            }

        except Exception as exc:
            logger.exception("Transcription failed")
            raise RuntimeError(
                f"Transcription failed: {exc}"
            ) from exc
