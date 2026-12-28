

def test_unaliased_platform_stays_plain_in_the_catalog():
    from gemini.rest_api.controllers.multivariate_analysis import catalog_trait_names
    sep = chr(31)
    out = catalog_trait_names([[f"VF{sep}Drone", f"VF{sep}M300"]], [["VF"]])
    assert out == [["VF"]]


def test_plain_name_of_a_mixed_trait_leaves_out_its_platform_parts():
    import pandas as pd
    from gemini.rest_api.controllers.multivariate_analysis import split_platforms
    df = pd.DataFrame({"trait_name": ["VF"] * 3, "platform": ["Drone", "Rover", None], "value": [1, 2, 3]})
    out, names = split_platforms(df, ["VF"])
    assert sorted(names) == ["VF", "VF (Drone)", "VF (Rover)"]
    assert out.loc[out["trait_name"] == "VF", "value"].tolist() == [3]
