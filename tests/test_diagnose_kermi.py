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
