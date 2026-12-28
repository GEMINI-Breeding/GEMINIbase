"""Zero-shot prompt parsing and the training dataset build (no models needed)."""
import json
from pathlib import Path

from PIL import Image

from gemini.workers.ml import training
from gemini.workers.ml.inference_utils import ModelSpec, _rename_zero_shot
from gemini.workers.ml.zero_shot import is_sam3, parse_prompts


def test_prompts_one_class_per_line_with_names():
    pairs = parse_prompts("pod: one mottled cowpea pod, not a leaf, not a stem\nflower: a single yellow cowpea flower")
    assert pairs == [
        ("pod", "one mottled cowpea pod, not a leaf, not a stem"),
        ("flower", "a single yellow cowpea flower"),
    ]


def test_old_comma_lists_still_mean_several_classes():
    assert parse_prompts("weed, crop, soil") == [("weed", "weed"), ("crop", "crop"), ("soil", "soil")]


def test_zero_shot_labels_get_the_class_names():
    spec = ModelSpec(source="huggingface", model_id="google/owlv2-base-patch16-ensemble",
                     zero_shot=True, prompt="pod: green cowpea pod, not a stem")
    assert spec.labels == ["green cowpea pod, not a stem"]
    out = _rename_zero_shot([{"class": "green cowpea pod, not a stem"}], spec)
    assert out[0]["class"] == "pod"


def test_sam3_is_recognised_and_allows_outlines():
    spec = ModelSpec(source="huggingface", task_type="segmentation", model_id="facebook/sam3",
                     zero_shot=True, prompt="pod: one cowpea pod")
    assert is_sam3("facebook/sam3") and spec.is_sam3
    spec.validate()  # zero-shot segmentation is allowed for SAM 3


def test_tiles_cover_a_long_strip():
    wins = training._tiles(3000, 500, 640)
    assert wins[0][0] == 0 and wins[-1][2] == 3000
    assert all(w[3] == 500 for w in wins)
    assert training._tiles(700, 600, 640) == [(0, 0, 700, 600)]


def test_dataset_from_coco(tmp_path: Path):
    src = tmp_path / "store"
    src.mkdir()
    images = []
    annotations = []
    for i in range(6):
        p = src / f"plot_{i}.png"
        Image.new("RGB", (1600, 400), (40, 120, 40)).save(p)
        images.append({"id": i + 1, "file_name": f"Processed/x/PlotImages/plot_{i}.png", "width": 1600, "height": 400})
        annotations.append({"id": i + 1, "image_id": i + 1, "category_id": 1,
                            "bbox": [100 + 200 * i, 100, 40, 30], "segmentation": []})
    coco = {"images": images, "annotations": annotations, "categories": [{"id": 1, "name": "pod"}]}

    def fetch(path: str, dest: str) -> None:
        Image.open(src / Path(path).name).save(dest)

    yaml_path, counts = training.build_dataset(coco, fetch, tmp_path / "ds", "detect", imgsz=640)
    data = json.loads(yaml_path.read_text())
    assert data["names"] == {"0": "pod"} or data["names"] == {0: "pod"}
    assert counts["images_train"] == 5 and counts["images_val"] == 1
    assert not counts["validation_is_training"]
    labels = list((tmp_path / "ds" / "labels" / "train").glob("*.txt"))
    lines = [l for f in labels for l in f.read_text().splitlines() if l]
    assert lines and all(l.startswith("0 ") and len(l.split()) == 5 for l in lines)
    # Every value is normalised to the tile.
    assert all(0 <= float(v) <= 1 for l in lines for v in l.split()[1:])


def test_few_images_use_all_for_both(tmp_path: Path):
    Image.new("RGB", (500, 500)).save(tmp_path / "a.png")
    coco = {"images": [{"id": 1, "file_name": "a.png", "width": 500, "height": 500}],
            "annotations": [{"id": 1, "image_id": 1, "category_id": 3, "bbox": [10, 10, 50, 50],
                             "segmentation": [[10, 10, 60, 10, 60, 60, 10, 60]]}],
            "categories": [{"id": 3, "name": "flower"}]}
    _, counts = training.build_dataset(coco, lambda p, d: Image.open(tmp_path / p).save(d),
                                       tmp_path / "ds", "segment")
    assert counts["validation_is_training"] and counts["tiles_train"] == counts["tiles_val"] == 1
    seg = (tmp_path / "ds" / "labels" / "train" / "0_0.txt").read_text().split()
    assert seg[0] == "0" and len(seg) == 9


