"""Season curves: a trait's time series per plot, smoothed and fitted (pure helpers).

A trait measured on many flights (flower count, pod count, canopy cover,
height) is a curve per plot. This module turns each plot's points into a
few numbers that describe the curve and do not belong to any one flight:
the parameters of a fitted curve (a logistic's size, rate and midpoint), and
readouts that any curve has (peak, when it peaked, onset, the fastest rise,
the area under it). Saved as plot traits with a season date scope, they go
into heritability, correlation, GWAS and export like any other trait.

Steps, each optional:

1. Smooth: a Gaussian kernel (its width in days), LOESS, a moving average
   or an only-increasing fit. Smoothing works on the plot's own points.
2. Fit: one curve from ``CURVES``. Each describes itself (equation,
   parameters with their meaning and units) so the app can show it. Fits are
   least squares within bounds, from several starting points.
3. Readouts: from the fitted curve, else from the smoothed or measured
   points joined by straight lines; read only inside the flown dates
   (nothing is extrapolated).

Time is in days: after planting when the planting date is given, otherwise
after the first flight.
"""

from __future__ import annotations

import math

from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional, Sequence

import numpy as np

# ── smoothing ────────────────────────────────────────────────────────────────

SMOOTHERS = {
    "none": "None",
    "gaussian": "Gaussian kernel",
    "loess": "LOESS",
    "moving": "Moving average",
    "increasing": "Only increasing",
}


def _points(t: Sequence[float], y: Sequence[Optional[float]]) -> tuple[np.ndarray, np.ndarray]:
    tt, yy = [], []
    for a, b in zip(t, y):
        if b is None or a is None:
            continue
        b = float(b)
        if math.isfinite(b):
            tt.append(float(a))
            yy.append(b)
    order = np.argsort(tt, kind="stable")
    return np.asarray(tt, float)[order], np.asarray(yy, float)[order]


def gaussian_kernel(t: np.ndarray, y: np.ndarray, width: float) -> np.ndarray:
    """Nadaraya–Watson: each point the Gaussian-weighted mean of all points,
    the weights' standard deviation `width` days. Uneven flights are fine."""
    if len(t) < 2 or width <= 0:
        return y.copy()
    d = (t[:, None] - t[None, :]) / width
    w = np.exp(-0.5 * d * d)
    return (w @ y) / w.sum(axis=1)


def loess(t: np.ndarray, y: np.ndarray, span: float = 0.5) -> np.ndarray:
    """Local straight lines with tricube weights over the nearest
    ceil(span·n) points (at least 3); the app's LOESS (smoothing.ts)."""
    n = len(t)
    if n < 3:
        return y.copy()
    k = min(n, max(3, math.ceil(span * n)))
    out = np.empty(n)
    for i, q in enumerate(t):
        idx = np.argsort(np.abs(t - q), kind="stable")[:k]
        dist = np.abs(t[idx] - q)
        dmax = dist.max() * 1.0001 or 1.0
        w = (1 - (dist / dmax) ** 3) ** 3
        sw, st, sy = w.sum(), (w * t[idx]).sum(), (w * y[idx]).sum()
        stt, sty = (w * t[idx] ** 2).sum(), (w * t[idx] * y[idx]).sum()
        den = sw * stt - st * st
        if abs(den) < 1e-12:
            out[i] = sy / sw
            continue
        b = (sw * sty - st * sy) / den
        out[i] = (sy - b * st) / sw + b * q
    return out


