#!/usr/bin/env python3
"""Nachman Productions - automatic video editor (ffmpeg + OpenCV).

Usage:  python3 edit.py recipe.json [--out DIR] [--preview]

All file paths in the recipe are relative to the recipe's folder. Only "clips" is required.

{
  "name": "my-video",
  "quality": "hd" | "4k",
  "formats": ["reels", "youtube"],          # reels | story | tiktok (9:16) | youtube (16:9) | square (1:1) | portrait (4:5)
  "fit": "smart",                           # smart (follow the subject) | blur (whole frame on blurred bg) | crop (centre)
  "look": "cinematic",                      # colour grade for the whole video, see LOOKS
  "clips": [
    {"file": "a.mp4", "start": 2.5, "end": 14,         # trim (seconds or "mm:ss")
     "effects": ["zoom_in", "vivid"],                   # see EFFECTS
     "transition": "circleopen",                        # transition INTO the next clip (overrides global)
     "speed": 1.0, "mute": false, "volume": 1.0, "fit": "blur"},
    {"file": "photo.jpg", "duration": 4, "effects": ["ken_burns"]}
  ],
  "transition": "auto",                     # auto (varied, tasteful) | none | any name in TRANSITIONS
  "transition_duration": 0.6,
  "font": "Heebo",                          # Heebo | Rubik
  "title": {"text": "...", "start": 0, "end": 3.5, "anim": "pop"},
  "texts": [{"text": "...", "start": 5, "end": 9, "position": "top|center|bottom", "anim": "pop|bounce|slide|zoom|fade", "color": "#FFD34D", "size": 1}],
  "lower_thirds": [{"text": "Rabbi X", "subtext": "Lesson 3", "start": 2, "end": 7}],
  "subtitles": "subs.srt" | [{"start": 0, "end": 2.5, "text": "..."}],
  "subtitle_style": "words",                # words (1-3 words pop, reels style) | box | outline | reels (big yellow)
  "music": {"file": "m.mp3", "volume": 0.18, "start": 0, "fade_out": 3, "duck": true},
  "logo": {"file": "logo.png", "position": "top-right", "size": 0.14, "opacity": 0.9},
  "enhance_audio": true, "fade_in": 0.4, "fade_out": 0.6,
  "progress_bar": false,
  "outro": {"text": "...", "subtext": "...", "duration": 3, "color": "#0b1d3a"},
  "thumbnail": {"time": 3, "text": "...", "subtext": "..."}
}
"""
import json, os, re, subprocess, sys, shutil, tempfile, argparse, itertools
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
FONTS = os.path.join(HERE, "fonts")
SIZES = {"reels": (1080, 1920), "story": (1080, 1920), "tiktok": (1080, 1920), "youtube": (1920, 1080),
         "square": (1080, 1080), "portrait": (1080, 1350)}
FPS = 30
KEY_COLOR = "&H0032E632"
KARAOKE_COLOR = "&H004DE1FF&"   # warm yellow for the word being spoken   # the studio's green for key words in subtitles (ASS = &HAABBGGRR)
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
# intermediate clips: very fast, visually lossless. Final pass: high quality
MID = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "12"]
FINAL = {"hd": ["-preset", "medium", "-crf", "17"], "4k": ["-preset", "fast", "-crf", "18"]}
ENH = ""
# every video clip gets a gentle clean-up: phone-noise reduction + a touch of sharpness
VCLEAN = "hqdn3d=1.5:1.5:5:5,unsharp=5:5:0.45:3:3:0"

TRANSITIONS = ("fade fadeblack fadewhite fadegrays dissolve wipeleft wiperight wipeup wipedown slideleft slideright "
               "slideup slidedown smoothleft smoothright smoothup smoothdown circleopen circleclose circlecrop rectcrop "
               "radial distance pixelize diagtl diagtr diagbl diagbr hlslice hrslice vuslice vdslice hblur squeezeh "
               "squeezev zoomin vertopen vertclose horzopen horzclose hlwind hrwind coverleft coverright coverup "
               "coverdown revealleft revealright revealup revealdown").split()
# "auto" = calm, professional transitions (the flashy ones only when a clip asks for them by name)
AUTO_POOL = ["fade", "smoothleft", "dissolve", "slideup", "fadeblack", "smoothright", "fade", "hblur"]
CUTS = ("none", "cut")

# whole-video colour grades
LOOKS = {
    "natural": "eq=contrast=1.04:saturation=1.08",
    "vivid": "eq=contrast=1.08:saturation=1.35",
    "cinematic": "eq=contrast=1.1:saturation=0.92,colorbalance=rs=-0.04:bs=0.05:rh=0.06:bh=-0.05,vignette=PI/6",
    "warm": "colorbalance=rs=0.08:gs=0.02:bs=-0.08,eq=saturation=1.1",
    "cool": "colorbalance=rs=-0.06:bs=0.08",
    "vintage": "curves=preset=vintage,noise=alls=7:allf=t,vignette=PI/5",
    "bw": "hue=s=0,eq=contrast=1.15",
    "sepia": "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131",
    "bright": "eq=brightness=0.04:gamma=1.08:saturation=1.1",
    "dreamy": "split[d1][d2];[d2]gblur=sigma=12[d3];[d1][d3]blend=all_mode=screen:all_opacity=0.35",
    "moody": "eq=contrast=1.15:brightness=-0.04:saturation=0.8,vignette=PI/4",
}

LOOKS["pro"] = "curves=master='0/0 0.25/0.235 0.75/0.775 1/1',vibrance=intensity=0.12"   # gentle S-curve + vibrance


