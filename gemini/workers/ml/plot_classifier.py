"""
TRAIN_MODEL, kind "plot_classifier": a whole-plot image classifier (Ultralytics
YOLO classification) from one class per plot image, for things a plot shows as
a whole when single objects are too small to count: a growth stage
(vegetative, flowering, pods filling, pods drying), lodging, a disease score.

Input (job parameters):
    kind            "plot_classifier"
    name            what to call the model (file name and trait)
    labels          {storage path of a plot image: class name}
    base            "convnext-t" (ConvNeXt-T, timm; best when the model runs on
                    other, blurrier images: Dec 2026 comparison) |
                    "yolo11n-cls" | "yolo11s-cls" (default, fastest) | "yolo11m-cls"
    val_dates       dates held out for validation (else a random 20 % of
                    images); scores are reported per date either way
    imgsz, epochs   override the defaults (224, 40)
    light_robust, blur_robust, blur_px, min_scale, quality_from
                    the same extra copies as detector training (training.py):
                    other light, and lower image quality matched to the
                    images the model will run on

A plot image is long and thin; the classifier sees squares. Each image is cut
into square tiles along its length, every tile with the plot's class, and the
inference's centre square is one of them. The run's result has accuracy per
class and per date, and the confusion between classes on the held-out images.

Output: weights at ``Models/weights/<time>-<name>.pt``, usable with
run_inference (local weights, task classification).
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from gemini.workers.ml import training

BASES = {"yolo11n-cls": "yolo11n-cls.pt", "yolo11s-cls": "yolo11s-cls.pt", "yolo11m-cls": "yolo11m-cls.pt",
         "convnext-t": "convnext_tiny.fb_in22k_ft_in1k"}
TIMM_BASES = {"convnext-t": 384}  # base: image size it trains and runs at
TIMM_MARK = "gemi_timm_classifier"


def load_timm(path: str) -> Optional[dict]:
    """A timm plot classifier saved by train() (None for anything else)."""
    if not str(path).lower().endswith(".pt"):
        return None
    import torch

    try:
        d = torch.load(path, map_location="cpu", weights_only=True)
    except Exception:  # noqa: BLE001 — an Ultralytics checkpoint (pickled classes)
        return None
    return d if isinstance(d, dict) and d.get(TIMM_MARK) else None


class TimmClassifier:
    """A saved timm classifier: predict() averages its scores over the
    image's square tiles (the same tiles it was trained on)."""

    def __init__(self, bundle: dict):
        import timm
        import torch

        self.classes = list(bundle["classes"])
        self.imgsz = int(bundle["imgsz"])
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = timm.create_model(bundle["arch"], pretrained=False, num_classes=len(self.classes))
        self.model.load_state_dict(bundle["state_dict"])
        self.model.to(self.dev).eval()
        self.mean = torch.tensor(bundle["mean"]).view(3, 1, 1)
        self.std = torch.tensor(bundle["std"]).view(3, 1, 1)

    def tensor(self, tile):
        import numpy as np
        import torch

        a = np.asarray(tile.convert("RGB").resize((self.imgsz, self.imgsz)), dtype=np.float32) / 255
        return (torch.tensor(a).permute(2, 0, 1) - self.mean) / self.std

    def predict(self, image_path: str, top_k: int = 5) -> List[dict]:
        import torch
        from PIL import Image

        with Image.open(image_path) as im:
            tiles = square_tiles(im.convert("RGB"), max_tiles=3)
        x = torch.stack([self.tensor(t) for t in tiles]).to(self.dev)
        with torch.no_grad():
            p = torch.softmax(self.model(x).float(), 1).mean(0).cpu().tolist()
        order = sorted(range(len(p)), key=lambda i: -p[i])[:top_k]
        return [{"class": self.classes[i], "confidence": round(float(p[i]), 4)} for i in order]


