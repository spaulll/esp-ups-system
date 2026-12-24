"""Phase 3.1: OTA idle pre-flight classification."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ota_preflight.py"

CLEAN = {
    "fw": "V9.2", "mainsUp": True, "wanUp": True,
    "sdMains": False, "sdWAN": False, "sdManual": False,
    "mainsFailSinceMs": 0, "wanFailSinceMs": 0,
    "wanSuspect": False, "mainsReturnSuspect": False,
    "wakePhase": 0, "sdPhase": 0, "gpioTestOverride": -1,
}


def _run(tmp_path, state, raw=None):
    path = tmp_path / "state.json"
    if raw is not None:
        path.write_text(raw)
    else:
        path.write_text(json.dumps(state))
    r = subprocess.run([sys.executable, str(SCRIPT), str(path)],
                       capture_output=True, text=True, cwd=str(ROOT))
    return r.returncode, r.stdout, r.stderr


def test_clean_v2_state_passes(tmp_path):
    code, out, _ = _run(tmp_path, CLEAN)
    assert code == 0 and "pre-flight OK" in out, (code, out)
    # gpioTestOverride is optional additive telemetry
    state = {k: v for k, v in CLEAN.items() if k != "gpioTestOverride"}
    code, out, _ = _run(tmp_path, state)
    assert code == 0 and "pre-flight OK" in out, (code, out)


@pytest.mark.parametrize("field,value", [
    ("sdMains", True), ("sdWAN", True), ("sdManual", True),
    ("mainsFailSinceMs", 3000), ("wanFailSinceMs", 1000),
    ("wanSuspect", True), ("mainsReturnSuspect", True),
    ("wakePhase", 1), ("wakePhase", 2), ("wakePhase", 3),
    ("sdPhase", 1), ("sdPhase", 2),
    ("gpioTestOverride", 0), ("gpioTestOverride", 1),
])
def test_each_incident_indicator_blocks_ota(tmp_path, field, value):
    state = dict(CLEAN)
    state[field] = value
    code, out, _ = _run(tmp_path, state)
    assert code == 1, (field, out)
    assert "FAILED" in out and field in out, out
    assert "pre-flight OK" not in out, out


@pytest.mark.parametrize("field,value", [
    ("sdMains", True), ("sdManual", True), ("mainsFailSinceMs", 1000),
    ("wanFailSinceMs", 500), ("wakePhase", 1), ("gpioTestOverride", 0),
])
def test_legacy_partial_state_still_refuses_present_active_fields(tmp_path, field, value):
    state = {field: value, "fw": "V7.0"}
    code, out, _ = _run(tmp_path, state)
    assert code == 1 and "FAILED" in out and field in out, out


def test_legacy_missing_v2_fields_is_clear_limited_warning(tmp_path):
    for legacy in ({"fw": "V7.0", "mainsUp": True, "wanUp": True},
                   {"fw": "V9.0", "sdMains": False, "mainsFailSinceMs": 0}):
        code, out, _ = _run(tmp_path, legacy)
        assert code == 0, out
        assert "v1 firmware detected" in out and "pre-flight limited" in out, out
        assert "v2 fields missing" in out, out


def test_malformed_state_json_fails_closed(tmp_path):
    code, out, _ = _run(tmp_path, None, raw="{not json")
    assert code == 1 and "FAILED" in out and "JSON" in out, out
    code, out, _ = _run(tmp_path, [])
    assert code == 1 and "FAILED" in out, out


def test_ota_script_uses_preflight_helper():
    text = (ROOT / "deploy" / "ota-esp32.sh").read_text()
    assert "scripts/ota_preflight.py" in text
    assert "assert not (d[" not in text


def test_non_ups_json_fails_closed(tmp_path):
    for bogus in ({}, {"error": "busy"}, {"fw": "V1"}, {"mainsUp": True}):
        code, out, _ = _run(tmp_path, bogus)
        assert code == 1 and "does not look like UPS firmware" in out, (bogus, out)
