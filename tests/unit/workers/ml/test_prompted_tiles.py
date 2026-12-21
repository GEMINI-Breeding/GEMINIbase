"""Find similar on large images: searched in 640-px tiles, finds merged."""
from PIL import Image

from gemini.workers.ml import prompted


def test_windows_cover_the_image():
    assert prompted._windows(500) == [0]
    starts = prompted._windows(1500)
    assert starts[0] == 0 and starts[-1] == 1500 - 640
    assert all(b - a <= 640 - 64 for a, b in zip(starts, starts[1:]))


def test_tiled_search_shifts_and_merges(tmp_path, monkeypatch):
    img = tmp_path / "plot.png"
    Image.new("RGB", (1500, 700)).save(img)
    calls = []

    def fake(image, boxes, classes, refer_image=None, conf=0.25, weights=""):
        calls.append((boxes, refer_image))
        # One object at the same full-image spot (700, 300) seen from every tile
        # that contains it, plus nothing else.
        x0, y0 = (int(v) for v in image.rsplit("t_", 1)[1][:-4].split("_"))
        if x0 <= 690 <= x0 + 620 and y0 <= 290 <= y0 + 620:
            return [{"class": "flower", "confidence": 0.5, "x": 700 - x0, "y": 300 - y0, "width": 20, "height": 20}]
        return []

    monkeypatch.setattr(prompted, "similar", fake)
    out = prompted._similar_tiled(str(img), [[100, 100, 120, 115]], ["flower"], 0.2, "w")
    assert len(out) == 1 and (out[0]["x"], out[0]["y"]) == (700, 300)
    # Examples are given in the reference tile's pixels, with that tile as reference.
    boxes, ref = calls[0]
    assert ref and ref.endswith("ref.png") and boxes == [[100, 100, 120, 115]]


def test_small_image_not_tiled(tmp_path):
    img = tmp_path / "small.png"
    Image.new("RGB", (640, 480)).save(img)
    assert prompted._similar_tiled(str(img), [[1, 1, 5, 5]], ["x"], 0.2, "w") is None