def auto_color(src, ss, d):
    """Like a colourist's first pass: measure a few frames and fix exposure and colour cast.
    Returns a filter string (or "" when the clip already looks right)."""
    n = 6
    vals = []
    for k in range(n):
        t = ss + d * (k + 0.5) / n
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                            "-vf", "scale=96:-2", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True)
        if p.stdout: vals.append(np.frombuffer(p.stdout, np.uint8).reshape(-1, 3))
    if not vals: return ""
    px = np.concatenate(vals).astype(np.float32) / 255
    luma = px @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    lo, med, hi = np.percentile(luma, [1, 50, 99])
    f = []
    # levels: stretch a washed-out / dark range, gently (half way to full range)
    imin, imax = max(0.0, lo * 0.5), min(1.0, 1 - (1 - hi) * 0.5)
    if imin > 0.015 or imax < 0.985:
        f.append(f"colorlevels=rimin={imin:.3f}:gimin={imin:.3f}:bimin={imin:.3f}:rimax={imax:.3f}:gimax={imax:.3f}:bimax={imax:.3f}")
        med = (med - imin) / max(0.2, imax - imin)
    # exposure: bring the middle tones to a pleasant level (too bright sun / dark room)
    # (lift dark footage; only tame clearly over-exposed footage, and gently: phone video is rarely too dark-looking)
    target = 0.45 if med < 0.45 else 0.62
    if (med < 0.40 or med > 0.68) and 0.03 < med < 0.97:
        g = float(np.clip(np.log(target) / np.log(med), 0.9, 1.35))
        f.append(f"eq=gamma={g:.3f}")
    # white balance: neutralise a colour cast measured on the mid-tones (half strength - keep the mood)
    mid = px[(luma > 0.25) & (luma < 0.8)]
    if len(mid) > 100:
        m = mid.mean(axis=0); g0 = m.mean()
        sh = np.clip((g0 - m) * 0.5, -0.06, 0.06)
        if np.abs(sh).max() > 0.012:
            f.append(f"colorbalance=rm={sh[0]:.3f}:gm={sh[1]:.3f}:bm={sh[2]:.3f}")
    return ",".join(f)


# per-clip effects ({W},{H},{n}=frames,{fps} are filled in)
EFFECTS = {
    **LOOKS,
    # slow, smooth push in / pull out (eased, on a 2x picture so it doesn't wobble), framed a bit above centre (faces)
    "zoom_in": "scale={W2}:{H2}:flags=bicubic,zoompan=z='1+0.1*(0.5-0.5*cos(PI*on/{n}))':x='iw/2-iw/zoom/2':y='(ih-ih/zoom)*0.4':d=1:s={W}x{H}:fps={fps}",
    "zoom_out": "scale={W2}:{H2}:flags=bicubic,zoompan=z='1.1-0.1*(0.5-0.5*cos(PI*on/{n}))':x='iw/2-iw/zoom/2':y='(ih-ih/zoom)*0.4':d=1:s={W}x{H}:fps={fps}",
    "punch_in": "zoompan=z='if(lt(on,{n}/2),1,1.15)':x='iw/2-iw/zoom/2':y='(ih-ih/zoom)*0.4':d=1:s={W}x{H}:fps={fps}",
    "shake": "crop=iw*0.96:ih*0.96:x='iw*0.02+iw*0.012*sin(t*31)':y='ih*0.02+ih*0.012*cos(t*23)',scale={W}:{H}",
    "flash": "fade=t=in:st=0:d=0.35:color=white",
    "blur_in": "gblur=sigma=18:enable='lt(t,0.25)',gblur=sigma=8:enable='between(t,0.25,0.5)'",
    "mirror": "hflip",
    "grain": "noise=alls=10:allf=t",
    "sharpen": "unsharp=5:5:0.9",
    "vignette": "vignette=PI/4",
    "glow": "split[g1][g2];[g2]gblur=sigma=18[g3];[g1][g3]blend=all_mode=screen:all_opacity=0.3",
    "rgb_split": "rgbashift=rh=-6:bh=6",
    "slowmo": None, "fast": None, "freeze_end": None, "ken_burns": None, "stabilize": None,  # handled in code
}


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        sys.stderr.write(" ".join(cmd)[:3000] + "\n" + p.stderr[-3000:])
        raise SystemExit("ffmpeg failed")
    return p.stdout


def t2s(v):
    if v is None or v == "": return None
    if isinstance(v, (int, float)): return float(v)
    s = 0.0
    for x in str(v).split(":"): s = s * 60 + float(x)
    return s


def probe(path):
    j = json.loads(run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration:stream=codec_type,width,height:stream_side_data=rotation",
                        "-of", "json", path]))
    dur = float(j.get("format", {}).get("duration", 0) or 0)
    st = j.get("streams", [])
    has_audio = any(s.get("codec_type") == "audio" for s in st)
    w = h = 0
    for s in st:
        if s.get("codec_type") == "video":
            w, h = s.get("width", 0), s.get("height", 0)
            rot = 0
            for sd in s.get("side_data_list", []) or []:
                rot = int(sd.get("rotation", 0) or 0)
            if abs(rot) in (90, 270): w, h = h, w
            break
    return dur, has_audio, w, h


def hexcolor(c):
    c = c.lstrip("#")
    return f"&H00{c[4:6]}{c[2:4]}{c[0:2]}&".upper()


def ffpath(p):
    return p.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