def test_short_query_fits_a_16_token_window():
    from gemini.workers.ml.zero_shot import short_query

    def fits(t: str) -> bool:          # one token per word, 16 at most (OWLv2)
        return len(t.split()) <= 16

    long = "a single small white or pale purple cowpea flower, not a leaf, not a pod"
    assert short_query("cowpea pod", fits) == "cowpea pod"
    assert short_query(long, lambda t: len(t.split()) <= 9) == "a single small white or pale purple cowpea flower"
    assert len(short_query(long, lambda t: len(t.split()) <= 4).split()) == 4
    assert fits(short_query(long, fits))


def _dated_coco(tmp_path: Path, dates):
    src = tmp_path / "store"
    src.mkdir(exist_ok=True)
    images, annotations = [], []
    for i, d in enumerate(dates):
        Image.new("RGB", (800, 400), (40, 120, 40)).save(src / f"plot_{i}.png")
        images.append({"id": i + 1, "file_name": f"Processed/2026/E/S/C/{d}/Drone/RGB/PlotImages/plot_{i}.png",
                       "width": 800, "height": 400})
        annotations.append({"id": i + 1, "image_id": i + 1, "category_id": 1, "bbox": [100, 100, 40, 30],
                            "segmentation": [], "source": "pseudo" if i % 2 else "hand"})
    coco = {"images": images, "annotations": annotations, "categories": [{"id": 1, "name": "flower"}]}
    return coco, (lambda p, dest: Image.open(src / Path(p).name).save(dest))


def test_held_out_dates_validate_only_on_those_dates(tmp_path: Path):
    dates = ["2026-08-24"] * 3 + ["2026-08-31"] * 2 + ["2026-09-01"] * 2
    coco, fetch = _dated_coco(tmp_path, dates)
    _, counts = training.build_dataset(coco, fetch, tmp_path / "ds", "detect", imgsz=640,
                                       val_dates=["2026-08-31", "2026-09-01"])
    assert counts["images_val"] == 4 and counts["images_train"] == 3
    assert set(counts["val_yaml_by_date"]) == {"2026-08-31", "2026-09-01"}
    assert counts["images_by_date"] == {"2026-08-24": 3, "2026-08-31": 2, "2026-09-01": 2}
    assert counts["objects_by_source"] == {"hand": 4, "pseudo": 3}


def test_light_copies_are_training_only_with_the_same_labels(tmp_path: Path):
    coco, fetch = _dated_coco(tmp_path, ["2026-08-24"] * 6)
    root = tmp_path / "ds"
    _, counts = training.build_dataset(coco, fetch, root, "detect", imgsz=640, light_robust=2)
    assert counts["light_copies"] == 2 * counts["tiles_train"]
    copies = sorted((root / "labels" / "train").glob("*_l*.txt"))
    assert copies and all(c.read_text() == (c.parent / (c.stem.split("_l")[0] + ".txt")).read_text() for c in copies)
    assert not list((root / "images" / "val").glob("*_l*.jpg"))


def test_light_variant_keeps_the_size_and_changes_the_light():
    import random
    tile = Image.new("RGB", (64, 48), (90, 140, 70))
    out = training.light_variant(tile, random.Random(1))
    assert out.size == tile.size and out.tobytes() != tile.tobytes()


def test_a_held_out_date_without_labels_is_an_error(tmp_path: Path):
    import pytest
    coco, fetch = _dated_coco(tmp_path, ["2026-08-24"] * 3)
    with pytest.raises(ValueError, match="held-out"):
        training.build_dataset(coco, fetch, tmp_path / "ds", "detect", val_dates=["2026-09-01"])


