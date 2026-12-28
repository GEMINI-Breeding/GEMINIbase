"""Plot images take each plot from its newest successful stitch."""
import json
import sys
import types

import pytest

from gemini.workers.stitch import georef
from gemini.workers.stitch import worker as stitch_worker


def square(x0, y0, size=1.0, **props):
    ring = [[x0, y0], [x0 + size, y0], [x0 + size, y0 + size], [x0, y0 + size], [x0, y0]]
    return {"type": "Feature", "properties": props,
            "geometry": {"type": "Polygon", "coordinates": [ring]}}


V1 = "Processed/S/E/L/P/D/Rover/RGB/AgRowStitch_v1/"
V2 = "Processed/S/E/L/P/D/Rover/RGB/AgRowStitch_v2/"
OBJECTS = {
    V1: [V1 + "georeferenced_plot_1_utm.tif", V1 + "full_res_mosaic_temp_plot_1.png",
         V1 + "georeferenced_plot_2_utm.tif"],  # plot 2 failed: no mosaic
    V2: [V2 + "georeferenced_plot_2_utm.tif", V2 + "full_res_mosaic_temp_plot_2.png"],
}
CENTRE = {"1": (0.5, 0.5), "2": (1.5, 0.5)}


class FakeMinio:
    def __init__(self):
        self.copies, self.puts = [], {}

    def list_objects(self, bucket, prefix, **kw):
        return [types.SimpleNamespace(object_name=n) for n in OBJECTS.get(prefix, [])]

    def get_object(self, *a, **k):
        raise FileNotFoundError

    def fget_object(self, bucket, name, local):
        open(local, "w").write(name)

    def remove_object(self, *a):
        pass

    def copy_object(self, bucket, dest, src):
        self.copies.append((dest, src.object_name))

    def put_object(self, bucket, name, data, length, content_type=None):
        self.puts[name] = json.loads(data.read())


@pytest.fixture
def run(monkeypatch):
    fake = FakeMinio()
    cc = types.ModuleType("minio.commonconfig")
    cc.CopySource = lambda bucket, name: types.SimpleNamespace(object_name=name)
    monkeypatch.setitem(sys.modules, "minio.commonconfig", cc)
    monkeypatch.setattr(stitch_worker, "_get_minio_client", lambda: fake)
    pid_of = lambda local: open(local).read().split("georeferenced_plot_")[1].split("_")[0]
    monkeypatch.setattr(georef, "center_wgs84", lambda local: CENTRE[pid_of(local)])
    monkeypatch.setattr(georef, "footprint_wgs84", lambda local: [[0, 0], [1, 0], [1, 1], [0, 0]])
    w = stitch_worker.StitchWorker.__new__(stitch_worker.StitchWorker)
    w._stage = lambda *a, **k: None
    return fake, w


def params(**extra):
    return {"stitch_prefix": V1, "plot_images_prefix": "Processed/x/PlotImages/",
            "boundaries": {"type": "FeatureCollection",
                           "features": [square(0, 0, plot=1), square(1, 0, plot=2)]},
            **extra}


def test_one_version_leaves_the_failed_plot_without_an_image(run):
    fake, w = run
    out = w._associate_boundaries("j", params())
    assert out["matched"] == 1


def test_a_restitch_fills_in_the_plot_it_made(run):
    fake, w = run
    out = w._associate_boundaries("j", params(extra_stitch_prefixes=[V2]))
    assert out["matched"] == 2
    srcs = dict(fake.copies)
    assert any(v == V2 + "full_res_mosaic_temp_plot_2.png" for v in srcs.values())
    rows = fake.puts[V1 + "association.json"]["plots"]
    assert {r["stitched_plot"]: r["stitch"] for r in rows} == {"1": V1, "2": V2}


def test_a_restitch_without_a_mosaic_keeps_the_older_good_plot(run, monkeypatch):
    fake, w = run
    V3 = "Processed/S/E/L/P/D/Rover/RGB/AgRowStitch_v3/"
    monkeypatch.setitem(OBJECTS, V3, [V3 + "georeferenced_plot_1_utm.tif"])  # plot 1 failed here
    out = w._associate_boundaries("j", params(extra_stitch_prefixes=[V3]))
    assert out["matched"] == 1
    rows = fake.puts[V1 + "association.json"]["plots"]
    assert {r["stitched_plot"]: r["stitch"] for r in rows}["1"] == V1
