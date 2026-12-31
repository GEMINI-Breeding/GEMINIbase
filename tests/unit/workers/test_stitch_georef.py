"""Georeferencing stitched ground plots (gemini.workers.stitch.georef).

Needs rasterio/pyproj, which live in the stitch worker image, not the unit
test environment; run there with

    docker compose run --rm --no-deps -v "$PWD/backend/tests:/app/tests" \\
        --entrypoint python geminibase-worker-stitch -m pytest /app/tests/unit/workers/test_stitch_georef.py
"""
import numpy as np
import pandas as pd
import pytest

rasterio = pytest.importorskip("rasterio")
pytest.importorskip("pyproj")
from PIL import Image  # noqa: E402

from gemini.workers.stitch import georef  # noqa: E402

LAT0, LON0 = 38.53662, -121.77654


def southbound(n=8, step_deg=3e-6):
    return pd.DataFrame({"lat": LAT0 - step_deg * np.arange(n), "lon": [LON0] * n})


def strip(path, w=600, h=200, colour=(40, 160, 40)):
    Image.new("RGB", (w, h), colour).save(path)
    return path


def test_plot_is_laid_along_its_track(tmp_path):
    gps = southbound()
    out = tmp_path / "georeferenced_plot_1_utm.tif"
    assert georef.georeference_plot(strip(tmp_path / "p1.png"), gps, out)
    with rasterio.open(out) as src:
        assert src.crs.to_epsg() == 32610  # UTM 10N for Davis
        assert src.count == 3
    ring = georef.footprint_wgs84(out)
    lats = [lat for _, lat in ring]
    lons = [lon for lon, _ in ring]
    # Spans the track's length north-south (~2.3 m) and ~1 m across it.
    assert min(lats) == pytest.approx(gps.lat.min(), abs=2e-6)
    assert max(lats) == pytest.approx(gps.lat.max(), abs=2e-6)
    assert max(lons) - min(lons) == pytest.approx(1.0 / (111_320 * np.cos(np.radians(LAT0))), rel=0.1)
    lon_c, lat_c = georef.center_wgs84(out)
    assert lat_c == pytest.approx(gps.lat.mean(), abs=1e-6)
    assert lon_c == pytest.approx(LON0, abs=1e-6)


def test_too_little_gps_is_refused(tmp_path):
    assert not georef.georeference_plot(
        strip(tmp_path / "p.png"), southbound(n=1), tmp_path / "x.tif"
    )


def test_combined_mosaic_is_a_cog_with_nodata_between_plots(tmp_path):
    a = tmp_path / "georeferenced_plot_1_utm.tif"
    b = tmp_path / "georeferenced_plot_2_utm.tif"
    track = southbound(n=20)
    georef.georeference_plot(strip(tmp_path / "a.png"), track.iloc[:6], a)
    georef.georeference_plot(strip(tmp_path / "b.png", colour=(200, 60, 60)), track.iloc[12:], b)
    utm, wgs = tmp_path / "combined_mosaic_utm.tif", tmp_path / "combined_mosaic.tif"
    assert georef.combine_utm_tiffs([a, b], utm, wgs)
    with rasterio.open(wgs) as src:
        assert src.crs.to_epsg() == 4326
        assert src.nodata == 0
        assert src.overviews(1), "a COG carries overviews"
        assert src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        data = src.read()
    covered = data.any(axis=0)
    # Both plots are there, with a gap of nodata between them.
    assert 0.2 < covered.mean() < 0.9
    rows = covered.any(axis=1)
    edges = np.flatnonzero(np.diff(rows.astype(int)))
    assert len(edges) >= 2, "expected a nodata band between the two plots"
    assert not (tmp_path / "combined_mosaic.plain.tif").exists()


