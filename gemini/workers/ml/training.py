"""
TRAIN_MODEL: fine-tune an Ultralytics YOLO model on a labeled set.

Input (job parameters):
    coco_path       storage path of the labeled set as COCO JSON; each
                    image's ``file_name`` is its storage object path (as the
                    app's labeling export writes it)
    name            what to call the model (file name and default trait)
    base            a starting checkpoint: "yolo11n" | "yolo11s" | "yolo11m"
                    (detection) or "yolo11n-seg" | "yolo11s-seg" (outlines)
    base_weights_path  instead of ``base``: an Ultralytics .pt in storage
                    (an agricultural model to start from, or an earlier run)
    preset          "few" (a handful of labeled images: early layers frozen,
                    strong augmentation, more patience) | "standard" | "quick"
    epochs, imgsz, freeze, val_fraction   override the preset
    augment         {"degrees": 20, "mixup": 0, ...}: change the default
                    augmentation (DEFAULT_AUGMENT; keys in AUGMENT_LIMITS)
    ignore boxes    COCO annotations with ``"ignore": true`` (uncertain
                    pseudo-labels): painted over with the tile's mean color,
                    so they teach neither "object" nor "background"
    light_robust    extra copies of each training tile under other light
                    (0-3, default 0): darker and brighter exposure, contrast,
                    white balance, sun glare and shadow, so counts depend less
                    on the light of the day; also widens the color jitter
    val_dates       ["2026-08-31", ...]: validate on these dates only (held
                    out from training), to see how the model does on days it
                    has not seen; otherwise a random 20 % of images. Scores
                    are reported per date either way (``metrics_by_date``)

Large plot images are cut into ``imgsz`` tiles (with the same overlap the
inference uses), so training sees objects at the scale inference does. The
split into training and validation is by image, not by tile, so the two never
share a picture; with fewer than 5 images all are used for both (the scores
are then optimistic, and the result says so).

The confidence threshold to count with is chosen on the validation tiles
(``thresholds``: best F1, and where detections equal labels).

Output: best weights uploaded to ``Models/weights/<time>-<name>.pt`` (the
folder the app lists uploaded weights from) and the run's metrics, with a
``<same>.json`` beside it: what the model was trained from (its parent
checkpoint, the labels by source, the dates) so versions can be traced.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

BASES: Dict[str, Tuple[str, str]] = {
    "yolo11n": ("yolo11n.pt", "detect"),
    "yolo11s": ("yolo11s.pt", "detect"),
    "yolo11m": ("yolo11m.pt", "detect"),
    "yolo11n-seg": ("yolo11n-seg.pt", "segment"),
    "yolo11s-seg": ("yolo11s-seg.pt", "segment"),
}

# Augmentation every run gets unless the job overrides it: plot images
# have no "up", so flips and small turns are free extra labels; scale and
# mosaic cover plants of other sizes; a little mixup softens overfitting on
# few images. (Ultralytics' own defaults flip only left-right and do not
# turn or mix.)
DEFAULT_AUGMENT: Dict[str, float] = dict(flipud=0.5, fliplr=0.5, degrees=10.0, translate=0.1,
                                         scale=0.5, mosaic=1.0, mixup=0.1)
# What a job may set (``augment``), and the range each value is held to.
AUGMENT_LIMITS: Dict[str, Tuple[float, float]] = {
    "flipud": (0, 1), "fliplr": (0, 1), "degrees": (0, 180), "translate": (0, 0.9),
    "scale": (0, 0.9), "shear": (0, 45), "perspective": (0, 0.001), "mosaic": (0, 1),
    "mixup": (0, 1), "copy_paste": (0, 1), "hsv_h": (0, 0.1), "hsv_s": (0, 1), "hsv_v": (0, 1),
}

# Few labels: keep the pretrained backbone (freeze the first 10 layers) and
# give it time; many labels: train everything.
PRESETS: Dict[str, dict] = {
    "few": dict(epochs=150, patience=50, freeze=10, lr0=0.002, close_mosaic=20),
    "standard": dict(epochs=100, patience=30, freeze=0),
    "quick": dict(epochs=30, patience=10, freeze=10),
}


def augmentation(params: dict) -> Dict[str, float]:
    """The run's augmentation: the defaults, wider color jitter with
    ``light_robust``, then the job's own ``augment`` values (clamped)."""
    out = dict(DEFAULT_AUGMENT)
    if int(params.get("light_robust") or 0):
        out.update(hsv_h=0.02, hsv_s=0.8, hsv_v=0.6)
    for k, v in (params.get("augment") or {}).items():
        if k in AUGMENT_LIMITS and isinstance(v, (int, float)):
            lo, hi = AUGMENT_LIMITS[k]
            out[k] = float(min(max(v, lo), hi))
    return out

