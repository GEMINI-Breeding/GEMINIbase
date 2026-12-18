"""
Crop classifier: count objects by sorting a fixed detector's boxes.

A detector that already finds the object roughly (a model trained elsewhere,
an earlier version, a zero-shot model saved as weights) proposes boxes at a
low confidence; a small classifier on image features of each box decides
which are the object. Only the classifier is trained, from the labeled set,
so a new model takes minutes instead of a detector's training run, and needs
no GPU. Replays on hand-checked cowpea flower plots reached the count error
of a detector trained on every labeled plot after about 300 labeling
decisions.

The model is one file, saved where trained weights go (``Models/weights/
<time>-<name>.pt``), so it is listed, picked and run like any other model.
It is a plain torch dict (``gemi_crop_classifier``), not an Ultralytics
checkpoint; the ML worker recognizes it before loading weights.

Features of a box (1049 values): CLIP ViT-B/32 image features of a tight
crop (1.2 times the box) and a wide one (4 times), and a color histogram of
the box (hue 12, saturation 6, value 6 bins). Training adds augmented views
(box shifted and resized, brightness 0.6-1.4, contrast and saturation
0.8-1.2, a small hue shift, flips and quarter turns): every view of each
object, one view of a quarter of the other boxes. Scoring averages the
classifier over four views (as is, mirrored both ways, turned 180 degrees).
Both together lowered the count error the most in the replays; either alone
did not.

TRAIN_MODEL parameters for this kind (``kind: "crop_classifier"``):
    coco_path                the labeled set (as for a detector). Every image
                             in it counts as fully labeled: its boxes the
                             objects, everything else not.
    proposer_weights_path    the detector whose boxes are sorted (.pt in
                             storage); or base_weights_path of an earlier
                             crop classifier, whose detector is reused
    proposer_floor           its confidence floor (default 0.01)
    proposer_top             boxes kept per image, most confident first (400)
    name, version_of, label_sets   as for a detector
"""
from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

MARK = "gemi_crop_classifier"
CLIP_ID = "openai/clip-vit-base-patch32"
FLOOR = 0.01
TOP = 400
VIEWS = 4          # augmented views of each object in training
NEG_SHARE = 0.25   # share of the other boxes that get one augmented view
SCALE = 20.0       # the logistic's input scale (features are unit length)
TTA = ("none", "lr", "tb", "rot180")
GEOMS = ("none", "lr", "tb", "rot180", "rot90", "rot270", "transpose", "transverse")
MIN_DATE_PLOTS, MIN_DATE_OBJECTS = 4, 10   # as the app's per-date thresholds

Box = Tuple[float, float, float, float]


# ---------------------------------------------------------------------------
# The model file
# ---------------------------------------------------------------------------

def is_bundle(path: str) -> bool:
    """Whether a weights file is a crop classifier (cheap: reads it once)."""
    return load_bundle(path) is not None


_bundles: Dict[str, Optional[dict]] = {}


def load_bundle(path: str) -> Optional[dict]:
    if path in _bundles:
        return _bundles[path]
    out = None
    if str(path).lower().endswith(".pt"):
        import torch

        try:
            d = torch.load(path, map_location="cpu", weights_only=True)
            if isinstance(d, dict) and d.get(MARK):
                out = d
        except Exception:  # noqa: BLE001 — an Ultralytics checkpoint (pickled classes) or anything else
            out = None
    _bundles[path] = out
    return out


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------