# ---------------------------------------------------------------- framing
def fit_chain(mode, sw, sh, W, H, src, ss, d, tmp, idx):
    """Filter chain that turns the source frame into WxH."""
    a_s, a_t = sw / max(1, sh), W / H
    bw, bh = W // 4 // 2 * 2, H // 4 // 2 * 2   # blurred background is made small (fast), then scaled up
    blur = (f"split[fa][fb];[fa]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"gblur=sigma=12,eq=brightness=-0.08:saturation=1.2,scale={W}:{H}[bg];"
            f"[fb]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    if abs(a_s - a_t) / a_t < 0.02:
        return f"scale={W}:{H}"
    if mode == "blur":
        return blur
    if mode == "smart" and a_s < a_t and W > H:
        return blur  # a tall phone video in a wide frame: cropping would lose too much
    if mode == "crop" or src is None:
        return f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    import reframe   # smart: follow the subject
    if a_s > a_t:
        cwp, chp = int(sh * a_t) // 2 * 2, sh // 2 * 2
    else:
        cwp, chp = sw // 2 * 2, int(sw / a_t) // 2 * 2
    track = reframe.analyze(src, ss, d, cwp / sw, chp / sh)
    cmdf = os.path.join(tmp, f"rf{idx}.cmd")
    room_x, room_y = sw - cwp, sh - chp
    lines, step = [], 1.0 / FPS
    for (t0, x0, y0), (t1, x1, y1) in zip(track, track[1:] + [track[-1]]):
        n = max(1, int(round((t1 - t0) / step))) if t1 > t0 else 1
        for k in range(n):
            f = k / n
            lines.append(f"{t0 + f*(t1-t0):.3f} crop@rf x {int((x0 + f*(x1-x0)) * room_x)}, crop@rf y {int((y0 + f*(y1-y0)) * room_y)};")
    open(cmdf, "w").write("\n".join(lines) + "\n")
    x0, y0 = int(track[0][1] * room_x), int(track[0][2] * room_y)
    return f"sendcmd=f='{ffpath(cmdf)}',crop@rf={cwp}:{chp}:{x0}:{y0},scale={W}:{H}"


def effect_chain(names, W, H, d):
    out, n = [], max(1, int(d * FPS))
    k = 2 if W * H <= 1920 * 1080 else 1.5   # supersampling for smooth zooms (less at 4K: it's heavy)
    W2, H2 = int(W * k) // 2 * 2, int(H * k) // 2 * 2
    for e in names or []:
        f = EFFECTS.get(e)
        if f: out.append(f.format(W=W, H=H, W2=W2, H2=H2, n=n, fps=FPS))
    return ",".join(out)


# ---------------------------------------------------------------- clips
def norm_clip(clip, base, W, H, r, tmp, idx):
    src = os.path.join(base, clip["file"])
    out = os.path.join(tmp, f"c{idx}.mp4")
    eff = list(clip.get("effects", []))
    speed = float(clip.get("speed", 1)) * (0.5 if "slowmo" in eff else 1) * (1.6 if "fast" in eff else 1)
    fit = clip.get("fit", r.get("fit", "smart"))
    if os.path.splitext(src)[1].lower() in IMG_EXT:
        d = float(clip.get("duration", 4))
        frames = int(d * FPS)
        from PIL import Image
        with Image.open(src) as im: sw, sh = im.size
        pre = fit_chain("blur" if fit == "smart" else fit, sw, sh, W * 2, H * 2, None, 0, d, tmp, idx)
        if "ken_burns" in eff or clip.get("zoom", True):
            pan = ["iw/2-(iw/zoom/2)", "0", "iw-(iw/zoom)"][idx % 3]
            move = (f",zoompan=z='min(1+0.0015*on,1.25)':x='{pan}':y='ih/2-(ih/zoom/2)'"
                    f":d={frames}:s={W}x{H}:fps={FPS}")
        else:
            move = f",scale={W}:{H}"
        fx = effect_chain([e for e in eff if e not in ("zoom_in", "zoom_out", "punch_in")], W, H, d)
        vf = f"[0:v]{pre}{move}" + (f",{fx}" if fx else "") + f",fps={FPS},format=yuv420p,setsar=1[v]"
        cmd = ["ffmpeg", "-y", "-loop", "1", "-t", str(d), "-i", src,
               "-f", "lavfi", "-t", str(d), "-i", "anullsrc=r=48000:cl=stereo",
               "-filter_complex", vf, "-map", "[v]", "-map", "1:a", "-t", str(d)]
    else:
        dur, has_audio, sw, sh = probe(src)
        ss = t2s(clip.get("start")) or 0.0
        ee = min(t2s(clip.get("end")) or dur, dur)
        d = max(0.1, ee - ss)
        od = d / speed
        fitc = fit_chain(fit, sw, sh, W, H, src, ss, d, tmp, idx)
        if "stabilize" in eff:  # two passes: measure the shake, then smooth it out
            trf = os.path.join(tmp, f"st{idx}.trf")
            try:
                run(["ffmpeg", "-y", "-ss", str(ss), "-t", str(d), "-i", src, "-vf",
                     f"vidstabdetect=shakiness=6:accuracy=12:result='{ffpath(trf)}'", "-f", "null", "-"])
                fitc = f"vidstabtransform=input='{ffpath(trf)}':smoothing=18:zoom=4:optzoom=0,{fitc}"
            except SystemExit:
                pass
        if r.get("enhance_video", True) and VCLEAN:
            fitc = f"{VCLEAN},{fitc}"
        if r.get("auto_color", True):
            ac = auto_color(src, ss, d)
            if ac: fitc = f"{ac},{fitc}"
        punch = float(clip.get("punch", 1) or 1)
        if punch > 1.001:   # a closer framing of the same shot (hides jump cuts), a bit above centre where faces are
            pw, ph = int(W * punch) // 2 * 2, int(H * punch) // 2 * 2
            fitc += f",scale={pw}:{ph}:flags=bicubic,crop={W}:{H}:{(pw - W) // 2}:{int((ph - H) * 0.35)}"
        fx = effect_chain(eff, W, H, od)
        tail = ""
        if "freeze_end" in eff:
            tail = ",tpad=stop_mode=clone:stop_duration=1.2"; od += 1.2
        vchain = (f"[0:v]{fitc},fps={FPS},setpts=(PTS-STARTPTS)/{speed}" + (f",{fx}" if fx else "") + tail +
                  ",format=yuv420p,setsar=1[v]")
        cmd = ["ffmpeg", "-y", "-ss", str(ss), "-t", str(d), "-i", src]
        if has_audio and not clip.get("mute"):
            at, sp = [], speed
            while sp > 2: at.append("atempo=2"); sp /= 2
            while sp < 0.5: at.append("atempo=0.5"); sp /= 0.5
            at.append(f"atempo={sp}")
            achain = (f"[0:a]aresample=48000,aformat=channel_layouts=stereo,{','.join(at)},"
                      f"volume={clip.get('volume', 1)}{ENH},afade=t=in:d=0.015,apad[a]")
            fc, amap = vchain + ";" + achain, "[a]"
        else:
            cmd += ["-f", "lavfi", "-t", str(od), "-i", "anullsrc=r=48000:cl=stereo"]
            fc, amap = vchain, "1:a"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", amap, "-t", f"{od:.3f}"]
    if not os.path.splitext(src)[1].lower() in IMG_EXT and has_audio and not clip.get("mute"):
        # a tiny fade at the end of every piece: hard cuts without a click
        i = cmd.index("-filter_complex") + 1
        cmd[i] = cmd[i].replace(",apad[a]", f",apad,afade=t=out:st={max(0, od - 0.025):.3f}:d=0.025[a]")
    cmd += [*MID, "-c:a", "pcm_s16le", "-ar", "48000", out.replace(".mp4", ".mov")]
    run(cmd)
    out = out.replace(".mp4", ".mov")
    return out, probe(out)[0]


def outro_clip(o, W, H, tmp):
    d = float(o.get("duration", 3))
    out = os.path.join(tmp, "outro.mov")
    c = o.get("color", "#0b1d3a")
    run(["ffmpeg", "-y", "-f", "lavfi", "-t", str(d), "-i", f"gradients=s={W}x{H}:c0={c}:c1=#1d3d6e:speed=0.02:r={FPS}",
         "-f", "lavfi", "-t", str(d), "-i", "anullsrc=r=48000:cl=stereo",
         "-map", "0:v", "-map", "1:a", "-t", str(d), *MID, "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-ar", "48000", out])
    return out, d


def pick_transitions(r, n):
    g = r.get("transition", "auto")
    pool = itertools.cycle(AUTO_POOL)
    res = []
    for i in range(n - 1):
        t = (r["clips"][i].get("transition") if i < len(r["clips"]) else None) or g
        if t == "auto": t = next(pool)
        if t not in TRANSITIONS and t not in CUTS: t = "fade"
        res.append(t)
    return res


def glue_cuts(clips, trans, tmp):
    """Join every run of clips that meet with a hard cut into one file (frame-exact, no overlap).
    Returns (groups, transitions between the groups)."""
    groups, gtrans, run_ = [], [], [clips[0]]
    for i in range(1, len(clips) + 1):
        if i < len(clips) and trans[i - 1] in CUTS:
            run_.append(clips[i]); continue
        if len(run_) == 1:
            groups.append(run_[0])
        else:
            lst = os.path.join(tmp, f"g{len(groups)}.txt")
            open(lst, "w").write("".join(f"file '{p}'\n" for p, _ in run_))
            out = os.path.join(tmp, f"g{len(groups)}.mov")
            run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])
            groups.append((out, sum(d for _, d in run_)))
        if i < len(clips):
            gtrans.append(trans[i - 1]); run_ = [clips[i]]
    return groups, gtrans


