"""Tests for the standalone diagnose_kermi.py script (loaded by path, not imported as a package)."""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "diagnose_kermi.py"
_spec = importlib.util.spec_from_file_location("diagnose_kermi", _SCRIPT)
diagnose = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(diagnose)

DEVICE_ID = "dev-1"


def _rejection(config_id):
    exc = {"ErrorCode": "EX_LO_DATAPOINT_005", "Data": {}}
    if config_id is not None:
        exc["Data"]["ConfigId"] = config_id
    return {"ResponseData": None, "StatusCode": 1, "ExceptionData": exc}


def _make_post(bad):
    """Fake post: rejects the first bad GUID (payload order) via ExceptionData.Data.ConfigId only."""
    calls = []

    def post(endpoint, payload):
        calls.append(payload)
        sent = [v["DatapointConfigId"] for v in payload["DatapointValues"]]
        for guid in sent:
            if guid in bad:
                return _rejection(guid.upper())
        return {"StatusCode": 0, "ResponseData": [{"DatapointConfigId": g, "Value": 1} for g in sent]}

    return post, calls


def test_find_error_guid_reads_exception_data():
    guid = diagnose._DP["hp_state"]
    raw = _rejection(guid.upper())
    assert diagnose._find_error_guid(raw) == guid


def test_drops_named_guids_until_accepted():
    guids = list(diagnose._DP.values())[:5]
    bad = {guids[1], guids[3]}
    post, calls = _make_post(bad)
    raw, dropped = diagnose._read_dropping_unknown(post, DEVICE_ID, guids)
    assert len(calls) == 3
    assert raw["StatusCode"] == 0
    assert dropped == [guids[1], guids[3]]
    assert [v["DatapointConfigId"] for v in calls[-1]["DatapointValues"]] == [guids[0], guids[2], guids[4]]


def test_stops_when_no_guid_named():
    guids = list(diagnose._DP.values())[:3]
    calls = []

    def post(endpoint, payload):
        calls.append(payload)
        return _rejection(None)

    raw, dropped = diagnose._read_dropping_unknown(post, DEVICE_ID, guids)
    assert len(calls) == 1
    assert raw["StatusCode"] == 1
    assert dropped == []


def test_all_bad_stops_when_empty():
    guids = list(diagnose._DP.values())[:4]
    post, calls = _make_post(set(guids))
    raw, dropped = diagnose._read_dropping_unknown(post, DEVICE_ID, guids)
    assert len(calls) == len(guids)
    assert all(c["DatapointValues"] for c in calls)
    assert dropped == guids


def _run_main(monkeypatch, capsys, configs=(), favorites=()):
    """main() against a fake x-center; returns the printed report."""

    def post(_opener, _base, endpoint, _payload, timeout=10):
        return {
            "Security/Login": {"isValid": True},
            "Datapoint/ReadValues": {"StatusCode": 0, "ResponseData": []},
            "Favorite/GetFavorites": {"ResponseData": list(favorites)},
            "Datapoint/GetConfigsByDeviceType": {"ResponseData": list(configs)},
        }[endpoint]

    monkeypatch.setattr(diagnose, "_post", post)
    monkeypatch.setattr(diagnose, "_get", lambda *_a: [{"DeviceId": DEVICE_ID, "DeviceType": 2, "Name": "hp"}])
    diagnose.main("host", "pw")
    return capsys.readouterr().out


def test_catalogue_lists_entries_with_null_fields(monkeypatch, capsys):
    configs = [
        {"DatapointConfigId": "guid-null", "WellKnownName": None, "DisplayName": None, "Unit": None, "Sort": None},
        {"DatapointConfigId": "guid-last", "WellKnownName": "HP_X", "DisplayName": "X", "Sort": 5},
    ]
    out = _run_main(monkeypatch, capsys, configs=configs)
    section = out.split("5. DATAPOINT CATALOGUE")[1]
    assert "guid-null" in section
    assert "guid-last" in section
    assert "Not available on this firmware" not in section


def test_favorites_list_entries_with_null_names(monkeypatch, capsys):
    favorites = [
        {
            "$type": "FavoriteDatapoint",
            "DatapointConfigId": "guid-fav",
            "DeviceId": DEVICE_ID,
            "DatapointConfig": {"WellKnownName": None, "DisplayName": None},
            "DatapointValue": {"Value": 1},
        }
    ]
    out = _run_main(monkeypatch, capsys, favorites=favorites)
    section = out.split("4. DATAPOINT DISCOVERY")[1].split("5. DATAPOINT CATALOGUE")[0]
    assert "guid-fav" in section
    assert "Not available on this firmware" not in section