Fetch = Callable[[str, str], None]           # (storage path, local path)
Upload = Callable[[str, str], None]          # (local path, storage path)
Progress = Callable[[float, dict], None]     # (0..100, detail)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "model"


def _tiles(w: int, h: int, size: int, overlap: int = 32) -> List[Tuple[int, int, int, int]]:
    """Tile windows (x0, y0, x1, y1) covering the image; one window if it is small."""
    if w <= size * 1.5 and h <= size * 1.5:
        return [(0, 0, w, h)]
    step = max(1, size - overlap)

    def starts(n: int) -> List[int]:
        if n <= size:
            return [0]
        s = list(range(0, n - size, step)) + [n - size]
        return sorted(set(s))

    return [(x, y, min(x + size, w), min(y + size, h)) for y in starts(h) for x in starts(w)]


def _yolo_lines(anns: List[dict], win: Tuple[int, int, int, int], cat_index: Dict[int, int],
                task: str) -> List[str]:
    """YOLO label lines for the annotations whose centre is in the window."""
    x0, y0, x1, y1 = win
    tw, th = x1 - x0, y1 - y0
    out: List[str] = []
    for a in anns:
        if a.get("ignore"):
            continue
        bx, by, bw, bh = a["bbox"]
        cx, cy = bx + bw / 2, by + bh / 2
        if not (x0 <= cx < x1 and y0 <= cy < y1):
            continue
        k = cat_index.get(a["category_id"])
        if k is None:
            continue
        clip = lambda v, lo, hi: min(max(v, lo), hi)  # noqa: E731
        if task == "segment":
            seg = a.get("segmentation") or []
            poly = seg[0] if seg and isinstance(seg[0], list) and len(seg[0]) >= 6 else \
                [bx, by, bx + bw, by, bx + bw, by + bh, bx, by + bh]
            pts = []
            for i in range(0, len(poly) - 1, 2):
                pts += [clip((poly[i] - x0) / tw, 0, 1), clip((poly[i + 1] - y0) / th, 0, 1)]
            out.append(" ".join([str(k)] + [f"{v:.6f}" for v in pts]))
        else:
            l, t = clip(bx, x0, x1), clip(by, y0, y1)
            r, b = clip(bx + bw, x0, x1), clip(by + bh, y0, y1)
            if r - l < 1 or b - t < 1:
                continue
            out.append(f"{k} {((l + r) / 2 - x0) / tw:.6f} {((t + b) / 2 - y0) / th:.6f} "
                       f"{(r - l) / tw:.6f} {(b - t) / th:.6f}")
    return out


_DATE = re.compile(r"/(\d{4}-\d{2}-\d{2})/")


def image_date(file_name: str) -> str:
    """The flight date in a storage path (Processed/…/{date}/…), or ""."""
    m = _DATE.search("/" + file_name)
    return m.group(1) if m else ""