class _Embedder:
    def __init__(self):
        import torch
        from transformers import CLIPModel, CLIPProcessor

        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.m = CLIPModel.from_pretrained(CLIP_ID).to(self.dev).eval()
        self.p = CLIPProcessor.from_pretrained(CLIP_ID)

    def pixels(self, crops):
        """CLIP's input for a batch. Crops already 224 x 224 RGB (as _crop makes
        them) need only scaling and normalizing, which the processor would do
        after a resize and center crop that change nothing; doing it here, as
        one tensor operation on the device, is many times faster."""
        import numpy as np
        import torch

        if all(c.size == (224, 224) and c.mode == "RGB" for c in crops):
            x = torch.from_numpy(np.stack([np.asarray(c) for c in crops])).to(self.dev)
            x = x.permute(0, 3, 1, 2).float() / 255.0
            mean = torch.tensor(self.p.image_processor.image_mean, device=self.dev).view(1, 3, 1, 1)
            std = torch.tensor(self.p.image_processor.image_std, device=self.dev).view(1, 3, 1, 1)
            return (x - mean) / std
        return self.p(images=crops, return_tensors="pt")["pixel_values"].to(self.dev)

    def __call__(self, crops):
        import torch

        out = []
        with torch.no_grad():
            for i in range(0, len(crops), 256):
                x = self.pixels(crops[i:i + 256])
                f = self.m.get_image_features(pixel_values=x)
                out.append(torch.nn.functional.normalize(f, dim=-1).cpu())
        return torch.cat(out) if out else torch.zeros(0, 512)


_emb: Optional[_Embedder] = None


def embedder() -> _Embedder:
    global _emb
    if _emb is None:
        _emb = _Embedder()
    return _emb


def _crop(im, box: Box, ctx: float, size: int = 224):
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    s = max(24.0, max(x1 - x0, y1 - y0) * ctx) / 2
    return im.crop((int(cx - s), int(cy - s), int(cx + s), int(cy + s))).resize((size, size))


def _hist(img):
    import numpy as np

    a = np.asarray(img.convert("HSV")).reshape(-1, 3).astype(np.float32)
    h = [np.histogram(a[:, i], bins=b, range=(0, 255))[0] for i, b in ((0, 12), (1, 6), (2, 6))]
    v = np.concatenate(h).astype(np.float32)
    return v / max(1.0, v.sum() / 3)


def _jitter(img, c: Optional[dict]):
    if not c:
        return img
    from PIL import Image, ImageEnhance

    img = ImageEnhance.Brightness(img).enhance(c["b"])
    img = ImageEnhance.Contrast(img).enhance(c["c"])
    img = ImageEnhance.Color(img).enhance(c["s"])
    if c["h"]:
        h, s, v = img.convert("HSV").split()
        h = h.point(lambda x: (x + c["h"]) % 256)
        img = Image.merge("HSV", (h, s, v)).convert("RGB")
    return img


def _geom(img, g: str):
    from PIL import Image

    ops = {"lr": Image.FLIP_LEFT_RIGHT, "tb": Image.FLIP_TOP_BOTTOM, "rot180": Image.ROTATE_180,
           "rot90": Image.ROTATE_90, "rot270": Image.ROTATE_270, "transpose": Image.TRANSPOSE,
           "transverse": Image.TRANSVERSE}
    return img.transpose(ops[g]) if g in ops else img


def features(im, views: Sequence[Tuple[Box, Optional[dict], str]]):
    """Features of (box, color change or None, geometry) views of one image."""
    import numpy as np
    import torch

    if not views:
        return torch.zeros(0, 512 * 2 + 24)
    tight, wide, cols = [], [], []
    for b, c, g in views:
        x0, y0, x1, y1 = [int(v) for v in b]
        box = im.crop((x0, y0, max(x0 + 2, x1), max(y0 + 2, y1)))
        tight.append(_geom(_jitter(_crop(im, b, 1.2), c), g))
        wide.append(_geom(_jitter(_crop(im, b, 4.0), c), g))
        cols.append(_hist(_jitter(box, c)))
    e = embedder()
    return torch.cat([e(tight), e(wide), torch.tensor(np.stack(cols))], 1)


