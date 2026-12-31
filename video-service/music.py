"""Background music from a big free library, picked automatically.

Openverse (by WordPress) indexes openly licensed music from Jamendo, ccMixter, Freesound, Wikimedia...
We only take licences that allow commercial use AND editing without forcing a licence on the video:
CC0, Public Domain and CC BY. CC BY needs a credit line, which we return so it goes into the order summary.

    name, credit = music.fetch("calm piano", 45, media_dir, log=print)
"""
import json, os, random, re, urllib.parse, urllib.request

API = "https://api.openverse.org/v1/audio/"
LICENSES = "cc0,pdm,by"
UA = {"User-Agent": "video-editor/1.0 (+https://github.com)"}


def _get(url, timeout=60):
    import time, urllib.error
    for attempt in range(4):   # the free library rate-limits anonymous use: wait and retry
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 502, 503) or attempt == 3: raise
            time.sleep(min(30, int(e.headers.get("Retry-After") or 0) or 10 * (attempt + 1)))


def search(query, page_size=20):
    q = urllib.parse.urlencode({"q": query, "category": "music", "license": LICENSES, "mature": "false",
                                "page_size": page_size})
    return json.loads(_get(f"{API}?{q}")).get("results", [])


def _credit(t):
    if t.get("attribution"):
        return t["attribution"]
    lic = (t.get("license") or "").upper()
    return f'"{t.get("title", "")}" by {t.get("creator", "unknown")} ({lic} {t.get("license_version", "")})'.strip()


def fetch(query, seconds, dest_dir, log=print, seed=None):
    """Download a fitting track (at least ~half the video long; it loops if shorter).
    Returns (file name relative to dest_dir's parent media dir, credit text or "") or (None, "")."""
    rnd = random.Random(seed)
    tried = []
    for q in [query, " ".join(query.split()[:2]), "background instrumental"]:
        if not q or q in tried: continue
        tried.append(q)
        try:
            res = search(q)
        except Exception as e:
            log(f"music library search failed: {e}"); return None, ""
        res = [t for t in res if t.get("url") and (t.get("license") or "").lower() in LICENSES.split(",")
               and (t.get("duration") or 0) / 1000 >= min(60, max(20, seconds * 0.5))
               and (t.get("duration") or 0) / 1000 <= 900]
        if not res: continue
        pick = rnd.choice(res[:6])
        ext = os.path.splitext(urllib.parse.urlparse(pick["url"]).path)[1].lower()
        ext = ext if ext in (".mp3", ".ogg", ".wav", ".flac", ".m4a") else ".mp3"
        os.makedirs(dest_dir, exist_ok=True)
        name = "stock_" + re.sub(r"[^\w]+", "_", pick.get("title", "track"))[:40] + ext
        path = os.path.join(dest_dir, name)
        try:
            open(path, "wb").write(_get(pick["url"], timeout=180))
        except Exception as e:
            log(f"music download failed: {e}"); continue
        if os.path.getsize(path) < 50_000: continue
        lic = pick.get("license", "").lower()
        log(f"music: {pick.get('title')} by {pick.get('creator')} ({lic}) for '{q}'")
        return name, ("" if lic in ("cc0", "pdm") else _credit(pick))
    return None, ""
