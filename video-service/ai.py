"""The 'AI editor': Gemini (free tier) listens to / watches the materials, reads the
customer's request and writes an edit recipe for edit.py.

    import ai
    recipe = ai.make_recipe(order, media_dir, log=print)

order = {"request": "...", "formats": ["reels"], "quality": "hd"|"4k", "name": "..."}
media_dir holds the customer's files. A file whose name starts with "logo__" is the logo,
"music__" is a music track. Everything else is material to edit.
Needs env GEMINI_API_KEY. Optional GEMINI_MODEL.
"""
import json, os, re, subprocess, time
import edit, speech, asr, music as music_lib

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".3gp", ".mts"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
MODELS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-3.5-flash", "gemini-2.5-flash"] if m]
EFFECT_NAMES = sorted(k for k in edit.EFFECTS)
LOOK_NAMES = sorted(edit.LOOKS)


def _client():
    from google import genai
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def _gen(cl, contents, schema, log, low_res=False):
    from google.genai import types
    cfg = dict(response_mime_type="application/json", response_json_schema=schema, max_output_tokens=65536)
    if low_res:
        cfg["media_resolution"] = types.MediaResolution.MEDIA_RESOLUTION_LOW
    last = None
    for model in MODELS:
        for attempt in range(4):
            try:
                resp = cl.models.generate_content(model=model, contents=contents,
                                                  config=types.GenerateContentConfig(**cfg))
                return json.loads(resp.text)
            except Exception as e:  # rate limit / overload / bad json -> wait and retry, then next model
                last = e
                msg = str(e)
                log(f"gemini {model} attempt {attempt + 1}: {msg[:160]}")
                if "404" in msg or "not found" in msg.lower(): break
                time.sleep(20 * (attempt + 1))
    raise RuntimeError(f"Gemini failed: {last}")


def _upload(cl, path):
    f = cl.files.upload(file=path)
    for _ in range(120):
        if getattr(f.state, "name", str(f.state)) != "PROCESSING": break
        time.sleep(5); f = cl.files.get(name=f.name)
    return f


