
"""Source-language transcription with word-level timestamps."""

import ctypes
import logging
import os
import re
import unicodedata
from pathlib import Path

# --- PyAV Compatibility Monkey-Patch ---
# Some PyAV versions do not accept the `metadata_errors` keyword argument
# passed by newer versions of faster-whisper.audio.decode_audio.
try:
    import av
    _orig_av_open = av.open
    def _safe_av_open(*args, **kwargs):
        try:
            return _orig_av_open(*args, **kwargs)
        except TypeError as err:
            if "metadata_errors" in str(err) and "metadata_errors" in kwargs:
                kwargs.pop("metadata_errors", None)
                return _orig_av_open(*args, **kwargs)
            raise
    av.open = _safe_av_open
except Exception:
    pass

try:
    import faster_whisper.audio as _fw_audio
    _orig_decode_audio = _fw_audio.decode_audio
    def _patched_decode_audio(input_file, sampling_rate=16000):
        try:
            return _orig_decode_audio(input_file, sampling_rate=sampling_rate)
        except TypeError as err:
            if "metadata_errors" in str(err):
                import av
                import numpy as np
                with av.open(input_file, mode="r") as container:
                    audio_stream = next((s for s in container.streams if s.type == "audio"), None)
                    if audio_stream is None:
                        return np.array([], dtype=np.float32)
                    resampler = av.AudioResampler(format="s16", layout="mono", rate=sampling_rate)
                    frames = []
                    for frame in container.decode(audio_stream):
                        resampled = resampler.resample(frame)
                        frames.append(resampled.to_ndarray())
                    if not frames:
                        return np.array([], dtype=np.float32)
                    raw_audio = np.concatenate(frames, axis=1).flatten()
                    return (raw_audio.astype(np.float32) / 32768.0)
            raise
    _fw_audio.decode_audio = _patched_decode_audio
except Exception:
    pass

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

# Urdu / Perso-Arabic to Hindi Devanagari character phonetics
_URDU_TO_DEVA = {
    'بھ': 'भ', 'پھ': 'फ', 'تھ': 'थ', 'ٹھ': 'ठ', 'جھ': 'झ', 'چھ': 'छ',
    'دھ': 'ध', 'ڈھ': 'ढ', 'کھ': 'ख', 'گھ': 'घ', 'ڑھ': 'ढ़',
    'آ': 'आ', 'ا': 'ा', 'ب': 'ब', 'پ': 'प', 'ت': 'त', 'ٹ': 'ट', 'ث': 'स',
    'ج': 'ज', 'چ': 'च', 'ح': 'ह', 'خ': 'ख़', 'د': 'द', 'ڈ': 'ड', 'ذ': 'ज़',
    'ر': 'र', 'ڑ': 'ड़', 'ز': 'ज़', 'ژ': 'ज़', 'س': 'स', 'श': 'श', 'ص': 'स',
    'ض': 'ज़', 'ط': 'त', 'ظ': 'ज़', 'ع': '', 'غ': 'ग़', 'ف': 'फ़', 'ق': 'क़',
    'ک': 'क', 'گ': 'ग', 'ل': 'ल', 'م': 'म', 'ن': 'न', 'ں': 'ं',
    'و': 'ो', 'ہ': 'ह', 'ھ': 'ह', 'ء': '', 'ی': 'ी', 'ے': 'े',
    'ۓ': 'ए', 'ئ': 'ई', 'ۂ': 'ह', 'أ': 'अ', 'إ': 'इ', 'ة': 'त',
    '۰': '0', '۱': '1', '۲': '2', '۳': '3', '۴': '4', '۵': '5', '۶': '6', '۷': '7', '۸': '8', '۹': '9',
    '،': ',', '؟': '?', '؛': ';'
}