def _train_timm(base: str, data: Path, classes: List[str], epochs: int, progress, workdir: Path) -> Path:
    """Fine-tune a timm backbone on the ImageFolder tree; returns the saved bundle."""
    import timm
    import torch
    import torch.nn.functional as F
    from PIL import Image

    imgsz = TIMM_BASES[base]
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    model = timm.create_model(BASES[base], pretrained=True, num_classes=len(classes)).to(dev)
    cfg = model.default_cfg
    helper = TimmClassifier.__new__(TimmClassifier)
    helper.imgsz = imgsz
    helper.mean = torch.tensor(cfg["mean"]).view(3, 1, 1)
    helper.std = torch.tensor(cfg["std"]).view(3, 1, 1)
    items = [(f, i) for i, c in enumerate(classes) for f in sorted((data / "train" / _safe(c)).glob("*.jpg"))]
    if not items:
        raise RuntimeError("No training images.")
    n = torch.bincount(torch.tensor([i for _, i in items]), minlength=len(classes)).float().clamp(min=1)
    # Square-root inverse frequency, capped: plain 1/n lets a class of ten
    # images take over the predictions (seen on a 10-image flowering class).
    w = (n.max() / n).sqrt().clamp(max=4.0)
    w = w / w.mean()
    opt = torch.optim.AdamW(model.parameters(), lr=2e-4, weight_decay=0.05)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
    amp = dev == "cuda"
    for ep in range(epochs):
        model.train()
        random.shuffle(items)
        for b in range(0, len(items), 16):
            xs, ys = [], []
            for f, i in items[b:b + 16]:
                with Image.open(f) as im:
                    t = im.convert("RGB")
                    if random.random() < 0.5:
                        t = t.transpose(Image.FLIP_LEFT_RIGHT)
                    if random.random() < 0.5:
                        t = t.transpose(Image.FLIP_TOP_BOTTOM)
                    xs.append(helper.tensor(t))
                ys.append(i)
            x, y = torch.stack(xs).to(dev), torch.tensor(ys, device=dev)
            with torch.autocast(dev, dtype=torch.bfloat16, enabled=amp):
                loss = F.cross_entropy(model(x), y, weight=w.to(dev), label_smoothing=0.1)
            opt.zero_grad()
            loss.backward()
            opt.step()
        sched.step()
        progress(15 + int(70 * (ep + 1) / epochs), {"stage": "training", "epoch": ep + 1, "epochs": epochs})
    out = workdir / "best.pt"
    torch.save({TIMM_MARK: True, "arch": BASES[base], "classes": classes, "imgsz": imgsz,
                "mean": list(cfg["mean"]), "std": list(cfg["std"]),
                "state_dict": {k: v.cpu() for k, v in model.state_dict().items()}}, out)
    return out


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "class"


def square_tiles(img, max_tiles: int = 4) -> list:
    """Square tiles along the image's long side (at most max_tiles, evenly
    spaced, overlapping when the image is not a whole number of squares)."""
    w, h = img.size
    s = min(w, h)
    n = max(1, min(max_tiles, round(max(w, h) / s)))
    span = max(w, h) - s
    out = []
    for i in range(n):
        off = int(round(span * (i / (n - 1) if n > 1 else 0.5)))
        box = (off, 0, off + s, s) if w >= h else (0, off, s, off + s)
        out.append(img.crop(box))
    return out


