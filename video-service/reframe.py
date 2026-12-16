"""Smart reframing: follow the subject (faces, then bodies, then motion) when a clip
is cropped to another aspect ratio, like a camera operator would.

analyze(src, start, dur, crop_w_frac, crop_h_frac) -> list of (t, x_frac, y_frac)
  x_frac / y_frac = top-left of the crop window as a fraction of the free room (0..1).
"""
import cv2, numpy as np

_C = cv2.data.haarcascades
FACE = cv2.CascadeClassifier(_C + "haarcascade_frontalface_default.xml")
PROFILE = cv2.CascadeClassifier(_C + "haarcascade_profileface.xml")
BODY = cv2.CascadeClassifier(_C + "haarcascade_upperbody.xml")
SAMPLE_FPS = 3
_FD = None


def _blaze():
    """MediaPipe BlazeFace full-range model (bundled in the face-detection-tflite wheel), run with LiteRT."""
    global _FD
    if _FD is None:
        try:
            import sys, types, math
            np.math = math  # fdlite still uses np.math
            if "tensorflow" not in sys.modules:
                from ai_edge_litert.interpreter import Interpreter
                tf = types.ModuleType("tensorflow"); tf.lite = types.SimpleNamespace(Interpreter=Interpreter)
                sys.modules["tensorflow"] = tf
            from fdlite import FaceDetection, FaceDetectionModel
            _FD = FaceDetection(model_type=FaceDetectionModel.FULL)
        except Exception as e:  # fall back to Haar cascades only
            print("reframe: BlazeFace unavailable:", e)
            _FD = False
    return _FD


def _detect(gray, rgb=None):
    h, w = gray.shape
    fd = _blaze()
    if fd and rgb is not None:
        from PIL import Image
        res = [d for d in fd(Image.fromarray(rgb)) if d.score > 0.55]
        if res:
            return [(int(d.bbox.xmin * w), int(d.bbox.ymin * h), int(d.bbox.width * w), int(d.bbox.height * h))
                    for d in res], "face"
    ms = max(18, int(min(w, h) * 0.06))
    for casc, kind in ((FACE, "face"), (PROFILE, "face")):
        r = casc.detectMultiScale(gray, 1.1, 5, minSize=(ms, ms))
        if len(r):
            return r, kind
    flipped = PROFILE.detectMultiScale(cv2.flip(gray, 1), 1.1, 5, minSize=(ms, ms))
    if len(flipped):
        return [(w - x - fw, y, fw, fh) for x, y, fw, fh in flipped], "face"
    r = BODY.detectMultiScale(gray, 1.08, 4, minSize=(ms * 2, ms * 2))
    if len(r):
        return r, "body"
    return [], None


def _subject_center(boxes, kind, w, h):
    boxes = sorted(boxes, key=lambda b: b[2] * b[3], reverse=True)
    main = boxes[0]
    # include other faces of similar size that sit close (two people talking)
    grp = [b for b in boxes if b[2] * b[3] > 0.45 * main[2] * main[3]]
    x0 = min(b[0] for b in grp); x1 = max(b[0] + b[2] for b in grp)
    y0 = min(b[1] for b in grp); y1 = max(b[1] + b[3] for b in grp)
    cx = (x0 + x1) / 2 / w
    # faces: keep eyes in upper third -> aim a bit below the face
    cy = ((y0 + y1) / 2 + (0.6 * (y1 - y0) if kind == "face" else 0)) / h
    return cx, cy


def analyze(src, start, dur, cw, ch):
    cap = cv2.VideoCapture(src)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000)
    step = max(1, int(round(fps / SAMPLE_FPS)))
    pts, prev, i, last_hist = [], None, 0, None
    cuts = set()
    while True:
        ok, frame = cap.read()
        if not ok: break
        t = i / fps
        if t > dur: break
        if i % step == 0:
            big = cv2.resize(frame, (640, int(640 * frame.shape[0] / frame.shape[1])))
            sm = cv2.resize(big, (320, int(320 * frame.shape[0] / frame.shape[1])))
            gray = cv2.equalizeHist(cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY))
            h, w = gray.shape
            hist = cv2.calcHist([sm], [0, 1, 2], None, [8, 8, 8], [0, 256] * 3)
            hist = cv2.normalize(hist, None).flatten()
            if last_hist is not None and cv2.compareHist(last_hist, hist, cv2.HISTCMP_BHATTACHARYYA) > 0.45:
                cuts.add(len(pts))
            last_hist = hist
            boxes, kind = _detect(gray, cv2.cvtColor(big, cv2.COLOR_BGR2RGB))
            if kind:
                c = _subject_center(boxes, kind, w, h); conf = 1.0 if kind == "face" else 0.6
            elif prev is not None:  # motion centroid as a weak hint
                diff = cv2.GaussianBlur(cv2.absdiff(gray, prev), (9, 9), 0)
                m = cv2.moments((diff > 18).astype(np.uint8))
                c = (m["m10"] / m["m00"] / w, m["m01"] / m["m00"] / h) if m["m00"] > w * h * 0.01 else None
                conf = 0.25
            else:
                c, conf = None, 0
            pts.append((t, c, conf))
            prev = gray
        i += 1
    cap.release()
    return _smooth(pts, cuts, cw, ch)


def _smooth(pts, cuts, cw, ch):
    """Camera-operator smoothing: dead zone, eased moves, hard jump only on scene cuts."""
    if not pts:
        return [(0.0, 0.5, 0.5)]
    # fill gaps: hold last good subject; default centre
    xs, ys, last = [], [], (0.5, 0.42)
    for k, (t, c, conf) in enumerate(pts):
        if k in cuts and c is None: last = (0.5, 0.42)
        if c is not None and conf >= 0.25: last = c if conf > 0.5 else (0.7 * last[0] + 0.3 * c[0], last[1])
        xs.append(last[0]); ys.append(last[1])
    # median filter removes detector flicker
    def med(a, r=3):
        return [float(np.median(a[max(0, i - r):i + r + 1])) for i in range(len(a))]
    xs, ys = med(xs), med(ys)
    out, cx, cy = [], xs[0], ys[0]
    dz_x, dz_y = cw * 0.18, ch * 0.18          # dead zone (fraction of full frame)
    vmax = 0.45 / SAMPLE_FPS                    # max pan speed: 35% of frame per second
    for k, (t, _, _) in enumerate(pts):
        tx, ty = xs[k], ys[k]
        if k in cuts:
            cx, cy = tx, ty
        else:
            for axis in (0, 1):
                cur, tgt, dz = (cx, tx, dz_x) if axis == 0 else (cy, ty, dz_y)
                d = tgt - cur
                if abs(d) > dz:
                    mv = max(-vmax, min(vmax, (d - np.sign(d) * dz) * 0.5))
                    cur += mv
                if axis == 0: cx = cur
                else: cy = cur
        # convert centre -> top-left fraction of free room
        fx = 0.5 if cw >= 0.999 else min(1, max(0, (cx - cw / 2) / (1 - cw)))
        fy = 0.5 if ch >= 0.999 else min(1, max(0, (cy - ch / 2) / (1 - ch)))
        out.append((t, fx, fy))
    return out