def moving(t: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Each point averaged with its neighbours on either side."""
    if len(y) < 3:
        return y.copy()
    out = y.copy()
    for i in range(len(y)):
        lo, hi = max(0, i - 1), min(len(y), i + 2)
        out[i] = y[lo:hi].mean()
    return out


def increasing(t: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Isotonic regression (pool adjacent violators)."""
    blocks: list[list[float]] = []  # [sum, count]
    for v in y:
        blocks.append([float(v), 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s, c = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += c
    out = []
    for s, c in blocks:
        out += [s / c] * int(c)
    return np.asarray(out)


def smooth(t: np.ndarray, y: np.ndarray, method: str = "none", width: float = 7.0, span: float = 0.5) -> np.ndarray:
    if method == "gaussian":
        return gaussian_kernel(t, y, width)
    if method == "loess":
        return loess(t, y, span)
    if method == "moving":
        return moving(t, y)
    if method == "increasing":
        return increasing(t, y)
    return y.copy()


# ── the curve library ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Param:
    key: str
    label: str
    meaning: str
    unit: str  # "value" (the trait's unit), "day", "per day", "" (none)


@dataclass(frozen=True)
class Curve:
    key: str
    label: str
    family: str  # "cumulative" | "peak" | "rise-fall"
    equation: str
    use: str
    params: tuple[Param, ...]
    f: Callable[..., np.ndarray] = field(repr=False)
    # (t, y) → list of starting points, and (t, y) → (lower, upper) bounds
    starts: Callable[[np.ndarray, np.ndarray], list[list[float]]] = field(repr=False)
    bounds: Callable[[np.ndarray, np.ndarray], tuple[list[float], list[float]]] = field(repr=False)

    def describe(self) -> dict:
        return {"key": self.key, "label": self.label, "family": self.family, "equation": self.equation,
                "use": self.use, "params": [vars(p) for p in self.params]}


def _span(t: np.ndarray) -> tuple[float, float, float]:
    lo, hi = float(t.min()), float(t.max())
    return lo, hi, max(hi - lo, 1.0)


def _max_rate(t: np.ndarray) -> float:
    """The steepest logistic rate the flights can tell apart: from 12% to 88%
    of the rise (4/r days) within half the typical (median) gap between
    flights. Not the closest gap: two flights a day apart late in the season
    say nothing about how steep an earlier rise was."""
    gaps = np.diff(np.unique(t))
    gap = float(np.median(gaps)) if len(gaps) else 7.0
    return 8.0 / max(gap, 0.5)


def _top(y: np.ndarray) -> float:
    return max(float(np.nanmax(y)), 1e-9)


def _sig(x):
    return 0.5 * (1 + np.tanh(0.5 * x))  # a logistic that does not overflow


def _logistic(t, K, r, m):
    return K * _sig(r * (t - m))


def _gompertz(t, K, r, m):
    return K * np.exp(-np.exp(np.clip(-r * (t - m), -50, 50)))


def _weibull_cdf(t, K, t0, lam, k):
    x = np.clip((t - t0) / lam, 0, None)
    return K * (1 - np.exp(-(x ** k)))


def _richards(t, K, r, m, nu):
    return K * np.power(1 + nu * np.exp(np.clip(-r * (t - m), -50, 50)), -1 / nu)


def _linear_plateau(t, P, b, t0):
    return np.clip(b * (t - t0), 0, P)


def _weibull_pulse(t, H, tp, lam, k):
    """A Weibull density shape scaled so its highest point is H at tp."""
    mode = ((k - 1) / k) ** (1 / k)
    t0 = tp - lam * mode
    x = np.clip((t - t0) / lam, 0, None)
    g = np.where(x > 0, x ** (k - 1) * np.exp(-(x ** k)), 0.0)
    gmax = mode ** (k - 1) * math.exp(-(mode ** k))
    return H * g / gmax


def _gauss_peak(t, H, tp, w):
    return H * np.exp(-0.5 * ((t - tp) / w) ** 2)


def _lognormal_peak(t, H, tp, t0, s):
    x = np.clip(t - t0, 1e-9, None)
    out = H * np.exp(-0.5 * ((np.log(x) - np.log(max(tp - t0, 1e-9))) / s) ** 2)
    return np.where(t > t0, out, 0.0)


def _beta(t, H, tb, tm, te):
    """Yin et al. (2003): zero before tb and after te, highest (H) at tm."""
    if not (tb < tm < te):
        return np.full_like(np.asarray(t, float), np.nan)
    p = (tm - tb) / (te - tm)
    a = np.clip((te - t) / (te - tm), 0, None)
    b = np.clip((t - tb) / (tm - tb), 0, None)
    return np.where((t > tb) & (t < te), H * a * b ** p, 0.0)


def _double_logistic(t, K, r1, m1, r2, m2):
    return K * (_sig(r1 * (t - m1)) - _sig(r2 * (t - m2)))


def _grid(lo, hi, n):
    return [lo + (hi - lo) * (i + 0.5) / n for i in range(n)]


def _starts_sigmoid(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [[top * 1.05, 6 / span, m] for m in _grid(lo, hi, 5)]


def _bounds_sigmoid(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [0, 1e-4, lo - span], [top * 5, _max_rate(t), hi + span]


def _starts_weibull_cdf(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [[top * 1.05, lo - 0.1 * span, span * f, k] for f in (0.3, 0.6) for k in (1.5, 3.0)]


def _bounds_weibull_cdf(t, y):
    lo, hi, span = _span(t)
    return [0, lo - 2 * span, 0.5, 0.3], [_top(y) * 5, hi, 5 * span, 15]


def _starts_richards(t, y):
    return [s + [nu] for s in _starts_sigmoid(t, y) for nu in (0.5, 2.0)]


def _bounds_richards(t, y):
    lo_b, hi_b = _bounds_sigmoid(t, y)
    return lo_b + [0.05], hi_b + [20]


def _starts_plateau(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [[top, top / (span * f), lo + span * g] for f in (0.3, 0.6) for g in (0.0, 0.3)]


def _bounds_plateau(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [0, 0, lo - span], [top * 3, top * 10, hi]


def _peak_times(t, y, n=5):
    lo, hi, _ = _span(t)
    best = float(t[int(np.argmax(y))])
    return sorted({best, *_grid(lo, hi, n)})


def _starts_pulse(t, y):
    _, _, span = _span(t)
    top = _top(y)
    return [[top, tp, span * f, k] for tp in _peak_times(t, y, 3) for f in (0.2, 0.5) for k in (2.0, 4.0)]


def _bounds_pulse(t, y):
    lo, hi, span = _span(t)
    return [0, lo, 1.0, 1.05], [_top(y) * 5, hi, 5 * span, 15]


def _starts_gauss(t, y):
    _, _, span = _span(t)
    return [[_top(y), tp, span * f] for tp in _peak_times(t, y) for f in (0.1, 0.25)]


def _bounds_gauss(t, y):
    lo, hi, span = _span(t)
    return [0, lo, 1.0], [_top(y) * 5, hi, 3 * span]


def _starts_lognormal(t, y):
    lo, _, span = _span(t)
    return [[_top(y), tp, lo - span * g, s] for tp in _peak_times(t, y, 3) for g in (0.1, 0.5) for s in (0.3, 0.7)]


def _bounds_lognormal(t, y):
    lo, hi, span = _span(t)
    return [0, lo, lo - 3 * span, 0.05], [_top(y) * 5, hi, hi - 1, 3]


def _starts_beta(t, y):
    lo, hi, span = _span(t)
    return [[_top(y), lo - 0.1 * span, tp, hi + 0.1 * span] for tp in _peak_times(t, y, 3)]


def _bounds_beta(t, y):
    lo, hi, span = _span(t)
    return [0, lo - 2 * span, lo, lo], [_top(y) * 5, hi, hi, hi + 2 * span]


def _starts_double(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [[top * 1.1, 8 / span, lo + span * a, 8 / span, lo + span * b] for a, b in ((0.2, 0.7), (0.3, 0.9), (0.1, 0.5))]


def _bounds_double(t, y):
    lo, hi, span = _span(t)
    top = _top(y)
    return [0, 1e-4, lo - span, 1e-4, lo], [top * 5, _max_rate(t), hi, _max_rate(t), hi + span]


_K = Param("size", "Size", "the level it levels off at", "value")
_RATE = Param("rate", "Rate", "how steep the rise is (larger: steeper)", "per day")
_MID = Param("midpoint", "Midpoint", "the day it is halfway up", "day")

CURVES: dict[str, Curve] = {c.key: c for c in [
    Curve("logistic", "Logistic", "cumulative", "y = K / (1 + e^(−r (t − m)))",
          "Counts that accumulate, height, cover: a symmetric S.",
          (_K, _RATE, _MID), _logistic, _starts_sigmoid, _bounds_sigmoid),
    Curve("gompertz", "Gompertz", "cumulative", "y = K · e^(−e^(−r (t − m)))",
          "An S that rises fast and approaches its level slowly.",
          (_K, _RATE, Param("midpoint", "Inflection", "the day it rises fastest", "day")),
          _gompertz, _starts_sigmoid, _bounds_sigmoid),
    Curve("weibull", "Weibull (normalized)", "cumulative", "y = K · (1 − e^(−((t − t₀) / λ)^k))",
          "An S whose rise can be lopsided; starts at t₀.",
          (_K, Param("start", "Start", "the day it starts rising", "day"),
           Param("scale", "Scale", "days from start to 63% of size", "day"),
           Param("shape", "Shape", "below 1: fast start; above 3: slow start, sharp finish", "")),
          _weibull_cdf, _starts_weibull_cdf, _bounds_weibull_cdf),
    Curve("richards", "Richards", "cumulative", "y = K · (1 + ν e^(−r (t − m)))^(−1/ν)",
          "A logistic with a shape parameter for an asymmetric S.",
          (_K, _RATE, Param("midpoint", "Midpoint", "the day of the reference point", "day"),
           Param("shape", "Shape (ν)", "1 is the logistic; the S leans early or late", "")),
          _richards, _starts_richards, _bounds_richards),
    Curve("linear_plateau", "Linear–plateau", "cumulative", "y = min(P, b · (t − t₀)), 0 before t₀",
          "A straight rise to a level; good with few flights.",
          (Param("plateau", "Plateau", "the level", "value"), Param("rate", "Rate", "rise per day", "value per day"),
           Param("start", "Start", "the day it starts rising", "day")),
          _linear_plateau, _starts_plateau, _bounds_plateau),
    Curve("weibull_pulse", "Single peak (Weibull)", "peak", "y = H · g((t − t₀)/λ) / g_max,  g(x) = x^(k−1) e^(−x^k)",
          "Flowering: one rise and fall, possibly lopsided.",
          (Param("height", "Peak height", "the highest value", "value"),
           Param("peak_time", "Peak time", "the day of the peak", "day"),
           Param("width", "Width (λ)", "how spread out the flush is", "day"),
           Param("shape", "Shape (k)", "about 3.6: symmetric; lower: long tail after the peak", "")),
          _weibull_pulse, _starts_pulse, _bounds_pulse),
    Curve("gaussian_peak", "Single peak (Gaussian)", "peak", "y = H · e^(−(t − tₚ)² / (2w²))",
          "A symmetric flush.",
          (Param("height", "Peak height", "the highest value", "value"),
           Param("peak_time", "Peak time", "the day of the peak", "day"),
           Param("width", "Width (w)", "days from the peak to 61% of it", "day")),
          _gauss_peak, _starts_gauss, _bounds_gauss),
    Curve("lognormal_peak", "Single peak (log-normal)", "peak", "y = H · e^(−(ln(t − t₀) − ln(tₚ − t₀))² / (2s²))",
          "A flush with a long tail after the peak.",
          (Param("height", "Peak height", "the highest value", "value"),
           Param("peak_time", "Peak time", "the day of the peak", "day"),
           Param("origin", "Origin (t₀)", "the day the curve starts from", "day"),
           Param("spread", "Spread (s)", "larger: wider and more lopsided", "")),
          _lognormal_peak, _starts_lognormal, _bounds_lognormal),
    Curve("beta", "Beta function (Yin 2003)", "peak", "y = H · ((tₑ − t)/(tₑ − tₘ)) · ((t − t_b)/(tₘ − t_b))^((tₘ − t_b)/(tₑ − tₘ))",
          "Crop-model rise and fall with a start, a peak and an end.",
          (Param("height", "Peak height", "the highest value", "value"),
           Param("start", "Start (t_b)", "the day it starts", "day"),
           Param("peak_time", "Peak time (tₘ)", "the day of the peak", "day"),
           Param("end", "End (tₑ)", "the day it is back to zero", "day")),
          _beta, _starts_beta, _bounds_beta),
    Curve("double_logistic", "Double logistic", "rise-fall", "y = K · (S(r₁ (t − m₁)) − S(r₂ (t − m₂))),  S(x) = 1/(1 + e^(−x))",
          "Green-up then senescence: a rise, a plateau, a fall.",
          (_K, Param("rise_rate", "Rise rate", "steepness of the rise", "per day"),
           Param("rise_mid", "Rise midpoint", "the day it is halfway up", "day"),
           Param("fall_rate", "Fall rate", "steepness of the fall", "per day"),
           Param("fall_mid", "Fall midpoint", "the day it is halfway down", "day")),
          _double_logistic, _starts_double, _bounds_double),
]}

# What a parameter stuck at its limit means, in words.
BOUND_NOTES = {
    "size": "not levelled off by the last flight: its size is a guess",
    "plateau": "not levelled off by the last flight: its plateau is a guess",
    "rate": "rises faster than the flights can show (all between two flights)",
    "rise_rate": "rises faster than the flights can show (all between two flights)",
    "fall_rate": "falls faster than the flights can show (all between two flights)",
    "height": "its peak height is not pinned down by the flights",
}

READOUTS = {
    "peak": ("Peak", "the highest value of the curve", "value"),
    "peak_time": ("Peak time", "the day of the highest value", "day"),
    "onset": ("Onset", "the day the curve first reaches the onset share of its peak", "day"),
    "end": ("End", "the day it falls back below the onset share of its peak, after the peak", "day"),
    "max_rate": ("Fastest rise", "the steepest rise, per day", "value per day"),
    "max_rate_time": ("Fastest rise time", "the day of the steepest rise", "day"),
    "auc": ("Area under the curve", "value × days over the flown dates", "value·day"),
}


def library() -> dict:
    return {"smoothers": SMOOTHERS, "curves": [c.describe() for c in CURVES.values()],
            "readouts": [{"key": k, "label": v[0], "meaning": v[1], "unit": v[2]} for k, v in READOUTS.items()]}


# ── fitting ──────────────────────────────────────────────────────────────────

def fit_curve(curve: Curve, t: np.ndarray, y: np.ndarray) -> Optional[dict]:
    """Least squares within bounds, from each starting point; the best."""
    from scipy.optimize import least_squares

    if len(t) < len(curve.params) + 1:
        return None
    lo, hi = curve.bounds(t, y)
    best = None
    for x0 in curve.starts(t, y):
        x0 = np.clip(np.asarray(x0, float), np.asarray(lo) + 1e-9, np.asarray(hi) - 1e-9)

        def res(p):
            v = curve.f(t, *p) - y
            return np.where(np.isfinite(v), v, 1e6)

        try:
            r = least_squares(res, x0, bounds=(lo, hi), max_nfev=2000)
        except Exception:  # a start the curve cannot be evaluated at
            continue
        if best is None or r.cost < best.cost:
            best = r
    if best is None:
        return None
    pred = curve.f(t, *best.x)
    ss_res = float(np.sum((y - pred) ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    return {"params": {p.key: float(v) for p, v in zip(curve.params, best.x)},
            "rmse": math.sqrt(ss_res / len(y)), "r2": (1 - ss_res / ss_tot) if ss_tot > 0 else None,
            "at_bound": [p.key for p, v, a, b in zip(curve.params, best.x, lo, hi)
                         if abs(v - a) <= 1e-6 * (abs(a) + 1) or abs(v - b) <= 1e-6 * (abs(b) + 1)]}


def readouts(tt: np.ndarray, yy: np.ndarray, onset_share: float = 0.5) -> dict:
    """Readouts of a curve given as dense points (t ascending)."""
    out: dict = {k: None for k in READOUTS}
    if len(tt) < 2 or not np.isfinite(yy).any():
        return out
    k = int(np.nanargmax(yy))
    peak = float(yy[k])
    out["peak"], out["peak_time"] = peak, float(tt[k])
    out["auc"] = float(np.trapezoid(yy, tt)) if hasattr(np, "trapezoid") else float(np.trapz(yy, tt))
    slope = np.diff(yy) / np.diff(tt)
    j = int(np.nanargmax(slope))
    out["max_rate"], out["max_rate_time"] = float(slope[j]), float((tt[j] + tt[j + 1]) / 2)
    if peak > 0:
        level = onset_share * peak
        if yy[0] < level:
            for i in range(1, k + 1):
                if yy[i] >= level:
                    a, b = yy[i - 1], yy[i]
                    out["onset"] = float(tt[i - 1] + (level - a) / (b - a) * (tt[i] - tt[i - 1])) if b != a else float(tt[i])
                    break
        for i in range(k + 1, len(yy)):
            if yy[i] < level:
                a, b = yy[i - 1], yy[i]
                out["end"] = float(tt[i - 1] + (level - a) / (b - a) * (tt[i] - tt[i - 1])) if b != a else float(tt[i])
                break
    return out


def window_notes(family: str, yd: np.ndarray, onset_share: float = 0.5) -> list[str]:
    """Say when the flights do not cover the part of the season a readout needs (e.g. a season cut off before the peak)."""
    if family == "cumulative" or len(yd) < 2 or not np.isfinite(yd).any():
        return []
    k = int(np.nanargmax(yd))
    if k == len(yd) - 1:
        return ["still rising at the last flight: the peak came later, so peak and peak time are the last flight's"]
    if k == 0:
        return ["already falling at the first flight: the peak came earlier, so peak and peak time are the first flight's"]
    if yd[0] >= onset_share * yd[k]:
        return ["already past the onset level at the first flight: onset is before the flights (left empty)"]
    return []


def dense(t: np.ndarray, n: int = 200) -> np.ndarray:
    return np.linspace(float(t.min()), float(t.max()), n)


def model_series(t: Sequence[float], y: Sequence[Optional[float]], *, smoother: str = "none", width: float = 7.0,
                 span: float = 0.5, curve: Optional[str] = None, onset_share: float = 0.5,
                 preview_points: int = 60) -> dict:
    """One series (a plot, or a genotype's means) through smoothing, fit and readouts."""
    tt, yy = _points(t, y)
    out: dict = {"n": int(len(tt)), "ok": False, "message": None, "params": {}, "quality": {},
                 "readouts": {k: None for k in READOUTS}, "smoothed": None, "curve": None}
    if len(tt) < 3:
        out["message"] = "fewer than three measured dates"
        return out
    ys = smooth(tt, yy, smoother, width, span)
    if smoother != "none":
        out["smoothed"] = [[float(a), float(b)] for a, b in zip(tt, ys)]
    target = ys
    if curve:
        c = CURVES[curve]
        fit = fit_curve(c, tt, target)
        if fit is None:
            out["message"] = f"too few dates for {c.label} ({len(c.params)} parameters)"
            return out
        out["params"] = fit["params"]
        # quality against the measured points, not the smoothed ones
        pred = c.f(tt, *fit["params"].values())
        ss_res = float(np.sum((yy - pred) ** 2))
        ss_tot = float(np.sum((yy - yy.mean()) ** 2))
        out["quality"] = {"rmse": math.sqrt(ss_res / len(yy)), "r2": (1 - ss_res / ss_tot) if ss_tot > 0 else None,
                          "at_bound": fit["at_bound"]}
        td = dense(tt)
        yd = c.f(td, *fit["params"].values())
        out["readouts"] = readouts(td, yd, onset_share)
        step = max(1, len(td) // preview_points)
        out["curve"] = [[float(a), float(b)] for a, b in zip(td[::step], yd[::step])]
        warn = []
        if out["quality"]["r2"] is not None and out["quality"]["r2"] < 0.5:
            warn.append("the curve follows the points poorly")
        for k in fit["at_bound"]:
            warn.append(BOUND_NOTES.get(k, f"{k} sits at its limit: the flights do not pin it down"))
        warn += window_notes(c.family, yd, onset_share)
        out["message"] = "; ".join(warn) or None
    else:
        out["readouts"] = readouts(tt, target, onset_share)
    out["ok"] = True
    return out


def held_out_rmse(t: Sequence[float], y: Sequence[Optional[float]], **kw) -> Optional[float]:
    """Leave each interior flight out, refit, and score the curve on it."""
    tt, yy = _points(t, y)
    if len(tt) < 5:
        return None
    errs = []
    for i in range(1, len(tt) - 1):
        keep = np.arange(len(tt)) != i
        r = model_series(tt[keep], yy[keep], **kw)
        if not r["ok"]:
            continue
        if r["curve"] is not None:
            c = CURVES[kw["curve"]]
            pred = float(c.f(np.asarray([tt[i]]), *r["params"].values())[0])
        else:
            pts = np.asarray(r["smoothed"] or [[a, b] for a, b in zip(tt[keep], yy[keep])])
            pred = float(np.interp(tt[i], pts[:, 0], pts[:, 1]))
        errs.append((pred - yy[i]) ** 2)
    return math.sqrt(sum(errs) / len(errs)) if errs else None


def day_numbers(dates: Sequence[date], planting: Optional[date]) -> list[float]:
    """Days after planting, or after the first date when there is none."""
    origin = planting or min(dates)
    return [float((d - origin).days) for d in dates]


def gdd_at(d: date, origin: date, daily: dict) -> tuple[float, int]:
    """Growing degree days from `origin` up to (not including) `d`, from daily values keyed by date; days
    without a value count as the mean day. Returns the sum and how many days were filled."""
    mean = float(np.mean(list(daily.values()))) if daily else 0.0
    total, filled, day = 0.0, 0, origin
    while day < d:
        v = daily.get(day)
        if v is None:
            filled += 1
            v = mean
        total += float(v)
        day = date.fromordinal(day.toordinal() + 1)
    return total, filled


def trait_name_for(source: str, curve: Optional[str], key: str) -> str:
    """`pod count (model) · logistic · midpoint`; readouts without a curve
    name the smoothing-free view: `pod count (model) · season · peak time`."""
    label = CURVES[curve].label if curve else "season"
    p = next((p for p in CURVES[curve].params if p.key == key), None) if curve else None
    what = p.label if p else READOUTS[key][0]
    return f"{source} · {label} · {what}"


def unit_for(unit: str, trait_units: Optional[str], x_axis: str) -> Optional[str]:
    v = trait_units or "value"
    if x_axis == "gdd":
        return {"value": trait_units, "day": "growing degree days (°C·d) after planting", "per day": "per °C·d",
                "value per day": f"{v} per °C·d", "value·day": f"{v}·°C·d", "": None}.get(unit, None)
    days = "days after planting" if x_axis == "dap" else "days after first flight"
    return {"value": trait_units, "day": days, "per day": "per day", "value per day": f"{v} per day",
            "value·day": f"{v}·day", "": None}.get(unit, None)
