"""Video from an idea: the customer writes what the video should be about (no materials),
and we make a narrated video: script -> one picture per scene -> voice-over in the idea's language ->
subtitles -> the normal edit.py render (moving pictures, transitions, colour, outro).

    import generate
    recipe = generate.make_recipe(order, media_dir, log=print)

Every step has a free fallback, so a video always comes out:
  script   Gemini (free tier)       -> else the idea split into sentences
  pictures image.pollinations.ai    -> else a designed title card for the scene
  voice    edge-tts (Hebrew, English, French, Spanish, German, Italian, Portuguese) -> else subtitles only
"""
import json, os, random, re, subprocess, time, urllib.parse, urllib.request
import edit

BRIEF_PREFIX = "brief__"          # the site uploads the idea as brief__idea.txt
# Narrator voices per language: the languages the site is offered in (and the subtitle fonts can write).
VOICES_BY_LANG = {
    "he": {"female": "he-IL-HilaNeural", "male": "he-IL-AvriNeural"},
    "en": {"female": "en-US-JennyNeural", "male": "en-US-GuyNeural"},
    "fr": {"female": "fr-FR-DeniseNeural", "male": "fr-FR-HenriNeural"},
    "es": {"female": "es-ES-ElviraNeural", "male": "es-ES-AlvaroNeural"},
    "de": {"female": "de-DE-KatjaNeural", "male": "de-DE-ConradNeural"},
    "it": {"female": "it-IT-ElsaNeural", "male": "it-IT-DiegoNeural"},
    "pt": {"female": "pt-BR-FranciscaNeural", "male": "pt-BR-AntonioNeural"},
}
VOICES = VOICES_BY_LANG["he"]
UA = {"User-Agent": "Mozilla/5.0 (video-worker)"}


def is_generate_order(media_dir, request=""):
    files = [f for f in os.listdir(media_dir) if os.path.isfile(os.path.join(media_dir, f)) and not f.startswith(".")]
    mats = [f for f in files if not f.startswith(("logo__", "music__", BRIEF_PREFIX))]
    return any(f.startswith(BRIEF_PREFIX) for f in files) and not mats


def read_idea(media_dir, request):
    parts = []
    for f in sorted(os.listdir(media_dir)):
        if f.startswith(BRIEF_PREFIX):
            try: parts.append(open(os.path.join(media_dir, f), encoding="utf-8", errors="ignore").read().strip())
            except OSError: pass
    req = (request or "").strip()
    if req and all(req not in p for p in parts): parts.append(req)
    return "\n".join(p for p in parts if p)[:4000]


def guess_lang(lang, idea):
    """The script writer names the language; without Gemini, Hebrew letters -> he, else Latin -> en."""
    if lang in VOICES_BY_LANG or lang == "other": return lang
    return "he" if re.search(r"[\u0590-\u05FF]", idea or "") else ("en" if re.search(r"[A-Za-z]", idea or "") else "he")


# ------------------------------------------------------------------ script
SCRIPT_SCHEMA = {"type": "object", "properties": {
    "language": {"type": "string", "enum": sorted(VOICES_BY_LANG) + ["other"],
                 "description": "language of the narration and all texts: the language the idea is written in, unless the customer asked for another"},
    "summary_he": {"type": "string", "description": "1-2 short sentences for the customer, in the customer's language: what the video is"},
    "title_he": {"type": "string", "description": "opening title, max 5 words"},
    "voice": {"type": "string", "enum": ["female", "male", "none"]},
    "look": {"type": "string", "enum": sorted(edit.LOOKS) + ["none"]},
    "style_en": {"type": "string", "description": "one visual style for ALL pictures, in English, e.g. 'warm cinematic photo, soft light'"},
    "scenes": {"type": "array", "minItems": 3, "maxItems": 14, "items": {"type": "object", "properties": {
        "narration_he": {"type": "string", "description": "what the narrator says in this scene, 1-2 short spoken sentences in the video's language"},
        "image_en": {"type": "string", "description": "detailed English description of the picture for this scene; no text or letters in the picture"},
        "search_en": {"type": "string", "description": "2-4 English keywords to find a real stock photo for this scene, e.g. 'hanukkah candles window'"},
        "on_screen_he": {"type": "string", "description": "optional big on-screen words (max 4), or empty"},
        "effect": {"type": "string", "enum": ["none", "zoom_in", "zoom_out", "flash", "vignette", "glow"]}},
        "required": ["narration_he", "image_en", "search_en", "on_screen_he", "effect"]}},
    "outro_he": {"type": "string", "description": "short closing line or call to action, or empty"},
    "thumbnail_he": {"type": "string", "description": "2-4 punchy words for the thumbnail"}},
    "required": ["language", "summary_he", "title_he", "voice", "look", "style_en", "scenes", "outro_he", "thumbnail_he"]}