def xfade_graph(clips, r, trans=None):
    """Filter-graph lines that join the clips with transitions. Returns (lines, vlabel, alabel, total, starts)."""
    if len(clips) == 1:
        return [], "[0:v]", "[0:a]", clips[0][1], [0.0]
    trans = trans or pick_transitions(r, len(clips))
    td0 = float(r.get("transition_duration", 0.6))
    parts, vprev, aprev, off, starts = [], "[0:v]", "[0:a]", 0.0, [0.0]
    for i in range(1, len(clips)):
        t = trans[i - 1]
        if t in CUTS:
            t, td = "fade", 0.04
        else:
            td = min(td0, clips[i - 1][1] / 2.5, clips[i][1] / 2.5)
        off += clips[i - 1][1] - td
        starts.append(off)
        parts.append(f"{vprev}[{i}:v]xfade=transition={t}:duration={td:.3f}:offset={off:.3f}[xv{i}]")
        parts.append(f"{aprev}[{i}:a]acrossfade=d={td:.3f}[xa{i}]")
        vprev, aprev = f"[xv{i}]", f"[xa{i}]"
    return parts, vprev, aprev, off + clips[-1][1], starts


# ---------------------------------------------------------------- text (ASS)
def ass_time(t):
    t = max(0, t); h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def parse_srt(path):
    txt = open(path, encoding="utf-8-sig").read()
    items = []
    for block in re.split(r"\n\s*\n", txt.strip()):
        lines = block.strip().splitlines()
        for i, l in enumerate(lines):
            m = re.match(r"(\S+)\s*-->\s*(\S+)", l)
            if m:
                f = lambda x: t2s(x.replace(",", "."))
                items.append({"start": f(m.group(1)), "end": f(m.group(2)), "text": "\n".join(lines[i + 1:])})
                break
    return items


def esc(t):
    t = str(t)
    if re.search(r"[֐-׿]", t):  # Hebrew: force right-to-left so ! ( ) sit correctly
        t = "\n".join("‏" + l + "‏" for l in t.split("\n"))
    return t.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


ANIM = {
    "pop": "\\fad(150,250)\\fscx40\\fscy40\\t(0,180,\\fscx112\\fscy112)\\t(180,300,\\fscx100\\fscy100)",
    "bounce": "\\fad(100,250)\\fscx30\\fscy30\\t(0,120,\\fscx125\\fscy125)\\t(120,220,\\fscx92\\fscy92)\\t(220,300,\\fscx100\\fscy100)",
    "fade": "\\fad(400,400)",
    "slide": "\\fad(200,300)",
    "zoom": "\\fad(300,300)\\fscx85\\fscy85\\t(0,{d},\\fscx110\\fscy110)",
}


def _bare(w):
    return re.sub(r"[^\w\u0590-\u05FF']", "", w).lower()