def _sh(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


# ------------------------------------------------------------------ transcription
SEG_SCHEMA = {"type": "object", "properties": {
    "language": {"type": "string"},
    "segments": {"type": "array", "items": {"type": "object", "properties": {
        "start": {"type": "number"}, "end": {"type": "number"}, "text": {"type": "string"},
        "filler": {"type": "boolean", "description": "true for ums, false starts, repeated takes, coughs"},
        "emphasis": {"type": "string", "description": "the ONE most important word of this segment, copied exactly as written in text (the word a professional editor would pop on screen), or empty"}},
        "required": ["start", "end", "text", "filler", "emphasis"]}}},
    "required": ["language", "segments"]}


MARK_SCHEMA = {"type": "object", "properties": {"marks": {"type": "array", "items": {"type": "object", "properties": {
    "i": {"type": "integer"}, "filler": {"type": "boolean"}, "emphasis": {"type": "string"}},
    "required": ["i", "filler", "emphasis"]}}}, "required": ["marks"]}


def _guess_emphasis(text, n):
    """Fallback key word: the longest real word, in two of every three segments."""
    if n % 3 == 2: return ""
    ws = [w.strip(".,!?:;\"'") for w in text.split()]
    ws = [w for w in ws if len(w) >= 4]
    return max(ws, key=len) if ws else ""


def transcribe(cl, path, dur, tmp, log):
    """Exact word timings from the local speech model; the AI only marks filler and key words.
    Falls back to the AI's own transcription when the local model isn't there."""
    ws = asr.words(path, log)
    if ws is not None:
        segs = asr.segments(ws)
        if not segs: return []
        listing = "\n".join(f"{i}: {sg['text']}" for i, sg in enumerate(segs))
        prompt = ("These are the subtitle segments of a recording (index: text). For each segment give filler=true "
                  "if an editor would cut it (ums, false starts, a sentence that is repeated right after - keep the "
                  "LAST, better take - off-topic chatter), and emphasis = the ONE strongest word of the segment "
                  "copied exactly as written (a key noun/verb/emotion, never a small word like של/את/זה), or empty "
                  "in about a third of the segments so it stays special.\n\n" + listing)
        marks = {}
        try:
            marks = {m["i"]: m for m in _gen(cl, [prompt], MARK_SCHEMA, log).get("marks", [])}
        except Exception as e:
            log(f"marking failed ({e}); guessing key words")
        for i, sg in enumerate(segs):
            m = marks.get(i, {})
            sg["filler"] = bool(m.get("filler", False))
            em = m.get("emphasis", "") if i in marks else _guess_emphasis(sg["text"], i)
            sg["emphasis"] = em if em and em in sg["text"] else ""
        log(f"transcribed {os.path.basename(path)}: {len(segs)} segments, word-exact")
        return segs
    mp3 = os.path.join(tmp, os.path.basename(path) + ".mp3")
    _sh(["ffmpeg", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", mp3])
    f = _upload(cl, mp3)
    prompt = (f"Transcribe all speech in this {dur:.0f}-second recording exactly as spoken, in the original language "
              "(usually Hebrew; keep Hebrew spelling, add natural punctuation). Split into subtitle segments of at "
              "most 8 words / 3.5 seconds that follow the speech rhythm. Times are seconds from the start of the "
              "file and must be accurate to 0.1 s. Mark filler=true for ums, false starts, repeated takes and "
              "similar parts that an editor would cut. emphasis: the single strongest word of the segment (a key "
              "noun/verb/emotion: e.g. 'אמונה', 'שמחה', 'מציאות'), never a small word like 'של', 'את', 'זה'; "
              "leave it empty in about a third of the segments so it stays special. No speech -> empty list.")
    res = _gen(cl, [f, prompt], SEG_SCHEMA, log)
    segs = [s for s in res.get("segments", []) if s.get("text", "").strip() and s["end"] > s["start"]]
    log(f"transcribed {os.path.basename(path)}: {len(segs)} segments")
    return segs


# ------------------------------------------------------------------ planning
def _plan_schema(files, music):
    return {"type": "object", "properties": {
        "summary_he": {"type": "string", "description": "2-3 short sentences for the customer, in the language of the customer's request (Hebrew by default): what you did"},
        "title": {"type": ["object", "null"], "properties": {"text": {"type": "string"}, "seconds": {"type": "number"}},
                  "required": ["text", "seconds"]},
        "clips": {"type": "array", "items": {"type": "object", "properties": {
            "file": {"type": "string", "enum": files},
            "start": {"type": "number"}, "end": {"type": "number"},
            "speed": {"type": "number"},
            "effects": {"type": "array", "items": {"type": "string", "enum": EFFECT_NAMES}},
            "transition": {"type": "string", "enum": edit.TRANSITIONS + ["cut"]},
            "tighten": {"type": "boolean", "description": "true = remove the pauses inside this range (a person talking); false = keep its natural timing (a demonstration, exercise, cooking step, ceremony, music, scenery)"}},
            "required": ["file", "start", "end", "speed", "effects", "transition", "tighten"]}},
        "look": {"type": "string", "enum": LOOK_NAMES + ["none"]},
        "subtitles": {"type": "boolean"},
        "subtitle_style": {"type": "string", "enum": ["words", "box", "outline", "reels"]},
        "texts": {"type": "array", "items": {"type": "object", "properties": {
            "clip": {"type": "integer"}, "at": {"type": "number"}, "seconds": {"type": "number"},
            "text": {"type": "string"}, "position": {"type": "string", "enum": ["top", "center", "bottom"]},
            "anim": {"type": "string", "enum": list(edit.ANIM)}, "color": {"type": "string"}},
            "required": ["clip", "at", "seconds", "text", "position", "anim", "color"]}},
        "lower_thirds": {"type": "array", "items": {"type": "object", "properties": {
            "clip": {"type": "integer"}, "at": {"type": "number"}, "seconds": {"type": "number"},
            "text": {"type": "string"}, "subtext": {"type": "string"}},
            "required": ["clip", "at", "seconds", "text", "subtext"]}},
        "music": {"type": ["object", "null"], "properties": {
            "file": {"type": "string", "enum": music or ["none"]}, "volume": {"type": "number"}},
            "required": ["file", "volume"]},
        "stock_music": {"type": "object", "description": "music from the free online library, used when 'music' is null", "properties": {
            "want": {"type": "boolean"},
            "query": {"type": "string", "description": "2-4 English words: mood + instrument/genre, e.g. 'calm piano ambient', 'uplifting acoustic guitar', 'emotional cinematic strings', 'happy ukulele'"},
            "volume": {"type": "number"}},
            "required": ["want", "query", "volume"]},
        "voiceover": {"type": "object", "description": "a narrator speaking over the footage", "properties": {
            "want": {"type": "boolean"},
            "voice": {"type": "string", "enum": ["female", "male"]},
            "language": {"type": "string", "description": "2-letter code of the narration language (he, en, fr, es, de, it, pt)"},
            "lines": {"type": "array", "items": {"type": "object", "properties": {
                "clip": {"type": "integer", "description": "index into your clips list: the line starts with this clip"},
                "text": {"type": "string"},
                "emphasis": {"type": "string", "description": "the one key word of the line, copied exactly, or empty"}},
                "required": ["clip", "text", "emphasis"]}}},
            "required": ["want", "voice", "language", "lines"]},
        "progress_bar": {"type": "boolean"},
        "outro": {"type": ["object", "null"], "properties": {"text": {"type": "string"}, "subtext": {"type": "string"}},
                  "required": ["text", "subtext"]},
        "thumbnail": {"type": "object", "properties": {
            "clip": {"type": "integer"}, "at": {"type": "number"}, "text": {"type": "string"}, "subtext": {"type": "string"}},
            "required": ["clip", "at", "text", "subtext"]}},
        "required": ["summary_he", "title", "clips", "look", "subtitles", "subtitle_style", "texts", "lower_thirds",
                     "music", "stock_music", "voiceover", "progress_bar", "outro", "thumbnail"]}


EDITOR_GUIDE = """You are the senior video editor of "Nachman Productions" (נחמן הפקות), an Israeli editing studio.
Plan the edit of the customer's materials so the result looks like a professional editor made it.

Rules:
- Do exactly what the customer asked. Their request wins over every default below.
- Every clip item is a [start,end] range (seconds) of one source file. Use several ranges of the same file to
  cut out dead air, long pauses, ums, false starts and repeated takes (segments marked filler=true). Never cut a
  sentence in the middle: start a range ~0.15 s before speech and end it ~0.3 s after.
- The engine snaps your cut points to the real pauses in the audio and, for ranges with tighten=true, removes
  the pauses inside them. So: choose WHAT to keep; don't split a range just to drop a short breath.
- Pace like a professional social-media editor: every second must earn its place. Drop repeated ideas, long
  introductions ("hi, so today I wanted to..."), thank-yous and goodbyes unless asked to keep them.
- Keep the story order of the speech unless the customer asks otherwise. Open with a strong hook: if the
  strongest sentence is in the middle, you MAY also place it first (1-2 sentences), then start the story.
- If the customer asked for a maximum length, respect it. Reels/TikTok: usually 15-90 s unless asked otherwise.
  A lesson, lecture or event: keep all the content (just clean it), up to 30 minutes.
- Images: use them as clips with start=0, end=<seconds to show, 2.5-5>, they get a slow Ken-Burns move.
- Transitions: between ranges of the SAME continuous talk ALWAYS use "cut" (a clean jump cut; the engine
  alternates wide/close framing so it looks intentional). Between different scenes or files use calm ones:
  fade, dissolve, smoothleft, smoothright, slideup, fadeblack. Flashy ones (circleopen, radial, zoomin,
  pixelize, wipes...) only if the customer wants a playful/energetic style. Most professional videos are
  80-90% plain cuts.
- Effects: use sparingly and with purpose (at most one effect on ~1 in 4 clips): zoom_in for one important
  sentence, flash on a reveal, slowmo for a beautiful moment, freeze_end before a title, bw/sepia for memories,
  stabilize for a clip that is visibly shaky (handheld walking, running) - not for steady shots. Never put
  shake, rgb_split, glow, grain or mirror on a talking person unless asked.
- look: one colour grade for the whole video. Every clip is already auto-corrected (exposure, white balance).
  "pro" (gentle contrast + vibrance) is the default; cinematic for events/weddings, warm for family/food,
  vivid for energetic social media.
- Subtitles: almost always true when there is speech (most viewers watch muted). "words" style (the studio's
  look: short white bursts, key words big in green) for vertical social videos, "box" for wide/YouTube,
  unless asked otherwise.
- texts: short on-screen titles (max ~6 words) for key points, in the customer's language. With "words"
  subtitles keep texts few (0-3) and at the top, so the screen doesn't get crowded. "at" is in SOURCE
  seconds of that clip's file. clip = index into your clips list.
- lower_thirds: name + role of a speaker when known from the request or the speech.
- title: for vertical social videos ALWAYS open with a hook title: 3-6 words that make people stay (a question
  or a promise taken from the content, e.g. "הסוד שאף אחד לא מספר"), 2-3 seconds. For events/lessons: the
  event or lesson name. outro: only if useful (e.g. call to action).
- voiceover: when the footage has no speech (scenery, b-roll, products, a place) and the customer asked for
  narration/speech/explanation - or the video would clearly be meaningless without it - set want=true and write
  the narration in the customer's language: short spoken sentences (6-14 words), about 2.3 words per second of
  the clip(s) they cover, a hook in the first line and a call to action or conclusion in the last. Leave ~0.5 s
  of air between lines. When there is real speech in the material, want=false (lines empty). The narration gets
  word-exact karaoke subtitles automatically; add texts for 2-4 key points on top.
- music: if the customer supplied music, use it. Otherwise, if the studio's library tracks fit, use one. Otherwise
  set music=null and stock_music.want=true with a mood query: the engine downloads a fitting track from a large
  free library by itself. Add music by default (calm/warm under talking, upbeat for energetic content) unless
  the customer asked for no music or it's a eulogy/very serious content (then stock_music.want=false). Volume 0.10-0.16 under speech, 0.35-0.6 for a video without speech. It
  ducks automatically under speech. The engine adds light sound effects (whoosh on transitions, pop on key
  words) and a quick zoom on each key word by itself.
- thumbnail: the most expressive frame (a face with emotion, a key moment) and a 2-4 word punchy title.
- All texts in Hebrew unless the material/request is in another language. Keep spelling correct.
"""


REVIEW_GUIDE = """
You are now the SENIOR editor reviewing the draft plan below, made by a junior editor for the request above.
Watch the materials again and fix the plan so the video feels like a top professional made it. Check:
1. Hook: do the first 3 seconds grab attention (strongest sentence/moment + hook title)? If not, fix it.
2. Story: is there a clear beginning, middle and a satisfying ending (a conclusion or call to action, not a
   sentence cut in the middle)? Ranges must start and end on whole sentences (see the transcripts).
3. Waste: remove repeated ideas, false starts, filler, weak or off-topic parts, long setup. Keep the length
   the customer asked for (reels: usually 30-60 s).
4. Visual variety: if there are several files (close-ups, b-roll, different angles), use them over long
   talking parts instead of one long shot.
5. Restraint: plain cuts inside a talk, few calm transitions, few effects, short on-screen texts.
6. Subtitles, title, thumbnail and texts in correct, natural language.
Return the complete FINAL plan in the same format (not a list of comments). Draft plan:
"""


def _map_time(r_clips, starts, i, at):
    c = r_clips[i]
    return starts[i] + max(0.0, (at - float(c.get("start", 0)))) / float(c.get("speed", 1) or 1)


def timeline_starts(r, durs):
    """Start time of each clip in the final video (same maths as edit.xfade_graph)."""
    trans = edit.pick_transitions(r, len(durs))
    td0 = float(r.get("transition_duration", 0.6))
    starts, off = [0.0], 0.0
    for i in range(1, len(durs)):
        t = trans[i - 1]
        td = 0.0 if t in edit.CUTS else min(td0, durs[i - 1] / 2.5, durs[i] / 2.5)
        off += durs[i - 1] - td
        starts.append(off)
    return starts


def make_recipe(order, media_dir, log=print, tmp=None):
    cl = _client()
    tmp = tmp or os.path.join(media_dir, ".ai"); os.makedirs(tmp, exist_ok=True)
    files = sorted(f for f in os.listdir(media_dir) if os.path.isfile(os.path.join(media_dir, f)) and not f.startswith("."))
    logo = next((f for f in files if f.startswith("logo__")), None)
    music = [f for f in files if f.startswith("music__") or os.path.splitext(f)[1].lower() in AUDIO_EXT]
    music += [os.path.join("_library", m) for m in order.get("music_library", [])]
    mats = [f for f in files if f not in music and f != logo and not f.startswith("brief__")
            and not f.lower().endswith((".txt", ".pdf", ".doc", ".docx"))]
    info, transcripts, total = [], {}, 0.0
    for f in mats:
        p = os.path.join(media_dir, f)
        ext = os.path.splitext(f)[1].lower()
        if ext in edit.IMG_EXT:
            from PIL import Image
            with Image.open(p) as im: w, h = im.size
            info.append({"file": f, "type": "image", "width": w, "height": h}); continue
        dur, has_audio, w, h = edit.probe(p)
        total += dur
        info.append({"file": f, "type": "video", "seconds": round(dur, 2), "width": w, "height": h, "has_audio": has_audio})
        if has_audio:
            transcripts[f] = transcribe(cl, p, dur, tmp, log)
    contents = []
    # let the model also SEE the videos when they are not too long (low-res proxies)
    if total <= 20 * 60:
        for it in info:
            if it["type"] != "video": continue
            px = os.path.join(tmp, it["file"] + ".proxy.mp4")
            _sh(["ffmpeg", "-y", "-i", os.path.join(media_dir, it["file"]), "-vf", "scale=-2:360,fps=2",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-an", px])
            contents += [f"Video file: {it['file']}", _upload(cl, px)]
    req = (f"{EDITOR_GUIDE}\n\nCUSTOMER REQUEST (verbatim):\n{order.get('request', '').strip() or '(none - use your judgement)'}\n\n"
           f"Output formats: {', '.join(order.get('formats', ['reels']))}\n"
           f"Materials: {json.dumps(info, ensure_ascii=False)}\n"
           f"Music files available: {json.dumps(music, ensure_ascii=False)}\n"
           f"Customer logo supplied: {'yes' if logo else 'no'}\n"
           f"Transcripts (seconds from start of each file): {json.dumps(transcripts, ensure_ascii=False)}\n")
    contents.append(req)
    names = [it["file"] for it in info]
    schema = _plan_schema(names, music)
    plan = _gen(cl, contents, schema, log, low_res=True)
    log("draft plan: " + plan.get("summary_he", ""))
    try:   # second pass: a senior editor reviews the draft and fixes it (the biggest quality jump for little cost)
        plan = _gen(cl, contents + [REVIEW_GUIDE + json.dumps(plan, ensure_ascii=False)], schema, log, low_res=True)
    except Exception as e:
        log(f"review pass failed, keeping the draft: {e}")
    log("plan: " + plan.get("summary_he", ""))
    return finish_recipe(plan_to_recipe(plan, order, info, transcripts, logo, media_dir), plan, order, media_dir, log)


def finish_recipe(r, plan, order, media_dir, log=print):
    """Steps after the plan is mapped to the timeline: stock music and narration."""
    sm = plan.get("stock_music") or {}
    if not r.get("music") and sm.get("want") and sm.get("query"):
        name, credit = music_lib.fetch(sm["query"], r.get("_seconds", 60), media_dir, log, seed=order.get("name"))
        if name:
            r["music"] = {"file": name, "volume": min(0.6, max(0.05, float(sm.get("volume", 0.14))))}
            if credit:
                r["credits"] = "Music: " + credit
                r["summary_he"] = (r.get("summary_he", "") + "\n\nקרדיט למוזיקה (חובה לפי הרישיון, אפשר להדביק בתיאור הסרטון): " + credit).strip()
    vo = plan.get("voiceover") or {}
    if vo.get("want") and vo.get("lines"):
        narrate(r, vo, media_dir, log)
    r.pop("_seconds", None); r.pop("_plan_starts", None)
    return r


def narrate(r, vo, media_dir, log):
    """Speak the plan's narration lines over the edit: one voice file, placed line by line on the timeline,
    with word-exact subtitles measured on the generated voice."""
    import generate
    lang = vo.get("language") if vo.get("language") in generate.VOICES_BY_LANG else "he"
    total, pstarts = r.get("_seconds", 60), r.get("_plan_starts", [])
    placed, t_free = [], 0.25
    for k, ln in enumerate(vo["lines"]):
        text = (ln.get("text") or "").strip()
        if not text: continue
        mp3 = os.path.join(media_dir, f".narr_{k:02d}.mp3")
        if not generate.speak(text, vo.get("voice", "female"), mp3, log, lang): continue
        d = edit.probe(mp3)[0]
        i = ln.get("clip", 0)
        at = pstarts[i] + 0.3 if 0 <= i < len(pstarts) and pstarts[i] is not None else t_free
        at = max(at, t_free)
        if at + d > total - 0.3: at = max(t_free, total - 0.3 - d)
        if at + d > total + 0.5: log(f"narration line {k} doesn't fit, skipped"); continue
        placed.append((mp3, at, d, text, ln.get("emphasis", ""))); t_free = at + d + 0.35
    if not placed:
        log("narration: no voice produced"); return
    ins, mix = [], []
    for j, (mp3, at, _, _, _) in enumerate(placed):
        ins += ["-i", mp3]; ms = int(at * 1000)
        mix.append(f"[{j}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={ms}|{ms}[v{j}]")
    fc = ";".join(mix) + ";" + "".join(f"[v{j}]" for j in range(len(placed))) + \
        f"amix=inputs={len(placed)}:normalize=0,apad,atrim=0:{total + 1:.3f}[o]"
    _sh(["ffmpeg", "-y", *ins, "-filter_complex", fc, "-map", "[o]", "-c:a", "pcm_s16le",
         os.path.join(media_dir, "voiceover.wav")])
    r["voiceover"] = {"file": "voiceover.wav", "volume": 1.0}
    for c in r["clips"]:                       # the footage's own sound goes into the background
        c["volume"] = min(float(c.get("volume", 1)), 0.2)
    subs = []
    for mp3, at, d, text, emph in placed:
        ws = asr.words(mp3, log, language=lang)
        item = {"start": round(at, 2), "end": round(at + d, 2), "text": text, "emphasis": emph if emph in text else ""}
        if ws:
            # keep the script's spelling; take the timing from the recognised words when the counts match
            tw = text.split()
            if len(tw) == len(ws):
                item["words"] = [{"start": round(at + w["start"], 2), "end": round(at + w["end"], 2), "word": t}
                                 for w, t in zip(ws, tw)]
            else:
                item["start"] = round(at + ws[0]["start"], 2); item["end"] = round(at + ws[-1]["end"], 2)
        subs.append(item)
    r["subtitles"] = subs
    if r.get("subtitle_style") not in ("words", "box", "outline", "reels"): r["subtitle_style"] = "words"
    log(f"narration: {len(placed)} lines")


ONCE = ("flash", "blur_in")                 # effects that belong at the start of a clip only
ZOOMS = ("zoom_in", "zoom_out", "punch_in")


def build_clips(plan, info, transcripts, media_dir, vertical):
    """Turn the plan's ranges into clips: cut points snapped to real pauses, long pauses removed from
    talking ranges, and jump cuts alternating wide/close. Returns (clips, pieces) where pieces[i] lists
    the clip indices made from plan clip i."""
    kinds = {it["file"]: it for it in info}
    sil = {}
    max_pause = 0.4 if vertical else 0.7
    clips, pieces = [], []
    for c in plan["clips"]:
        it = kinds.get(c["file"])
        pieces.append([])
        if not it: continue
        if it["type"] == "image":
            pieces[-1].append(len(clips))
            clips.append({"file": c["file"], "duration": max(1.5, min(8, float(c["end"]) - float(c["start"]) or 4)),
                          "effects": c.get("effects", []), "transition": c.get("transition"), "start": 0, "speed": 1})
            continue
        s = max(0.0, float(c["start"])); e = min(float(it["seconds"]), float(c["end"]))
        if e - s < 0.3: continue
        sp = min(2.0, max(0.5, float(c.get("speed", 1) or 1)))
        ranges = [(s, e)]
        if transcripts.get(c["file"]):     # speech: never cut inside a word, drop the dead air
            if c["file"] not in sil:
                sil[c["file"]] = speech.silences(os.path.join(media_dir, c["file"]))
            s, e = speech.snap(sil[c["file"]], s, e)
            e = min(e, float(it["seconds"]))
            ranges = speech.tighten(sil[c["file"]], s, e, max_pause) if c.get("tighten", True) else [(s, e)]
        eff = list(c.get("effects", []))
        zoom_at = max(range(len(ranges)), key=lambda k: ranges[k][1] - ranges[k][0])
        for k, (a, b) in enumerate(ranges):
            fx = [x for x in eff if (x not in ONCE or k == 0) and (x != "freeze_end" or k == len(ranges) - 1)
                  and (x not in ZOOMS or k == zoom_at)]
            pieces[-1].append(len(clips))
            clips.append({"file": c["file"], "start": round(a, 2), "end": round(b, 2), "speed": sp, "effects": fx,
                          "transition": c.get("transition") if k == len(ranges) - 1 else "cut"})
    # jump cuts inside the same shot: alternate wide / close framing, like a human editor does
    close = False
    for j in range(1, len(clips)):
        a, b = clips[j - 1], clips[j]
        if (a["file"] == b["file"] and "duration" not in b and a.get("transition") in edit.CUTS
                and not any(x in ZOOMS for x in a["effects"] + b["effects"])):
            close = not close
            if close: b["punch"] = 1.12
        else:
            close = False
    return clips, pieces


def plan_to_recipe(plan, order, info, transcripts, logo, media_dir):
    fmt = (order.get("formats") or ["reels"])[0]
    W0, H0 = edit.SIZES.get(fmt, (1080, 1920))
    clips, pieces = build_clips(plan, info, transcripts, media_dir, H0 > W0)
    if not clips:  # safety net: whole materials in order
        clips = [{"file": it["file"], **({"duration": 4} if it["type"] == "image" else {})} for it in info]
        pieces = [[k] for k in range(len(clips))]

    def locate(i, at):
        """Plan clip i at source second `at` -> (index of our clip, at), or (None, at)."""
        if not 0 <= i < len(pieces) or not pieces[i]: return None, at
        dist = lambda j: (0 if clips[j].get("start", 0) <= at <= clips[j].get("end", at) else
                          min(abs(at - clips[j].get("start", 0)), abs(at - clips[j].get("end", at))))
        best = min(pieces[i], key=dist)
        c = clips[best]
        if "end" in c: at = min(max(at, c["start"]), c["end"])
        return best, at
    r = {"name": order.get("name", "video"), "quality": order.get("quality", "hd"),
         "formats": order.get("formats", ["reels"]), "fit": "smart", "transition": "auto", "clips": clips,
         "look": None if plan.get("look") in (None, "none") else plan["look"],
         "subtitle_style": plan.get("subtitle_style", "words"), "progress_bar": bool(plan.get("progress_bar"))}
    durs = []
    for c in clips:
        d = c["duration"] if "duration" in c else (c["end"] - c["start"]) / c.get("speed", 1)
        if "freeze_end" in c.get("effects", []): d += 1.2
        if "slowmo" in c.get("effects", []): d *= 2
        if "fast" in c.get("effects", []): d /= 1.6
        durs.append(d)
    starts = timeline_starts(r, durs)
    total = starts[-1] + durs[-1]
    if plan.get("subtitles"):
        subs, prev = [], {}
        for i, c in enumerate(clips):
            for n, sg in enumerate(transcripts.get(c["file"], [])):
                s0, e0 = max(sg["start"], c.get("start", 0)), min(sg["end"], c.get("end", 0))
                if e0 - s0 < 0.25: continue
                ms = round(_map_time(clips, starts, i, s0), 2)
                me = round(min(_map_time(clips, starts, i, e0), starts[i] + durs[i]), 2)
                key = (c["file"], n)
                wl = [{"start": round(_map_time(clips, starts, i, w["start"]), 2),
                       "end": round(_map_time(clips, starts, i, min(w["end"], c.get("end", w["end"]))), 2),
                       "word": w["word"]} for w in sg.get("words", [])
                      if w["start"] >= c.get("start", 0) - 0.05 and w["end"] <= c.get("end", 0) + 0.1]
                if key in prev and prev[key][0] == i - 1:   # the same sentence continues after a removed pause
                    prev[key][1]["end"] = me; prev[key][1].setdefault("words", []).extend(wl); prev[key][0] = i; continue
                item = {"start": ms, "end": me, "text": sg["text"].strip(), "emphasis": sg.get("emphasis", "")}
                if wl: item["words"] = wl
                prev[key] = [i, item]; subs.append(item)
        subs.sort(key=lambda x: x["start"])
        for a, b in zip(subs, subs[1:]):
            a["end"] = min(a["end"], b["start"])
        r["subtitles"] = [x for x in subs if x["end"] - x["start"] >= 0.2]
    if plan.get("title") and plan["title"].get("text"):
        r["title"] = {"text": plan["title"]["text"], "start": 0.2, "end": 0.2 + min(5, max(2, plan["title"].get("seconds", 3)))}
    r["texts"] = []
    for t in plan.get("texts", []):
        i, at = locate(t.get("clip", 0), t["at"])
        if i is None: continue
        s = _map_time(clips, starts, i, at)
        r["texts"].append({"text": t["text"], "start": round(s, 2), "end": round(s + max(1.5, t.get("seconds", 3)), 2),
                           "position": t.get("position", "top"), "anim": t.get("anim", "pop"),
                           **({"color": t["color"]} if re.match(r"^#[0-9a-fA-F]{6}$", t.get("color", "")) else {})})
    r["lower_thirds"] = []
    for t in plan.get("lower_thirds", []):
        i, at = locate(t.get("clip", 0), t["at"])
        if i is None: continue
        s = _map_time(clips, starts, i, at)
        r["lower_thirds"].append({"text": t["text"], "subtext": t.get("subtext", ""), "start": round(s, 2),
                                  "end": round(s + max(3, t.get("seconds", 5)), 2)})
    mu = plan.get("music")
    if mu and mu.get("file") not in (None, "none"):
        r["music"] = {"file": mu["file"], "volume": min(0.6, max(0.05, float(mu.get("volume", 0.18))))}
    if logo:
        r["logo"] = {"file": logo}
    if plan.get("outro") and plan["outro"].get("text"):
        r["outro"] = {"text": plan["outro"]["text"], "subtext": plan["outro"].get("subtext", ""), "duration": 3}
        total += 3
    th = plan.get("thumbnail") or {}
    i, at = locate(th.get("clip", 0), th.get("at", 0))
    if i is None: i, at = 0, clips[0].get("start", 0)
    r["thumbnail"] = {"time": round(min(total - 0.1, _map_time(clips, starts, i, at)), 2),
                      "text": th.get("text", ""), "subtext": th.get("subtext", "")}
    r["summary_he"] = plan.get("summary_he", "")
    r["_seconds"] = total
    r["_plan_starts"] = [starts[p[0]] if p else None for p in pieces]
    return r
