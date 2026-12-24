"""Georeference a stitched plot from the GPS of its own frames (tie points).

georef.georeference_plot lays a mosaic along its GPS line with the length set
to the GPS distance between the first and last frame. The mosaic is one frame
footprint longer than that (it runs from the near edge of the first frame to
the far edge of the last), so plots come out short: 27-47% on the 2025-08-08
example run. AgRowStitch mosaics are also mirror images of the frames.

Here, some of the plot's frames are matched into the mosaic (SIFT, plain and
mirrored). Each match ties a mosaic pixel to that frame's GPS position. A
similarity fit gives heading and cross-track placement; along the row, the
mosaic is placed piecewise-linearly between tie points, which follows uneven
stretch inside the plot. Across the row the fitted scale is used, i.e. the
mosaic is assumed locally isotropic (true of the matched frames on the
example run). A track corrected onto a stretched drone map (Plot Marking,
"Mark from drone") breaks that: its length is the map's, not the ground's, so
the width is then scaled from the rover's own positions, which the corrected
file keeps as lat_raw / lon_raw. The mosaic is resampled to a north-up UTM
GeoTIFF. No camera height or footprint is assumed.

The ties also show how much of the mosaic the frames account for
(frame_cover): stretches of the mosaic no frame matches are usually where
AgRowStitch smeared or stretched the plot (half of plot 11 on the example run).
They are reported, not cut.

    pin_plot(mosaic_png, frames, out_tif) -> dict | None   (None: use georef)
"""
from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

logger = logging.getLogger(__name__)

WORK_WIDTH = 640  # frames are matched at this width, the mosaic at the same scale


def _gray(img, cv2):
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img


def _match(frame, mosaic_features, cv2, sift, clahe, min_inliers=15):
    """Similarity frame -> mosaic (2x3) and inlier count, or None."""
    k1, d1 = sift.detectAndCompute(clahe.apply(frame), None)
    k2, d2 = mosaic_features
    if d1 is None or d2 is None or len(k1) < min_inliers or len(k2) < min_inliers:
        return None
    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(d1, d2, k=2)
    good = [m for m, n in (p for p in pairs if len(p) == 2) if m.distance < 0.8 * n.distance]
    if len(good) < min_inliers:
        return None
    src = np.float32([k1[m.queryIdx].pt for m in good])
    dst = np.float32([k2[m.trainIdx].pt for m in good])
    cv2.setRNGSeed(0)  # RANSAC samples at random: a fixed seed makes reruns write the same GeoTIFF
    M, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
    if M is None or int(inl.sum()) < min_inliers:
        return None
    scale = math.hypot(M[0, 0], M[1, 0])
    if not 0.6 < scale < 1.6:
        return None
    return M, int(inl.sum())


