"""The crop classifier loop: feature cache, refit on answers, stop signal.

CLIP and the detector are replaced by fakes, as in test_crop_classifier:
a box's features are its color; the detector proposes red boxes (the
objects) and green ones.
"""
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

torch = pytest.importorskip("torch")
pytest.importorskip("numpy")

from gemini.workers.ml import crop_classifier as CC  # noqa: E402
from gemini.workers.ml import crop_loop as CL  # noqa: E402

SLOTS = [(10 + 60 * i, 10 + 60 * r, 40 + 60 * i, 40 + 60 * r) for r in range(2) for i in range(4)]


class FakeEmbedder:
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
    monkeypatch.setattr(CC, "propose", lambda proposer, path, floor, top: [(b, 0.3) for b in SLOTS][:top])
    CL._mem.clear()


def _store(tmp_path: Path, plots=8):
    """Plots on two dates; plot i has 1 + i % 8 red boxes, the rest green."""
    store = tmp_path / "store"
    images = []
    for i in range(plots):
        n_red = 1 + i % 8
        date = "2026-07-13" if i % 2 == 0 else "2026-08-10"
        name = f"Processed/2026/E/L/P/{date}/Drone/RGB/PlotFrames/straightened/p{i}.png"
        f = store / name
        f.parent.mkdir(parents=True, exist_ok=True)
        im = Image.new("RGB", (260, 120), (90, 70, 50))
        d = ImageDraw.Draw(im)
        for j, b in enumerate(SLOTS):
            d.rectangle(b, fill=(220, 30, 30) if j < n_red else (30, 200, 40))
        im.save(f)
        images.append((name, n_red))
    (store / "detector.pt").write_bytes(b"not a classifier")
    return store, images


def _io(store: Path):
    def fetch(obj, dest):
        Path(dest).write_bytes((store / obj).read_bytes())

    def upload(local, obj):
        (store / obj).parent.mkdir(parents=True, exist_ok=True)
        (store / obj).write_bytes(Path(local).read_bytes())

    return fetch, upload


def _work(tmp_path, name="work"):
    w = tmp_path / name
    w.mkdir(exist_ok=True)
    return w


def test_cache_then_refit_ranks_plots(tmp_path):
    store, images = _store(tmp_path)
    fetch, upload = _io(store)
    out = CL.prepare({"proposer_weights_path": "detector.pt", "images": [n for n, _ in images]},
                     fetch, upload, lambda *a: None, _work(tmp_path))
    key = out["feature_key"]
    assert out["new_images"] == 8 and out["new_proposals"] == 64
    # A second run finds everything cached.
    again = CL.prepare({"proposer_weights_path": "detector.pt", "images": [n for n, _ in images]},
                       fetch, upload, lambda *a: None, _work(tmp_path))
    assert again["new_images"] == 0 and again["feature_key"] == key

    # Answers on two plots only: one red yes, one green no each.
    answers = {images[0][0]: {"yes": [SLOTS[0]], "no": [SLOTS[7]]},
               images[1][0]: {"yes": [SLOTS[0]], "no": [SLOTS[6]]}}
    r = CL.refit({"feature_key": key, "answers": answers, "loop": "t", "page": 6, "save_as": "flowers loop"},
                 fetch, upload, lambda *a: None, _work(tmp_path))
    assert r["answers"] == 4 and r["plot_dates"] == 8 and r["index"] == "relative"
    scores = json.loads((store / r["scores_path"]).read_text())["scores"]
    order = sorted(images, key=lambda x: scores[x[0]]["score"])
    assert [n for _, n in order] == sorted(n for _, n in images)
    assert r["rho"] is None and r["stop"]["stop"] is False
    # The saved model is a crop classifier the worker can run.
    assert CC.load_bundle(str(store / r["weights_path"]))["relative"] is True

    # A second refit on the same answers ranks the same: agreement 1.
    r2 = CL.refit({"feature_key": key, "answers": answers, "loop": "t"},
                  fetch, upload, lambda *a: None, _work(tmp_path))
    assert r2["rho"] == pytest.approx(1.0) and len(r2["history"]) == 2


def test_unsure_tiles_skip_answers_and_spread_over_dates():
    rows = [{"image": "a", "date": "d1", "box": [0, 0, 1, 1], "p": p} for p in (0.5, 0.45, 0.95, 0.05)] + \
           [{"image": "b", "date": "d2", "box": [0, 0, 1, 1], "p": p} for p in (0.6, 0.3)]
    page = CL._pick_unsure(rows, ["d2", "d1"], 4)
    assert [r["date"] for r in page] == ["d2", "d1", "d2", "d1"]
    assert all(0.1 <= r["p"] <= 0.9 for r in page)


def test_labels_from_answers():
    boxes = [(0, 0, 10, 10), (20, 0, 30, 10), (40, 0, 50, 10)]
    assert CL.proposal_labels(boxes, {"yes": [(0, 0, 10, 10)], "no": [(21, 0, 30, 10)]}) == {0: 1, 1: 0}
    assert CL.proposal_labels(boxes, {"yes": [(0, 0, 10, 10)], "complete": True}) == {0: 1, 1: 0, 2: 0}


def test_stop_signal():
    hist = [{"rho": 0.97}, {"rho": 0.985}, {"rho": 0.99}]
    good = {"d1": {"plots": 4, "rho": 0.8}, "d2": {"plots": 3, "rho": 0.6}}
    s = CL.stop_signal(hist, {"d1": 60, "d2": 50}, ["d1", "d2"], good)
    assert s["stop"] is True
    s = CL.stop_signal(hist[:2], {"d1": 60, "d2": 50}, ["d1", "d2"], good)
    assert s["stop"] is False and any("steady" in m for m in s["missing"])
    s = CL.stop_signal(hist, {"d1": 100, "d2": 10}, ["d1", "d2"], good)
    assert s["stop"] is False and s["short_dates"] == {"d2": 5}