def word_chunks(seg, max_words=3, max_chars=16):
    """Split a subtitle into short bursts that follow the speech.
    Returns (start, end, text, is_key, words) where words = [(start, end, word), ...]: exact times when the
    transcript has word timings, else spread by word length. The segment's key word ("emphasis") gets a burst of
    its own so it can be shown big."""
    s, e = t2s(seg["start"]), t2s(seg["end"])
    if seg.get("words"):
        ws = [(t2s(w["start"]), t2s(w["end"]), w["word"]) for w in seg["words"] if str(w["word"]).strip()]
    else:
        txt = str(seg["text"]).split()
        tot = sum(len(w) + 2 for w in txt) or 1
        ws, t = [], s
        for w in txt:
            d = (e - s) * (len(w) + 2) / tot; ws.append((t, t + d, w)); t += d
    if not ws: return []
    keys = seg.get("emphasis") or []
    if isinstance(keys, str): keys = [keys]
    keys = {_bare(k) for k in keys if _bare(k)}
    is_key = lambda w: _bare(w) in keys
    groups, i = [], 0
    while i < len(ws):
        if is_key(ws[i][2]):
            grp = [ws[i]]
        else:
            grp = []
            for w in ws[i:i + max_words]:
                if is_key(w[2]) or (grp and (len(" ".join(x[2] for x in grp + [w])) > max_chars
                                              or w[0] - grp[-1][1] > 0.3)): break
                grp.append(w)
                if re.search(r"[,.!?:;]$", w[2]): break
        key = len(grp) == 1 and is_key(grp[0][2])
        if groups and not key and not groups[-1][1] and len(grp) == 1 and len(_bare(grp[0][2])) <= 3:
            groups[-1][0].extend(grp)   # a lonely little word ("לי", "את") joins the burst before it
        else:
            groups.append([grp, key])
        i += len(grp)
    out = []
    for k, (grp, key) in enumerate(groups):
        b0 = grp[0][0] if k else min(s, grp[0][0])
        b1 = groups[k + 1][0][0][0] if k + 1 < len(groups) else max(e, grp[-1][1])
        if b1 - grp[-1][1] > 0.6: b1 = grp[-1][1] + 0.35   # don't hold text on screen through a pause
        out.append((b0, max(b1, b0 + 0.12), " ".join(w[2] for w in grp), key, grp))
    return out


def build_ass(r, base, W, H, total, path):
    font = {"heebo": "Heebo Black", "rubik": "Rubik"}.get(str(r.get("font", "Heebo")).lower(), r.get("font"))
    bold = -1 if font == "Rubik" else 0
    u = min(W, H) / 1080
    vert = H > W
    sub_style = r.get("subtitle_style", "words" if vert else "box")
    sub_y = int(H * (0.24 if vert else 0.07))
    S = lambda size, prim, back, border, outl, shad, align, mv, oc="&H00000000": (
        f"{font},{int(size*u)},{prim},&H000000FF,{oc},{back},{bold},0,0,0,100,100,0,0,{border},"
        f"{outl*u:.0f},{shad*u:.0f},{align},70,70,{mv},-1")
    styles = {
        "Title": S(100, "&H00FFFFFF", "&H64000000", 1, 6, 3, 5, 0),
        "Hook": S(86, "&H00FFFFFF", "&H00000000", 3, 22, 0, 5, 0, "&H00249A1E"),
        "Text": S(72, "&H00FFFFFF", "&H64000000", 1, 5, 2, 5, 0),
        "SubBox": S(58, "&H00FFFFFF", "&H50000000", 3, 14, 0, 2, sub_y),
        "SubOutline": S(62, "&H00FFFFFF", "&H80000000", 1, 5, 2, 2, sub_y),
        "SubReels": S(78, "&H0000E5FF", "&H80000000", 1, 7, 3, 2, sub_y),
        "SubWords": S(90, "&H00FFFFFF", "&H90000000", 1, 8, 3, 2, sub_y),
        "SubKey": S(150, KEY_COLOR, "&H90000000", 1, 10, 4, 2, sub_y),
        "LowerT": S(66, "&H00FFFFFF", "&H00000000", 3, 18, 0, 1, 0, "&H00A0501E"),
        "LowerS": S(46, "&H00202020", "&H00000000", 3, 12, 0, 1, 0, "&H0000D7FF"),
    }
    sub_name = {"box": "SubBox", "outline": "SubOutline", "reels": "SubReels", "words": "SubWords"}.get(sub_style, "SubBox")
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding\n" + "".join(f"Style: {k},{v}\n" for k, v in styles.items()) +
            "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    ev = []
    posmap = {"top": int(H * 0.14), "center": H // 2, "bottom": int(H * 0.8), "hook": int(H * 0.6)}

    def text_event(t, style, layer, default_pos):
        s = t2s(t.get("start", 0)); e = t2s(t.get("end", s + 3))
        y = posmap.get(t.get("position", default_pos), posmap[default_pos])
        sc = t.get("size", 1)
        col = f"\\c{hexcolor(t['color'])}" if t.get("color") else ""
        anim = t.get("anim", "pop")
        place = f"\\move({W + W // 2},{y},{W // 2},{y},0,350)" if anim == "slide" else f"\\pos({W // 2},{y})"
        a = ANIM.get(anim, ANIM["pop"]).replace("{d}", str(int((e - s) * 1000)))
        size = f"\\fs{int(float(styles[style].split(',')[1]) * sc)}" if sc != 1 else ""
        ev.append(f"Dialogue: {layer},{ass_time(s)},{ass_time(e)},{style},,0,0,0,,{{\\an5{place}{size}{a}{col}}}{esc(t['text'])}")

    if r.get("title"):
        if vert:   # social video: the opening hook in a green box, below the face and above the subtitles
            text_event({"end": 3.5, "anim": "bounce", **r["title"], "position": "hook"}, "Hook", 3, "hook")
        else:
            text_event({"position": "center", "end": 3.5, **r["title"]}, "Title", 3, "center")
    for t in r.get("texts", []):
        text_event(t, "Text", 2, "top")
    for lt in r.get("lower_thirds", []):
        s = t2s(lt.get("start", 1)); e = t2s(lt.get("end", s + 5))
        x, y = int(W * 0.06), int(H * (0.78 if vert else 0.82))
        ev.append(f"Dialogue: 2,{ass_time(s)},{ass_time(e)},LowerT,,0,0,0,,{{\\an1\\move({-W // 2},{y},{x},{y},0,350)\\fad(0,300)}}{esc(lt['text'])}")
        if lt.get("subtext"):
            y2 = y + int(96 * u)
            ev.append(f"Dialogue: 2,{ass_time(s + 0.25)},{ass_time(e)},LowerS,,0,0,0,,{{\\an1\\move({-W // 2},{y2},{x},{y2},0,350)\\fad(0,300)}}{esc(lt['subtext'])}")
    subs = r.get("subtitles")
    if isinstance(subs, str): subs = parse_srt(os.path.join(base, subs))
    for sb in subs or []:
        if sub_name == "SubWords":
            # house style: short white bursts with a dark outline; the key word pops alone, big and green
            for s, e, txt, key, wds in word_chunks(sb):
                if not key and len(wds) > 1 and r.get("karaoke", True):
                    # karaoke: the word being spoken lights up (exact when the transcript has word timings)
                    for k, (w0, w1, _) in enumerate(wds):
                        a0 = s if k == 0 else w0
                        a1 = e if k == len(wds) - 1 else wds[k + 1][0]
                        if a1 - a0 < 0.02: continue
                        parts = [esc(w) if j != k else f"{{\\c{KARAOKE_COLOR}}}{esc(w)}{{\\c&H00FFFFFF&}}"
                                 for j, (_, _, w) in enumerate(wds)]
                        pop = "\\fscx85\\fscy85\\t(0,80,\\fscx100\\fscy100)" if k == 0 else ""
                        ev.append(f"Dialogue: 0,{ass_time(a0)},{ass_time(a1)},SubWords,,0,0,0,,{{{pop}}}" + " ".join(parts))
                    continue
                if key:
                    ev.append(f"Dialogue: 1,{ass_time(s)},{ass_time(e)},SubKey,,0,0,0,,"
                              f"{{\\fscx55\\fscy55\\t(0,110,\\fscx112\\fscy112)\\t(110,200,\\fscx100\\fscy100)}}{esc(txt)}")
                else:
                    ev.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},SubWords,,0,0,0,,"
                              f"{{\\fscx85\\fscy85\\t(0,80,\\fscx100\\fscy100)}}{esc(txt)}")
        else:
            ev.append(f"Dialogue: 0,{ass_time(t2s(sb['start']))},{ass_time(t2s(sb['end']))},{sub_name},,0,0,0,,{esc(sb['text'])}")
    if r.get("outro"):
        o = r["outro"]; d = float(o.get("duration", 3))
        ev.append(f"Dialogue: 3,{ass_time(total - d + 0.2)},{ass_time(total)},Title,,0,0,0,,{{\\an5\\pos({W // 2},{H // 2}){ANIM['bounce']}}}{esc(o.get('text', ''))}")
        if o.get("subtext"):
            ev.append(f"Dialogue: 3,{ass_time(total - d + 0.5)},{ass_time(total)},Text,,0,0,0,,{{\\an5\\pos({W // 2},{int(H * 0.6)})\\fad(300,0)\\c&H0000E5FF&}}{esc(o['subtext'])}")
    open(path, "w", encoding="utf-8").write(head + "\n".join(ev) + "\n")
    return bool(ev)


