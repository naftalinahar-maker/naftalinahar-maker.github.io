"""Where people speak and where they pause, measured from the sound itself.

The AI's timestamps are only roughly right (often 0.2-0.5 s off), so cutting exactly where it says
chops the first or last syllable or leaves dead air. This module listens to the audio and:
  - snaps every cut to the nearest real pause (never in the middle of a word),
  - removes long pauses inside a kept range (tight, jump-cut pacing like a human editor).

    sil = speech.silences(path)               # [(start, end), ...] in seconds
    s, e = speech.snap(sil, s, e)             # cut points moved into pauses
    parts = speech.tighten(sil, s, e, 0.45)   # [(s1, e1), (s2, e2), ...] without the long pauses
"""
import subprocess
import numpy as np

RATE = 16000
HOP = 0.02            # 20 ms frames
LEAD = 0.10           # keep this much air before the first word of a piece
TAIL = 0.16           # ...and after the last word
_CACHE = {}


def _levels(path):
    """Loudness (dB) of every 20 ms frame of the file's audio."""
    if path in _CACHE:
        return _CACHE[path]
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(RATE),
                        "-af", "highpass=f=90,lowpass=f=6000", "-f", "s16le", "-"], capture_output=True)
    a = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n = int(RATE * HOP)
    if len(a) < n:
        _CACHE[path] = np.zeros(0); return _CACHE[path]
    a = a[: len(a) // n * n].reshape(-1, n)
    db = 10 * np.log10(np.mean(a * a, axis=1) + 1e-10)
    _CACHE[path] = db
    return db


def silences(path, min_len=0.22):
    """Pauses in the speech. The threshold adapts to the recording (quiet room, wind, music...)."""
    db = _levels(path)
    if len(db) < 10:
        return []
    floor, loud = np.percentile(db, 8), np.percentile(db, 92)
    if loud - floor < 10:      # no clear speech/pause contrast (music, constant noise): don't touch it
        return []
    thr = max(floor + 6, loud - 26, floor + (loud - floor) * 0.3)
    quiet = db < thr
    # smooth single-frame blips (a click inside a pause, a short dip inside a word)
    k = np.convolve(quiet.astype(float), np.ones(3) / 3, mode="same") > 0.5
    out, i, n = [], 0, len(k)
    while i < n:
        if k[i]:
            j = i
            while j < n and k[j]: j += 1
            s, e = i * HOP, j * HOP
            if e - s >= min_len or i == 0 or j == n:
                out.append((round(s, 3), round(e, 3)))
            i = j
        else:
            i += 1
    return out


def _inside(sil, t):
    for s, e in sil:
        if s <= t <= e: return (s, e)
    return None


def snap(sil, s, e, back=0.6, fwd=0.8):
    """Move a [s, e] range so it starts just before speech and ends just after it."""
    if not sil:
        return s, e
    p = _inside(sil, s)
    if p:                                   # starts in a pause: trim the dead air, keep a breath
        s = max(s, p[1] - LEAD)
    else:                                   # starts inside a word: go back to the pause before it
        before = [x for x in sil if x[1] <= s and s - x[1] <= back]
        if before: s = max(before[-1][0], before[-1][1] - LEAD)
    p = _inside(sil, e)
    if p:                                   # ends in a pause: don't drag on
        e = min(e, p[0] + TAIL)
    else:                                   # ends inside a word: let the word finish
        after = [x for x in sil if x[0] >= e and x[0] - e <= fwd]
        if after: e = min(after[0][1], after[0][0] + TAIL)
    return round(s, 3), round(max(e, s + 0.3), 3)


def tighten(sil, s, e, max_pause=0.45, min_piece=0.35):
    """Split [s, e] at every pause longer than max_pause, keeping a little air around the words."""
    parts, cur = [], s
    for a, b in sil:
        if b <= s or a >= e or b - a < max_pause:
            continue
        a2, b2 = max(a, s), min(b, e)
        if b2 - a2 < max_pause:
            continue
        cut_end, nxt = a2 + TAIL, b2 - LEAD
        if cut_end - cur >= min_piece:
            parts.append((round(cur, 3), round(cut_end, 3)))
            cur = nxt
        elif not parts:                      # a pause right at the start: just skip it
            cur = nxt
    if e - cur >= min_piece:
        parts.append((round(cur, 3), round(e, 3)))
    elif parts:
        parts[-1] = (parts[-1][0], round(e, 3))
    return parts or [(s, e)]
