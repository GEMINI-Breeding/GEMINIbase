"""Heritability with the field design's blocks, and the REML boundary refit."""

import numpy as np
import pandas as pd

from gemini.rest_api.controllers.multivariate_analysis import _h2_panel


def _field(block_shift: float, seed: int = 1, n_g: int = 30, n_b: int = 3) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    g = rng.normal(0, 1.0, n_g)
    rows = []
    for b in range(n_b):
        for i in range(n_g):
            rows.append({"accession_name": f"G{i}", "_block": str(b + 1),
                         "y": 10 + g[i] + block_shift * b + rng.normal(0, 1.0)})
    return pd.DataFrame(rows)


def test_blocks_are_fitted_and_lift_h2_when_blocks_differ():
    df = _field(block_shift=3.0)
    one_way = _h2_panel("y", "env", df.drop(columns=["_block"]))
    blocked = _h2_panel("y", "env", df)
    assert one_way.design_terms == []
    assert blocked.design_terms == ["block"]
    assert blocked.var_e < one_way.var_e * 0.5
    assert blocked.h2 > one_way.h2 + 0.2


def test_blocks_change_little_when_blocks_do_not_differ():
    df = _field(block_shift=0.0, seed=3)
    one_way = _h2_panel("y", "env", df.drop(columns=["_block"]))
    blocked = _h2_panel("y", "env", df)
    assert abs(blocked.h2 - one_way.h2) < 0.08


def test_blups_stay_on_the_trait_scale():
    df = _field(block_shift=3.0)
    p = _h2_panel("y", "env", df)
    means = df.groupby("accession_name")["y"].mean()
    blups = {b.accession_name: b.blup for b in p.blups}
    # BLUPs shrink genotype means toward the average block's mean, in the trait's units.
    assert abs(p.grand_mean - df["y"].mean()) < 0.5
    assert np.corrcoef([blups[a] for a in means.index], means.values)[0, 1] > 0.95


def test_a_small_valued_trait_gives_the_same_h2_as_its_scaled_copy():
    df = _field(block_shift=0.0, seed=5).drop(columns=["_block"])
    small = df.assign(y=df["y"] / 1000.0)
    a, b = _h2_panel("y", "env", df), _h2_panel("y", "env", small)
    assert abs(a.h2 - b.h2) < 1e-3
    assert abs(a.var_g / 1e6 - b.var_g) < 1e-6
