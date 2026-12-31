"""
Pure planning for RUN_STITCH: which frames make up each plot, which crop
rule applies to it, and the AgRowStitch config it runs with. Ported from
GEMINI-App main's ground.run_stitching; kept free of AgRowStitch, torch
and MinIO so it can be unit-tested.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

# UI direction → AgRowStitch stitching_direction (legacy names included,
# as main accepts them).
DIRECTION_MAP = {
    "down": "DOWN",
    "up": "UP",
    "left": "LEFT",
    "right": "RIGHT",
    "north_to_south": "DOWN",
    "south_to_north": "UP",
    "east_to_west": "LEFT",
    "west_to_east": "RIGHT",
}

def orientation_fix(stitching_direction: str, change_orientation: Any) -> Any:
    """AgRowStitch's change_orientation for this plot, so the mosaic is not a mirror image.

    AgRowStitch turns every frame so the stitching edge is on the left: UP and DOWN
    rotate it 90 degrees (no mirroring), LEFT leaves it, and RIGHT flips it left-right.
    A RIGHT mosaic is therefore a mirror image of the field unless change_orientation
    is '180', which flips it back (and moves the frames' positions with it). A value
    the person set themselves is kept.
    """
    if str(stitching_direction).upper() == "RIGHT" and change_orientation in (None, False, "", "False", "false"):
        return "180"
    return change_orientation


# The only keys AgRowStitch.load_config accepts — any other key is a
# KeyError inside AgRowStitch, so unknown ones are dropped (and reported).
AGROWSTITCH_KEYS = {
    "image_directory", "parent_directory", "save_output", "device",
    "batch_size", "final_resolution", "seam_resolution",
    "stitching_direction", "mask", "camera", "GPS", "keypoint_prop",
    "forward_limit", "xy_ratio", "scale_constraint", "min_inliers",
    "max_RANSAC_thresh", "max_reprojection_error", "final_straighten",
    "change_orientation", "save_full_resolution", "save_resized_resolution",
    "final_size", "crop_size", "save_low_resolution", "low_resolution",
    "verbose", "points_per_image", "straightening_threshold",
}

# Knobs the pipeline settings expose directly (main's agrowstitch_params).
STRUCTURED_KEYS = ("forward_limit", "max_reprojection_error", "batch_size", "min_inliers")


def image_column(df: pd.DataFrame) -> Optional[str]:
    """The msgs_synced column naming each row's top-camera frame."""
    col = next((c for c in df.columns if "top" in c.lower() and "file" in c.lower()), None)
    if col:
        return col
    col = next(
        (c for c in df.columns if c.lower() in ("image_path", "image", "filename", "file", "path")),
        None,
    )
    if col:
        return col
    return next((c for c in df.columns if "file" in c.lower() or "path" in c.lower()), None)


def basenames(df: pd.DataFrame) -> pd.Series:
    col = image_column(df)
    if col is None:
        raise ValueError(
            "msgs_synced.csv has no image column (expected e.g. /top/rgb_file)."
        )
    return df[col].apply(
        lambda v: str(v).replace("\\", "/").split("/")[-1] if pd.notna(v) and str(v) else ""
    )


def plot_rows(df: pd.DataFrame, names: pd.Series, start: str, end: str) -> pd.DataFrame:
    """Rows from the plot's start frame to its end frame, in capture order.

    Either order of marking works (end before start is swapped). Raises if
    a marked frame isn't in this track.
    """
    s = names == start
    e = names == end
    missing = [n for n, m in ((start, s), (end, e)) if not m.any()]
    if missing:
        raise ValueError(f"marked frame(s) not in this track: {', '.join(missing)}")
    si = df.index[s][0]
    ei = df.index[e][-1]
    if si > ei:
        si, ei = df.index[e][0], df.index[s][-1]
    return df.loc[si:ei]


def _rule_mask(rule: dict) -> List[int]:
    return [
        int(rule.get("mask_left", 0)),
        int(rule.get("mask_right", 0)),
        int(rule.get("mask_top", 0)),
        int(rule.get("mask_bottom", 0)),
    ]


def dominant_heading(rows: pd.DataFrame) -> str:
    if "direction" not in rows.columns:
        return ""
    mode = rows["direction"].dropna().astype(str).str.strip().str.lower().mode()
    return mode.iloc[0] if not mode.empty else ""


def choose_crop_mask(
    crop_rules: Optional[List[dict]], ui_direction: str, heading: str
) -> Optional[List[int]]:
    """The mask of the crop rule that applies to this plot.

    A "heading" rule lists GPS headings (north/east/…) and applies to plots
    whose dominant heading is one of them; a "plot" rule lists stitching
    directions (up/down/…) and applies to plots marked with one. A rule
    listing none is the catch-all.

    A rule that names this plot wins over the catch-all wherever it sits in
    the list. (Main took the first match, so its default rule — first, and
    matching everything — shadowed every rule added after it.)
    """
    catch_all = None
    for rule in crop_rules or []:
        if rule.get("filterMode", "heading") == "heading":
            wanted = [h.lower() for h in (rule.get("headings") or [])]
            key = heading
        else:
            wanted = [d.lower() for d in (rule.get("directions") or [])]
            key = ui_direction.lower()
        if not wanted:
            if catch_all is None:
                catch_all = rule
        elif key and key in wanted:
            return _rule_mask(rule)
    return _rule_mask(catch_all) if catch_all is not None else None


def default_mask(params: dict) -> Optional[List[int]]:
    """Pipeline-wide mask: the catch-all crop rule, or legacy flat keys.

    (Main took the first rule without *directions* — in heading mode that
    could be a rule meant only for, say, northbound plots.)
    """
    rules = params.get("crop_rules")
    if rules:
        return choose_crop_mask(rules, "", "")
    if {"mask_left", "mask_right", "mask_top", "mask_bottom"} & set(params):
        return _rule_mask(params)
    return None


def build_base_config(
    defaults: dict, params: dict, custom: Optional[dict] = None
) -> tuple[Dict[str, Any], List[str]]:
    """AgRowStitch's own defaults, then the pipeline's knobs, then any custom
    options. Returns (config, dropped_keys)."""
    config = dict(defaults)
    mask = default_mask(params)
    if mask is not None:
        config["mask"] = mask
    for k in STRUCTURED_KEYS:
        if params.get(k) is not None:
            config[k] = params[k]
    if custom:
        config.update(custom)
    dropped = sorted(k for k in config if k not in AGROWSTITCH_KEYS)
    for k in dropped:
        config.pop(k)
    return config, dropped


# ── several plots in one frame ───────────────────────────────────────────────
#
# A rover camera can see more than one plot at once: on some fields one pass
# shows a plot in the top half of every frame and the neighbouring plot in
# the bottom half. Plot Marking then marks the stretch once and records each
# plot's lane: lane k of N, the frame split top/bottom or left/right. Each
# lane is stitched from its own band of the frames, and placed beside the
# GPS line (which runs through the frame centre) by where that band sits.


def lane_mask(lane: int, lanes: int, split: str, width: int, height: int) -> List[int]:
    """[left, right, top, bottom] pixels to mask so only lane `lane` (1-based,
    counted from the top or the left) of `lanes` remains."""
    if lanes <= 1:
        return [0, 0, 0, 0]
    k = max(1, min(int(lane), int(lanes)))
    size = width if split == "left_right" else height
    lo = round((k - 1) * size / lanes)
    hi = round(k * size / lanes)
    if split == "left_right":
        return [lo, size - hi, 0, 0]
    return [0, 0, lo, size - hi]


def merge_masks(a: Optional[List[int]], b: Optional[List[int]]) -> Optional[List[int]]:
    """Both masks at once: the larger crop on each side."""
    if a is None:
        return b
    if b is None:
        return a
    return [max(int(x), int(y)) for x, y in zip(a, b)]


def band_offset_px(mask: List[int], split: str, width: int, height: int) -> float:
    """How far the kept band's centre sits from the frame centre, in frame
    pixels across the track (+ = towards the frame's bottom / right)."""
    left, right, top, bottom = (int(v) for v in mask)
    if split == "left_right":
        return (left + (width - left - right) / 2.0) - width / 2.0
    return (top + (height - top - bottom) / 2.0) - height / 2.0


def band_along_px(mask: List[int], split: str, width: int, height: int) -> int:
    """Pixels along the track that one kept frame spans (the mosaic holds the
    span between the first and last frame centres plus this)."""
    left, right, top, bottom = (int(v) for v in mask)
    return (height - top - bottom) if split == "left_right" else (width - left - right)


def band_size_px(mask: List[int], split: str, width: int, height: int) -> int:
    """Pixels across the track that the kept band spans."""
    left, right, top, bottom = (int(v) for v in mask)
    return (width - left - right) if split == "left_right" else (height - top - bottom)