# High-frequency dictionary for conversational Hindustani
_URDU_WORD_MAP = {
    'سالو': 'सालों', 'سالوں': 'सालों', 'پہلے': 'पहले', 'ہم': 'हम', 'ہمیں': 'हमें', 'ہمارا': 'हमारा', 'ہماری': 'हमारी', 'ہمارے': 'हमारे',
    'نے': 'ने', 'وہ': 'वो', 'کیا': 'किया', 'جو': 'जो', 'ضروری': 'ज़रूरी', 'ضری': 'ज़रूरी', 'ضرور': 'ज़रूर',
    'تھا': 'था', 'تھی': 'थी', 'تھے': 'थे', 'اپنی': 'अपनी', 'اپنے': 'अपने', 'اپنا': 'अपना', 'அپنی': 'अपनी',
    'دنیا': 'दुनिया', 'تنیا': 'दुनिया', 'تنیاء': 'दुनिया', 'کے': 'के', 'بارے': 'बारे', 'میں': 'में',
    'سوچا': 'सोचा', 'سوچھا': 'सोचा', 'پر': 'पर', 'براہ': 'पर हमें', 'پتا': 'पता', 'نہیں': 'नहीं',
    'زندگی': 'ज़िंदगी', 'چن': 'चुन', 'چھو': 'जो', 'چھون': 'चुन', 'رہے': 'रहे', 'رہا': 'रहा', 'رہی': 'रही', 'ہیں': 'हैं', 'ہے': 'है', 'ہوں': 'हूँ',
    'اس': 'इस', 'کا': 'का', 'کی': 'की', 'یہ': 'यह', 'انجام': 'अंजाम', 'ہوگا': 'होगा', 'ہوگی': 'होगी', 'ہوںگے': 'होंगे',
    'تم': 'तुम', 'تمہیں': 'तुम्हें', 'تمہارا': 'तुम्हारा', 'آپ': 'आप', 'کون': 'कौन', 'ہو': 'हो', 'جب': 'जब', 'تک': 'तक',
    'کیوں': 'क्यों', 'کیسے': 'कैसे', 'بات': 'बात', 'اور': 'और', 'تو': 'तो', 'کہ': 'कि', 'اگر': 'अगर', 'مगर': 'मगर',
    'اب': 'अब', 'تب': 'तब', 'سب': 'सब', 'کچھ': 'कुछ', 'کوئی': 'कोई', 'کہاں': 'कहाँ', 'یہاں': 'यहाँ', 'وہاں': 'वहाँ',
    'صحیح': 'सही', 'صحیتا': 'सही था', 'غلط': 'गलत', 'جھوٹ': 'झूठ', 'سच': 'सच', 'بولنا': 'बोलना', 'چور': 'चोर',
    'لگتا': 'लगता', 'دیکھ': 'देख', 'دیکھو': 'देखो', 'سنو': 'सुनो', 'کرو': 'करो', 'کرना': 'करना', 'ہونا': 'होना',
    'وقت': 'वक़्त', 'جانتا': 'जानता', 'جانتے': 'जानते', 'بعد': 'बाद', 'پھر': 'फिर', 'اسے': 'उसे', 'انھیں': 'उन्हें',
    'بلکل': 'बिल्कुल', 'صحی': 'सही', 'فیصلہ': 'फ़ैसला', 'فیسرہ': 'फ़ैसला', 'لیا': 'लिया', 'دینا': 'देना', 'دیا': 'दिया'
}


def _clean_arabic_to_devanagari_word(w: str) -> str:
    if not w or not any('\u0600' <= ch <= '\u06ff' for ch in w):
        return w

    leading = re.match(r'^[^\w\u0600-\u06ff]+', w)
    lead_s = leading.group(0) if leading else ""
    trailing = re.search(r'[^\w\u0600-\u06ff]+$', w)
    trail_s = trailing.group(0) if trailing else ""

    core = w[len(lead_s):len(w)-len(trail_s)] if (lead_s or trail_s) else w

    if core in _URDU_WORD_MAP:
        return lead_s + _URDU_WORD_MAP[core] + trail_s

    res = core
    for k in sorted(_URDU_TO_DEVA.keys(), key=len, reverse=True):
        res = res.replace(k, _URDU_TO_DEVA[k])

    if res.startswith('ा'):
        res = 'आ' + res[1:]
    elif res.startswith('ो'):
        res = 'ओ' + res[1:]
    elif res.startswith('े'):
        res = 'ए' + res[1:]
    elif res.startswith('ी'):
        res = 'ई' + res[1:]

    return lead_s + res + trail_s


def _convert_perso_arabic_to_devanagari(text: str) -> str:
    if not text or not any('\u0600' <= ch <= '\u06ff' for ch in text):
        return text
    words = text.split()
    return " ".join(_clean_arabic_to_devanagari_word(w) for w in words)


def _script_match(segments, script):
    letters = [character for segment in segments for character in segment.text if character.isalpha()]
    matching = sum(unicodedata.name(character, "").startswith(script + " ") for character in letters)
    return matching, len(letters)


def _register_nvidia_dll_dirs() -> None:
    """Expose pip-installed nvidia/*/bin DLL folders on Windows PATH and DLL search paths."""
    if os.name != "nt":
        return
    try:
        import sysconfig
        purelib = Path(sysconfig.get_paths().get("purelib", ""))
        nvidia_root = purelib / "nvidia"
        if not nvidia_root.is_dir():
            return
        for sub in ("cublas", "cudnn", "cuda_runtime"):
            bin_dir = nvidia_root / sub / "bin"
            if bin_dir.is_dir():
                bin_str = str(bin_dir)
                if bin_str not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = bin_str + os.pathsep + os.environ.get("PATH", "")
                if hasattr(os, "add_dll_directory"):
                    try:
                        os.add_dll_directory(bin_str)
                    except OSError:
                        pass
    except Exception:
        pass


