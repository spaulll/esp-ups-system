#!/usr/bin/env python3
"""OTA idle pre-flight: refuse to OTA the ESP32 mid-incident.

Reads `/state` JSON from a file (or stdin with `-`) and validates that every
incident/countdown/wake/shutdown indicator is absent. Old v1/partial firmware
missing v2 fields falls back to a clearly logged limited check; any indicator
that *is* present and active still blocks the OTA.
"""
import json
import sys

REQUIRED_V2 = (
    "sdMains", "sdWAN", "sdManual",
    "mainsFailSinceMs", "wanFailSinceMs",
    "wanSuspect", "mainsReturnSuspect",
    "wakePhase", "sdPhase",
)
FLAG_FIELDS = ("sdMains", "sdWAN", "sdManual")
ZERO_MS_FIELDS = ("mainsFailSinceMs", "wanFailSinceMs")
FALSE_FIELDS = ("wanSuspect", "mainsReturnSuspect")
PHASE_FIELDS = ("wakePhase", "sdPhase")
# Minimum a v1 /state must carry for the limited check to mean anything. An
# empty object, an error body, or another device answering on the ESP's IP
# (DHCP change) must fail closed, not pass as "v1 detected".
UPS_MARKERS = ("mainsUp", "sdMains", "sdWAN", "sdManual", "mainsFailSinceMs")


def _is_clear_bool(value):
    return value in (False, 0)


def _check_fields(state, only_present=False):
    problems = []

    def has(key):
        return (key in state) or not only_present

    for key in FLAG_FIELDS:
        if has(key) and not _is_clear_bool(state.get(key)):
            problems.append(f"{key} is active ({state.get(key)!r})")
    for key in ZERO_MS_FIELDS:
        if has(key):
            val = state.get(key)
            if not _is_clear_bool(val) or val is False:
                # Accept literal 0 only; bool False is not a millisecond value.
                if val != 0 or isinstance(val, bool):
                    problems.append(f"{key} is nonzero ({val!r})")
    for key in FALSE_FIELDS:
        if has(key) and not _is_clear_bool(state.get(key)):
            problems.append(f"{key} is active ({state.get(key)!r})")
    for key in PHASE_FIELDS:
        if has(key):
            val = state.get(key)
            if val != 0 or isinstance(val, bool):
                problems.append(f"{key} is active ({val!r})")
    if "gpioTestOverride" in state:
        val = state.get("gpioTestOverride")
        # -1 = live sensing; any non-negative value is simulated test input.
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val != -1:
            problems.append(
                f"gpioTestOverride is active ({val!r}) — restore live sensing")
    return problems


def evaluate(state):
    """Return (ok, lines) for a parsed /state object."""
    if not isinstance(state, dict):
        return False, ["OTA pre-flight FAILED: /state is not a JSON object"]
    full_v2 = all(k in state for k in REQUIRED_V2)
    if full_v2:
        problems = _check_fields(state, only_present=False)
        if problems:
            lines = ["OTA pre-flight FAILED — ESP32 is not idle:"]
            lines.extend(f"  - {p}" for p in problems)
            return False, lines
        return True, ["pre-flight OK (v2 state idle)"]

    # Legacy / partial firmware: check every indicator we *do* have, then
    # continue only with a clear limited-preflight warning.
    problems = _check_fields(state, only_present=True)
    if problems:
        lines = ["OTA pre-flight FAILED — ESP32 is not idle:"]
        lines.extend(f"  - {p}" for p in problems)
        return False, lines
    if not isinstance(state.get("fw"), str) or not any(k in state for k in UPS_MARKERS):
        return False, ["OTA pre-flight FAILED: /state does not look like UPS firmware "
                       "(no fw / mains / flag fields)"]
    missing = [k for k in REQUIRED_V2 if k not in state]
    return True, [
        "v1 firmware detected — pre-flight limited "
        f"(v2 fields missing: {', '.join(missing)}); continuing"
    ]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: ota_preflight.py <state.json|->", file=sys.stderr)
        return 2
    path = argv[0]
    try:
        if path == "-":
            state = json.load(sys.stdin)
        else:
            with open(path) as f:
                state = json.load(f)
    except Exception as e:
        print(f"OTA pre-flight FAILED: cannot read /state JSON ({type(e).__name__})")
        return 1
    ok, lines = evaluate(state)
    for line in lines:
        print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
