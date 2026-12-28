"""Bundles that carry files: what is taken, smaller copies, boxes scaled with
them, paths for a copy, and the zip round trip (no storage, no database)."""

import io
import json
import zipfile

import numpy as np
import pandas as pd
import pytest
from PIL import Image

from gemini.bundles import files as F
from gemini.bundles.format import Bundle, Existing, plan, read_bundle, write_bundle


def _img(fmt: str, size=(2000, 1000), mode="RGB") -> bytes:
    buf = io.BytesIO()
    if mode == "F":
        Image.fromarray(np.full((size[1], size[0]), 31.5, dtype=np.float32), "F").save(buf, fmt)
    else:
        Image.new(mode, size, (120, 200, 40)).save(buf, fmt)
    return buf.getvalue()


@pytest.mark.parametrize("rel,kind", [
    ("2026-08-10/Drone/RGB/PlotFrames/crops/plot_1_frame1.jpg", "plot"),
    ("2026-08-10/Drone/RGB/PlotFrames/manifest.csv", "plot"),
    ("2026-08-10/Drone/RGB/PlotImages/plot_1.png", "plot"),
    ("2026-08-10/Drone/RGB/PlotImages/inference/all-plots.json", "result"),
    ("2026-08-10/Drone/RGB/predictions/flower.json", "result"),
    ("2026-08-10/Drone/RGB/traits/boundaries-v1.geojson", "result"),
    ("2026-08-10/Drone/RGB/odm_orthophoto-1.tif", "ortho"),
    ("2026-08-10/Drone/RGB/odm_cameras-1.json", "result"),
    ("Plot-Boundary-WGS84.geojson", "result"),
    ("2026-08-10/Drone/RGB/somewhere/else.bin", None),
])
def test_kind(rel, kind):
    assert F.kind(rel) == kind


def test_orthomosaics_only_at_full_size_and_when_asked():
    o = "2026-08-10/Drone/RGB/odm_orthophoto-1.tif"
    assert not F.wanted(o, "full", False)
    assert F.wanted(o, "full", True)
    assert not F.wanted(o, "preview", True)
    assert not F.wanted("2026-08-10/Drone/RGB/PlotImages/p.png", "none", True)


def test_member_and_destination_drop_the_experiment():
    m = F.member_name("Processed", "2026", "Davis", "Cowpea", "2026-08-10/Drone/RGB/PlotImages/p.png")
    assert m == "files/Processed/2026/Davis/Cowpea/2026-08-10/Drone/RGB/PlotImages/p.png"
    assert F.destination(m, "Copy") == "Processed/2026/Copy/Davis/Cowpea/2026-08-10/Drone/RGB/PlotImages/p.png"


@pytest.mark.parametrize("fmt,name", [("JPEG", "a.jpg"), ("PNG", "a.png"), ("TIFF", "a.tif")])
def test_shrink_keeps_format_and_aspect(fmt, name):
    s = F.shrink(name, _img(fmt), 500)
    assert s.data is not None and s.scale == pytest.approx(0.25)
    with Image.open(io.BytesIO(s.data)) as im:
        assert im.format == fmt and im.size == (500, 250)


def test_shrink_keeps_temperatures():
    s = F.shrink("t.tif", _img("TIFF", mode="F"), 500)
    with Image.open(io.BytesIO(s.data)) as im:
        assert im.mode == "F"
        assert np.asarray(im).mean() == pytest.approx(31.5)


def test_small_images_and_other_files_pass_unchanged():
    raw = _img("JPEG", (400, 300))
    assert F.shrink("a.jpg", raw, 1024).data == raw
    assert F.shrink("m.csv", b"a,b", 10).data == b"a,b"
    assert F.shrink("bad.png", b"not an image", 10).data is None


def test_boxes_scale_with_their_image():
    doc = {"1": {"object_name": "Processed/x/p1.png", "count": 1,
                 "predictions": [{"x": 100, "y": 50, "width": 20, "height": 10, "confidence": 0.9,
                                  "points": [{"x": 10, "y": 20}, [30, 40]]}]},
           "2": {"object_name": "Processed/x/p2.png", "predictions": [{"x": 100, "y": 50}]}}
    out, n = F.scale_results(json.dumps(doc).encode(), {"Processed/x/p1.png": 0.5})
    got = json.loads(out)
    assert n == 1
    p = got["1"]["predictions"][0]
    assert (p["x"], p["y"], p["width"], p["height"], p["confidence"]) == (50, 25, 10, 5, 0.9)
    assert p["points"] == [{"x": 5, "y": 10}, [15, 20]]
    assert got["1"]["preview_scale"] == 0.5
    assert got["2"]["predictions"][0]["x"] == 100  # its image was not made smaller
    assert F.scale_results(b"{}", {"a": 0.5}) == (b"{}", 0)


def test_paths_follow_a_copy():
    raw = b"Processed/2026/GEMINI-26/Davis/a.png,Raw/2026/GEMINI-26/Davis/b.JPG,Processed/2026/GEMINI-26X/c"
    out = F.rewrite_paths("m.csv", raw, ["2026"], "GEMINI-26", "Copy").decode()
    assert out == "Processed/2026/Copy/Davis/a.png,Raw/2026/Copy/Davis/b.JPG,Processed/2026/GEMINI-26X/c"
    assert F.rewrite_paths("a.png", raw, ["2026"], "GEMINI-26", "Copy") == raw


def _bundle():
    return Bundle(experiment={"experiment_name": "E", "seasons": [{"season_name": "2026"}],
                              "sites": [{"site_name": "Davis"}], "populations": [{"population_name": "Cowpea"}]},
                  records=pd.DataFrame(columns=[]))


class Unseekable(io.RawIOBase):
    def __init__(self):
        self.buf = io.BytesIO()

    def writable(self):
        return True

    def write(self, b):
        return self.buf.write(b)


def test_files_stream_into_an_unseekable_file_and_read_back():
    m1 = "files/Processed/2026/Davis/Cowpea/2026-08-10/Drone/RGB/PlotImages/p.png"
    m2 = "files/Processed/2026/Davis/Cowpea/2026-08-10/Drone/RGB/predictions/r.json"
    out = Unseekable()
    man = write_bundle(out, _bundle(), files=iter([(m1, _img("PNG", (40, 20))), (m2, b"{}")]),
                       images={"size": "preview", "max_px": 1024})
    assert man["version"] == 2 and man["level"] == "images" and man["counts"]["files"] == 2
    data = out.buf.getvalue()
    b = read_bundle(io.BytesIO(data))
    assert [f["name"] for f in b.files] == [m1, m2]
    assert b.manifest["images"]["size"] == "preview"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.getinfo(m1).compress_type == zipfile.ZIP_STORED
        assert z.getinfo(m2).compress_type == zipfile.ZIP_DEFLATED
    p = plan(b, Existing(files={F.destination(m1, "E")}))
    assert p["files"] == {"new": 1, "already": 1, "bytes_new": 2}
    assert p["images"] == {"size": "preview", "max_px": 1024}


def test_tables_only_bundle_stays_version_1():
    buf = io.BytesIO()
    assert write_bundle(buf, _bundle())["version"] == 1
    assert read_bundle(io.BytesIO(buf.getvalue())).files == []


def test_previews_carry_the_view_not_the_temperatures():
    objs = ["T/crops/p1_T.jpg", "T/crops/p1_T.tif", "T/straightened/p1.png", "T/straightened/p1.tif",
            "T/straightened/p2.tif", "RGB/crops/p1_V.jpg"]
    assert F.data_twins(objs) == {"T/crops/p1_T.tif", "T/straightened/p1.tif"}
