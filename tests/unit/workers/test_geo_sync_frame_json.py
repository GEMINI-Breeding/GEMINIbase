"""Positions from per-frame JSON sidecars (a phone rig's meta_json/)."""

import json

from gemini.workers.geo import sync

RIG = {"attitude": {"pitch": "-0.5", "roll": "-3.5", "yaw": "-0.7"},
       "gps": {"altitude": "19.12", "latitude": "38.53698338", "longitude": "-121.77664181",
               "timestamp": "2024-08-15 18:22:24 +0000"},
       "info": {"epochTime": "1723746145.9634728"}}


def test_phone_rig_json_gives_position_and_time():
    rec = sync.frame_json_record(json.dumps(RIG).encode())
    assert abs(rec["lat"] - 38.53698338) < 1e-9 and abs(rec["lon"] + 121.77664181) < 1e-9
    assert rec["alt"] == 19.12 and abs(rec["timestamp"] - 1723746145.963) < 1e-3
    assert rec["time_zone_known"] is True


def test_fix_time_is_used_without_epoch_and_flat_files_read():
    d = {"gps": dict(RIG["gps"])}
    assert sync.frame_json_record(json.dumps(d).encode())["timestamp"] == 1723746144.0
    flat = {"lat": 38.5, "lon": -121.7, "time": 1723746145000}
    rec = sync.frame_json_record(json.dumps(flat).encode())
    assert rec["lat"] == 38.5 and rec["timestamp"] == 1723746145.0 and rec["alt"] is None


def test_no_position_is_none():
    assert sync.frame_json_record(b'{"gps": {"latitude": "0", "longitude": "0"}}') is None
    assert sync.frame_json_record(b'{"info": {}}') is None
    assert sync.frame_json_record(b"not json") is None


def test_sidecar_index_matches_stems():
    idx = sync.frame_json_index(["Raw/a/Metadata/meta_json/240815_IMG_00001.json",
                                 "Raw/a/Metadata/meta_json/collection.json", "Raw/a/Images/240815_IMG_00001.jpg"])
    assert idx == {"240815_IMG_00001": "Raw/a/Metadata/meta_json/240815_IMG_00001.json"}