# ---------------------------------------------------------------- final pass (join + grade + text + logo + music)
def subtitle_items(r, base):
    subs = r.get("subtitles")
    if isinstance(subs, str): subs = parse_srt(os.path.join(base, subs))
    return subs or []


def key_moments(r, base):
    """(start, end) of every key word that pops on screen (the green ones)."""
    if r.get("subtitle_style", "words") != "words": return []
    out = []
    for sb in subtitle_items(r, base):
        for s, e, _, key, _ in word_chunks(sb):
            if key: out.append((s, e))
    return out


def _sfx_whoosh(sr, d=0.55):
    n = int(sr * d); t = np.arange(n) / sr
    x = np.random.default_rng(7).standard_normal(n)
    # noise swept through a moving band-pass: a soft "whoosh"
    out, lp, bp = np.zeros(n), 0.0, 0.0
    for i in range(n):
        f = 400 + 3200 * np.sin(np.pi * t[i] / d) ** 2
        a = 2 * np.pi * f / sr
        lp += a * (x[i] - lp); bp += a * (lp - bp)
        out[i] = lp - bp
    env = np.sin(np.pi * t / d) ** 2
    return out * env / (np.abs(out).max() + 1e-9)


def _sfx_pop(sr, d=0.11):
    t = np.arange(int(sr * d)) / sr
    f = 1400 * np.exp(-t * 25) + 380
    return np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-t * 38)


