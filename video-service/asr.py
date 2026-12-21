"""Word-level speech recognition (exact time of every word), run on the worker itself.

Uses faster-whisper with ivrit.ai's Hebrew-tuned Whisper large-v3-turbo model: much more accurate Hebrew than a
general model, and word timestamps to ~0.05 s, so subtitles light up exactly on the word and cuts never clip one.
If the library or model isn't available, words() returns None and the editor falls back to Gemini's timings.

    ws = asr.words("talk.mp4", log=print)   # [{"start": 1.30, "end": 1.62, "word": "בגינה"}, ...] or None
    segs = asr.segments(ws)                 # subtitle-sized groups: [{"start", "end", "text", "words"}]
"""
import os, subprocess
import numpy as np

MODEL = os.environ.get("ASR_MODEL", "ivrit-ai/whisper-large-v3-turbo-ct2")
_M = None


def _model(log):
    global _M
    if _M is None:
        try:
            from faster_whisper import WhisperModel
            _M = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
        except Exception as e:
            log(f"asr unavailable ({e}); using the AI's timings")
            _M = False
    return _M


def words(path, log=print, language=None):
    m = _model(log)
    if not m:
        return None
    a = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                       capture_output=True).stdout
    audio = np.frombuffer(a, np.float32)
    if len(audio) < 16000 * 0.5:
        return []
    try:
        segs, info = m.transcribe(audio, language=language, word_timestamps=True, vad_filter=True,
                                  vad_parameters={"min_silence_duration_ms": 400}, beam_size=5,
                                  condition_on_previous_text=False)
        out = [{"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word.strip()}
               for s in segs for w in (s.words or []) if w.word.strip()]
    except Exception as e:
        log(f"asr failed ({e}); using the AI's timings")
        return None
    log(f"asr {os.path.basename(path)}: {len(out)} words ({getattr(info, 'language', '?')})")
    return out


def segments(ws, max_words=7, gap=0.35):
    """Group words into subtitle segments that break on pauses, punctuation or length."""
    segs, cur = [], []
    for i, w in enumerate(ws):
        cur.append(w)
        nxt = ws[i + 1]["start"] if i + 1 < len(ws) else 1e9
        if len(cur) >= max_words or nxt - w["end"] > gap or w["word"][-1:] in ".,?!:;":
            segs.append(cur); cur = []
    if cur: segs.append(cur)
    return [{"start": s[0]["start"], "end": s[-1]["end"], "text": " ".join(w["word"] for w in s),
             "words": s} for s in segs]
