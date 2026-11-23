
"""Source-language transcription with word-level timestamps."""

import logging
import unicodedata
from pathlib import Path
from faster_whisper import WhisperModel

logger = logging.getLogger(__name__)

_SCRIPT_HINTS = {
    "hi": ("DEVANAGARI", "यह हिन्दी भाषा का संवाद है। इसे देवनागरी लिपि में लिखें।"),
    "mr": ("DEVANAGARI", "हा मराठी संवाद देवनागरी लिपीत लिहा."),
    "gu": ("GUJARATI", "આ ગુજરાતી સંવાદ ગુજરાતી લિપિમાં લખો."),
    "pa": ("GURMUKHI", "ਪੰਜਾਬੀ ਗੱਲਬਾਤ ਗੁਰਮੁਖੀ ਲਿਪੀ ਵਿੱਚ ਲਿਖੋ।"),
    "ur": ("ARABIC", "اردو گفتگو کو اردو رسم الخط میں لکھیں۔"),
    "ta": ("TAMIL", "தமிழ் உரையாடலைத் தமிழ் எழுத்தில் எழுதவும்."),
    "te": ("TELUGU", "తెలుగు సంభాషణను తెలుగు లిపిలో రాయండి."),
    "bn": ("BENGALI", "বাংলা কথোপকথন বাংলা লিপিতে লিখুন।"),
}


def _script_match(segments, script):
    letters = [character for segment in segments for character in segment.text if character.isalpha()]
    matching = sum(unicodedata.name(character, "").startswith(script + " ") for character in letters)
    return matching, len(letters)


class TranscriptionService:

    def __init__(self, model_size="medium", language=None):
        self.language = language
        self.model_size = model_size
        self.script_model = None

        logger.info("Loading Whisper model: %s", model_size)

        self.model = WhisperModel(
            model_size,
            device="cpu",
            compute_type="int8",
            cpu_threads=4,
            num_workers=2,
        )

        logger.info("Whisper model ready")

    def _script_model(self):
        if self.model_size not in {"tiny", "base"}:
            return self.model
        if self.script_model is None:
            try:
                self.script_model = WhisperModel("small", device="cpu", compute_type="int8", local_files_only=True)
            except Exception:
                logger.warning("Cached Whisper Small unavailable for script correction", exc_info=True)
                self.script_model = self.model
        return self.script_model

    def transcribe(self, audio_path, language=None):

        audio_path = Path(audio_path)

        if not audio_path.is_file():
            raise FileNotFoundError(
                f"Audio not found: {audio_path}"
            )

        selected_language = language or self.language

        try:
            def decode(model, language_code, prompt=None):
                segments, info = model.transcribe(
                    str(audio_path),
                    language=language_code,
                    initial_prompt=prompt,
                    task="transcribe",
                    beam_size=1,
                    best_of=1,
                    vad_filter=True,
                    vad_parameters=dict(min_silence_duration_ms=400),
                    word_timestamps=True,
                    condition_on_previous_text=False,
                )
                return list(segments), info

            chosen_hint = _SCRIPT_HINTS.get(selected_language)
            segments, info = decode(self.model, selected_language, chosen_hint[1] if chosen_hint else None)
            detected_hint = _SCRIPT_HINTS.get(info.language)
            if detected_hint:
                script, prompt = detected_hint
                matching, total = _script_match(segments, script)
                if total and matching * 2 < total:
                    try:
                        corrected, corrected_info = decode(self._script_model(), info.language, prompt)
                        corrected_matches, corrected_total = _script_match(corrected, script)
                        if corrected_matches * 2 > corrected_total and corrected_matches * 3 >= total:
                            segments, info = corrected, corrected_info
                            logger.info("Corrected caption script for %s", info.language)
                    except Exception:
                        logger.warning("Could not retry transcription in the expected script", exc_info=True)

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
