"""Plot classifier training: square tiles, the image folder and held-out dates."""

import shutil

import numpy as np
from PIL import Image

from gemini.workers.ml import plot_classifier


def _plot(path, colour, w=200, h=600):
    rng = np.random.default_rng(len(str(path)))
    a = (np.array(colour, dtype=float) + rng.normal(0, 25, (h, w, 3))).clip(0, 255).astype("uint8")
    Image.fromarray(a).save(path)


def test_square_tiles_cover_a_tall_plot():
    tiles = plot_classifier.square_tiles(Image.new("RGB", (200, 650)))
    assert len(tiles) == 3 and all(t.size == (200, 200) for t in tiles)
    assert len(plot_classifier.square_tiles(Image.new("RGB", (300, 300)))) == 1


def test_dataset_holds_out_dates_and_keeps_copies_in_training(tmp_path):
    src = tmp_path / "store"
    src.mkdir()
    labels = {}
    for d in ("2026-07-10", "2026-08-20"):
        for n, (cls, col) in enumerate([("flowering", (200, 180, 60)), ("dry pods", (150, 110, 60))] * 3):
            p = src / f"Processed/2026/E/L/P/{d}/Drone/RGB/PlotImages/plot_{n}_{cls[:3]}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            _plot(p, col)
            labels[str(p.relative_to(src))] = cls

    def fetch(obj, dest):
        shutil.copy(src / obj, dest)

    out = plot_classifier.build_dataset(labels, fetch, tmp_path / "ds", imgsz=64, val_dates=["2026-08-20"],
                                        light_robust=1, blur_robust=1)
    assert out["images_train"] == 6 and out["images_val"] == 6
    assert out["images_by_date"] == {"2026-07-10": 6, "2026-08-20": 6}
    assert all(p.startswith("Processed/2026/E/L/P/2026-08-20") for p, _ in out["val_images"])
    train = list((tmp_path / "ds/train").rglob("*.jpg"))
    val = list((tmp_path / "ds/val").rglob("*.jpg"))
    assert any("_q0" in t.name for t in train) and any("_l0" in t.name for t in train)
    assert not any("_q" in v.name or "_l" in v.name for v in val)
    assert {p.name for p in (tmp_path / "ds/train").iterdir()} == {"dry_pods", "flowering"}


def test_one_class_is_refused(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        plot_classifier.build_dataset({"a.png": "x"}, lambda o, d: None, tmp_path, imgsz=64)


def test_timm_classifier_round_trip(tmp_path):
    """A saved ConvNeXt-style bundle loads, and scores average over the tiles."""
    import pytest

    torch = pytest.importorskip("torch")
    timm = pytest.importorskip("timm")
    from PIL import Image

    m = timm.create_model("resnet18", pretrained=False, num_classes=3)
    path = tmp_path / "m.pt"
    torch.save({plot_classifier.TIMM_MARK: True, "arch": "resnet18", "classes": ["a", "b", "c"], "imgsz": 64,
                "mean": [0.5, 0.5, 0.5], "std": [0.25, 0.25, 0.25], "state_dict": m.state_dict()}, path)
    bundle = plot_classifier.load_timm(str(path))
    assert bundle and bundle["classes"] == ["a", "b", "c"]
    img = tmp_path / "plot.png"
    Image.new("RGB", (60, 200), (40, 120, 40)).save(img)
    out = plot_classifier.TimmClassifier(bundle).predict(str(img), top_k=3)
    assert [p["class"] for p in out] and abs(sum(p["confidence"] for p in out) - 1) < 0.01
    plain = tmp_path / "other.pt"
    torch.save({"x": 1}, plain)
    assert plot_classifier.load_timm(str(plain)) is None


def test_convnext_is_a_base():
    assert "convnext-t" in plot_classifier.BASES and plot_classifier.TIMM_BASES["convnext-t"] == 384