def _detect_whisper_backend() -> tuple[str, str]:
    """Choose CUDA (when cuBLAS is loadable) or multi-threaded int8 CPU for faster-whisper."""
    requested = (os.environ.get("WHISPER_DEVICE") or "auto").strip().lower()
    if requested in ("auto", "cuda"):
        try:
            _register_nvidia_dll_dirs()
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                cublas_lib = "cublas64_12.dll" if os.name == "nt" else "libcublas.so.12"
                ctypes.CDLL(cublas_lib)
                compute = (os.environ.get("WHISPER_COMPUTE_TYPE") or "float16").strip()
                return "cuda", compute
        except Exception as exc:
            if requested == "cuda":
                logger.warning("Requested CUDA Whisper unavailable (%s); falling back to CPU", exc)
            else:
                logger.info("Whisper CUDA skipped (%s); using CPU int8", exc)
    compute = (os.environ.get("WHISPER_COMPUTE_TYPE") or "int8").strip()
    if compute in ("float16", "int8_float16"):
        compute = "int8"
    return "cpu", compute


class TranscriptionService:

    def __init__(self, model_size="base", language=None):
        self.language = language
        self.model_size = model_size
        self.script_model = None
        self._cpu_fallback_model = None

        self.device, self.compute_type = _detect_whisper_backend()
        cpu_threads = int(os.environ.get("WHISPER_THREADS", min(16, max(4, os.cpu_count() or 8))))
        num_workers = int(os.environ.get("WHISPER_WORKERS", 2 if self.device == "cpu" else 1))
        self.cpu_threads = cpu_threads

        logger.info(
            "Loading Whisper model: %s (device=%s, compute=%s, threads=%d)",
            model_size, self.device, self.compute_type, cpu_threads,
        )

        self.model = WhisperModel(
            model_size,
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=cpu_threads if self.device == "cpu" else 4,
            num_workers=max(1, num_workers),
        )

        logger.info("Whisper model ready (%s, %s, %s)", self.device, self.compute_type, model_size)

    def _get_cpu_fallback(self) -> WhisperModel:
        if self._cpu_fallback_model is None:
            self._cpu_fallback_model = WhisperModel(
                self.model_size,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.cpu_threads,
                num_workers=2,
            )
        return self._cpu_fallback_model

    def _script_model(self):
        return self.model

    def transcribe(self, audio_path, language=None):

        audio_path = Path(audio_path)

        if not audio_path.is_file():
            raise FileNotFoundError(
                f"Audio not found: {audio_path}"
            )

        selected_language = language or self.language
        if selected_language in ("auto", "none", ""):
            selected_language = None

        try:
            def decode(model, language_code, prompt=None, use_vad=True):
                segments, info = model.transcribe(
                    str(audio_path),
                    language=language_code,
                    initial_prompt=prompt,
                    task="transcribe",
                    beam_size=1,
                    best_of=1,
                    vad_filter=use_vad,
                    vad_parameters=dict(min_silence_duration_ms=400) if use_vad else None,
                    word_timestamps=True,
                    condition_on_previous_text=False,
                )
                return list(segments), info

            chosen_hint = _SCRIPT_HINTS.get(selected_language)
            prompt = chosen_hint[1] if chosen_hint else None
            try:
                segments, info = decode(self.model, selected_language, prompt, use_vad=True)
                if not any((s.text or "").strip() for s in segments):
                    segments, info = decode(self.model, selected_language, prompt, use_vad=False)
            except RuntimeError as rt_err:
                err_low = str(rt_err).lower()
                if self.device == "cuda" and any(k in err_low for k in ("cublas", "cudnn", "cuda")):
                    logger.warning("CUDA Whisper runtime error (%s); switching to CPU int8", rt_err)
                    self.device = "cpu"
                    self.compute_type = "int8"
                    self.model = self._get_cpu_fallback()
                    segments, info = decode(self.model, selected_language, prompt, use_vad=True)
                    if not any((s.text or "").strip() for s in segments):
                        segments, info = decode(self.model, selected_language, prompt, use_vad=False)
                else:
                    raise

            results = []
            all_words = []
            should_convert_urdu = (selected_language != "ur")

            for segment in segments:
                raw_text = " ".join(segment.text.split())
                if not raw_text:
                    continue

                text = _convert_perso_arabic_to_devanagari(raw_text) if should_convert_urdu else raw_text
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

                        converted_w = _clean_arabic_to_devanagari_word(word_text) if should_convert_urdu else word_text

                        item = {
                            "start": round(float(word.start), 3),
                            "end": round(float(word.end), 3),
                            "word": converted_w,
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

            final_lang = "hi" if (info.language == "ur" and selected_language != "ur") else info.language

            return {
                "language": final_lang,
                "segments": results,
                "words": all_words,
                "total_words": len(all_words)
            }

        except Exception as exc:
            logger.exception("Transcription failed")
            raise RuntimeError(
                f"Transcription failed: {exc}"
            ) from exc