def test_lane_band_is_placed_beside_the_gps_line(tmp_path):
    # Two plots per frame (top / bottom): each band is stitched separately
    # and must land on its own side of the GPS line, at its true width.
    gps = southbound()
    out_top = tmp_path / "top.tif"
    out_bottom = tmp_path / "bottom.tif"
    band = {"offset_px": -270.0, "size_px": 540}  # top half of a 1080-px frame
    assert georef.georeference_plot(strip(tmp_path / "t.png", h=150), gps, out_top, band=band)
    assert georef.georeference_plot(
        strip(tmp_path / "b.png", h=150), gps, out_bottom, band={**band, "offset_px": 270.0}
    )
    (lon_t, _), (lon_b, _) = georef.center_wgs84(out_top), georef.center_wgs84(out_bottom)
    # Opposite sides of the line, symmetric about it.
    assert (lon_t - LON0) * (lon_b - LON0) < 0
    assert (lon_t - LON0) == pytest.approx(-(lon_b - LON0), rel=1e-3)
    # Square pixels: the band spans h * (track length / w) across the track,
    # and its centre sits half a band from the line.
    track_m = np.hypot(0, 3e-6 * 7 * 111_320)
    band_m = 150 * track_m / 600
    m_per_deg_lon = 111_320 * np.cos(np.radians(LAT0))
    assert abs(lon_t - LON0) * m_per_deg_lon == pytest.approx(band_m / 2, rel=0.05)


def test_lane_band_counts_one_frame_beyond_the_gps_span(tmp_path):
    # The mosaic holds the span between the first and last frame centres plus
    # one frame's own length: scaled by the span alone, the band comes out at
    # its true width (Riverside lanes were 40-60 % too narrow without this).
    gps = southbound()
    track_m = np.hypot(0, 3e-6 * 7 * 111_320)
    # Mosaic 900 px long = the GPS span (600 px) + one frame (1080 px at 150/540 = 300 px).
    band = {"offset_px": -270.0, "size_px": 540, "along_px": 1080}  # 1080 * 150/540 = 300 mosaic px
    out = tmp_path / "top.tif"
    assert georef.georeference_plot(strip(tmp_path / "t.png", w=900, h=150), gps, out, band=band)
    with rasterio.open(out) as src:
        px = float(np.hypot(src.transform.a, src.transform.d))
    assert px * 900 == pytest.approx(track_m * 900 / 600, rel=0.02)
    # The band is 150 px across at the same scale: 1.5 x the old estimate.
    assert px * 150 == pytest.approx(150 * track_m / 600, rel=0.02)


def _column_zero_lat(tif):
    with rasterio.open(tif) as src:
        x, y = src.transform * (0, src.height / 2)
        from pyproj import Transformer
        return Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True).transform(x, y)[1]


def test_first_frame_side_sets_which_end_of_the_mosaic_meets_the_track_start(tmp_path):
    gps = southbound()  # starts in the north
    grew_left, grew_right = tmp_path / "l.tif", tmp_path / "r.tif"
    assert georef.georeference_plot(strip(tmp_path / "p.png"), gps, grew_left)
    assert georef.georeference_plot(strip(tmp_path / "p.png"), gps, grew_right, first_frame_left=True)
    # A mosaic that grew leftward has its first frame on the right: column 0 is the
    # track's end (south). One turned back from a RIGHT stitch starts at column 0.
    assert _column_zero_lat(grew_left) == pytest.approx(gps.lat.min(), abs=2e-6)
    assert _column_zero_lat(grew_right) == pytest.approx(gps.lat.max(), abs=2e-6)


def test_first_frame_side_is_read_from_agrowstitchs_frame_record(tmp_path):
    assert georef.first_frame_at_left(tmp_path) is None
    pd.DataFrame({"image": ["a", "b", "c"], "x": [4400.0, 2700.0, 1050.0], "y": [480.0] * 3}).to_csv(
        tmp_path / "full_res_images_image_registration.csv")
    assert georef.first_frame_at_left(tmp_path) is False
    pd.DataFrame({"image": ["a", "b", "c"], "x": [100.0, 1800.0, 3400.0], "y": [480.0] * 3}).to_csv(
        tmp_path / "full_res_images_image_registration.csv")
    assert georef.first_frame_at_left(tmp_path) is True