def tta_features(im, boxes: Sequence[Box]):
    """Features of every box in each TTA view, as [len(TTA), n, 1048]: the same
    values as ``features`` with (box, None, g) for each view, but each box is
    cropped once and all views go through CLIP in one pass."""
    import numpy as np
    import torch

    if not boxes:
        return torch.zeros(len(TTA), 0, 512 * 2 + 24)
    tight, wide, cols = [], [], []
    for b in boxes:
        x0, y0, x1, y1 = [int(v) for v in b]
        tight.append(_crop(im, b, 1.2))
        wide.append(_crop(im, b, 4.0))
        cols.append(_hist(im.crop((x0, y0, max(x0 + 2, x1), max(y0 + 2, y1)))))
    crops = [_geom(c, g) for g in TTA for c in tight] + [_geom(c, g) for g in TTA for c in wide]
    e = embedder()(crops)
    n, v = len(boxes), len(TTA)
    t, w = e[: n * v].reshape(v, n, -1), e[n * v:].reshape(v, n, -1)
    h = torch.tensor(np.stack(cols)).unsqueeze(0).expand(v, n, -1)
    return torch.cat([t, w, h], 2)


def random_view(rng: random.Random, b: Box) -> Tuple[Box, dict, str]:
    x0, y0, x1, y1 = b
    w, h = x1 - x0, y1 - y0
    k = rng.uniform(0.85, 1.15)
    cx, cy = (x0 + x1) / 2 + rng.uniform(-0.1, 0.1) * w, (y0 + y1) / 2 + rng.uniform(-0.1, 0.1) * h
    box = (cx - w * k / 2, cy - h * k / 2, cx + w * k / 2, cy + h * k / 2)
    color = {"b": rng.uniform(0.6, 1.4), "c": rng.uniform(0.8, 1.2), "s": rng.uniform(0.8, 1.2),
             "h": int(rng.uniform(-6, 6))}
    return box, color, rng.choice(GEOMS)


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------

def fit(X, y, steps: int = 300, wd: float = 1e-3):
    """Logistic regression, classes balanced. Returns (w, b)."""
    import torch

    w = torch.zeros(X.shape[1], requires_grad=True)
    b = torch.zeros(1, requires_grad=True)
    yf = y.float()
    pw = (len(y) - yf.sum()) / max(1.0, float(yf.sum()))
    opt = torch.optim.Adam([w, b], lr=0.05)
    for _ in range(steps):
        opt.zero_grad()
        loss = torch.nn.functional.binary_cross_entropy_with_logits(X @ w * SCALE + b, yf, pos_weight=pw) \
            + wd * (w * w).sum()
        loss.backward()
        opt.step()
    return w.detach(), b.detach()


def score(w, b, views_feats: List) -> List[float]:
    """Mean probability over views (each a [n, 1049] tensor)."""
    import torch

    p = sum(torch.sigmoid(f @ w * SCALE + b) for f in views_feats) / len(views_feats)
    return [float(v) for v in p]


def tta_scores(im, boxes: List[Box], w, b) -> List[float]:
    if not boxes:
        return []
    return score(w, b, list(tta_features(im, boxes)))


# ---------------------------------------------------------------------------
# Proposals, labels, thresholds
# ---------------------------------------------------------------------------

def _iou(a: Box, b: Box) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def label_boxes(props: List[Tuple[Box, float]], gt: List[Box], iou: float = 0.5) -> List[int]:
    """1 for each proposal matched one to one (most confident first) to a
    labeled object at IoU >= ``iou``, else 0."""
    y = [0] * len(props)
    used: set = set()
    for i in sorted(range(len(props)), key=lambda i: -props[i][1]):
        best, bj = 0.0, -1
        for j, g in enumerate(gt):
            if j not in used:
                v = _iou(props[i][0], g)
                if v > best:
                    best, bj = v, j
        if best >= iou:
            used.add(bj)
            y[i] = 1
    return y


GRID = [round(0.05 + 0.01 * i, 2) for i in range(86)]


def match_threshold(rows: List[Tuple[List[float], int]]) -> Optional[float]:
    """The threshold whose counts are closest to the labeled counts, summed
    over images: rows are (scores of an image's boxes, its labeled count)."""
    if not rows:
        return None
    errs = [sum(abs(sum(1 for c in cs if c >= t) - n) for cs, n in rows) for t in GRID]
    return GRID[min(range(len(GRID)), key=lambda i: (errs[i], abs(GRID[i] - 0.5)))]


