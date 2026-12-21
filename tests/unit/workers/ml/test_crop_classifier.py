"""The crop classifier: training, saving, recognizing and counting with it.

CLIP and the detector are replaced by fakes: a box's "features" are its
color, and the detector proposes fixed boxes, half of them on red squares
(the objects) and half on green ones.
"""
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

torch = pytest.importorskip("torch")

from gemini.workers.ml import crop_classifier as CC  # noqa: E402

RED = [(10 + 60 * i, 10, 40 + 60 * i, 40) for i in range(4)]
GREEN = [(10 + 60 * i, 70, 40 + 60 * i, 100) for i in range(4)]


class FakeEmbedder:
    """512 values from the crop's mean color, unit length."""

    def __call__(self, crops):
        out = []
        for c in crops:
            r, g, b = [v / 255 for v in c.resize((1, 1)).getpixel((0, 0))]
            v = torch.zeros(512)
            v[0], v[1], v[2] = r, g, b + 0.01
            out.append(torch.nn.functional.normalize(v, dim=0))
        return torch.stack(out)


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    monkeypatch.setattr(CC, "embedder", lambda: FakeEmbedder())

    def propose(proposer, image_path, floor, top):
        return [(b, 0.3) for b in RED + GREEN][:top]

    monkeypatch.setattr(CC, "propose", propose)


def _image(path: Path, n_red: int = 4):
    im = Image.new("RGB", (260, 120), (90, 70, 50))
    d = ImageDraw.Draw(im)
    for b in RED[:n_red]:
        d.rectangle(b, fill=(220, 30, 30))
    for b in RED[n_red:] + GREEN:
        d.rectangle(b, fill=(30, 200, 40))
    im.save(path)


def _store(tmp_path: Path):
    store = tmp_path / "store"
    store.mkdir()
    images, anns = [], []
    for i in range(6):
        n_red = 1 + i % 4
        name = f"Processed/2026/E/L/P/2026-07-{13 + i % 2:02d}/Drone/RGB/PlotFrames/straightened/p{i}.png"
        f = store / name
        f.parent.mkdir(parents=True, exist_ok=True)
        _image(f, n_red)
        images.append({"id": i, "file_name": name, "width": 260, "height": 120})
        for j, b in enumerate(RED[:n_red]):
            anns.append({"id": len(anns), "image_id": i, "category_id": 1,
                         "bbox": [b[0], b[1], b[2] - b[0], b[3] - b[1]]})
    (store / "labels.json").write_text(json.dumps(
        {"images": images, "annotations": anns, "categories": [{"id": 1, "name": "flower"}]}))
    (store / "detector.pt").write_bytes(b"not a classifier")
    return store


def test_trains_saves_and_counts(tmp_path):
    store = _store(tmp_path)

    def fetch(obj, dest):
        Path(dest).write_bytes((store / obj).read_bytes())

    def upload(local, obj):
        (store / obj).parent.mkdir(parents=True, exist_ok=True)
        (store / obj).write_bytes(Path(local).read_bytes())

    work = tmp_path / "work"
    work.mkdir()
    out = CC.train({"coco_path": "labels.json", "proposer_weights_path": "detector.pt", "name": "flowers"},
                   fetch, upload, lambda *a: None, work)
    assert out["kind"] == "crop_classifier" and out["classes"] == ["flower"]
    model = store / out["weights_path"]
    lineage = json.loads(model.with_suffix(".json").read_text())
    assert lineage["proposer"] == "detector.pt" and lineage["proposer_recall"] == 1.0
    th = lineage["thresholds"]
    assert th["count_threshold"] is not None
    assert th["count_mae"] < 0.5
    # Each date has 3 plots and at least 6 objects: under the per-date minimum.
    assert th["count_threshold_by_date"] == {}
    # Every plot's out-of-fold scores are saved, for the app's model check.
    plots = lineage["oof_plots"]
    assert len(plots) == 6 and {p["date"] for p in plots} == {"2026-07-13", "2026-07-14"}
    assert all(set(p) >= {"image", "labeled", "count", "count_date", "scores"} for p in plots)
    assert set(lineage["metrics_by_date"]) == {"2026-07-13", "2026-07-14"}
    assert out["metrics_by_date"] == lineage["metrics_by_date"]

    CC._bundles.clear()
    bundle = CC.load_bundle(str(model))
    assert bundle is not None and CC.load_bundle(str(store / "detector.pt")) is None
    img = tmp_path / "new.png"
    _image(img, 3)
    preds = CC.predict(bundle, "detector.pt", str(img), 0.01)
    kept = [p for p in preds if p["confidence"] >= th["count_threshold"]]
    assert len(kept) == 3
    assert all(p["class"] == "flower" and "proposer_confidence" in p for p in preds)


def test_needs_a_detector(tmp_path):
    with pytest.raises(ValueError, match="proposer_weights_path"):
        CC.train({"coco_path": "x.json"}, lambda *a: None, lambda *a: None, lambda *a: None, tmp_path)


def test_match_threshold_follows_counts():
    rows = [([0.9, 0.8, 0.2], 2), ([0.7, 0.1], 1)]
    t = CC.match_threshold(rows)
    assert 0.2 < t <= 0.7


def test_labels_match_one_to_one():
    props = [((0, 0, 10, 10), 0.9), ((1, 1, 11, 11), 0.5), ((50, 50, 60, 60), 0.4)]
    assert CC.label_boxes(props, [(0, 0, 10, 10)]) == [1, 0, 0]


def test_tta_features_match_features(tmp_path):
    img = tmp_path / "x.png"
    _image(img, 2)
    im = Image.open(img).convert("RGB")
    boxes = RED + GREEN[:2]
    fast = CC.tta_features(im, boxes)
    for v, g in enumerate(CC.TTA):
        slow = CC.features(im, [(b, None, g) for b in boxes])
        assert torch.allclose(fast[v], slow, atol=1e-6)