WRITER_GUIDE = """You are the script writer and director of "Nachman Productions" (נחמן הפקות).
Turn the customer's idea into a short, moving, professional video told in scenes.
- Do exactly what the customer asked (length, tone, audience, language). Language: the language the idea is
  written in (Hebrew, English, French, ...), unless the customer asks for another. Default: 30-60 seconds,
  5-8 scenes, a strong hook in the first scene and a warm ending.
- Narration: natural spoken language, short sentences, correct spelling. Respect Jewish/Israeli sensibilities.
- All the *_he fields (title, on-screen words, outro, thumbnail, summary) are in the video's language too.
- Pictures: each image_en is a rich, concrete description (subject, place, light, mood, camera angle) in ONE
  consistent style for the whole video (style_en). Never ask for text, letters or logos inside pictures.
  Modest dress for people. Avoid real famous people and brands.
- voice: female or male narrator that fits the topic; "none" only if the customer asked for no voice.
"""


def write_script(idea, fmt, log):
    try:
        import ai
        cl = ai._client()
        req = f"{WRITER_GUIDE}\nOutput format: {fmt}\nCUSTOMER IDEA (verbatim):\n{idea or '(none)'}"
        plan = ai._gen(cl, [req], SCRIPT_SCHEMA, log)
        if plan.get("scenes"): return plan
    except Exception as e:
        log(f"script: Gemini unavailable ({str(e)[:120]}), using the idea as it is")
    sents = [s.strip() for s in re.split(r"(?<=[.!?\n])\s+", idea or "") if s.strip()] or ["נחמן הפקות"]
    while len(sents) < 3 and len(sents[-1].split()) > 6:
        w = sents.pop().split(); sents += [" ".join(w[:len(w) // 2]), " ".join(w[len(w) // 2:])]
    return {"summary_he": "סרטון קצר לפי הרעיון שכתבת.", "title_he": "", "voice": "female", "look": "natural",
            "style_en": "beautiful cinematic photo, soft natural light",
            "scenes": [{"narration_he": s, "image_en": s, "search_en": "", "on_screen_he": "", "effect": "none"} for s in sents[:14]],
            "outro_he": "", "thumbnail_he": sents[0][:30]}


# ------------------------------------------------------------------ pictures
def _fetch(url, dest, timeout=120):
    import io
    from PIL import Image
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if len(data) < 5000: raise RuntimeError("not an image")
    Image.open(io.BytesIO(data)).convert("RGB").save(dest, quality=93)   # any format -> jpg


def _gemini_picture(prompt, W, H, dest, log):
    """Free-tier Gemini image model, when the key and quota allow it."""
    try:
        import ai
        from google.genai import types
        cl = ai._client()
        ratio = "9:16" if H > W * 1.3 else "16:9" if W > H * 1.3 else "1:1"
        for model in ("gemini-2.5-flash-image", "gemini-3.1-flash-image-preview"):
            try:
                resp = cl.models.generate_content(model=model, contents=[prompt], config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"], image_config=types.ImageConfig(aspect_ratio=ratio)))
                for part in resp.candidates[0].content.parts:
                    if getattr(part, "inline_data", None) and part.inline_data.data:
                        import io
                        from PIL import Image
                        Image.open(io.BytesIO(part.inline_data.data)).convert("RGB").save(dest, quality=93); return True
            except Exception as e:
                log(f"picture ({model}): {str(e)[:100]}")
    except Exception as e:
        log(f"picture (gemini): {str(e)[:100]}")
    return False


def _stock_picture(query, W, H, dest, used, log):
    """A real, freely licensed photo from Openverse (no key needed)."""
    if not query.strip(): return False
    try:
        url = ("https://api.openverse.org/v1/images/?page_size=20&mature=false&license_type=all&q=" +
               urllib.parse.quote(query) + ("&aspect_ratio=tall" if H > W * 1.3 else "&aspect_ratio=wide" if W > H * 1.3 else ""))
        req = urllib.request.Request(url, headers=UA)
        res = json.load(urllib.request.urlopen(req, timeout=40)).get("results", [])
        res = [x for x in res if x.get("url") and x["url"] not in used and (x.get("width") or 0) >= 640]
        for x in res[:5]:
            try:
                _fetch(x["url"], dest, timeout=60); used.add(x["url"]); return True
            except Exception as e:
                log(f"stock photo: {str(e)[:80]}")
    except Exception as e:
        log(f"stock search: {str(e)[:100]}")
    return False


def make_picture(prompt, style, W, H, dest, seed, log, query="", used=None):
    full = f"{prompt}. {style}. high detail, professional photography, no text, no letters, no watermark"
    if _gemini_picture(full, W, H, dest, log): return True
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(full[:900]) +
           f"?width={W}&height={H}&seed={seed}&nologo=true&model=flux")
    for attempt in range(2):
        try:
            _fetch(url, dest); return True
        except Exception as e:
            log(f"picture attempt {attempt + 1}: {str(e)[:100]}")
            if "402" in str(e) or "401" in str(e): break
            time.sleep(10)
    return _stock_picture(query, W, H, dest, used if used is not None else set(), log)


def title_card(text, W, H, dest, idx):
    """Fallback picture: a soft coloured background (the scene's words appear as subtitles)."""
    from PIL import Image, ImageDraw, ImageFilter
    pal = [((255, 140, 40), (30, 90, 200)), ((40, 170, 120), (20, 40, 90)), ((250, 200, 60), (200, 70, 40)),
           ((60, 140, 255), (20, 160, 140))][idx % 4]
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    for y in range(H):
        f = y / max(1, H - 1)
        d.line([(0, y), (W, y)], fill=tuple(int(pal[0][k] * (1 - f) + pal[1][k] * f) for k in range(3)))
    for k in range(5):  # soft light spots
        rr = random.Random(idx * 10 + k)
        x, y, sz = rr.randint(0, W), rr.randint(0, H), rr.randint(W // 14, W // 7)
        d.ellipse([x - sz, y - sz, x + sz, y + sz], fill=(255, 255, 255))
    im = Image.blend(Image.new("RGB", (W, H), pal[1]), im, 0.9).filter(ImageFilter.GaussianBlur(W // 25))
    im = Image.blend(im, Image.new("RGB", (W, H), (0, 0, 0)), 0.15)  # the scene's words come as big subtitles
    im.save(dest, quality=92)


# ------------------------------------------------------------------ voice
def speak(text, voice, dest, log, lang="he"):
    if not text.strip() or voice == "none": return False
    voices = VOICES_BY_LANG.get(lang)
    if not voices:
        log(f"voice: no narrator for language {lang!r}, subtitles only"); return False
    try:
        import asyncio, edge_tts
        async def go():
            await edge_tts.Communicate(text, voices.get(voice, voices["female"]), rate="-4%").save(dest)
        for attempt in range(3):
            try:
                asyncio.run(go())
                if os.path.getsize(dest) > 2000: return True
            except Exception as e:
                log(f"voice attempt {attempt + 1}: {str(e)[:100]}"); time.sleep(5 * (attempt + 1))
    except ImportError:
        log("voice: edge-tts not installed")
    return False


def _sh(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode: raise RuntimeError(p.stderr[-800:])
    return p.stdout


# ------------------------------------------------------------------ recipe
def make_recipe(order, media_dir, log=print, tmp=None):
    import ai
    fmts = order.get("formats") or ["reels"]
    W0, H0 = edit.SIZES[fmts[0]]
    pw, ph = (W0 * 2 // 3) // 16 * 16, (H0 * 2 // 3) // 16 * 16   # picture size: same shape as the video
    idea = read_idea(media_dir, order.get("request", ""))
    # the customer picks the look on the site: "[pictures:photos]" (real photos) or "[pictures:cards]" (colour backgrounds)
    cards = "[pictures:cards]" in idea
    idea = re.sub(r"\[pictures:\w+\]", "", idea).strip()
    log("generate: writing the script")
    plan = write_script(idea, fmts[0], log)
    scenes = plan["scenes"][:14]
    logo = next((f for f in os.listdir(media_dir) if f.startswith("logo__")), None)
    voice = plan.get("voice", "female")
    lang = guess_lang(plan.get("language"), idea)
    log(f"generate: language {lang}")
    clips, alens, seed0, used = [], [], random.randint(1, 10 ** 6), set()
    for i, sc in enumerate(scenes):
        pic = f"gen_{i:02d}.jpg"
        log(f"generate: picture {i + 1}/{len(scenes)}")
        if cards or not make_picture(sc.get("image_en") or sc["narration_he"], plan.get("style_en", ""), pw, ph,
                            os.path.join(media_dir, pic), seed0 + i, log, sc.get("search_en", ""), used):
            title_card(sc.get("on_screen_he") or sc["narration_he"], pw, ph, os.path.join(media_dir, pic), i)
        mp3 = os.path.join(media_dir, f".voice_{i:02d}.mp3")
        alen = edit.probe(mp3)[0] if speak(sc["narration_he"], voice, mp3, log, lang) else 0.0
        alens.append(alen)
        words = len(sc["narration_he"].split())
        dur = max(2.8, (alen or words * 0.42) + 0.9)
        eff = ["ken_burns"] + ([sc["effect"]] if sc.get("effect") in ("flash", "vignette", "glow") else [])
        clips.append({"file": pic, "duration": round(dur, 2), "effects": eff,
                      "transition": ["fade", "smoothleft", "circleopen", "slideup", "fadewhite", "smoothright"][i % 6]})
    r = {"name": order.get("name", "video"), "quality": order.get("quality", "hd"), "formats": fmts,
         "fit": "blur", "transition": "auto", "clips": clips,
         "look": None if plan.get("look") in (None, "none") else plan["look"],
         "subtitle_style": "words" if H0 > W0 else "box", "progress_bar": False, "enhance_audio": False}
    durs = [c["duration"] for c in clips]
    starts = ai.timeline_starts(r, durs)
    total = starts[-1] + durs[-1]
    # voice-over: every scene's sentence starts 0.35 s into its scene
    if any(alens):
        ins, mix = [], []
        for i, al in enumerate(alens):
            if not al: continue
            ins += ["-i", os.path.join(media_dir, f".voice_{i:02d}.mp3")]
            ms = int((starts[i] + 0.35) * 1000)
            mix.append(f"[{len(mix)}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={ms}|{ms}[v{len(mix)}]")
        fc = ";".join(mix) + ";" + "".join(f"[v{k}]" for k in range(len(mix))) + \
             f"amix=inputs={len(mix)}:normalize=0,apad,atrim=0:{total + 4:.3f}[o]"
        _sh(["ffmpeg", "-y", *ins, "-filter_complex", fc, "-map", "[o]", "-c:a", "pcm_s16le",
             os.path.join(media_dir, "voiceover.wav")])
        r["music"] = {"file": "voiceover.wav", "volume": 1.0, "duck": False, "fade_out": 0.8}
    subs = []
    for i, sc in enumerate(scenes):
        s = starts[i] + 0.35
        e = s + (alens[i] or durs[i] - 0.8)
        subs.append({"start": round(s, 2), "end": round(min(e, starts[i] + durs[i]), 2), "text": sc["narration_he"].strip()})
    r["subtitles"] = subs
    r["texts"] = []
    for i, sc in enumerate(scenes):
        if sc.get("on_screen_he"):
            r["texts"].append({"text": sc["on_screen_he"], "start": round(starts[i] + 0.2, 2),
                               "end": round(starts[i] + min(durs[i], 2.6), 2), "position": "top", "anim": "pop"})
    if plan.get("title_he"):
        r["title"] = {"text": plan["title_he"], "start": 0.2, "end": min(3.2, durs[0])}
    if plan.get("outro_he"):
        r["outro"] = {"text": plan["outro_he"], "subtext": "", "duration": 3}
    if logo: r["logo"] = {"file": logo}
    r["thumbnail"] = {"time": round(min(total - 0.2, starts[min(1, len(starts) - 1)] + 1.0), 2),
                      "text": plan.get("thumbnail_he", ""), "subtext": ""}
    r["summary_he"] = plan.get("summary_he", "")
    return r