def propose(proposer_path: str, image_path: str, floor: float, top: int) -> List[Tuple[Box, float]]:
    from gemini.workers.ml.inference_utils import ModelSpec, run_inference_on_image

    spec = ModelSpec(source="local_weights", task_type="detection", weights_path=proposer_path)
    preds = run_inference_on_image(image_path=image_path, confidence_threshold=floor, spec=spec)
    preds = sorted(preds, key=lambda p: -float(p.get("confidence") or 0))[:top]
    return [((p["x"] - p["width"] / 2, p["y"] - p["height"] / 2,
              p["x"] + p["width"] / 2, p["y"] + p["height"] / 2), float(p.get("confidence") or 0))
            for p in preds]


def predict(bundle: dict, proposer_local: str, image_path: str, floor: float) -> List[dict]:
    """Detections of one image: the proposer's boxes with the classifier's
    probability as their confidence, down to ``floor``."""
    from PIL import Image

    props = propose(proposer_local, image_path, float(bundle.get("floor", FLOOR)), int(bundle.get("top", TOP)))
    if not props:
        return []
    with Image.open(image_path) as pic:
        im = pic.convert("RGB")
        p = tta_scores(im, [b for b, _ in props], bundle["w"], bundle["b"])
    cls = str(bundle.get("class") or "object")
    out = []
    for (b, c), s in zip(props, p):
        if s < floor:
            continue
        out.append({"class": cls, "confidence": s, "proposer_confidence": c,
                    "x": (b[0] + b[2]) / 2, "y": (b[1] + b[3]) / 2,
                    "width": b[2] - b[0], "height": b[3] - b[1]})
    return out


# ---------------------------------------------------------------------------
# Training (TRAIN_MODEL, kind "crop_classifier")
# ---------------------------------------------------------------------------