def sfx_track(events, total, path, sr=48000):
    """One audio file with all the small sound effects (whoosh on transitions, pop on key words)."""
    import wave
    buf = np.zeros(int(sr * (total + 1)))
    snd = {"whoosh": (_sfx_whoosh(sr), 0.30), "pop": (_sfx_pop(sr), 0.16)}
    for kind, at in events:
        x, vol = snd[kind]
        i = int(max(0, at - (len(x) / sr / 2 if kind == "whoosh" else 0)) * sr)
        j = min(len(buf), i + len(x)); buf[i:j] += x[: j - i] * vol
    pcm = (np.clip(buf, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(np.repeat(pcm, 2).tobytes())


def finish(clips, r, base, W, H, tmp, out, enc):
    inputs = []
    trans = pick_transitions(r, len(clips))
    if r.get("outro") and trans and trans[-1] in CUTS: trans[-1] = "fade"
    clips, trans = glue_cuts(clips, trans, tmp)
    for p, _ in clips: inputs += ["-i", p]
    fc, v, a, total, starts = xfade_graph(clips, r, trans)
    idx = len(clips)
    look = r.get("look")
    if look in LOOKS:
        fc.append(f"{v}{LOOKS[look]}[vg]"); v = "[vg]"
    keys = key_moments(r, base)
    if keys and r.get("key_zoom", True):   # a quick punch-in on every key word, in sync with the green word
        en = "+".join(f"between(t,{a:.2f},{b + 0.25:.2f})" for a, b in keys)
        zw, zh = int(W * 1.08) // 2 * 2, int(H * 1.08) // 2 * 2
        fc.append(f"{v}split[kz0][kz1]")
        fc.append(f"[kz1]scale={zw}:{zh},crop={W}:{H}:{(zw - W) // 2}:{int((zh - H) * 0.35)}[kz2]")
        fc.append(f"[kz0][kz2]overlay=0:0:enable='{en}'[vk]"); v = "[vk]"
    ass = os.path.join(tmp, "t.ass")
    if build_ass(r, base, W, H, total, ass):
        fc.append(f"{v}subtitles='{ffpath(ass)}':fontsdir='{ffpath(FONTS)}'[vs]"); v = "[vs]"
    if r.get("logo"):
        lg = r["logo"]; inputs += ["-i", os.path.join(base, lg["file"])]
        lw = int(min(W, H) * float(lg.get("size", 0.14)) * (1.25 if W > H else 1))
        m = int(min(W, H) * 0.04)
        top = int(H * 0.06) if H > W else m
        pos = {"top-right": f"W-w-{m}:{top}", "top-left": f"{m}:{top}", "bottom-right": f"W-w-{m}:H-h-{m}",
               "bottom-left": f"{m}:H-h-{m}"}.get(lg.get("position", "top-right"), f"W-w-{m}:{top}")
        fc.append(f"[{idx}:v]scale={lw}:-1,format=rgba,colorchannelmixer=aa={lg.get('opacity', 0.92)}[lg]")
        fc.append(f"{v}[lg]overlay={pos}[vl]"); v = "[vl]"; idx += 1
    if r.get("progress_bar"):
        bh = max(6, int(min(W, H) * 0.008))
        fc.append(f"color=c=0xFFD34D:s={W}x{bh}:r={FPS}[pb]")
        fc.append(f"{v}[pb]overlay=x='-w+w*t/{total:.3f}':y=H-h:shortest=1[vp]"); v = "[vp]"
    fi, fo = float(r.get("fade_in", 0.4)), float(r.get("fade_out", 0.6))
    vf = []
    if fi: vf.append(f"fade=t=in:st=0:d={fi}")
    if fo: vf.append(f"fade=t=out:st={max(0, total - fo):.3f}:d={fo}")
    if vf: fc.append(f"{v}{','.join(vf)}[vf]"); v = "[vf]"
    if r.get("voiceover"):   # narration over the footage (the music below ducks under it)
        vo = r["voiceover"]; inputs += ["-i", os.path.join(base, vo["file"])]
        fc.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume={vo.get('volume', 1.0)},"
                  f"apad,atrim=0:{total:.3f}[vo]")
        fc.append(f"{a}[vo]amix=inputs=2:duration=first:normalize=0[avo]"); a = "[avo]"; idx += 1
    if r.get("music"):
        mu = r["music"]; inputs += ["-stream_loop", "-1", "-i", os.path.join(base, mu["file"])]
        mfo = float(mu.get("fade_out", 3))
        fc.append(f"[{idx}:a]atrim=start={t2s(mu.get('start', 0)) or 0},asetpts=PTS-STARTPTS,atrim=0:{total:.3f},"
                  f"aresample=48000,aformat=channel_layouts=stereo,volume={mu.get('volume', 0.18)},"
                  f"afade=t=in:d=1,afade=t=out:st={max(0, total - mfo):.3f}:d={mfo}[mu]")
        if mu.get("duck", True):  # music goes down automatically while someone speaks
            fc.append(f"{a}asplit[sp1][sp2]")
            fc.append("[mu][sp2]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[mud]")
            fc.append("[sp1][mud]amix=inputs=2:duration=first:normalize=0[am]")
        else:
            fc.append(f"{a}[mu]amix=inputs=2:duration=first:normalize=0[am]")
        a = "[am]"; idx += 1
    if r.get("sfx", True):   # light sound design, like a professional edit
        ev = [("whoosh", starts[i] + min(float(r.get("transition_duration", 0.6)), 0.6) / 2)
              for i in range(1, len(starts)) if trans[i - 1] not in CUTS]
        ev += [("pop", a0) for a0, _ in keys]
        if r.get("title"): ev.append(("whoosh", t2s(r["title"].get("start", 0)) or 0.15))
        if ev:
            sfx = os.path.join(tmp, "sfx.wav"); sfx_track(ev, total, sfx)
            inputs += ["-i", sfx]
            fc.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo[sx]")
            fc.append(f"{a}[sx]amix=inputs=2:duration=first:normalize=0[asx]"); a = "[asx]"; idx += 1
    if fo: fc.append(f"{a}afade=t=out:st={max(0, total - fo):.3f}:d={fo}[af]"); a = "[af]"
    fc.append(f"{a}loudnorm=I=-15:TP=-1.5:LRA=11,aresample=48000[ao]"); a = "[ao]"
    if v.startswith("[") and v[1:-1].count(":"):  # raw input label -> pass through a named filter
        fc.append(f"{v}null[vn]"); v = "[vn]"
    run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", v, "-map", a,
         "-t", f"{total:.3f}", "-c:v", "libx264", *enc, "-profile:v", "high", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
    return total


def thumbnail(video, r, base, W, H, tmp, out):
    th = r.get("thumbnail") or {}
    frame = os.path.join(tmp, "frame.png")
    run(["ffmpeg", "-y", "-ss", str(t2s(th.get("time", 1)) or 1), "-i", video, "-frames:v", "1", frame])
    if not th.get("text"):
        run(["ffmpeg", "-y", "-i", frame, "-q:v", "2", out]); return
    ass = os.path.join(tmp, "thumb.ass")
    build_ass({"font": r.get("font", "Heebo")}, base, W, H, 10, ass)
    u = min(W, H) / 1080
    lines = [f"Dialogue: 1,0:00:00.00,0:00:10.00,Title,,0,0,0,,{{\\an5\\pos({W // 2},{int(H * 0.42)})\\fs{int(140 * u)}\\bord{11 * u:.0f}}}{esc(th['text'])}"]
    if th.get("subtext"):
        lines.append(f"Dialogue: 1,0:00:00.00,0:00:10.00,Text,,0,0,0,,{{\\an5\\pos({W // 2},{int(H * 0.62)})\\c&H0000E5FF&\\bord{8 * u:.0f}}}{esc(th['subtext'])}")
    open(ass, "a", encoding="utf-8").write("\n".join(lines) + "\n")
    vf = f"eq=contrast=1.12:saturation=1.25:brightness=0.02,vignette=PI/5,subtitles='{ffpath(ass)}':fontsdir='{ffpath(FONTS)}'"
    run(["ffmpeg", "-y", "-i", frame, "-vf", vf, "-frames:v", "1", "-q:v", "2", out])


def preview(video, W, H, out):
    """Watermarked copy the customer sees before paying: a small semi-transparent stamp that jumps
    to a new place every few seconds (owner wants it small, moving, not hiding the video)."""
    pw, ph = (720, int(720 * H / W)) if W <= H else (int(720 * W / H), 720)
    pw -= pw % 2; ph -= ph % 2
    dur = probe(video)[0] or 1
    rlm = "\u200f"
    small = rlm + "נחמן הפקות · תצוגה מקדימה" + rlm
    big = rlm + "תצוגה מקדימה" + rlm + "\\N" + rlm + "נחמן הפקות" + rlm
    fs_small = max(18, int(min(pw, ph) / 20)); fs_big = max(22, int(min(pw, ph) / 16))
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {pw}\nPlayResY: {ph}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Grid,Heebo Black,{fs_small},&HA0FFFFFF,&H00FFFFFF,&HC0000000,&H00000000,0,0,0,0,100,100,0,0,1,1.2,0,5,0,0,0,-1\n"
            f"Style: Big,Heebo Black,{fs_big},&H40FFFFFF,&H00FFFFFF,&H80000000,&H00000000,0,0,0,0,100,100,0,0,1,3,0,5,0,0,0,-1\n"
            "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    ev = []
    end = ass_time(dur + 1)
    # a small stamp that jumps to a new spot every 3 seconds, so it can't be cropped out but hides little
    spots = [(0.25, 0.2), (0.75, 0.8), (0.75, 0.2), (0.5, 0.3), (0.8, 0.5), (0.25, 0.4), (0.75, 0.4)]  # away from subtitles (center/bottom)
    t, k = 0.0, 0
    while t < dur:
        fx, fy = spots[k % len(spots)]; k += 1
        ev.append(f"Dialogue: 2,{ass_time(t)},{ass_time(min(dur + 1, t + 3))},Big,,0,0,0,,"
                  f"{{\\pos({int(pw * fx)},{int(ph * fy)})\\frz{-12 if k % 2 else 12}\\fad(200,200)}}{big}")
        t += 3
    ass = os.path.join(os.path.dirname(out) or ".", ".wm.ass")
    open(ass, "w", encoding="utf-8").write(head + "\n".join(ev) + "\n")
    vf = f"scale={pw}:{ph},subtitles='{ffpath(ass)}':fontsdir='{ffpath(FONTS)}'"
    run(["ffmpeg", "-y", "-i", video, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
         "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out])
    os.remove(ass)


def render(r, base, outdir, make_preview=False, log=print):
    global ENH
    ENH = (",highpass=f=70,afftdn=nf=-25,acompressor=threshold=-21dB:ratio=2.5:attack=8:release=150:makeup=2,"
           "equalizer=f=3200:t=q:w=1.3:g=2" if r.get("enhance_audio", True) else "")
    q = "4k" if str(r.get("quality", "hd")).lower() in ("4k", "uhd", "2160") else "hd"
    mult = 2 if q == "4k" else 1
    os.makedirs(outdir, exist_ok=True)
    name, made = r.get("name", "video"), []
    for fmt in r.get("formats", ["reels"]):
        W, H = SIZES[fmt][0] * mult, SIZES[fmt][1] * mult
        tmp = tempfile.mkdtemp(prefix=f"ve-{fmt}-")
        log(f"[{fmt}] {W}x{H}: preparing {len(r['clips'])} clips")
        clips = []
        for i, c in enumerate(r["clips"]):
            clips.append(norm_clip(c, base, W, H, r, tmp, i))
            log(f"[{fmt}] clip {i + 1}/{len(r['clips'])} ready")
        if r.get("outro"): clips.append(outro_clip(r["outro"], W, H, tmp))
        out = os.path.join(outdir, f"{name}-{fmt}.mp4")
        log(f"[{fmt}] final render")
        total = finish(clips, r, base, W, H, tmp, out, FINAL[q])
        item = {"format": fmt, "video": out, "duration": round(total, 2), "width": W, "height": H}
        if r.get("thumbnail") is not False:
            th = os.path.join(outdir, f"{name}-{fmt}-thumbnail.jpg")
            thumbnail(out, r, base, W, H, tmp, th); item["thumbnail"] = th
        if make_preview:
            pv = os.path.join(outdir, f"{name}-{fmt}-preview.mp4")
            preview(out, W, H, pv); item["preview"] = pv
        made.append(item)
        shutil.rmtree(tmp, ignore_errors=True)
        log(f"[{fmt}] done")
    json.dump(made, open(os.path.join(outdir, "manifest.json"), "w"), ensure_ascii=False, indent=1)
    return made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("recipe"); ap.add_argument("--out"); ap.add_argument("--preview", action="store_true")
    args = ap.parse_args()
    r = json.load(open(args.recipe, encoding="utf-8"))
    base = os.path.dirname(os.path.abspath(args.recipe))
    render(r, base, args.out or os.path.join(base, "out"), args.preview, lambda m: print(m, flush=True))


if __name__ == "__main__":
    main()
