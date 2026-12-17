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
import edit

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
        "filler": {"type": "boolean", "description": "true for ums, false starts, repeated takes, coughs"}},
        "required": ["start", "end", "text", "filler"]}}},
    "required": ["language", "segments"]}


def transcribe(cl, path, dur, tmp, log):
    mp3 = os.path.join(tmp, os.path.basename(path) + ".mp3")
    _sh(["ffmpeg", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", mp3])
    f = _upload(cl, mp3)
    prompt = (f"Transcribe all speech in this {dur:.0f}-second recording exactly as spoken, in the original language "
              "(usually Hebrew; keep Hebrew spelling, add natural punctuation). Split into subtitle segments of at "
              "most 8 words / 3.5 seconds that follow the speech rhythm. Times are seconds from the start of the "
              "file and must be accurate to 0.1 s. Mark filler=true for ums, false starts, repeated takes and "
              "similar parts that an editor would cut. No speech -> empty list.")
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
            "transition": {"type": "string", "enum": edit.TRANSITIONS + ["cut"]}},
            "required": ["file", "start", "end", "speed", "effects", "transition"]}},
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
        "progress_bar": {"type": "boolean"},
        "outro": {"type": ["object", "null"], "properties": {"text": {"type": "string"}, "subtext": {"type": "string"}},
                  "required": ["text", "subtext"]},
        "thumbnail": {"type": "object", "properties": {
            "clip": {"type": "integer"}, "at": {"type": "number"}, "text": {"type": "string"}, "subtext": {"type": "string"}},
            "required": ["clip", "at", "text", "subtext"]}},
        "required": ["summary_he", "title", "clips", "look", "subtitles", "subtitle_style", "texts", "lower_thirds",
                     "music", "progress_bar", "outro", "thumbnail"]}


EDITOR_GUIDE = """You are the senior video editor of "Nachman Productions" (נחמן הפקות), an Israeli editing studio.
Plan the edit of the customer's materials so the result looks like a professional editor made it.

Rules:
- Do exactly what the customer asked. Their request wins over every default below.
- Every clip item is a [start,end] range (seconds) of one source file. Use several ranges of the same file to
  cut out dead air, long pauses, ums, false starts and repeated takes (segments marked filler=true). Never cut a
  sentence in the middle: start a range ~0.15 s before speech and end it ~0.3 s after.
- Keep the story order of the speech unless the customer asks otherwise. Open with a strong hook.
- If the customer asked for a maximum length, respect it. Reels/TikTok: usually 15-90 s unless asked otherwise.
  A lesson, lecture or event: keep all the content (just clean it), up to 30 minutes.
- Images: use them as clips with start=0, end=<seconds to show, 2.5-5>, they get a slow Ken-Burns move.
- Transitions: between ranges of the SAME continuous talk use "cut" (jump cut) or "fade"; between different
  scenes use tasteful transitions (fade, smoothleft, circleopen, slideup, dissolve, zoomin, fadewhite, hblur,
  coverleft, radial). Vary them; avoid gimmicky ones unless the customer wants a playful style.
- Effects: use sparingly and with purpose: zoom_in / punch_in to emphasise an important sentence, flash on a
  beat or reveal, slowmo for a beautiful moment, freeze_end before a title, bw/sepia for memories,
  stabilize for a clip that is visibly shaky (handheld walking, running) - not for steady shots.
- look: one colour grade for the whole video (natural is a safe default; cinematic for events/weddings,
  warm for family/food, vivid for social media).
- Subtitles: almost always true when there is speech (most viewers watch muted). "words" style for vertical
  social videos, "box" for wide/YouTube, unless asked otherwise.
- texts: short on-screen titles (max ~6 words) for key points, in the customer's language. "at" is in SOURCE
  seconds of that clip's file. clip = index into your clips list.
- lower_thirds: name + role of a speaker when known from the request or the speech.
- title: an opening title only when it helps (event name, lesson name). outro: only if useful (e.g. call to action).
- music: pick a track only if music files were supplied, or the customer asked for music. Volume 0.10-0.25 under
  speech, 0.35-0.6 for a video without speech. It ducks automatically under speech.
- thumbnail: the most expressive frame (a face with emotion, a key moment) and a 2-4 word punchy title.
- All texts in Hebrew unless the material/request is in another language. Keep spelling correct.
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
        td = 0.04 if t in ("none", "cut") else min(td0, durs[i - 1] / 2.5, durs[i] / 2.5)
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
    plan = _gen(cl, contents, _plan_schema(names, music), log, low_res=True)
    log("plan: " + plan.get("summary_he", ""))
    return plan_to_recipe(plan, order, info, transcripts, logo, media_dir)


def plan_to_recipe(plan, order, info, transcripts, logo, media_dir):
    kinds = {it["file"]: it for it in info}
    clips = []
    for c in plan["clips"]:
        it = kinds.get(c["file"])
        if not it: continue
        if it["type"] == "image":
            clips.append({"file": c["file"], "duration": max(1.5, min(8, float(c["end"]) - float(c["start"]) or 4)),
                          "effects": c.get("effects", []), "transition": c.get("transition"), "start": 0, "speed": 1})
        else:
            s = max(0.0, float(c["start"])); e = min(float(it["seconds"]), float(c["end"]))
            if e - s < 0.3: continue
            sp = min(2.0, max(0.5, float(c.get("speed", 1) or 1)))
            clips.append({"file": c["file"], "start": round(s, 2), "end": round(e, 2), "speed": sp,
                          "effects": c.get("effects", []), "transition": c.get("transition")})
    if not clips:  # safety net: whole materials in order
        clips = [{"file": it["file"], **({"duration": 4} if it["type"] == "image" else {})} for it in info]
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
        subs = []
        for i, c in enumerate(clips):
            for sg in transcripts.get(c["file"], []):
                s0, e0 = max(sg["start"], c.get("start", 0)), min(sg["end"], c.get("end", 0))
                if e0 - s0 < 0.25: continue
                subs.append({"start": round(_map_time(clips, starts, i, s0), 2),
                             "end": round(min(_map_time(clips, starts, i, e0), starts[i] + durs[i]), 2),
                             "text": sg["text"].strip()})
        r["subtitles"] = subs
    if plan.get("title") and plan["title"].get("text"):
        r["title"] = {"text": plan["title"]["text"], "start": 0.2, "end": 0.2 + min(5, max(2, plan["title"].get("seconds", 3)))}
    r["texts"] = []
    for t in plan.get("texts", []):
        i = t.get("clip", 0)
        if not 0 <= i < len(clips): continue
        s = _map_time(clips, starts, i, t["at"])
        r["texts"].append({"text": t["text"], "start": round(s, 2), "end": round(s + max(1.5, t.get("seconds", 3)), 2),
                           "position": t.get("position", "top"), "anim": t.get("anim", "pop"),
                           **({"color": t["color"]} if re.match(r"^#[0-9a-fA-F]{6}$", t.get("color", "")) else {})})
    r["lower_thirds"] = []
    for t in plan.get("lower_thirds", []):
        i = t.get("clip", 0)
        if not 0 <= i < len(clips): continue
        s = _map_time(clips, starts, i, t["at"])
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
    i = th.get("clip", 0) if 0 <= th.get("clip", 0) < len(clips) else 0
    r["thumbnail"] = {"time": round(min(total - 0.1, _map_time(clips, starts, i, th.get("at", clips[i].get("start", 0)))), 2),
                      "text": th.get("text", ""), "subtext": th.get("subtext", "")}
    r["summary_he"] = plan.get("summary_he", "")
    return r
