"""The files a bundle carries beside its tables: plot images and frames,
the results drawn on them (predictions, boundaries) and, when asked for,
each flight's orthomosaic.

Files sit in a bundle as ``files/<root>/<season>/<site>/<population>/<rest>``:
the path they had in storage with the experiment left out, so an import puts
them under whatever name the experiment has there.

Images travel at full size, or as smaller copies to look at (``preview``):
each image no larger than ``max_px`` on its long side. Box positions in the
results are scaled with them, so detections still sit on the right spot.
Smaller copies are for viewing only; models should not be trained or run on
them, and the bundle and the destination both say so.

Nothing here touches storage or a database: the pure parts, for tests.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from typing import Optional

IMAGE_SIZES = ("none", "preview", "full")
DEFAULT_MAX_PX = 1024
PREVIEW_MARKER = "bundle-preview.json"

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RASTER = re.compile(r"\.(jpe?g|png|tiff?)$", re.IGNORECASE)
_TEXT = re.compile(r"\.(json|geojson|csv|txt)$", re.IGNORECASE)
_STORED = re.compile(r"\.(jpe?g|png)$", re.IGNORECASE)  # compressed already


def is_date(part: str) -> bool:
    return bool(_DATE.match(part))


def kind(rel: str) -> Optional[str]:
    """What a file below a population folder is, from its path there
    (``2026-08-10/Drone/RGB/PlotFrames/crops/x.jpg``): ``plot`` (plot images
    and frames, with their tables), ``result`` (predictions, boundaries,
    inference runs, other small files), ``ortho`` (a flight's orthomosaic and
    elevation rasters) or None (not carried)."""
    parts = rel.split("/")
    if not parts or not is_date(parts[0]):
        # Beside the dates: plot boundaries, plot markings.
        return "result" if not _RASTER.search(rel) else None
    if "PlotImages" in parts and "inference" in parts:
        return "result"
    if "PlotImages" in parts or "PlotFrames" in parts:
        return "plot"
    if "predictions" in parts or "traits" in parts or "plot-boundaries" in parts:
        return "result"
    # {date}/{platform}/{sensor}/file: the flight's own outputs.
    if len(parts) == 4:
        return "ortho" if _RASTER.search(rel) else "result"
    return None


def wanted(rel: str, images: str, orthomosaics: bool) -> bool:
    k = kind(rel)
    if images == "none" or k is None:
        return False
    if k == "ortho":
        # A smaller copy of an orthomosaic would lose its place on the map.
        return orthomosaics and images == "full"
    return True


def data_twins(objects: list[str]) -> set[str]:
    """TIFFs that have a picture of themselves beside them (``x.tif`` next to
    ``x.jpg`` or ``x.png``): a thermal frame's temperatures and its colour
    view. Smaller copies are for looking, so they carry the view only."""
    views = {o.rsplit(".", 1)[0] for o in objects if re.search(r"\.(jpe?g|png)$", o, re.IGNORECASE)}
    return {o for o in objects if re.search(r"\.tiff?$", o, re.IGNORECASE) and o.rsplit(".", 1)[0] in views}


def member_name(root: str, season: str, site: str, population: str, rel: str) -> str:
    return f"files/{root}/{season}/{site}/{population}/{rel}"


def destination(member: str, experiment: str) -> str:
    """The storage path for a bundle member, under ``experiment``."""
    _files, root, season, rest = member.split("/", 3)
    return f"{root}/{season}/{experiment}/{rest}"


def compress_type(name: str) -> int:
    import zipfile
    return zipfile.ZIP_STORED if _STORED.search(name) else zipfile.ZIP_DEFLATED


@dataclass
class Shrunk:
    data: Optional[bytes]  # None: could not be made smaller (left out)
    scale: float           # new size / old size (1.0: unchanged)
    size: tuple[int, int] = (0, 0)


def shrink(name: str, raw: bytes, max_px: int) -> Shrunk:
    """A smaller copy of an image in the same format, or the image itself
    when it is small enough already. Radiometric TIFFs keep their values
    (resampled, not rescaled to 8 bits)."""
    if not _RASTER.search(name):
        return Shrunk(raw, 1.0)
    from PIL import Image

    try:
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            if max(w, h) <= max_px:
                return Shrunk(raw, 1.0, (w, h))
            s = max_px / max(w, h)
            size = (max(1, round(w * s)), max(1, round(h * s)))
            fmt = im.format
            out = io.BytesIO()
            if fmt == "JPEG":
                im.convert("RGB").resize(size, Image.LANCZOS).save(out, "JPEG", quality=82, optimize=True)
            elif fmt == "PNG":
                small = im.resize(size, Image.LANCZOS)
                small.save(out, "PNG", optimize=True)
            elif fmt == "TIFF":
                # Values matter here (temperatures): resample, keep the mode.
                small = im.resize(size, Image.BILINEAR if im.mode in ("F", "I", "I;16") else Image.LANCZOS)
                small.save(out, "TIFF", compression="tiff_deflate")
            else:
                return Shrunk(raw, 1.0, (w, h))
            return Shrunk(out.getvalue(), size[0] / w, size)
    except Exception:
        return Shrunk(None, 1.0)


_BOX_KEYS = ("x", "y", "width", "height", "x_min", "y_min", "x_max", "y_max", "cx", "cy")


def _scale_points(pts, s: float):
    if isinstance(pts, list):
        out = []
        for p in pts:
            if isinstance(p, dict):
                out.append({k: (v * s if k in ("x", "y") and isinstance(v, (int, float)) else v) for k, v in p.items()})
            elif isinstance(p, (list, tuple)) and all(isinstance(v, (int, float)) for v in p):
                out.append([v * s for v in p])
            else:
                out.append(p)
        return out
    return pts


def _scale_prediction(p: dict, s: float) -> dict:
    q = dict(p)
    for k in _BOX_KEYS:
        if isinstance(q.get(k), (int, float)) and not isinstance(q.get(k), bool):
            q[k] = q[k] * s
    if "points" in q:
        q["points"] = _scale_points(q["points"], s)
    if isinstance(q.get("bbox"), list) and all(isinstance(v, (int, float)) for v in q["bbox"]):
        q["bbox"] = [v * s for v in q["bbox"]]
    return q


def scale_results(raw: bytes, scales: dict[str, float]) -> tuple[bytes, int]:
    """Results whose boxes belong to images that were made smaller, with the
    boxes scaled to match. ``scales`` maps a storage path to its factor.
    Returns the new content and how many plots' boxes were scaled."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw, 0
    n = 0

    def walk(v):
        nonlocal n
        if isinstance(v, dict):
            s = scales.get(v.get("object_name")) if isinstance(v.get("object_name"), str) else None
            if s and s != 1.0 and isinstance(v.get("predictions"), list):
                n += 1
                return {**{k: walk(x) for k, x in v.items() if k != "predictions"},
                        "predictions": [_scale_prediction(p, s) if isinstance(p, dict) else p
                                        for p in v["predictions"]],
                        "preview_scale": s}
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    out = walk(doc)
    if not n:
        return raw, 0
    return json.dumps(out, ensure_ascii=False).encode(), n


def rewrite_paths(name: str, raw: bytes, seasons: list[str], old: str, new: str) -> bytes:
    """Paths in a text file (``Processed/2026/<old>/…``) moved to the
    experiment's name here, for a bundle brought in as a copy."""
    if old == new or not _TEXT.search(name):
        return raw
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        return raw
    for root in ("Processed", "Raw"):
        for s in seasons:
            text = text.replace(f"{root}/{s}/{old}/", f"{root}/{s}/{new}/")
    return text.encode()


def marker(bundle_object: str, max_px: int, created_at: Optional[str]) -> bytes:
    """Written beside smaller copies on import: what they are and where they came from."""
    return json.dumps({
        "preview": True,
        "max_px": max_px,
        "note": "Smaller copies brought in from a bundle, for viewing. Do not train or run models on them.",
        "bundle": bundle_object,
        "exported_at": created_at,
    }, indent=1).encode()
