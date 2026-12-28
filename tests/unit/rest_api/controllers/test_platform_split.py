"""A trait measured from rover and drone is kept apart, not pooled."""
import pandas as pd

from gemini.rest_api.controllers.multivariate_analysis import (
    MultivariateRequest,
    platform_of,
    split_platforms,
)


def test_platform_from_record_info_or_the_flight_in_the_dataset_name():
    assert platform_of({"platform": "Amiga"}, None) == "Rover"
    assert platform_of({}, "EXTRACT_TRAITS · GEMINI · 2025/Davis/Legumes · 2025-08-08 Drone/RGB · ab12cd34") == "Drone"
    assert platform_of({"sheet": "x"}, "Hand counts 2025") is None


def test_mixed_platforms_split_and_single_platform_traits_stay():
    df = pd.DataFrame([
        {"trait_name": "Vegetation_Fraction", "platform": "Rover", "trait_value": 0.4},
        {"trait_name": "Vegetation_Fraction", "platform": "Drone", "trait_value": 0.5},
        {"trait_name": "height", "platform": "Drone", "trait_value": 1.0},
        {"trait_name": "yield", "platform": None, "trait_value": 3.0},
    ])
    out, names = split_platforms(df, ["Vegetation_Fraction", "height", "yield"])
    assert names == ["Vegetation_Fraction (Drone)", "Vegetation_Fraction (Rover)", "height", "yield"]
    assert set(out["trait_name"]) == set(names)


def test_requests_can_pool_and_the_trait_list_can_be_replaced():
    req = MultivariateRequest(trait_names=["a"])
    assert req.split_platforms is False
    req.trait_names = ["a (Rover)", "a (Drone)"]
    assert req.trait_names == ["a (Rover)", "a (Drone)"]


def test_catalog_lists_a_mixed_trait_once_per_platform():
    from gemini.rest_api.controllers.multivariate_analysis import catalog_trait_names

    sep = chr(31)
    rows = [
        [f"Vegetation_Fraction{sep}Drone", f"Height{sep}DJI"],
        [f"Vegetation_Fraction{sep}Amiga", f"yield{sep}"],
    ]
    out = catalog_trait_names(rows, [["Height", "Vegetation_Fraction"], ["Vegetation_Fraction", "yield"]])
    assert out[0] == ["Height", "Vegetation_Fraction (Drone)"]
    assert out[1] == ["Vegetation_Fraction (Rover)", "yield"]


def test_a_platform_part_is_read_from_its_name():
    from gemini.rest_api.controllers.multivariate_analysis import split_trait_platform

    assert split_trait_platform("Vegetation_Fraction (Rover)") == ("Vegetation_Fraction", "Rover")
    assert split_trait_platform("pod count (drone 10 m, retrained)") is None
