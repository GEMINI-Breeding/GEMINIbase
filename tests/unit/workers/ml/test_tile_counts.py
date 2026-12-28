"""A ground track's raw frames: a plot's tiles (frames that do not overlap)
add up to its count; other images of a plot (views of the same ground) do not."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PIL")
from gemini.workers.ml import worker as W  # noqa: E402


def _run(prefix, names, per_image):
    obj = [SimpleNamespace(object_name=prefix + n) for n in names]
    client = MagicMock()
    client.list_objects.return_value = obj
    spec = SimpleNamespace(display_id="m", source="local", task_type="detection")
    me = W.MlWorker.__new__(W.MlWorker)
    me.report_progress = MagicMock()
    me.is_cancelled = MagicMock(return_value=False)

    def predict(_spec, local, _p):
        n = per_image[local.rsplit("_", 1)[-1] if False else next(k for k in per_image if local.endswith(k))]
        return [{"class": "flower", "confidence": 0.9}] * n

    with patch.object(W, "_get_minio_client", return_value=client), \
            patch.object(W, "_resolve_model_spec", return_value=spec), \
            patch.object(W, "_predict", side_effect=predict):
        return me._locate_plants_batch("job", {"images_prefix": prefix})


def test_tiles_of_a_plot_add_up():
    names = ["plot_1_accession_A_tile01.jpg", "plot_1_accession_A_tile02.jpg",
             "plot_1_accession_A_tile03.jpg", "plot_2_accession_B_tile01.jpg"]
    per = {"tile01.jpg": 2, "tile02.jpg": 3, "tile03.jpg": 4}
    r = _run("Processed/x/PlotFrames/tiles/", names, per)
    assert r["counts_by_plot"] == {"1": 9, "2": 2}
    assert r["summed_over_tiles"] == {"1": 3, "2": 1}


def test_crops_of_a_plot_count_once():
    names = ["plot_1_accession_A_frame1_x.jpg", "plot_1_accession_A_frame2_y.jpg"]
    per = {"x.jpg": 5, "y.jpg": 7}
    r = _run("Processed/x/PlotFrames/crops/", names, per)
    assert r["counts_by_plot"] == {"1": 5}
    assert "summed_over_tiles" not in r


def test_scoring_names_every_image_and_skips_listing():
    """A test set's images, named one by one from several dates: each is
    its own entry (same plot on two dates included), nothing is listed."""
    client = MagicMock()
    spec = SimpleNamespace(display_id="m", source="local", task_type="detection")
    me = W.MlWorker.__new__(W.MlWorker)
    me.report_progress = MagicMock()
    me.is_cancelled = MagicMock(return_value=False)
    names = [
        "Processed/a/2026-07-27/PlotImages/plot_1_accession_A.png",
        "Processed/a/2026-08-03/PlotImages/plot_1_accession_A.png",
        "Processed/a/2026-08-03/PlotImages/notes.txt",
    ]

    def predict(_spec, local, _p):
        return [{"class": "flower", "confidence": 0.9}] * 2

    with patch.object(W, "_get_minio_client", return_value=client), \
            patch.object(W, "_resolve_model_spec", return_value=spec), \
            patch.object(W, "_predict", side_effect=predict):
        r = me._locate_plants_batch(
            "job", {"images_prefix": "Processed/a/", "image_names": names}
        )
    client.list_objects.assert_not_called()
    assert r["counts_by_plot"] == {names[0]: 2, names[1]: 2}
    assert "ingested" not in r


def test_a_subset_of_plots_is_keyed_by_plot_and_counted_apart():
    """Some of a flight's plots (a treatment, a sample): only those images,
    keyed by plot like a whole run, with boundaries counted into Analyze
    under the subset's own dataset so another subset does not replace it."""
    client = MagicMock()
    spec = SimpleNamespace(display_id="m", source="local", task_type="detection")
    me = W.MlWorker.__new__(W.MlWorker)
    me.report_progress = MagicMock()
    me.is_cancelled = MagicMock(return_value=False)
    me._ingest_detection_counts = MagicMock(return_value={"records": 2})
    prefix = "Processed/a/2026-07-13/Drone/RGB/PlotImages/"
    names = [prefix + "plot_3_accession_A.png", prefix + "plot_9_accession_B.png"]
    boundaries = {"type": "FeatureCollection", "features": []}

    def predict(_spec, local, _p):
        return [{"class": "flower", "confidence": 0.9}] * 4

    with patch.object(W, "_get_minio_client", return_value=client), \
            patch.object(W, "_resolve_model_spec", return_value=spec), \
            patch.object(W, "_predict", side_effect=predict), \
            patch.object(W, "_run_dataset_name", return_value="ds"):
        r = me._locate_plants_batch(
            "job",
            {
                "images_prefix": prefix,
                "image_names": names,
                "image_subset": True,
                "subset_label": "treatment Deficit",
                "count_label": "flower v2",
                "boundaries": boundaries,
                "output_predictions_path": "Processed/a/out.json",
            },
        )
    client.list_objects.assert_not_called()
    assert r["counts_by_plot"] == {"3": 4, "9": 4}
    kw = me._ingest_detection_counts.call_args.kwargs
    assert kw["label"] == "flower v2"
    assert kw["dataset_label"] == "flower v2 · treatment Deficit"


def test_a_subset_without_a_label_never_replaces_the_whole_flight():
    """Run on some plots with no subset_label: its counts still go in their
    own dataset (named by the plots), never the flight's, whose other plots'
    counts it would otherwise remove. The same plots give the same name."""
    labels = []
    for names in (["plot_KD1_accession_A.png", "plot_KW2_accession_B.png"],
                  ["plot_KW2_accession_B.png", "plot_KD1_accession_A.png"],
                  ["plot_KD3_accession_C.png", "plot_KW2_accession_B.png"]):
        client = MagicMock()
        spec = SimpleNamespace(display_id="m", source="local", task_type="detection")
        me = W.MlWorker.__new__(W.MlWorker)
        me.report_progress = MagicMock()
        me.is_cancelled = MagicMock(return_value=False)
        me._ingest_detection_counts = MagicMock(return_value={"records": 2})
        prefix = "Processed/a/2026-07-23/Drone/RGB/PlotImages/"
        with patch.object(W, "_get_minio_client", return_value=client), \
                patch.object(W, "_resolve_model_spec", return_value=spec), \
                patch.object(W, "_predict", return_value=[]), \
                patch.object(W, "_run_dataset_name", return_value="ds"):
            me._locate_plants_batch("job", {
                "images_prefix": prefix,
                "image_names": [prefix + n for n in names],
                "image_subset": True,
                "count_label": "panicle",
                "boundaries": {"type": "FeatureCollection", "features": []},
                "output_predictions_path": "Processed/a/out.json",
            })
        labels.append(me._ingest_detection_counts.call_args.kwargs["dataset_label"])
    assert all(lab.startswith("panicle · 2 plots ") for lab in labels)
    assert labels[0] == labels[1] != labels[2]