def find_ties(mosaic_png: Path, frames: Sequence[tuple[Path, float, float]]):
    """frames: (image path, x, y) in a metric CRS. Returns [(u, v, x, y, mirrored, extent)],
    extent = the matched frame's length along the mosaic's u axis, in mosaic pixels."""
    import cv2

    # No feature cap: the mosaic's features are computed once and spread over the whole plot,
    # so a cap leaves few near any one frame (more ties per plot, and fewer bad worst cases).
    sift, clahe = cv2.SIFT_create(), cv2.createCLAHE(2.0, (8, 8))
    mosaic = cv2.imread(str(mosaic_png), cv2.IMREAD_GRAYSCALE)
    ties, small, feats, s = [], None, None, None
    for path, x, y in frames:
        img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            continue
        k = WORK_WIDTH / img.shape[1]
        img = cv2.resize(img, (WORK_WIDTH, round(img.shape[0] * k)), interpolation=cv2.INTER_AREA)
        if small is None:
            s = k
            small = cv2.resize(mosaic, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
            feats = sift.detectAndCompute(clahe.apply(small), None)
        best = None
        for mirrored in (True, False):
            r = _match(cv2.flip(img, 1) if mirrored else img, feats, cv2, sift, clahe)
            if r and (best is None or r[1] > best[0][1]):
                best = (r, mirrored)
        if best:
            (M, _), mirrored = best
            u, v = M @ (img.shape[1] / 2, img.shape[0] / 2, 1)
            extent = abs(M[0, 0]) * img.shape[1] + abs(M[0, 1]) * img.shape[0]
            if 0 <= u < small.shape[1] and 0 <= v < small.shape[0]:
                ties.append((u / s, v / s, x, y, mirrored, extent / s))
    return ties


def frame_cover(ties, mosaic_width: float) -> float:
    """Share of the mosaic's length (u) that lies under a matched frame."""
    covered, end = 0.0, 0.0
    for a, b in sorted((t[0] - t[5] / 2, t[0] + t[5] / 2) for t in ties):
        a, b = max(a, end, 0.0), min(b, mosaic_width)
        if b > a:
            covered, end = covered + b - a, b
    return float(covered / mosaic_width) if mosaic_width > 0 else 0.0


class TieTransform:
    """Mosaic pixel (u, v) -> world (x, y) through tie points."""

    def __init__(self, ties, across: float = 1.0):
        """across: scale across the row over the fitted scale (1 = isotropic)."""
        t = np.asarray([r[:4] for r in ties], float)
        self.mirrored = 2 * sum(r[4] for r in ties) >= len(ties)
        # A frame is an ordinary overhead view (image -> map flips y); a mirrored mosaic is not.
        self.sv = (1.0 if self.mirrored else -1.0) * across
        p = np.column_stack([t[:, 0], self.sv * t[:, 1]])
        q = t[:, 2:4]
        mp, mq = p.mean(0), q.mean(0)
        u_, sv_, vt = np.linalg.svd((q - mq).T @ (p - mp))
        d = np.sign(np.linalg.det(u_ @ vt)) or 1.0
        self.R = u_ @ np.diag([1.0, d]) @ vt
        self.s = float((sv_ * [1.0, d]).sum() / ((p - mp) ** 2).sum())
        self.t = mq - self.s * self.R @ mp
        # along-track: true position of each tie in the fitted frame, against its u
        true = (q - self.t) @ self.R / self.s
        self.order = np.argsort(p[:, 0])
        self.u, self.k = p[self.order, 0], true[self.order, 0]

    def along(self, u):
        u = np.asarray(u, float)
        k = np.interp(u, self.u, self.k)
        k = np.where(u < self.u[0], self.k[0] + (u - self.u[0]), k)
        return np.where(u > self.u[-1], self.k[-1] + (u - self.u[-1]), k)

    def to_world(self, u, v):
        local = np.stack([self.along(u), self.sv * np.asarray(v, float)])
        return (self.s * self.R @ local).T + self.t

    def along_inverse(self, k):
        """Mosaic u of an along-row position k (needs ties in order, see monotonic_ties)."""
        k = np.asarray(k, float)
        ku, uu = (self.k, self.u) if self.k[-1] >= self.k[0] else (self.k[::-1], self.u[::-1])
        u = np.interp(k, ku, uu)
        u = np.where(k < ku[0], uu[0] + (k - ku[0]), u)
        return np.where(k > ku[-1], uu[-1] + (k - ku[-1]), u)

    def to_pixel(self, x, y):
        k, v = self.R.T @ (np.stack([x, y]) - self.t[:, None]) / self.s
        return self.along_inverse(k), v / self.sv


def monotonic_ties(ties):
    """Drop ties that would fold the mosaic onto itself.

    Along the row, a tie's mosaic position (u) and its ground position must increase together.
    A frame matched to a look-alike stretch of row breaks that (on the example run, one frame
    of plot 10 landed 50 cm from its place), and the along-row map is then not invertible.
    Keeps the longest run of ties that is in order; between runs as long, the one whose
    along-row scale is the most even (a misplaced tie makes the scale jump next to it).
    """
    if len(ties) < 3:
        return list(ties)
    tf = TieTransform(ties)
    k, u, n = tf.k, tf.u, len(ties)
    # best[i] = (ties in the run ending at i, -sum |log local scale|); the fit makes scale ~1
    best, prev = [(1, 0.0)] * n, [-1] * n
    for i in range(n):
        for j in range(i):
            if k[j] < k[i] and u[j] < u[i]:
                cand = (best[j][0] + 1, best[j][1] - abs(math.log((k[i] - k[j]) / (u[i] - u[j]))))
                if cand > best[i]:
                    best[i], prev[i] = cand, j
    i, keep = max(range(n), key=best.__getitem__), []
    while i >= 0:
        keep.append(int(tf.order[i]))
        i = prev[i]
    return [ties[i] for i in sorted(keep)]


def holdout_error_m(ties) -> Optional[float]:
    """RMS ground error of each tie predicted from the others (needs >= 4 ties)."""
    if len(ties) < 4:
        return None
    e = []
    for i, r in enumerate(ties):
        x, y = TieTransform(ties[:i] + ties[i + 1:]).to_world([r[0]], [r[1]])[0]
        e.append(math.hypot(x - r[2], y - r[3]))
    return float(np.sqrt(np.mean(np.square(e))))


def across_scale(ties, own_ties) -> float:
    """The mosaic's true scale over its scale on the track it is placed with: the same ties at
    the rover's own positions, over the ties as placed."""
    return TieTransform(own_ties).s / TieTransform(ties).s


def write_geotiff(mosaic_png: Path, tf: TieTransform, out_tif: Path, epsg: int,
                  res_m: Optional[float] = None):
    """Resample the mosaic to a GeoTIFF whose pixel grid follows the row (a rotated raster, like
    georef.georeference_plot's), so the raster's corners are the plot's outline: footprints,
    centres and plot boundaries built from it are the plot's. res_m defaults to the mosaic's
    own ground pixel size. Returns the mosaic's (width, height)."""
    import cv2
    import rasterio
    from rasterio.transform import Affine

    img = cv2.cvtColor(cv2.imread(str(mosaic_png)), cv2.COLOR_BGR2RGB)
    h, w = img.shape[:2]
    res = res_m or tf.s
    r = res / tf.s  # one output pixel in the fitted frame's units
    k0, k1 = sorted(float(k) for k in tf.along([0.0, float(w)]))
    q0, q1 = sorted((0.0, tf.sv * h))  # across the row, q = sv * v
    W, H = int(math.ceil((k1 - k0) / r)), int(math.ceil((q1 - q0) / r))
    # output pixel (col, row) -> fitted frame (k0 + col * r, q1 - row * r) -> world via s R + t
    u = tf.along_inverse(k0 + (np.arange(W) + 0.5) * r).astype(np.float32)
    v = ((q1 - (np.arange(H) + 0.5) * r) / tf.sv).astype(np.float32)
    out = cv2.remap(img, np.broadcast_to(u[None, :], (H, W)), np.broadcast_to(v[:, None], (H, W)),
                    cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    a = res * tf.R @ np.diag([1.0, -1.0])
    x0, y0 = tf.t + tf.s * tf.R @ (k0, q1)
    with rasterio.open(str(out_tif), "w", driver="GTiff", height=H, width=W, count=3, dtype=out.dtype,
                       crs=f"EPSG:{epsg}", transform=Affine(a[0, 0], a[0, 1], x0, a[1, 0], a[1, 1], y0),
                       compress="deflate", tiled=True) as dst:
        dst.write(np.moveaxis(out, -1, 0))
    return w, h


def pin_plot(mosaic_png: Path, frames: Sequence[tuple[Path, float, float]], out_tif: Path,
             *, own: Optional[Sequence[tuple[float, float]]] = None,
             every: int = 2, min_ties: int = 3) -> Optional[dict]:
    """frames: (image path, lat, lon) in capture order. own: each frame's (lat, lon) as the
    rover recorded it, when frames carry a corrected track; sets the plot's width. Writes
    out_tif and returns {"georef": "frame_ties", "tie_frames", "mirrored", "holdout_rms_cm",
    "frame_cover", "across_scale"}, or None when fewer than min_ties frames match (the caller
    then uses georef)."""
    from pyproj import Transformer

    from .georef import pick_utm_epsg

    # A frame without a GPS fix can't be a tie. The others stay the same: every 2nd one and both ends.
    fix = [i for i, f in enumerate(frames) if np.isfinite(f[1:]).all()]
    if len(fix) < 2:
        return None
    sub = sorted({*range(0, len(frames), every), fix[0], fix[-1]} & set(fix))
    if own is not None and not np.isfinite([own[i] for i in sub]).all():
        own = None
    lat0 = float(np.mean([frames[i][1] for i in fix]))
    lon0 = float(np.mean([frames[i][2] for i in fix]))
    epsg = pick_utm_epsg(lon0, lat0)
    tr = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    pts = [(frames[i][0], *tr.transform(frames[i][2], frames[i][1])) for i in sub]
    found = find_ties(Path(mosaic_png), pts)
    ties = monotonic_ties(found)
    if len(ties) < len(found):
        logger.info("%s: dropped %d tie frame(s) out of order along the row", Path(out_tif).stem,
                    len(found) - len(ties))
    if len(ties) < min_ties:
        logger.info("%s: %d tie frames, using the GPS-line georeference", Path(out_tif).stem, len(ties))
        return None
    across = 1.0
    if own is not None:
        at = {pt[1:]: tr.transform(own[i][1], own[i][0]) for i, pt in zip(sub, pts)}
        across = across_scale(ties, [(*t[:2], *at[t[2:4]], *t[4:]) for t in ties])
    tf = TieTransform(ties, across)
    w, _ = write_geotiff(Path(mosaic_png), tf, Path(out_tif), epsg)
    err = holdout_error_m(ties)
    cover = frame_cover(ties, w)
    if cover < 0.9:
        logger.warning("%s: frames account for only %.0f%% of the mosaic's length; the rest is likely "
                       "smeared or stretched by the stitch", Path(out_tif).stem, 100 * cover)
    return {"georef": "frame_ties", "tie_frames": len(ties), "mirrored": tf.mirrored,
            "holdout_rms_cm": None if err is None else round(err * 100, 1), "frame_cover": round(cover, 2),
            "across_scale": round(across, 3)}