def light_variant(img, rng: random.Random):
    """The same tile under other light: exposure (gamma and gain), contrast,
    white balance, and sometimes a glare spot or a shadow band. Geometry is
    unchanged, so the tile's labels still apply."""
    import numpy as np
    from PIL import Image

    a = np.asarray(img, dtype=np.float32) / 255.0
    h, w = a.shape[:2]
    a = np.clip(a, 0, 1) ** rng.uniform(0.6, 1.6)                       # exposure curve
    a = a * rng.uniform(0.65, 1.35)                                    # gain
    m = a.mean()
    a = (a - m) * rng.uniform(0.7, 1.3) + m                            # contrast
    a = a * np.array([rng.uniform(0.85, 1.15), 1.0, rng.uniform(0.85, 1.15)], dtype=np.float32)  # white balance
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    if rng.random() < 0.35:                                            # sun glare: a bright, washed-out spot
        cx, cy, r = rng.uniform(0, w), rng.uniform(0, h), rng.uniform(0.15, 0.5) * max(w, h)
        g = np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * r * r))[..., None] * rng.uniform(0.25, 0.6)
        a = a * (1 - g) + g
    if rng.random() < 0.35:                                            # a shadow band across the tile
        ang = rng.uniform(0, np.pi)
        d = (xx - w / 2) * np.cos(ang) + (yy - h / 2) * np.sin(ang)
        width = rng.uniform(0.15, 0.45) * max(w, h)
        off = rng.uniform(-0.4, 0.4) * max(w, h)
        band = 1 / (1 + np.exp(-(width / 2 - np.abs(d - off)) / (0.03 * max(w, h))))
        a = a * (1 - band[..., None] * rng.uniform(0.3, 0.6))
    return Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))


def _masked(crop, anns: List[dict], win: Tuple[int, int, int, int]):
    """The tile with its uncertain objects ("ignore" boxes: detections nobody
    has confirmed or rejected) painted over with the tile's mean color, so
    they are taught neither as objects nor as background."""
    from PIL import ImageDraw, ImageStat

    boxes = []
    x0, y0, x1, y1 = win
    for a in anns:
        if not a.get("ignore"):
            continue
        bx, by, bw, bh = a["bbox"]
        if bx + bw <= x0 or bx >= x1 or by + bh <= y0 or by >= y1:
            continue
        pad = 0.15 * max(bw, bh)
        boxes.append((bx - x0 - pad, by - y0 - pad, bx - x0 + bw + pad, by - y0 + bh + pad))
    if not boxes:
        return crop
    out = crop.copy()
    fill = tuple(int(v) for v in ImageStat.Stat(crop).mean[:3])
    draw = ImageDraw.Draw(out)
    for b in boxes:
        draw.rectangle(b, fill=fill)
    return out