def build_dataset(labels: Dict[str, str], fetch: Callable[[str, str], None], root: Path, imgsz: int = 224,
                  val_dates: Optional[List[str]] = None, val_fraction: float = 0.2, seed: int = 0,
                  light_robust: int = 0, blur_robust: int = 0, quality: Optional[dict] = None) -> dict:
    """An ImageFolder tree (train/<class>/, val/<class>/) of square tiles."""
    from PIL import Image

    classes = sorted({str(c) for c in labels.values()})
    if len(classes) < 2:
        raise ValueError("A plot classifier needs at least two classes.")
    paths = sorted(labels)
    rng = random.Random(seed)
    if val_dates:
        held = set(val_dates)
        val = {p for p in paths if training.image_date(p) in held}
        if not val or len(val) == len(paths):
            raise ValueError("val_dates must hold out some images and leave some to train on.")
    else:
        order = paths[:]
        rng.shuffle(order)
        val = set(order[: max(1, round(len(order) * val_fraction))])
    quality = dict(quality or {})
    counts = {"classes": classes, "images_train": 0, "images_val": 0, "tiles_train": 0, "tiles_val": 0,
              "images_by_class": {c: 0 for c in classes}, "images_by_date": {}, "val_images": []}
    for split in ("train", "val"):
        for c in classes:
            (root / split / _safe(c)).mkdir(parents=True, exist_ok=True)
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    for n, p in enumerate(paths):
        c = str(labels[p])
        split = "val" if p in val else "train"
        local = src / f"{n}{Path(p).suffix or '.png'}"
        try:
            fetch(p, str(local))
            with Image.open(local) as im:
                im = im.convert("RGB")
                tiles = square_tiles(im)
        except Exception:
            continue
        finally:
            local.unlink(missing_ok=True)
        counts[f"images_{split}"] += 1
        counts["images_by_class"][c] += 1
        d = training.image_date(p) or "undated"
        counts["images_by_date"][d] = counts["images_by_date"].get(d, 0) + 1
        if split == "val":
            counts["val_images"].append([p, c])
        for t, tile in enumerate(tiles):
            tile = tile.resize((imgsz, imgsz))
            stem = f"{n}_{t}"
            tile.save(root / split / _safe(c) / f"{stem}.jpg", quality=95)
            counts[f"tiles_{split}"] += 1
            if split != "train":
                continue
            for k in range(light_robust):
                training.light_variant(tile, rng).save(root / "train" / _safe(c) / f"{stem}_l{k}.jpg", quality=92)
            for k in range(blur_robust):
                training.quality_variant(tile, rng, float(quality.get("blur_px", 3.0)),
                                         float(quality.get("min_scale", 0.5))).save(
                    root / "train" / _safe(c) / f"{stem}_q{k}.jpg", quality=95)
    if not counts["images_train"] or not counts["images_val"]:
        raise ValueError("No images could be read for training or validation.")
    return counts


def _centre_square(path: str, fetch, root: Path, name: str, imgsz: int):
    """The image's middle square at the classifier's size: the view training
    and inference both have."""
    from PIL import Image

    local = root / name
    try:
        fetch(path, str(local))
        with Image.open(local) as im:
            tiles = square_tiles(im.convert("RGB"), max_tiles=1)
            return tiles[0].resize((imgsz, imgsz))
    except Exception:
        return None
    finally:
        local.unlink(missing_ok=True)


def measure_quality(labeled: List[str], targets: List[str], fetch, root: Path, imgsz: int) -> dict:
    """training.fit_quality on squares at the classifier's size: how much
    blur and loss of detail make the labeled plots look like the plots the
    model will classify."""
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(0)
    labeled = labeled[:]
    rng.shuffle(labeled)
    src = [t for t in (_centre_square(p, fetch, root, f"s{i}{Path(p).suffix}", imgsz)
                       for i, p in enumerate(labeled[:12])) if t is not None]
    dst = [t for t in (_centre_square(p, fetch, root, f"t{i}{Path(p).suffix}", imgsz)
                       for i, p in enumerate(targets)) if t is not None]
    return training.fit_quality(src, dst)


def evaluate(model, val_images: List[list], fetch: Callable[[str, str], None], workdir: Path,
             classes: List[str]) -> dict:
    """Accuracy on the held-out plot images as inference sees them (whole
    image, centre square), per class and per date, and the confusion."""
    from collections import defaultdict

    conf: Dict[str, Dict[str, int]] = {c: {d: 0 for d in classes} for c in classes}
    by_date: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
    names = getattr(model, "names", {}) or {}
    for i, (p, truth) in enumerate(val_images):
        local = workdir / f"eval_{i}{Path(p).suffix or '.png'}"
        try:
            fetch(p, str(local))
            if isinstance(model, TimmClassifier):
                got = model.predict(str(local), top_k=1)[0]["class"]
            else:
                r = model.predict(str(local), verbose=False)[0]
                got = str(names.get(int(r.probs.top1), "")) if getattr(r, "probs", None) is not None else ""
        except Exception:
            continue
        finally:
            local.unlink(missing_ok=True)
        got = next((c for c in classes if _safe(c) == got or c == got), got)
        if truth in conf and got in conf[truth]:
            conf[truth][got] += 1
        d = training.image_date(p) or "undated"
        by_date[d][0] += int(got == truth)
        by_date[d][1] += 1
    total = sum(sum(r.values()) for r in conf.values())
    right = sum(conf[c][c] for c in classes)
    per_class = {c: (round(conf[c][c] / sum(conf[c].values()), 3) if sum(conf[c].values()) else None)
                 for c in classes}
    return {"accuracy": round(right / total, 3) if total else None, "images": total,
            "accuracy_by_class": per_class, "confusion": conf,
            "accuracy_by_date": {d: round(a / n, 3) for d, (a, n) in sorted(by_date.items()) if n}}