def test_uncertain_objects_are_painted_over_not_labelled(tmp_path: Path):
    src = tmp_path / "store"
    src.mkdir()
    pic = Image.new("RGB", (600, 400), (40, 120, 40))
    pic.paste((250, 250, 250), (300, 100, 330, 130))           # the uncertain object
    pic.save(src / "a.png")
    coco = {"images": [{"id": 1, "file_name": "a.png", "width": 600, "height": 400}],
            "annotations": [{"id": 1, "image_id": 1, "category_id": 1, "bbox": [100, 100, 30, 30]},
                            {"id": 2, "image_id": 1, "category_id": 1, "bbox": [300, 100, 30, 30], "ignore": True}],
            "categories": [{"id": 1, "name": "flower"}]}
    _, counts = training.build_dataset(coco, lambda p, d: Image.open(src / p).save(d), tmp_path / "ds", "detect")
    assert counts["objects"] == 1 and counts["objects_masked"] == 1
    lines = (tmp_path / "ds" / "labels" / "train" / "0_0.txt").read_text().splitlines()
    assert len(lines) == 1
    tile = Image.open(tmp_path / "ds" / "images" / "train" / "0_0.jpg")
    assert max(tile.getpixel((315, 115))) < 200                 # painted over


def test_default_augmentation_with_overrides_held_to_range():
    a = training.augmentation({})
    assert a["flipud"] == 0.5 and a["degrees"] == 10.0 and "hsv_v" not in a
    b = training.augmentation({"light_robust": 2, "augment": {"degrees": 500, "mixup": 0, "bogus": 3}})
    assert b["hsv_v"] == 0.6 and b["degrees"] == 180 and b["mixup"] == 0 and "bogus" not in b


def test_thresholds_from_labels():
    # Two labeled objects; detections: two true ones (0.9, 0.6), a false one (0.4), a weak true duplicate.
    gt = [(0, (0, 0, 10, 10)), (0, (20, 20, 30, 30))]
    det = [(0, (0, 0, 10, 10), 0.9), (0, (20, 20, 30, 30), 0.6), (0, (50, 50, 60, 60), 0.4),
           (0, (1, 1, 10, 10), 0.3)]
    t = training.sweep_thresholds([(gt, det)])
    assert 0.4 < t["f1_threshold"] <= 0.6 and t["f1"] == 1.0
    assert t["count_detections"] == 2 and 0.4 < t["count_threshold"] <= 0.6
    assert t["labeled_objects"] == 2 and t["curve"][0]["t"] == 0.05
    assert training.sweep_thresholds([([], det)]) is None


def test_counts_use_the_threshold_but_keep_lower_predictions():
    from gemini.workers.ml import worker
    p = {"confidence_threshold": 0.4}
    preds = [{"confidence": 0.9}, {"confidence": 0.2}]
    assert worker.prediction_floor(p) == 0.05 and len(worker.counted(preds, p, "detection")) == 1
    assert worker.prediction_floor({"confidence_threshold": 0.02}) == 0.02


def _textured(seed: int = 0, size=(96, 96)):
    import random as _r
    rng = _r.Random(seed)
    im = Image.new("RGB", size, (40, 120, 40))
    for _ in range(200):
        x, y = rng.randrange(size[0]), rng.randrange(size[1])
        im.putpixel((x, y), (230, 200, 240))
    return im


def test_blur_copies_are_training_only_with_the_same_labels(tmp_path: Path):
    coco, fetch = _dated_coco(tmp_path, ["2026-08-24"] * 6)
    root = tmp_path / "ds"
    _, counts = training.build_dataset(coco, fetch, root, "detect", imgsz=640, blur_robust=1,
                                       quality={"blur_px": 5, "min_scale": 0.4})
    assert counts["blur_copies"] == counts["tiles_train"]
    copies = sorted((root / "labels" / "train").glob("*_q*.txt"))
    assert copies and all(c.read_text() == (c.parent / (c.stem.split("_q")[0] + ".txt")).read_text() for c in copies)
    assert not list((root / "images" / "val").glob("*_q*.jpg"))


def test_quality_variant_is_softer_and_keeps_the_size():
    import random
    tile = _textured()
    out = training.quality_variant(tile, random.Random(2), blur_px=6, min_scale=0.4)
    assert out.size == tile.size
    assert training.sharpness(out) < training.sharpness(tile)


def test_fit_quality_chooses_more_blur_for_softer_targets():
    import random
    from PIL import ImageFilter
    train = [_textured(i) for i in range(4)]
    soft = [t.filter(ImageFilter.GaussianBlur(2.5)) for t in train]
    q = training.fit_quality(train, soft)
    assert q["measured"] and q["softer_than_labeled"]
    assert q["blur_px"] > 0 or q["min_scale"] < 1
    same = training.fit_quality(train, train)
    assert same["blur_px"] == 0 and same["min_scale"] == 1.0
