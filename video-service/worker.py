#!/usr/bin/env python3
"""Render worker (runs on GitHub Actions). Takes queued orders from the Google Apps Script backend,
edits them with ai.py + edit.py and uploads the results back to the order's Drive folder.

env: BACKEND_URL (Apps Script web-app URL), WORKER_SECRET, [GEMINI_API_KEY - else taken from the backend], [TIME_BUDGET_MIN=330]
"""
import json, os, shutil, sys, time, traceback, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ai, edit, generate

URL = os.environ["BACKEND_URL"]
SECRET = os.environ["WORKER_SECRET"]
T0 = time.time()
BUDGET = float(os.environ.get("TIME_BUDGET_MIN", "330")) * 60
WORK = os.environ.get("WORK_DIR", os.path.join(os.getcwd(), "work"))


def call(action, **kw):
    body = json.dumps({"action": action, "secret": SECRET, **kw}).encode()
    for attempt in range(5):
        try:
            req = urllib.request.Request(URL, data=body, headers={"Content-Type": "text/plain;charset=utf-8"})
            with urllib.request.urlopen(req, timeout=120) as r:  # Apps Script answers after a redirect
                res = json.loads(r.read().decode())
            if not res.get("ok", True): raise RuntimeError(res.get("error"))
            return res
        except Exception as e:
            if attempt == 4: raise
            print(f"backend {action} failed ({e}), retrying", flush=True); time.sleep(10 * (attempt + 1))


class Drive:
    def __init__(self): self.tok, self.at = None, 0

    def token(self):
        if time.time() - self.at > 40 * 60:
            self.tok = call("worker_token")["token"]; self.at = time.time()
        return self.tok

    def download(self, fid, dest):
        req = urllib.request.Request(f"https://www.googleapis.com/drive/v3/files/{fid}?alt=media",
                                     headers={"Authorization": f"Bearer {self.token()}"})
        with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 8 << 20)

    def upload(self, path, folder, mime):
        size = os.path.getsize(path)
        meta = json.dumps({"name": os.path.basename(path), "parents": [folder]}).encode()
        req = urllib.request.Request("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
                                     data=meta, method="POST", headers={
                                         "Authorization": f"Bearer {self.token()}",
                                         "Content-Type": "application/json; charset=UTF-8",
                                         "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
        with urllib.request.urlopen(req, timeout=120) as r:
            loc = r.headers["Location"]
        chunk, off = 32 << 20, 0
        with open(path, "rb") as f:
            while off < size:
                data = f.read(chunk)
                end = off + len(data) - 1
                req = urllib.request.Request(loc, data=data, method="PUT", headers={
                    "Content-Length": str(len(data)), "Content-Range": f"bytes {off}-{end}/{size}"})
                try:
                    with urllib.request.urlopen(req, timeout=600) as r:
                        return json.loads(r.read().decode())["id"]
                except urllib.error.HTTPError as e:
                    if e.code != 308: raise
                off = end + 1
        raise RuntimeError("upload did not finish")


def process(job, drive):
    jid = job["id"]
    if job.get("gemini_key"): os.environ["GEMINI_API_KEY"] = job["gemini_key"]
    d = os.path.join(WORK, jid); media = os.path.join(d, "media"); out = os.path.join(d, "out")
    os.makedirs(os.path.join(media, "_library"), exist_ok=True)
    prog = lambda p, m: (print(f"[{jid}] {p}% {m}", flush=True), call("worker_progress", id=jid, progress=p, message=m))
    prog(3, "מוריד את החומרים")
    for f in job["files"]:
        drive.download(f["id"], os.path.join(media, f["name"]))
    # pieces uploaded through the fallback path: name.__part00000, name.__part00001 ...
    parts = {}
    for n in sorted(os.listdir(media)):
        m = __import__("re").match(r"(.+)\.__part(\d+)$", n)
        if m: parts.setdefault(m.group(1), []).append(n)
    for name, ps in parts.items():
        with open(os.path.join(media, name), "wb") as out_f:
            for pn in sorted(ps):
                with open(os.path.join(media, pn), "rb") as pf: shutil.copyfileobj(pf, out_f, 8 << 20)
                os.remove(os.path.join(media, pn))
    for f in job.get("music_library", []):
        drive.download(f["id"], os.path.join(media, "_library", f["name"]))
    prog(10, "הבינה המלאכותית צופה בחומרים ומתכננת את העריכה")
    order = {"request": job.get("request", ""), "formats": job.get("formats") or ["reels"],
             "quality": job.get("quality", "hd"), "name": "nachman-" + jid,
             "music_library": [f["name"] for f in job.get("music_library", [])]}
    if generate.is_generate_order(media, order["request"]):   # no materials, only an idea -> make the video
        prog(12, "כותב תסריט ומכין תמונות וקריינות")
        recipe = generate.make_recipe(order, media, log=lambda m: print(f"[{jid}] {m}", flush=True))
    else:
        recipe = ai.make_recipe(order, media, log=lambda m: print(f"[{jid}] {m}", flush=True))
    json.dump(recipe, open(os.path.join(d, "recipe.json"), "w"), ensure_ascii=False, indent=1)
    n_fmt = len(recipe["formats"]); done = [0]

    def log(m):
        print(f"[{jid}] {m}", flush=True)
        if m.endswith("done"): done[0] += 1
        if "clip" in m or "final" in m or m.endswith("done"):
            p = 20 + int(70 * done[0] / n_fmt)
            try: call("worker_progress", id=jid, progress=p, message="עורך: " + m)
            except Exception: pass
    made = edit.render(recipe, media, out, make_preview=True, log=log)
    prog(92, "מעלה את הסרטים המוכנים")
    outputs = []
    for m in made:
        outputs.append({"format": m["format"], "duration": m["duration"], "width": m["width"], "height": m["height"],
                        "videoId": drive.upload(m["video"], job["folderId"], "video/mp4"),
                        "previewId": drive.upload(m["preview"], job["folderId"], "video/mp4"),
                        "thumbId": drive.upload(m["thumbnail"], job["folderId"], "image/jpeg") if m.get("thumbnail") else ""})
    call("worker_done", id=jid, outputs=outputs, summary=recipe.get("summary_he", ""),
         recipe=json.dumps(recipe, ensure_ascii=False)[:40000])
    shutil.rmtree(d, ignore_errors=True)


def main():
    drive = Drive()
    while time.time() - T0 < BUDGET - 60 * 60:   # don't start a job with less than an hour left
        job = call("worker_next").get("job")
        if not job:
            print("no queued jobs", flush=True); return
        try:
            process(job, drive)
        except BaseException as e:
            traceback.print_exc()
            msg = f"{type(e).__name__}: {e}"[:900]
            try: call("worker_fail", id=job["id"], error=msg)
            except Exception: pass
            shutil.rmtree(os.path.join(WORK, job["id"]), ignore_errors=True)
            if isinstance(e, KeyboardInterrupt): raise


if __name__ == "__main__":
    main()