def test_stop_needs_a_check_on_every_date():
    hist = [{"rho": 0.99}, {"rho": 0.99}]
    ans = {"d1": 60, "d2": 50}
    # Steady and enough answers, but no held-out plots: not done.
    s = CL.stop_signal(hist, ans, ["d1", "d2"])
    assert s["stop"] is False and s["unchecked_dates"] == {"d1": 3, "d2": 3}
    # d2's ranking disagrees with its hand counts.
    s = CL.stop_signal(hist, ans, ["d1", "d2"], {"d1": {"plots": 5, "rho": 0.9}, "d2": {"plots": 5, "rho": 0.1}})
    assert s["stop"] is False and s["disagree_dates"] == {"d2": 0.1}
    # Accepted by the person: done, and said so.
    s = CL.stop_signal(hist, ans, ["d1", "d2"], {"d1": {"plots": 5, "rho": 0.9}}, accepted=["d2"])
    assert s["stop"] is True and s["accepted_dates"] == ["d2"]


def test_date_checks():
    scores = {"a": {"date": "d1", "score": 5.0}, "b": {"date": "d1", "score": 10.0},
              "c": {"date": "d1", "score": 20.0}, "x": {"date": "d2", "score": 9.0}}
    c = CL.date_checks(scores, {"a": 2, "b": 4, "c": 9, "x": 3, "missing": 7})
    assert {k: c["d1"][k] for k in ("plots", "rho", "index_per_object")} == \
        {"plots": 3, "rho": 1.0, "index_per_object": 2.333}
    assert c["d1"]["calibrated"] and not c["d2"]["calibrated"]
    assert c["d2"]["plots"] == 1 and c["d2"]["rho"] is None


def test_spearman():
    assert CL.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert CL.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert CL.spearman([1, 2], [1, 2]) is None


def test_refit_cold_start_pages_from_detector(tmp_path):
    """No answers yet, or only yes: no classifier to fit. The first page comes
    from the detector's confidence, spread over dates, and nothing can be saved."""
    store, images = _store(tmp_path, plots=2)
    fetch, upload = _io(store)
    key = CL.prepare({"proposer_weights_path": "detector.pt", "images": [n for n, _ in images]},
                     fetch, upload, lambda *a: None, _work(tmp_path))["feature_key"]
    for answers in ({}, {images[0][0]: {"yes": [SLOTS[0]]}}):
        r = CL.refit({"feature_key": key, "answers": answers, "loop": "cold", "page": 5},
                     fetch, upload, lambda *a: None, _work(tmp_path))
        assert r["cold_start"] is True and r["stop"]["stop"] is False and r["weights_path"] is None
        assert len(r["unsure"]) == 5 and all(t["p"] == pytest.approx(0.3) for t in r["unsure"])
        assert SLOTS[0] not in [tuple(t["box"]) for t in r["unsure"] if t["image"] == images[0][0]] or not answers
    with pytest.raises(ValueError, match="before saving"):
        CL.refit({"feature_key": key, "answers": {}, "save_as": "x"}, fetch, upload, lambda *a: None, _work(tmp_path))


def test_refit_never_asks_about_held_out_plots(tmp_path):
    """Plots that check the loop (held-out test plots) are scored but never
    offered as tiles: an answer there would leak into the check."""
    store, images = _store(tmp_path, plots=4)
    fetch, upload = _io(store)
    key = CL.prepare({"proposer_weights_path": "detector.pt", "images": [n for n, _ in images]},
                     fetch, upload, lambda *a: None, _work(tmp_path))["feature_key"]
    held = images[2][0]
    for answers in ({}, {images[0][0]: {"yes": [SLOTS[0]], "no": [SLOTS[7]]}}):
        r = CL.refit({"feature_key": key, "answers": answers, "loop": f"held-{len(answers)}", "page": 50,
                      "checks": {held: 3}}, fetch, upload, lambda *a: None, _work(tmp_path))
        assert all(t["image"] != held for t in r["unsure"])
        if not answers:  # cold start: every box is in the unsure band, held-out ones left out
            assert len(r["unsure"]) == 3 * len(SLOTS)


def test_calibration_into_counts():
    # index = 2 x count on every plot: factor 0.5, no error left
    pairs = [(2.0, 1.0), (6.0, 3.0), (10.0, 5.0), (20.0, 10.0)]
    c = CL.calibration(pairs, 1.0)
    assert c["calibrated"] and c["factor"] == pytest.approx(0.5)
    assert c["loo_error"]["median"] == pytest.approx(0.0)
    # too few plots, or a ranking that disagrees: a factor but no counts
    assert not CL.calibration(pairs[:2], 1.0)["calibrated"]
    assert not CL.calibration(pairs, 0.2)["calibrated"]


def test_calibrated_dates_get_counts():
    scores = {f"d1/p{i}.png": {"date": "d1", "score": 2.0 * i} for i in range(1, 6)}
    scores.update({f"d2/p{i}.png": {"date": "d2", "score": float(i)} for i in range(1, 6)})
    checks = {"d1/p1.png": 1, "d1/p2.png": 2, "d1/p3.png": 3, "d2/p1.png": 1}
    checked = CL.date_checks(scores, checks)
    CL.calibrate_scores(scores, checked)
    assert checked["d1"]["calibrated"] and not checked["d2"]["calibrated"]
    assert scores["d1/p5.png"]["count"] == pytest.approx(5.0)
    assert "count" not in scores["d2/p5.png"]