def build_dataset(coco: dict, fetch: Fetch, root: Path, task: str, imgsz: int = 640,
                  val_fraction: float = 0.2, seed: int = 0, light_robust: int = 0,
                  val_dates: Optional[List[str]] = None) -> Tuple[Path, dict]:
    """Write a YOLO dataset (tiles + labels + data.yaml) from COCO; returns
    the yaml path and counts."""
    from PIL import Image

    cats = sorted(coco.get("categories") or [], key=lambda c: c["id"])
    names = [c["name"] for c in cats]
    cat_index = {c["id"]: i for i, c in enumerate(cats)}
    anns_by_image: Dict[int, List[dict]] = {}
    for a in coco.get("annotations") or []:
        anns_by_image.setdefault(a["image_id"], []).append(a)
    images = [im for im in coco.get("images") or []
              if any(not a.get("ignore") for a in anns_by_image.get(im["id"], []))]
    if not images:
        raise ValueError("The labeled set has no saved images with kept objects.")
    if not names:
        raise ValueError("The labeled set has no classes.")

    rng = random.Random(seed)
    if val_dates:
        held = set(val_dates)
        val_ids = {im["id"] for im in images if image_date(im["file_name"]) in held}
        if not val_ids:
            raise ValueError(f"No labeled image is from the held-out date(s) {', '.join(sorted(held))}.")
        if len(val_ids) == len(images):
            raise ValueError("Every labeled image is from a held-out date: nothing is left to train on.")
        shared = False
    else:
        order = images[:]
        rng.shuffle(order)
        n_val = 0 if len(order) < 5 else max(1, round(len(order) * val_fraction))
        val_ids = {im["id"] for im in order[:n_val]}
        shared = n_val == 0
    light_robust = max(0, min(int(light_robust or 0), 3))

    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    counts = {"images_train": 0, "images_val": 0, "tiles_train": 0, "tiles_val": 0, "objects": 0,
              "light_copies": 0, "objects_by_source": {}, "images_by_date": {}}
    val_by_date: Dict[str, List[str]] = {}
    for split in ("train", "val"):
        (root / "images" / split).mkdir(parents=True, exist_ok=True)
        (root / "labels" / split).mkdir(parents=True, exist_ok=True)

    for n, im in enumerate(images):
        local = src / f"{n}{Path(im['file_name']).suffix or '.png'}"
        fetch(im["file_name"], str(local))
        anns = anns_by_image[im["id"]]
        counts["objects"] += sum(1 for a in anns if not a.get("ignore"))
        counts["objects_masked"] = counts.get("objects_masked", 0) + sum(1 for a in anns if a.get("ignore"))
        for a in anns:
            if a.get("ignore"):
                continue
            src_name = str(a.get("source") or "hand")
            counts["objects_by_source"][src_name] = counts["objects_by_source"].get(src_name, 0) + 1
        date = image_date(im["file_name"]) or "undated"
        counts["images_by_date"][date] = counts["images_by_date"].get(date, 0) + 1
        splits = ["train", "val"] if shared else (["val"] if im["id"] in val_ids else ["train"])
        with Image.open(local) as pic:
            pic = pic.convert("RGB")
            w, h = pic.size
            windows = _tiles(w, h, imgsz)
            empty_kept = 0
            for t, win in enumerate(windows):
                lines = _yolo_lines(anns, win, cat_index, task)
                # Some empty tiles teach "nothing here"; not all of them.
                if not lines:
                    if empty_kept >= max(1, len(windows) // 4):
                        continue
                    empty_kept += 1
                crop = _masked(pic.crop(win), anns, win)
                for split in splits:
                    stem = f"{n}_{t}"
                    crop.save(root / "images" / split / f"{stem}.jpg", quality=95)
                    (root / "labels" / split / f"{stem}.txt").write_text("\n".join(lines))
                    counts[f"tiles_{split}"] += 1
                    if split == "val":
                        val_by_date.setdefault(date, []).append(stem)
                    # The same tile under other light, for training only.
                    if split == "train" and not shared:
                        for k in range(light_robust):
                            light_variant(crop, rng).save(root / "images" / "train" / f"{stem}_l{k}.jpg", quality=92)
                            (root / "labels" / "train" / f"{stem}_l{k}.txt").write_text("\n".join(lines))
                            counts["light_copies"] += 1
        for split in splits:
            counts[f"images_{split}"] += 1
        local.unlink(missing_ok=True)

    yaml_path = root / "data.yaml"
    yaml_path.write_text(json.dumps({
        "path": str(root), "train": "images/train", "val": "images/val",
        "names": {i: n for i, n in enumerate(names)},
    }))
    # One validation list per date, for scores per date after training.
    per_date = {}
    if len(val_by_date) > 1 or val_dates:
        for date, stems in val_by_date.items():
            lst = root / f"val_{date}.txt"
            lst.write_text("\n".join(str(root / "images" / "val" / f"{st}.jpg") for st in stems))
            y = root / f"data_{date}.yaml"
            y.write_text(json.dumps({"path": str(root), "train": "images/train", "val": str(lst),
                                     "names": {i: n for i, n in enumerate(names)}}))
            per_date[date] = str(y)
    counts["classes"] = names
    counts["validation_is_training"] = shared
    counts["val_yaml_by_date"] = per_date
    return yaml_path, counts


Box = Tuple[float, float, float, float]


def _iou(a: Box, b: Box) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def sweep_thresholds(images: List[Tuple[List[Tuple[int, Box]], List[Tuple[int, Box, float]]]],
                     iou: float = 0.5) -> Optional[dict]:
    """Choose the confidence threshold from labeled images (the standard way:
    a sweep against held-out labels). Each image: its labeled objects
    (class, box) and the model's detections (class, box, confidence).

    Returns the threshold of best F1 (detections matched to labels one to
    one at IoU >= ``iou``, same class, most confident first), the threshold
    at which the number of detections equals the number of labels (mean
    counts unbiased: the one for counting), and the curve (every 0.05)."""
    n_gt = sum(len(g) for g, _ in images)
    if not n_gt:
        return None
    grid = [round(0.05 + 0.01 * i, 2) for i in range(91)]
    # Each detection, once: matched (at which rank) or not, at any threshold
    # the greedy one-to-one match only depends on the detections above it.
    rows = []
    for t in grid:
        tp = fp = 0
        for gt, det in images:
            kept = sorted((d for d in det if d[2] >= t), key=lambda d: -d[2])
            used: set = set()
            for c, b, _ in kept:
                best, bi = 0.0, -1
                for i, (gc, gb) in enumerate(gt):
                    if i in used or gc != c:
                        continue
                    v = _iou(b, gb)
                    if v > best:
                        best, bi = v, i
                if best >= iou:
                    used.add(bi)
                    tp += 1
                else:
                    fp += 1
        p = tp / (tp + fp) if tp + fp else 1.0
        r = tp / n_gt
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        rows.append({"t": t, "precision": round(p, 4), "recall": round(r, 4), "f1": round(f1, 4),
                     "detections": tp + fp})
    best_f1 = max(rows, key=lambda x: (x["f1"], -x["t"]))
    count = min(rows, key=lambda x: (abs(x["detections"] - n_gt), abs(x["t"] - best_f1["t"])))
    return {
        "f1_threshold": best_f1["t"], "f1": best_f1["f1"],
        "precision": best_f1["precision"], "recall": best_f1["recall"],
        "count_threshold": count["t"], "count_detections": count["detections"], "labeled_objects": n_gt,
        "curve": [x for x in rows if abs((x["t"] * 100) % 5) < 1e-6],
    }


def _val_pairs(model, val_dir: Path, labels_dir: Path, imgsz: int, device) -> list:
    """Labels and detections (down to 0.01) of each validation tile."""
    from PIL import Image

    pairs = []
    files = sorted(val_dir.glob("*.jpg"))
    for k in range(0, len(files), 16):
        batch = files[k:k + 16]
        for f, res in zip(batch, model.predict([str(x) for x in batch], conf=0.01, imgsz=imgsz,
                                                device=device, verbose=False)):
            w, h = Image.open(f).size
            gt = []
            lab = labels_dir / f"{f.stem}.txt"
            for line in (lab.read_text().splitlines() if lab.exists() else []):
                v = [float(x) for x in line.split()]
                if len(v) == 5:
                    c, cx, cy, bw, bh = v
                    gt.append((int(c), ((cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h)))
                elif len(v) > 5:                                   # an outline: its box
                    xs, ys = v[1::2], v[2::2]
                    gt.append((int(v[0]), (min(xs) * w, min(ys) * h, max(xs) * w, max(ys) * h)))
            det = []
            if res.boxes is not None:
                for b, c, cf in zip(res.boxes.xyxy.tolist(), res.boxes.cls.tolist(), res.boxes.conf.tolist()):
                    det.append((int(c), tuple(b), float(cf)))
            pairs.append((gt, det))
    return pairs


def _metrics(results_dict: dict) -> dict:
    keys = {"metrics/mAP50(B)": "map50", "metrics/mAP50-95(B)": "map50_95",
            "metrics/precision(B)": "precision", "metrics/recall(B)": "recall",
            "metrics/mAP50(M)": "mask_map50", "metrics/mAP50-95(M)": "mask_map50_95"}
    return {v: round(float(results_dict[k]), 4) for k, v in keys.items() if k in (results_dict or {})}


def train(params: dict, fetch: Fetch, upload: Upload, progress: Progress, workdir: Path,
          base_weights: Callable[[str], str], job_id: str = "") -> dict:
    """Run one training job; returns the job result."""
    import torch
    from ultralytics import YOLO, settings

    settings.update({"sync": False})
    name = str(params.get("name") or "trained model")
    preset = dict(PRESETS.get(params.get("preset") or "standard", PRESETS["standard"]))
    for k in ("epochs", "freeze", "patience"):
        if params.get(k) is not None:
            preset[k] = int(params[k])
    imgsz = int(params.get("imgsz") or 640)

    # Starting point: an app checkpoint, or weights from storage.
    if params.get("base_weights_path"):
        local_base = workdir / "base.pt"
        fetch(params["base_weights_path"], str(local_base))
        base_label = Path(params["base_weights_path"]).name
    else:
        key = params.get("base") or "yolo11n"
        if key not in BASES:
            raise ValueError(f"Unknown starting model '{key}'. Use one of: {', '.join(BASES)}.")
        local_base = Path(base_weights(BASES[key][0]))
        base_label = key
    model = YOLO(str(local_base))
    task = model.task if model.task in ("detect", "segment") else "detect"

    progress(5, {"stage": "preparing the labeled images"})
    coco_local = workdir / "coco.json"
    fetch(params["coco_path"], str(coco_local))
    coco = json.loads(coco_local.read_text())
    light = int(params.get("light_robust") or 0)
    val_dates = [str(d) for d in (params.get("val_dates") or []) if d]
    data_yaml, counts = build_dataset(coco, fetch, workdir / "data", task, imgsz=imgsz,
                                      val_fraction=float(params.get("val_fraction", 0.2)),
                                      light_robust=light, val_dates=val_dates)
    aug = augmentation(params)
    preset.update(aug)

    cuda = torch.cuda.is_available()
    epochs = int(preset.pop("epochs"))
    if not cuda:
        epochs = min(epochs, 40)   # a CPU run: keep it to hours, not days

    def on_epoch(trainer) -> None:
        e = int(getattr(trainer, "epoch", 0)) + 1
        m = _metrics(getattr(trainer, "metrics", {}) or {})
        progress(10 + 85 * e / max(epochs, 1), {"stage": f"training: epoch {e} of {epochs}", **m})

    model.add_callback("on_fit_epoch_end", on_epoch)
    progress(10, {"stage": f"training on {'GPU' if cuda else 'CPU'}",
                  "tiles": counts["tiles_train"]})
    results = model.train(
        data=str(data_yaml), epochs=epochs, imgsz=imgsz, device=0 if cuda else "cpu",
        batch=16 if cuda else 4, workers=2, project=str(workdir / "runs"), name="run",
        exist_ok=True, plots=False, verbose=False, seed=0, **preset,
    )
    save_dir = Path(getattr(model.trainer, "save_dir", workdir / "runs" / "run"))
    best = save_dir / "weights" / "best.pt"
    if not best.exists():
        best = save_dir / "weights" / "last.pt"

    # Scores on each date's validation images: how the model does on days
    # with other light (or, held out, days it never saw).
    by_date: Dict[str, dict] = {}
    if counts.get("val_yaml_by_date"):
        progress(95, {"stage": "scoring each date"})
        scorer = YOLO(str(best))
        for date, y in sorted(counts["val_yaml_by_date"].items()):
            try:
                r = scorer.val(data=y, imgsz=imgsz, device=0 if cuda else "cpu", batch=8 if cuda else 2,
                               plots=False, verbose=False, project=str(workdir / "runs"), name=f"val_{date}",
                               exist_ok=True)
                by_date[date] = _metrics(getattr(r, "results_dict", {}) or {})
            except Exception as e:  # noqa: BLE001 — one date's score must not lose the model
                by_date[date] = {"error": str(e)[:200]}

    # The confidence threshold to count with, chosen on the validation tiles.
    thresholds = None
    if not counts["validation_is_training"]:
        progress(95.5, {"stage": "choosing the confidence threshold"})
        try:
            thresholds = sweep_thresholds(_val_pairs(YOLO(str(best)), workdir / "data" / "images" / "val",
                                                     workdir / "data" / "labels" / "val", imgsz,
                                                     0 if cuda else "cpu"))
        except Exception as e:  # noqa: BLE001 — a threshold must not lose the model
            thresholds = {"error": str(e)[:200]}

    import time

    weights_path = f"Models/weights/{int(time.time() * 1000)}-{_safe(name)}.pt"
    progress(96, {"stage": "saving the model"})
    upload(str(best), weights_path)
    results_csv = save_dir / "results.csv"
    log_path = None
    if results_csv.exists() and job_id:
        log_path = f"Models/training/{job_id}/results.csv"
        upload(str(results_csv), log_path)
    shutil.rmtree(workdir / "data", ignore_errors=True)

    metrics = _metrics(getattr(results, "results_dict", {}) or {})
    lineage = {
        "name": name, "weights_path": weights_path,
        "parent": params.get("base_weights_path") or None, "base": base_label,
        "version_of": params.get("version_of") or None,
        "light_robust": light, "val_dates": val_dates,
        "objects_by_source": counts["objects_by_source"], "images_by_date": counts["images_by_date"],
        "metrics": metrics, "metrics_by_date": by_date, "thresholds": thresholds,
        "coco_path": params.get("coco_path"),
        # What the Training tab groups and links models by: the objects it
        # finds, the labeled sets it learned from, and how it was checked.
        "classes": counts.get("classes"),
        "label_sets": [str(d) for d in (params.get("label_sets") or [])],
        "objects": counts.get("objects"),
        "images_train": counts.get("images_train"), "images_val": counts.get("images_val"),
        "validation_is_training": counts.get("validation_is_training"),
        "augment": aug, "task_type": "segmentation" if task == "segment" else "detection",
        "job_id": job_id or None, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    side = workdir / "lineage.json"
    side.write_text(json.dumps(lineage, indent=2))
    upload(str(side), weights_path[: -len(".pt")] + ".json")

    return {
        "weights_path": weights_path,
        "weights_name": f"{_safe(name)}.pt",
        "name": name,
        "task_type": "segmentation" if task == "segment" else "detection",
        "base": base_label,
        "preset": params.get("preset") or "standard",
        "epochs": epochs,
        "epochs_run": int(getattr(model.trainer, "epoch", epochs - 1)) + 1,
        "device": "GPU" if cuda else "CPU",
        "metrics": metrics,
        "metrics_by_date": by_date,
        "thresholds": thresholds,
        "parent": lineage["parent"],
        "version_of": lineage["version_of"],
        "light_robust": light,
        "augment": aug,
        "val_dates": val_dates,
        "objects_by_source": counts["objects_by_source"],
        "images_by_date": counts["images_by_date"],
        "light_copies": counts["light_copies"],
        "objects_masked": counts.get("objects_masked", 0),
        "results_csv": log_path,
        **{k: counts[k] for k in ("images_train", "images_val", "tiles_train", "tiles_val",
                                  "objects", "classes", "validation_is_training")},
    }