def _safe(name: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "model"


def train(params: dict, fetch: Callable[[str, str], None], upload: Callable[[str, str], None],
          progress: Callable[[float, dict], None], workdir: Path, job_id: str = "") -> dict:
    import torch
    from PIL import Image

    from gemini.workers.ml.training import image_date

    name = str(params.get("name") or "crop classifier")
    proposer = params.get("proposer_weights_path")
    floor = float(params.get("proposer_floor") or FLOOR)
    top = int(params.get("proposer_top") or TOP)
    parent = params.get("base_weights_path") or None
    if parent:
        local_parent = workdir / "parent.pt"
        fetch(parent, str(local_parent))
        pb = load_bundle(str(local_parent))
        if pb is None:
            raise ValueError("base_weights_path is not a crop classifier. To sort a detector's boxes, "
                             "give it as proposer_weights_path.")
        proposer = proposer or pb["proposer"]
        floor = float(params.get("proposer_floor") or pb.get("floor", FLOOR))
        top = int(params.get("proposer_top") or pb.get("top", TOP))
    if not proposer:
        raise ValueError("A crop classifier needs the detector whose boxes it sorts (proposer_weights_path).")
    if not params.get("coco_path"):
        raise ValueError("TRAIN_MODEL needs coco_path: the labeled set as COCO JSON in storage.")

    progress(3, {"stage": "loading the labeled set and the detector"})
    coco_local = workdir / "coco.json"
    fetch(params["coco_path"], str(coco_local))
    coco = json.loads(coco_local.read_text())
    cats = sorted(coco.get("categories") or [], key=lambda c: c["id"])
    if not cats:
        raise ValueError("The labeled set has no classes.")
    cls = cats[0]["name"]
    proposer_local = workdir / "proposer.pt"
    fetch(proposer, str(proposer_local))
    if load_bundle(str(proposer_local)) is not None:
        raise ValueError("The detector to sort boxes from is itself a crop classifier; pick a detector.")
    anns: Dict[int, List[dict]] = {}
    for a in coco.get("annotations") or []:
        if not a.get("ignore"):
            anns.setdefault(a["image_id"], []).append(a)
    images = list(coco.get("images") or [])
    if not images:
        raise ValueError("The labeled set has no saved images.")

    rng = random.Random(0)
    per_image = []   # (date, labeled count, orig feats, labels, aug feats, aug labels, tta feats)
    found = total = 0
    for n, im in enumerate(images):
        progress(5 + 75 * n / len(images), {"stage": f"reading image {n + 1} of {len(images)}"})
        local = workdir / f"img{n}{Path(im['file_name']).suffix or '.png'}"
        fetch(im["file_name"], str(local))
        gt = [(a["bbox"][0], a["bbox"][1], a["bbox"][0] + a["bbox"][2], a["bbox"][1] + a["bbox"][3])
              for a in anns.get(im["id"], [])]
        props = propose(str(proposer_local), str(local), floor, top)
        y = label_boxes(props, gt)
        found += sum(y)
        total += len(gt)
        with Image.open(local) as pic:
            pic = pic.convert("RGB")
            boxes = [b for b, _ in props]
            tta = [features(pic, [(b, None, g) for b in boxes]) for g in TTA]
            views, ya = [], []
            for b, t in zip(boxes, y):
                k = VIEWS if t else (1 if rng.random() < NEG_SHARE else 0)
                for _ in range(k):
                    views.append(random_view(rng, b))
                    ya.append(t)
            aug = features(pic, views)
        local.unlink(missing_ok=True)
        per_image.append({"date": image_date(im["file_name"]) or "undated", "n": len(gt),
                          "y": torch.tensor(y, dtype=torch.long), "tta": tta, "aug": aug,
                          "ya": torch.tensor(ya, dtype=torch.long)})

    def rows(items):
        X = [it["tta"][0] for it in items] + [it["aug"] for it in items]
        Y = [it["y"] for it in items] + [it["ya"] for it in items]
        return torch.cat(X), torch.cat(Y)

    X, Y = rows(per_image)
    if int(Y.sum()) == 0:
        raise ValueError("None of the detector's boxes matched a labeled object: label some objects, "
                         "or pick a detector that finds them.")
    progress(82, {"stage": "training the classifier"})
    w, b = fit(X, Y)

    # The counting threshold, from scores the classifier gave images it was
    # not trained on (5 folds; all images in one fold below 5).
    progress(88, {"stage": "choosing the counting threshold"})
    order = list(range(len(per_image)))
    random.Random(1).shuffle(order)
    folds = min(5, len(order))
    oof: Dict[int, List[float]] = {}
    for f in range(folds):
        test = [i for j, i in enumerate(order) if j % folds == f]
        train_items = [per_image[i] for i in order if i not in test] or per_image
        Xf, Yf = rows(train_items)
        wf, bf = fit(Xf, Yf) if int(Yf.sum()) else (w, b)
        for i in test:
            oof[i] = score(wf, bf, per_image[i]["tta"])
    all_rows = [(oof[i], per_image[i]["n"]) for i in range(len(per_image))]
    thr = match_threshold(all_rows)
    by_date: Dict[str, float] = {}
    plots_by_date: Dict[str, int] = {}
    dates = sorted({it["date"] for it in per_image})
    for d in dates:
        idx = [i for i, it in enumerate(per_image) if it["date"] == d]
        objs = sum(per_image[i]["n"] for i in idx)
        plots_by_date[d] = len(idx)
        if d != "undated" and (len(idx) >= MIN_DATE_PLOTS or objs >= MIN_DATE_OBJECTS):
            t = match_threshold([all_rows[i] for i in idx])
            if t is not None:
                by_date[d] = t
    counted = sum(sum(1 for c in oof[i] if c >= (by_date.get(per_image[i]["date"], thr))) for i in oof)
    labeled = sum(it["n"] for it in per_image)

    # Honest per-plot counts: each plot's date threshold is matched on the
    # other plots of its date (leave one plot out), as the app's model check
    # scores detectors; dates without enough other plots use the overall one.
    def loo_date_thr(i: int) -> Optional[float]:
        d = per_image[i]["date"]
        others = [all_rows[j] for j in range(len(per_image)) if j != i and per_image[j]["date"] == d]
        if d == "undated" or not others:
            return None
        if len(others) < MIN_DATE_PLOTS and sum(n for _, n in others) < MIN_DATE_OBJECTS:
            return None
        return match_threshold(others)

    oof_plots = []
    for i, it in enumerate(per_image):
        t = loo_date_thr(i)
        oof_plots.append({
            "image": images[i]["file_name"], "date": it["date"], "labeled": it["n"],
            "count": sum(1 for c in oof[i] if c >= thr),
            "count_date": sum(1 for c in oof[i] if c >= (t if t is not None else thr)),
            # scores on the plot when it was left out (the model check reads these like a
            # detector's confidences on fresh plots)
            "scores": [round(float(c), 3) for c in oof[i] if c >= 0.05],
        })
    mae = sum(abs(p["count_date"] - p["labeled"]) for p in oof_plots) / max(1, len(oof_plots))
    metrics_by_date = {}
    for d in dates:
        ps = [p for p in oof_plots if p["date"] == d]
        metrics_by_date[d] = {
            "plots": len(ps), "labeled": sum(p["labeled"] for p in ps),
            "count": sum(p["count_date"] for p in ps),
            "count_mae": round(sum(abs(p["count_date"] - p["labeled"]) for p in ps) / len(ps), 3),
            "count_mae_one_threshold": round(sum(abs(p["count"] - p["labeled"]) for p in ps) / len(ps), 3),
        }

    progress(95, {"stage": "saving the model"})
    weights_path = f"Models/weights/{int(time.time() * 1000)}-{_safe(name)}.pt"
    local_model = workdir / "model.pt"
    torch.save({MARK: 1, "w": w, "b": b, "class": cls, "proposer": proposer, "floor": floor, "top": top,
                "clip": CLIP_ID, "tta": list(TTA)}, str(local_model))
    upload(str(local_model), weights_path)
    thresholds = {
        "count_threshold": thr, "count_threshold_by_date": by_date, "count_by_date_plots": plots_by_date,
        "chosen_from": "scores on images left out of training (5 folds)",
        "count_detections": counted, "labeled_objects": labeled, "count_mae": round(mae, 3),
    }
    images_by_date = {d: plots_by_date[d] for d in dates}
    lineage = {
        "name": name, "weights_path": weights_path, "kind": "crop_classifier",
        "proposer": proposer, "proposer_floor": floor, "proposer_top": top,
        "proposer_recall": round(found / total, 3) if total else None,
        "parent": parent, "base": "crop classifier", "version_of": params.get("version_of") or None,
        "objects_by_source": {}, "images_by_date": images_by_date, "metrics": {"count_mae": round(mae, 3)},
        "metrics_by_date": metrics_by_date, "oof_plots": oof_plots, "thresholds": thresholds,
        "coco_path": params.get("coco_path"),
        "classes": [cls], "label_sets": [str(d) for d in (params.get("label_sets") or [])],
        "objects": labeled, "images_train": len(per_image), "images_val": len(per_image),
        "validation_is_training": False, "augment": {"views": VIEWS, "flip_averaging": True},
        "task_type": "detection", "job_id": job_id or None,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    side = workdir / "lineage.json"
    side.write_text(json.dumps(lineage, indent=2))
    upload(str(side), weights_path[: -len(".pt")] + ".json")
    return {
        "weights_path": weights_path, "weights_name": f"{_safe(name)}.pt", "name": name,
        "kind": "crop_classifier", "task_type": "detection", "base": "crop classifier",
        "proposer": proposer, "proposer_recall": lineage["proposer_recall"],
        "device": "GPU" if torch.cuda.is_available() else "CPU",
        "metrics": lineage["metrics"], "metrics_by_date": metrics_by_date, "thresholds": thresholds,
        "parent": parent, "version_of": lineage["version_of"],
        "images_train": len(per_image), "images_val": len(per_image), "objects": labeled,
        "classes": [cls], "images_by_date": images_by_date, "validation_is_training": False,
    }