def train(params: dict, fetch, upload, progress, workdir: Path, base_weights=None, job_id: str = "") -> dict:
    name = str(params.get("name") or "plot classes")
    labels = {str(k): str(v) for k, v in (params.get("labels") or {}).items()}
    if not labels:
        raise ValueError("labels: {plot image path: class} is empty.")
    base = str(params.get("base") or "yolo11s-cls")
    if base not in BASES:
        raise ValueError(f"base: one of {sorted(BASES)}")
    timm_base = base in TIMM_BASES
    imgsz = int(params.get("imgsz") or (TIMM_BASES[base] if timm_base else 224))
    epochs = int(params.get("epochs") or (15 if timm_base else 40))
    blur = int(params.get("blur_robust") or 0)
    quality = {"blur_px": 3.0 if params.get("blur_px") is None else float(params["blur_px"]),
               "min_scale": 0.5 if params.get("min_scale") is None else float(params["min_scale"])}
    if blur and params.get("quality_from"):
        progress(3, {"stage": "measuring how sharp the images to classify are"})
        quality = measure_quality(list(labels), list(params["quality_from"])[:12], fetch, workdir / "quality", imgsz)
    progress(5, {"stage": "preparing the plot images"})
    counts = build_dataset(labels, fetch, workdir / "data", imgsz=imgsz,
                           val_dates=[str(d) for d in params.get("val_dates") or [] if d],
                           light_robust=int(params.get("light_robust") or 0), blur_robust=blur, quality=quality)
    progress(15, {"stage": "training", "images": counts["images_train"]})
    if timm_base:
        best = _train_timm(base, workdir / "data", counts["classes"], epochs, progress, workdir)
        scored = TimmClassifier(load_timm(str(best)))
    else:
        from ultralytics import YOLO

        local_base = base_weights(BASES[base]) if base_weights else BASES[base]
        model = YOLO(local_base)
        model.train(data=str(workdir / "data"), imgsz=imgsz, epochs=epochs, patience=15,
                    project=str(workdir / "runs"), name="cls", exist_ok=True, verbose=False, plots=False,
                    fliplr=0.5, flipud=0.5)
        best = next((workdir / "runs" / "cls" / "weights").glob("best.pt"), None)
        if best is None:
            raise RuntimeError("Training finished without weights.")
        scored = YOLO(str(best))
    progress(90, {"stage": "scoring the held-out plots"})
    scores = evaluate(scored, counts["val_images"], fetch, workdir, counts["classes"])
    weights_path = f"Models/weights/{int(time.time() * 1000)}-{_safe(name)}.pt"
    upload(str(best), weights_path)
    lineage = {"name": name, "weights_path": weights_path, "kind": "plot_classifier", "task_type": "classification",
               "base": base, "classes": counts["classes"], "images_by_class": counts["images_by_class"],
               "images_by_date": counts["images_by_date"], "val_dates": params.get("val_dates") or [],
               "light_robust": int(params.get("light_robust") or 0),
               **({"blur_robust": blur, "quality": quality} if blur else {}), "metrics": scores}
    meta = workdir / "lineage.json"
    meta.write_text(json.dumps(lineage))
    upload(str(meta), weights_path[:-3] + ".json")
    return {**lineage, "images_train": counts["images_train"], "images_val": counts["images_val"],
            "tiles_train": counts["tiles_train"], "job_id": job_id}
