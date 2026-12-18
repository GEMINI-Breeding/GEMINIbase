"""
Crop classifier loop: cached features, a fast refit, and when to stop.

The crop classifier (crop_classifier.py) sorts a fixed detector's boxes.
Its features depend only on the detector and the image, not on any label,
so they are computed once per image and kept in storage; every later refit
reads them instead of running the detector and CLIP again. A refit then
takes seconds: it fits the classifier on the answers given so far, scores
every cached plot-date, and hands back the boxes it is least sure of for
the next page of tiles.

Two TRAIN_MODEL kinds (no new job type):

``kind: "crop_features"``  cache proposals and features for images
    proposer_weights_path    the detector (or base_weights_path of a crop
                             classifier, whose detector is reused)
    proposer_floor, proposer_top   as for the crop classifier (0.01, 400)
    images                   storage paths of the plot images
    refresh                  recompute images already cached (default no)
  → feature_key: the cache's name, for crop_refit

``kind: "crop_refit"``  fit on answers, score every plot-date
    feature_key              from crop_features
    answers                  {image: {"yes": [box…], "no": [box…],
                             "complete": bool}} (boxes x0,y0,x1,y1 in image
                             pixels), or answers_path: the same as JSON in
                             storage. A yes box marks the proposal it
                             matches (IoU >= 0.5) as the object; a no box
                             marks the proposal it matches as not. A
                             complete image's other proposals are not.
    loop                     the loop's name: its state (the scores of the
                             last refit, the agreement history) is kept
                             under it, for the stop signal
    images                   plot-dates to score (default: all cached)
    active_dates             dates being labeled (default: every date with
                             an answer); the next tiles are spread over them
    page                     unsure tiles to hand back (25)
    checks                   {image: hand count} of held-out, fully
                             validated plots (test sets: never trained on).
                             Each date's ranking is compared with them.
    accept_dates             dates the person accepts without a passing
                             check (none validated, or the ranking
                             disagrees); recorded with a saved model
    save_as                  also save the classifier as a model, by name

What a refit's scores are: the sum of the classifier's probabilities over a
plot's boxes, a relative index of how many objects it holds. It ranks plots
and dates; it is not a count (the replays' 31 August mean was about half the
hand count), so it is stored as is, in object units, never rescaled. The
loop never writes labels: answers stay with the label set that holds them.

Stop signal: stop when the ranking of all scored plot-dates agrees with the
previous refit's at Spearman >= 0.98 on two refits in a row, after at least
100 answers and at least 15 on each active date, and when every active date
is checked: at least 3 held-out validated plots on it, whose hand counts the
date's scores rank at Spearman >= 0.5. A steady ranking is not an accurate
one: in a replay on the 2026 cowpea flowers the refits agreed at 0.98 or
more from about 240 answers while the ranking of held-out plots stayed
poor, and late dates scored several times their hand counts. A date with no
passing check stops the loop only when the person accepts it (accept_dates);
a saved model records which dates were checked and which were accepted.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from gemini.workers.ml import crop_classifier as CC

FEATURE_VERSION = 1
CACHE_ROOT = "Models/cache/crop_features"
LOOP_ROOT = "Models/cache/crop_loop"
PAGE = 25
STOP_RHO, STOP_STREAK, STOP_MIN_ANSWERS, STOP_MIN_PER_DATE = 0.98, 2, 100, 15
STOP_MIN_CHECKS, STOP_CHECK_RHO = 3, 0.5
UNSURE_LOW, UNSURE_HIGH = 0.1, 0.9

Box = Tuple[float, float, float, float]
Fetch = Callable[[str, str], None]
Upload = Callable[[str, str], None]


def _sha(text: str, n: int = 16) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:n]


def feature_key(proposer: str, floor: float, top: int) -> str:
    return _sha(f"{proposer}|{floor:g}|{top}|{CC.CLIP_ID}|v{FEATURE_VERSION}")


def _image_object(key: str, image: str) -> str:
    return f"{CACHE_ROOT}/{key}/{_sha(image)}.npz"


def _read_json(fetch: Fetch, workdir, obj: str) -> Optional[dict]:
    local = workdir / ("r-" + _sha(obj) + ".json")
    try:
        fetch(obj, str(local))
        return json.loads(local.read_text())
    except Exception:  # noqa: BLE001 — not there yet
        return None
    finally:
        local.unlink(missing_ok=True)


def _write_json(upload: Upload, workdir, obj: str, data) -> None:
    local = workdir / ("w-" + _sha(obj) + ".json")
    local.write_text(json.dumps(data))
    upload(str(local), obj)
    local.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Feature cache
# ---------------------------------------------------------------------------

def _resolve_proposer(params: dict, fetch: Fetch, workdir) -> Tuple[str, float, int]:
    proposer = params.get("proposer_weights_path")
    floor = params.get("proposer_floor")
    top = params.get("proposer_top")
    parent = params.get("base_weights_path")
    if parent and not proposer:
        local = workdir / "parent.pt"
        fetch(parent, str(local))
        pb = CC.load_bundle(str(local))
        if pb is None:
            raise ValueError("base_weights_path is not a crop classifier; give the detector as "
                             "proposer_weights_path.")
        proposer = pb["proposer"]
        floor = floor if floor is not None else pb.get("floor")
        top = top if top is not None else pb.get("top")
    if not proposer:
        raise ValueError("Caching features needs the detector whose boxes are sorted (proposer_weights_path).")
    return str(proposer), float(floor if floor is not None else CC.FLOOR), int(top if top is not None else CC.TOP)


def prepare(params: dict, fetch: Fetch, upload: Upload, progress: Callable[[float, dict], None],
            workdir) -> dict:
    """Proposals and features of each image, cached in storage once."""
    import numpy as np
    from PIL import Image

    from gemini.workers.ml.training import image_date

    images = [str(i) for i in (params.get("images") or [])]
    if not images:
        raise ValueError("crop_features needs images: the plot images to cache.")
    proposer, floor, top = _resolve_proposer(params, fetch, workdir)
    key = feature_key(proposer, floor, top)
    index_obj = f"{CACHE_ROOT}/{key}/index.json"
    index = _read_json(fetch, workdir, index_obj) or {}
    entries: Dict[str, dict] = dict(index.get("images") or {})
    todo = [i for i in dict.fromkeys(images) if params.get("refresh") or i not in entries]

    proposer_local = workdir / "proposer.pt"
    if todo:
        fetch(proposer, str(proposer_local))
        if CC.load_bundle(str(proposer_local)) is not None:
            raise ValueError("The detector to sort boxes from is itself a crop classifier; pick a detector.")

    def save_index() -> None:
        # Merge with what other jobs wrote meanwhile, then write.
        now = _read_json(fetch, workdir, index_obj) or {}
        merged = dict(now.get("images") or {})
        merged.update(entries)
        _write_json(upload, workdir, index_obj, {
            "proposer": proposer, "floor": floor, "top": top, "clip": CC.CLIP_ID,
            "version": FEATURE_VERSION, "images": merged})

    proposals = 0
    secs = {"download": 0.0, "detector": 0.0, "features": 0.0, "upload": 0.0}

    def local_of(image: str):
        return workdir / ("img-" + _sha(image) + (("." + image.rsplit(".", 1)[-1]) if "." in image else ".png"))

    def download(image: str) -> float:
        t = time.time()
        fetch(image, str(local_of(image)))
        return time.time() - t

    # The next image downloads while this one is processed.
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=1)
    pending = pool.submit(download, todo[0]) if todo else None
    for n, image in enumerate(todo):
        progress(2 + 95 * n / len(todo), {"stage": f"caching image {n + 1} of {len(todo)}"})
        local = local_of(image)
        secs["download"] += pending.result()
        pending = pool.submit(download, todo[n + 1]) if n + 1 < len(todo) else None
        t = time.time()
        props = CC.propose(str(proposer_local), str(local), floor, top)
        boxes = [b for b, _ in props]
        secs["detector"] += time.time() - t
        t = time.time()
        with Image.open(local) as pic:
            pic = pic.convert("RGB")
            width, height = pic.size
            feats = CC.tta_features(pic, boxes).numpy().astype(np.float16)
        secs["features"] += time.time() - t
        local.unlink(missing_ok=True)
        t = time.time()
        buf = workdir / "feat.npz"
        np.savez(buf, boxes=np.asarray(boxes, np.float32).reshape(-1, 4),
                 conf=np.asarray([c for _, c in props], np.float32), feats=feats)
        upload(str(buf), _image_object(key, image))
        buf.unlink(missing_ok=True)
        secs["upload"] += time.time() - t
        entries[image] = {"date": image_date(image) or "undated", "n": len(boxes),
                          "width": width, "height": height}
        proposals += len(boxes)
        if (n + 1) % 25 == 0:
            save_index()
    if todo:
        save_index()
    return {"kind": "crop_features", "feature_key": key, "proposer": proposer, "proposer_floor": floor,
            "proposer_top": top, "images": len(set(images)), "new_images": len(todo),
            "new_proposals": proposals, "cached_images": len(entries),
            "seconds": {k: round(v, 1) for k, v in secs.items()},
            "device": getattr(CC.embedder(), "dev", None) if todo else None}


# Features already read by this worker process: (key, image) → (boxes, conf, feats).
_mem: Dict[Tuple[str, str], tuple] = {}


def _load(fetch: Fetch, workdir, key: str, image: str):
    import numpy as np

    k = (key, image)
    if k not in _mem:
        local = workdir / ("f-" + _sha(image) + ".npz")
        fetch(_image_object(key, image), str(local))
        with np.load(local) as z:
            _mem[k] = (z["boxes"], z["conf"], z["feats"])
        local.unlink(missing_ok=True)
    return _mem[k]


# ---------------------------------------------------------------------------
# Answers → labeled proposals
# ---------------------------------------------------------------------------

def proposal_labels(boxes: Sequence[Box], answer: dict) -> Dict[int, int]:
    """Proposal index → 1 (the object) or 0 (not), from one image's answers.
    Proposals without an answer are left out, unless the image is complete."""
    props = [(tuple(map(float, b)), 1.0) for b in boxes]
    yes = [tuple(map(float, b)) for b in answer.get("yes") or []]
    no = [tuple(map(float, b)) for b in answer.get("no") or []]
    out: Dict[int, int] = {}
    if yes:
        for i, t in enumerate(CC.label_boxes(props, yes)):
            if t:
                out[i] = 1
    for i, (b, _) in enumerate(props):
        if i in out:
            continue
        if any(CC._iou(b, r) >= 0.5 for r in no):
            out[i] = 0
        elif answer.get("complete"):
            out[i] = 0
    return out


# ---------------------------------------------------------------------------
# Ranking agreement and the stop signal
# ---------------------------------------------------------------------------

def _ranks(values: Sequence[float]) -> List[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    r = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def spearman(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    if len(a) != len(b) or len(a) < 3:
        return None
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va = sum((x - ma) ** 2 for x in ra) ** 0.5
    vb = sum((y - mb) ** 2 for y in rb) ** 0.5
    return cov / (va * vb) if va and vb else None


def date_checks(scores: Dict[str, dict], checks: Dict[str, float]) -> Dict[str, dict]:
    """Per date, the held-out validated plots scored: how many, how well the
    scores rank their hand counts (Spearman), and index units per
    hand-counted object (a date far from the others is over- or
    under-counted)."""
    by: Dict[str, List[Tuple[float, float]]] = {}
    for image, n in (checks or {}).items():
        s = scores.get(image)
        if s is not None:
            by.setdefault(s["date"], []).append((s["score"], float(n)))
    out = {}
    for d, pairs in sorted(by.items()):
        sc, hand = [p[0] for p in pairs], [p[1] for p in pairs]
        r = spearman(sc, hand)
        out[d] = {"plots": len(pairs), "rho": None if r is None else round(r, 3),
                  "index_per_object": round(sum(sc) / sum(hand), 3) if sum(hand) else None}
        out[d].update(calibration(pairs, r))
    return out


def _factor(pairs: List[Tuple[float, float]]) -> Optional[float]:
    """Hand count per index unit, fitted through the origin."""
    den = sum(s * s for s, _ in pairs)
    return sum(s * h for s, h in pairs) / den if den > 0 else None


def calibration(pairs: List[Tuple[float, float]], rho: Optional[float],
                min_plots: int = STOP_MIN_CHECKS, min_rho: float = STOP_CHECK_RHO) -> dict:
    """Turning a date's index into counts from its held-out plots.

    count = factor x index, the factor fitted through the origin on the
    date's held-out plots (index, hand count). A date is calibrated only
    when it has enough plots and their ranking agrees with the hand counts:
    a factor fitted where the order is wrong would make counts that look
    exact and are not. ``loo_error`` is the leave-one-out error: each plot
    predicted from a factor fitted on the others, as the median and mean
    absolute difference from its hand count."""
    a = _factor(pairs)
    ok = a is not None and len(pairs) >= min_plots and rho is not None and rho >= min_rho
    out: dict = {"calibrated": bool(ok), "factor": None if a is None else round(a, 4)}
    if len(pairs) >= 2 and a is not None:
        errs = []
        for i, (s, h) in enumerate(pairs):
            ai = _factor(pairs[:i] + pairs[i + 1:])
            if ai is not None:
                errs.append(abs(ai * s - h))
        if errs:
            errs.sort()
            mid = len(errs) // 2
            med = errs[mid] if len(errs) % 2 else (errs[mid - 1] + errs[mid]) / 2
            out["loo_error"] = {"median": round(med, 2), "mean": round(sum(errs) / len(errs), 2)}
    return out


def calibrate_scores(scores: Dict[str, dict], checked: Dict[str, dict]) -> None:
    """Add ``count`` to every plot on a calibrated date (in place)."""
    for s in scores.values():
        c = checked.get(s["date"]) or {}
        if c.get("calibrated") and c.get("factor") is not None:
            s["count"] = round(c["factor"] * s["score"], 2)


def stop_signal(history: List[dict], answers_by_date: Dict[str, int], active_dates: Iterable[str],
                checks_by_date: Optional[Dict[str, dict]] = None, accepted: Iterable[str] = (),
                rho: float = STOP_RHO, streak: int = STOP_STREAK, min_answers: int = STOP_MIN_ANSWERS,
                min_per_date: int = STOP_MIN_PER_DATE, min_checks: int = STOP_MIN_CHECKS,
                check_rho: float = STOP_CHECK_RHO) -> dict:
    """Whether to stop asking, and what is still missing if not."""
    active = list(active_dates)
    accepted = {str(d) for d in accepted}
    checks_by_date = checks_by_date or {}
    missing = []
    total = sum(answers_by_date.values())
    if total < min_answers:
        missing.append(f"{min_answers - total} more answers")
    short = {d: min_per_date - answers_by_date.get(d, 0) for d in active
             if answers_by_date.get(d, 0) < min_per_date}
    if short:
        missing.append("more answers on " + ", ".join(f"{d} ({n})" for d, n in sorted(short.items())))
    recent = [h.get("rho") for h in history[-streak:]]
    steady = len(recent) == streak and all(r is not None and r >= rho for r in recent)
    if not steady:
        missing.append(f"ranking steady (Spearman >= {rho}) on {streak} refits in a row")
    unchecked: Dict[str, int] = {}
    disagree: Dict[str, Optional[float]] = {}
    for d in active:
        if d in accepted:
            continue
        c = checks_by_date.get(d) or {}
        if c.get("plots", 0) < min_checks:
            unchecked[d] = min_checks - c.get("plots", 0)
        elif c.get("rho") is None or c["rho"] < check_rho:
            disagree[d] = c.get("rho")
    if unchecked:
        missing.append("held-out validated plots on " + ", ".join(
            f"{d} ({n} more)" for d, n in sorted(unchecked.items())) + ", or accept those dates unchecked")
    if disagree:
        missing.append("the ranking disagrees with hand counts on " + ", ".join(
            f"{d} (Spearman {r})" for d, r in sorted(disagree.items())) + ": answer more there, or accept them")
    return {"stop": not missing, "missing": missing, "answers": total, "short_dates": short,
            "last_rho": recent[-1] if recent else None, "unchecked_dates": unchecked,
            "disagree_dates": disagree, "accepted_dates": sorted(d for d in accepted if d in active)}


# ---------------------------------------------------------------------------
# Refit
# ---------------------------------------------------------------------------

def _pick_unsure(rows: List[dict], active: List[str], page: int) -> List[dict]:
    """The proposals nearest 0.5, taken in turn from each active date (the
    date with the fewest answers first), so every date gets asked."""
    by_date: Dict[str, List[dict]] = {}
    for r in rows:
        if UNSURE_LOW <= r["p"] <= UNSURE_HIGH:
            by_date.setdefault(r["date"], []).append(r)
    for v in by_date.values():
        v.sort(key=lambda r: abs(r["p"] - 0.5))
    order = [d for d in active if d in by_date] or sorted(by_date)
    out, i = [], 0
    while len(out) < page and any(by_date.get(d) for d in order):
        d = order[i % len(order)]
        if by_date.get(d):
            out.append(by_date[d].pop(0))
        i += 1
    return out


def refit(params: dict, fetch: Fetch, upload: Upload, progress: Callable[[float, dict], None],
          workdir, job_id: str = "") -> dict:
    import numpy as np
    import torch

    key = params.get("feature_key")
    if not key:
        raise ValueError("crop_refit needs feature_key (from a crop_features job).")
    index = _read_json(fetch, workdir, f"{CACHE_ROOT}/{key}/index.json")
    if not index:
        raise ValueError(f"No cached features under {key}: run crop_features first.")
    entries: Dict[str, dict] = index["images"]
    answers = params.get("answers")
    if answers is None and params.get("answers_path"):
        answers = _read_json(fetch, workdir, params["answers_path"])
    answers = answers or {}
    missing = [i for i in answers if i not in entries]
    if missing:
        raise ValueError(f"{len(missing)} answered images have no cached features (first: {missing[0]}); "
                         "run crop_features on them.")
    scope = [str(i) for i in (params.get("images") or entries)]
    scope = [i for i in scope if i in entries]
    for i in answers:
        if i not in scope:
            scope.append(i)

    progress(5, {"stage": "reading cached features"})
    X, Y = [], []
    answers_by_date: Dict[str, int] = {}
    answered: Dict[str, set] = {}
    for image, ans in answers.items():
        boxes, _, feats = _load(fetch, workdir, key, image)
        labels = proposal_labels([tuple(b) for b in boxes], ans)
        answered[image] = set(labels)
        date = entries[image]["date"]
        n_ans = len(ans.get("yes") or []) + len(ans.get("no") or [])
        answers_by_date[date] = answers_by_date.get(date, 0) + n_ans
        if labels:
            idx = sorted(labels)
            for v in range(feats.shape[0]):
                X.append(torch.from_numpy(feats[v][idx].astype(np.float32)))
                Y.append(torch.tensor([labels[i] for i in idx], dtype=torch.long))
    # Cold start: with no answers yet (a loop started from scratch), or only
    # one kind, there is nothing to fit; the first page comes from the
    # detector's own confidence, and the classifier takes over once answered.
    cold = not X
    if not cold:
        Xt, Yt = torch.cat(X), torch.cat(Y)
        cold = int(Yt.sum()) == 0 or int(Yt.sum()) == len(Yt)
    if cold and params.get("save_as"):
        raise ValueError("Answer at least one page (some yes and some no) before saving the classifier.")
    w = b = None
    if not cold:
        progress(30, {"stage": "fitting the classifier"})
        w, b = CC.fit(Xt, Yt)

    held_out = {str(k) for k in (params.get("checks") or {})}
    progress(50, {"stage": f"scoring {len(scope)} plot-dates"})
    scores: Dict[str, dict] = {}
    rows: List[dict] = []
    for image in scope:
        boxes, conf, feats = _load(fetch, workdir, key, image)
        if len(boxes) == 0:
            scores[image] = {"date": entries[image]["date"], "score": 0.0, "proposals": 0}
            continue
        p = ([float(c) for c in conf] if cold else
             CC.score(w, b, [torch.from_numpy(feats[v].astype(np.float32)) for v in range(feats.shape[0])]))
        scores[image] = {"date": entries[image]["date"], "score": round(float(sum(p)), 3),
                         "proposals": len(p)}
        done = answered.get(image, set())
        # Held-out plots (the checks) score the loop: never ask about them.
        if answers.get(image, {}).get("complete") or image in held_out:
            continue
        for i, (bx, c, pv) in enumerate(zip(boxes, conf, p)):
            if i not in done:
                rows.append({"image": image, "date": entries[image]["date"],
                             "box": [round(float(v), 1) for v in bx], "p": round(pv, 3),
                             "proposer_confidence": round(float(c), 3)})

    loop = str(params.get("loop") or "")
    if cold:
        dates = sorted({s["date"] for s in scores.values()})
        active = [str(d) for d in (params.get("active_dates") or dates)]
        unsure = _pick_unsure(rows, sorted(active, key=lambda d: answers_by_date.get(d, 0)),
                              int(params.get("page") or PAGE))
        n_answers = sum(answers_by_date.values())
        return {"kind": "crop_refit", "feature_key": key, "loop": loop or None, "cold_start": True,
                "answers": n_answers, "answers_by_date": answers_by_date, "trained_on": 0,
                "plot_dates": len(scores), "by_date": {}, "rho": None, "history": [],
                "stop": {"stop": False, "missing": ["answer the first page"], "answers": n_answers,
                         "short_dates": {}, "last_rho": None},
                "checks_by_date": {}, "unsure": unsure, "scores_path": None, "weights_path": None,
                "index": "relative"}
    state_obj = f"{LOOP_ROOT}/{_sha(loop or key)}/state.json"
    state = _read_json(fetch, workdir, state_obj) or {"history": []}
    prev = state.get("scores") or {}
    common = sorted(set(prev) & set(scores))
    rho = spearman([prev[i] for i in common], [scores[i]["score"] for i in common]) if common else None
    n_answers = sum(answers_by_date.values())
    history = list(state.get("history") or [])
    history.append({"answers": n_answers, "rho": None if rho is None else round(rho, 4),
                    "plots_compared": len(common), "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    active = [str(d) for d in (params.get("active_dates") or sorted(answers_by_date))]
    checks = {str(k): float(v) for k, v in (params.get("checks") or {}).items()}
    checked = date_checks(scores, checks)
    accepted = [str(d) for d in (params.get("accept_dates") or [])]
    stop = stop_signal(history, answers_by_date, active, checked, accepted)
    unsure = _pick_unsure(rows, sorted(active, key=lambda d: answers_by_date.get(d, 0)),
                          int(params.get("page") or PAGE))

    progress(85, {"stage": "saving"})
    _write_json(upload, workdir, state_obj, {
        "loop": loop, "feature_key": key, "history": history,
        "scores": {i: s["score"] for i, s in scores.items()}})
    scores_obj = f"{LOOP_ROOT}/{_sha(loop or key)}/scores-{len(history)}.json"
    calibrate_scores(scores, checked)
    calibrated = sorted(d for d, c in checked.items() if c.get("calibrated"))
    _write_json(upload, workdir, scores_obj, {
        "index": "relative", "units": "objects (sum of probabilities)",
        "count": "factor x index on calibrated dates, from their held-out plots",
        "calibrated_dates": calibrated,
        "calibration": {d: {k: c.get(k) for k in ("factor", "plots", "rho", "loo_error")}
                        for d, c in checked.items() if c.get("calibrated")},
        "scores": scores})
    by_date: Dict[str, dict] = {}
    for s in scores.values():
        d = by_date.setdefault(s["date"], {"plots": 0, "score_sum": 0.0})
        d["plots"] += 1
        d["score_sum"] += s["score"]
    for date, d in by_date.items():
        d["score_mean"] = round(d.pop("score_sum") / d["plots"], 3)
        c = checked.get(date) or {}
        d["calibrated"] = bool(c.get("calibrated"))
        if d["calibrated"]:
            d["count_mean"] = round(c["factor"] * d["score_mean"], 2)

    model = None
    if params.get("save_as"):
        name = str(params["save_as"])
        model = f"Models/weights/{int(time.time() * 1000)}-{CC._safe(name)}.pt"
        local = workdir / "model.pt"
        torch.save({CC.MARK: 1, "w": w, "b": b, "class": str(params.get("class") or "object"),
                    "proposer": index["proposer"], "floor": index["floor"], "top": index["top"],
                    "clip": CC.CLIP_ID, "tta": list(CC.TTA), "relative": True}, str(local))
        upload(str(local), model)
        _write_json(upload, workdir, model[: -len(".pt")] + ".json", {
            "name": name, "weights_path": model, "kind": "crop_classifier", "index": "relative",
            "proposer": index["proposer"], "proposer_floor": index["floor"], "proposer_top": index["top"],
            "feature_key": key, "loop": loop or None, "answers": n_answers, "answers_by_date": answers_by_date,
            "checks_by_date": checked, "calibrated_dates": calibrated,
            "calibration": {d: checked[d]["factor"] for d in calibrated},
            "accepted_dates": stop["accepted_dates"],
            "unchecked_dates": sorted(stop["unchecked_dates"]), "disagree_dates": sorted(stop["disagree_dates"]),
            "classes": [str(params.get("class") or "object")], "task_type": "detection",
            "thresholds": {"count_threshold": None}, "job_id": job_id or None,
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    return {"kind": "crop_refit", "feature_key": key, "loop": loop or None, "answers": n_answers,
            "answers_by_date": answers_by_date, "trained_on": int(len(Yt) // len(CC.TTA)),
            "plot_dates": len(scores), "by_date": by_date, "rho": history[-1]["rho"], "history": history,
            "stop": stop, "checks_by_date": checked, "unsure": unsure, "scores_path": scores_obj,
            "weights_path": model, "calibrated_dates": calibrated,
            "index": "relative"}
