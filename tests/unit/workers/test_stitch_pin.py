"""Frame-tie georeferencing of stitched plots (gemini.workers.stitch.pin).

Needs OpenCV, rasterio and pyproj, which live in the stitch worker image; run
there as in test_stitch_georef.py.
"""
import math

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
rasterio = pytest.importorskip("rasterio")
pytest.importorskip("pyproj")
from pyproj import Transformer  # noqa: E402

from gemini.workers.stitch import pin  # noqa: E402

LAT0, LON0 = 38.53662, -121.77654
MPP = 0.002  # ground metres per pixel of the synthetic field and frames


def field(w=1200, h=5000, seed=0):
    """A ground strip with plant-like texture; north is up, 1 px = MPP m."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), (60, 90, 120), np.uint8)
    for _ in range(4000):
        c = (int(rng.integers(0, w)), int(rng.integers(0, h)))
        cv2.ellipse(img, c, (int(rng.integers(4, 18)), int(rng.integers(3, 10))), float(rng.uniform(0, 180)),
                    0, 360, (int(rng.integers(20, 80)), int(rng.integers(100, 220)), int(rng.integers(20, 90))), -1)
    return img


def setup(tmp_path, squeeze=1.0):
    g = field()
    h, w = g.shape[:2]
    tr = Transformer.from_crs("EPSG:4326", "EPSG:32610", always_xy=True)
    inv = Transformer.from_crs("EPSG:32610", "EPSG:4326", always_xy=True)
    x0, y0 = tr.transform(LON0, LAT0)  # world position of the field's top-left corner
    frames, fw, fh = [], 640, 360
    # The rover drives north up the middle of the strip; frames have "forward" at image right.
    for k, row in enumerate(range(h - 400, 400, -120)):
        # Rotate so north (up in the field) points to the frame's right.
        rot = cv2.rotate(g[row - fw // 2: row + fw // 2, w // 2 - fh // 2: w // 2 + fh // 2], cv2.ROTATE_90_CLOCKWISE)
        p = tmp_path / f"f{k:03d}.png"
        cv2.imwrite(str(p), rot)
        lon, lat = inv.transform(x0 + (w / 2) * MPP, y0 - row * MPP)
        frames.append((p, lat, lon))
    # The mosaic: the strip as the frames see it (north to the right), mirrored, optionally
    # at another scale (AgRowStitch output is not at the frames' scale).
    strip = cv2.rotate(g[200:h - 200, w // 2 - 180: w // 2 + 180], cv2.ROTATE_90_CLOCKWISE)
    mos = cv2.flip(strip, 1)
    if squeeze != 1.0:
        mos = cv2.resize(mos, None, fx=squeeze, fy=squeeze, interpolation=cv2.INTER_AREA)
    mp = tmp_path / "mosaic.png"
    cv2.imwrite(str(mp), mos)
    return g, frames, mp, (x0, y0)


def located(tif, g, origin, patch_xy):
    """Where a field patch ends up in the GeoTIFF, vs where it truly is (metres)."""
    from rasterio.vrt import WarpedVRT

    with rasterio.open(tif) as src, WarpedVRT(src, crs=src.crs) as vrt:  # north-up view of the raster
        img = np.moveaxis(vrt.read(), 0, -1)
        t = vrt.transform
    px, py = patch_xy
    patch = g[py - 40: py + 40, px - 40: px + 40]
    k = t.a / MPP  # resample the patch to the GeoTIFF's pixel size
    patch = cv2.resize(patch, None, fx=1 / k, fy=1 / k, interpolation=cv2.INTER_AREA)
    res = cv2.matchTemplate(cv2.cvtColor(img, cv2.COLOR_RGB2BGR), patch, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(res)
    cx, cy = t @ (loc[0] + patch.shape[1] / 2, loc[1] + patch.shape[0] / 2)
    true = (origin[0] + px * MPP, origin[1] - py * MPP)
    return math.hypot(cx - true[0], cy - true[1]), score


@pytest.mark.parametrize("squeeze", [1.0, 0.8])
def test_pinned_plot_lands_on_the_ground(tmp_path, squeeze):
    g, frames, mp, origin = setup(tmp_path, squeeze)
    out = tmp_path / "georeferenced_plot_1_utm.tif"
    info = pin.pin_plot(mp, frames, out, every=3)
    assert info and info["georef"] == "frame_ties" and info["mirrored"]
    assert info["tie_frames"] >= 5 and info["frame_cover"] > 0.9
    for py in (1000, 2500, 4000):  # patches along the plot
        err, score = located(out, g, origin, (600, py))
        assert score > 0.5 and err < 0.03, (py, err, score)


def test_too_few_ties_falls_back(tmp_path):
    _, frames, _, _ = setup(tmp_path)
    blank = tmp_path / "blank.png"
    cv2.imwrite(str(blank), np.full((360, 3000, 3), 90, np.uint8))
    assert pin.pin_plot(blank, frames, tmp_path / "x.tif") is None


def test_rerun_writes_the_same_geotiff(tmp_path):
    _, frames, mp, _ = setup(tmp_path)
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    pin.pin_plot(mp, frames, a, every=3)
    pin.pin_plot(mp, frames, b, every=3)
    with rasterio.open(a) as ra, rasterio.open(b) as rb:
        assert ra.transform == rb.transform and (ra.read() == rb.read()).all()


def test_mosaic_stretch_no_frame_matches_is_reported(tmp_path):
    # A stitch that smeared the plot: half the mosaic is ground none of the frames show.
    _, frames, mp, _ = setup(tmp_path)
    mos = cv2.imread(str(mp))
    other = cv2.resize(field(seed=1)[:mos.shape[1], :mos.shape[0]], (mos.shape[1], mos.shape[0]))
    cv2.imwrite(str(mp), np.hstack([mos, other]))
    info = pin.pin_plot(mp, frames, tmp_path / "x.tif", every=3)
    assert info and 0.4 < info["frame_cover"] < 0.6


def test_geotiff_corners_are_the_plot_outline(tmp_path):
    # The raster follows the row, so its corners (what footprints and plot boundaries are built
    # from) are the plot's outline, not a north-up box around it.
    g, frames, mp, origin = setup(tmp_path)
    out = tmp_path / "georeferenced_plot_1_utm.tif"
    pin.pin_plot(mp, frames, out, every=3)
    with rasterio.open(out) as src:
        t, w, h = src.transform, src.width, src.height
    xs, ys = zip(*(t @ c for c in ((0, 0), (w, 0), (w, h), (0, h))))
    # the strip's true extent: 360 px across (x), rows 200..h-200 along (y)
    x0, x1 = origin[0] + (600 - 180) * MPP, origin[0] + (600 + 180) * MPP
    y0, y1 = origin[1] - (g.shape[0] - 200) * MPP, origin[1] - 200 * MPP
    assert abs(min(xs) - x0) < 0.03 and abs(max(xs) - x1) < 0.03
    assert abs(min(ys) - y0) < 0.03 and abs(max(ys) - y1) < 0.03


def test_track_corrected_onto_a_short_map_keeps_the_plot_width(tmp_path):
    # The drone map is 17% short along the row, and the track was corrected onto it: the plot
    # takes the map's length but keeps its true width, which the rover's own GPS gives.
    g, frames, mp, origin = setup(tmp_path)
    lat0 = frames[0][1]
    short = [(p, lat0 + 0.83 * (lat - lat0), lon) for p, lat, lon in frames]
    size = {}
    for name, own in (("without", None), ("with", [f[1:] for f in frames])):
        info = pin.pin_plot(mp, short, tmp_path / f"{name}.tif", own=own, every=3)
        with rasterio.open(tmp_path / f"{name}.tif") as src:
            t, w, h = src.transform, src.width, src.height
        c = [np.array(t @ q) for q in ((0, 0), (w, 0), (0, h), (w / 2, h / 2))]
        size[name] = math.dist(c[0], c[1]), math.dist(c[0], c[2]), c[3]
        assert info["across_scale"] == pytest.approx(1 / 0.83 if own else 1.0, abs=0.01)
    length, width = (g.shape[0] - 400) * MPP, 360 * MPP
    assert size["without"][1] == pytest.approx(0.83 * width, abs=0.01)  # what own is for
    assert size["with"][1] == pytest.approx(width, abs=0.01)
    assert size["with"][0] == pytest.approx(0.83 * length, abs=0.05)
    assert np.hypot(*(size["with"][2] - size["without"][2])) < 0.01  # and stays where it was


def test_own_positions_change_nothing_on_an_uncorrected_track(tmp_path):
    _, frames, mp, _ = setup(tmp_path)
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    pin.pin_plot(mp, frames, a, every=3)
    assert pin.pin_plot(mp, frames, b, own=[f[1:] for f in frames], every=3)["across_scale"] == 1.0
    with rasterio.open(a) as ra, rasterio.open(b) as rb:
        assert ra.transform == rb.transform and (ra.read() == rb.read()).all()


def test_a_frame_without_gps_is_left_out(tmp_path):
    # One photo without a fix must not cost the plot its placement, or its true width.
    _, frames, mp, _ = setup(tmp_path)
    nan = float("nan")
    lat0 = frames[0][1]
    own = [f[1:] for f in frames]
    short = [(p, lat0 + 0.83 * (lat - lat0), lon) for p, lat, lon in frames]
    short[3], own[3] = (short[3][0], nan, nan), (nan, nan)
    info = pin.pin_plot(mp, short, tmp_path / "a.tif", own=own, every=1)
    assert info and info["tie_frames"] >= 5
    assert info["across_scale"] == pytest.approx(1 / 0.83, abs=0.01)
    # No own position for a frame that is placed: the width can't be trusted to it.
    own[5] = (nan, nan)
    assert pin.pin_plot(mp, short, tmp_path / "b.tif", own=own, every=1)["across_scale"] == 1.0
    assert pin.pin_plot(mp, [(p, nan, nan) for p, _, _ in frames], tmp_path / "c.tif") is None


def test_a_frame_without_gps_does_not_change_which_others_are_used(tmp_path, monkeypatch):
    # Swapping the rest for their neighbours moves a plot that the stitch smeared by a metre.
    _, frames, mp, _ = setup(tmp_path)
    used, real = [], pin.find_ties
    monkeypatch.setattr(pin, "find_ties", lambda m, pts: used.append([p for p, *_ in pts]) or real(m, pts))
    pin.pin_plot(mp, frames, tmp_path / "all.tif")
    nan = float("nan")
    gap = [(p, nan, nan) if i == 2 else (p, la, lo) for i, (p, la, lo) in enumerate(frames)]
    pin.pin_plot(mp, gap, tmp_path / "gap.tif")
    assert used[1] == [p for p in used[0] if p != frames[2][0]]


def test_tie_out_of_order_along_the_row_is_dropped():
    # (u, v, x, y, mirrored, extent): frames 2 m apart along x, at 1000 px per m in the mosaic;
    # the 4th matched a look-alike stretch 1.5 m back.
    ties = [(1000.0 * i, 50.0, 2.0 * i, 0.0, True, 900.0) for i in range(6)]
    ties[3] = (1500.0, 50.0, 6.0, 0.0, True, 900.0)
    assert pin.monotonic_ties(ties) == [ties[i] for i in (0, 1, 2, 4, 5)]
