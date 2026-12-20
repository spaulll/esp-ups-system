"""WAN double-check handshake: ESP suspect -> Pi probes -> confirm/clear.

Locked rules under test:
  - suspect alone never alerts (early alert fires on CONFIRM only)
  - both Pi probes fail -> wan_confirm command, pending state, NO alert /
    history / permanent latch until the ESP confirms (wan_down event or
    /state confirmed field)
  - any probe succeeds -> wan_clear command, log only (no alert, no history)
  - recovery before confirm (wan_cleared) produces no false alert/history/
    latch; the next real outage still alerts
  - ESP-confirmed wan_down without a seen suspect (Pi was deaf) still alerts
  - duplicate wan_down after a confirm is dropped (no double alert)
  - re-suspect after a confirm quietly re-arms the ESP (no second alert)
  - pending expires on wan_cleared / wan_restored / esp_booted /
    online_confirmed / next suspect / TTL
"""
import time

import pytest

from conftest import stub_esp


def _stub_probes(pm, ip_ok, web_ok):
    pm._wan_probe_ip = lambda timeout=5: ip_ok
    pm._wan_probe_web = lambda timeout=5: web_ok


def _stub_esp_cmd(pm):
    sent = []
    pm._esp_command = lambda d: (sent.append(d) or True)
    return sent


def _wait_tg(pm, wait_for, needle, timeout=3.0):
    """Wait until a TG delivery containing needle lands (not just queued)."""
    assert wait_for(
        lambda: any(d[0] == "tg" and needle in d[1] for d in pm.delivered),
        timeout=timeout), pm.delivered
    return next(d[1] for d in pm.delivered if d[0] == "tg" and needle in d[1])


def _confirm_wan(pm, wait_for, seq=2, data="src=pi"):
    pm.process_event("wan_down", seq, {"event": "wan_down", "data": data})
    return _wait_tg(pm, wait_for, "Internet Down")


def test_suspect_has_no_taxonomy_entry(pm):
    """Suspect must be unrenderable: no taxonomy entry means no code path
    can turn a bare suspect into a user-visible alert by accident."""
    assert "wan_suspect" not in pm.EVENT_TAXONOMY
    assert "wan_cleared" not in pm.EVENT_TAXONOMY


def test_suspect_both_fail_sends_confirm_without_premature_alert(pm, wait_for):
    _stub_probes(pm, False, False)
    sent = _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert sent == [{"cmd": "wan_confirm"}], sent
    time.sleep(0.3)
    assert pm.delivered == [], f"must not alert before ESP confirms: {pm.delivered}"
    assert pm._wan_confirmed is False
    assert pm._wan_pending is not None and pm._wan_pending["seq"] == 1
    assert pm._load_history() == [], "no history before ESP confirms"
    with pm._notify_lock:
        assert pm._info_pending is None
    # ESP confirms via wan_down ledger event -> one alert + open history
    msg = _confirm_wan(pm, wait_for, seq=2)
    assert "Confirmed" in msg, msg
    assert "~10 minutes" in msg, msg
    assert pm._wan_confirmed is True
    assert pm._wan_pending is None
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan" and hist[0]["end"] is None, hist


def test_suspect_both_fail_adopts_state_confirmed_field(pm, wait_for):
    """ESP confirmation can be observed via /state's explicit confirmed field
    even before/without the wan_down event being reconciled."""
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert pm._wan_pending is not None and pm._wan_confirmed is False
    stub_esp(pm, state={"seq": 1, "wanDownNotified": True,
                        "wanFailSinceMs": 1000, "wanTimeoutMs": 600000},
             events=[])
    pm.reconcile_once()
    msg = _wait_tg(pm, wait_for, "Internet Down")
    assert "Confirmed" in msg, msg
    assert pm._wan_confirmed is True
    assert pm._wan_pending is None
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan", hist


def test_pending_adopts_legacy_state_wan_fail_since_ms(pm, wait_for):
    """Older firmware lacks wanDownNotified; wanFailSinceMs > 0 means the
    confirmed countdown is live."""
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    stub_esp(pm, state={"seq": 1, "wanFailSinceMs": 1000,
                        "wanTimeoutMs": 600000}, events=[])
    pm.reconcile_once()
    _wait_tg(pm, wait_for, "Internet Down")
    assert pm._wan_confirmed is True
    assert len(pm._load_history()) == 1


def test_recovery_before_confirm_produces_no_false_alert_history_latch(pm, wait_for):
    _stub_probes(pm, False, False)
    sent = _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert sent == [{"cmd": "wan_confirm"}]
    assert pm._wan_pending is not None and pm._wan_confirmed is False
    # ESP recovered and answered the late confirm with wan_cleared(recovered)
    pm.process_event("wan_cleared", 2,
                     {"event": "wan_cleared", "data": "src=recovered"})
    time.sleep(0.3)
    assert pm.delivered == [], f"false alert on recovery race: {pm.delivered}"
    assert pm._load_history() == []
    assert pm._wan_confirmed is False
    assert pm._wan_pending is None
    # next real outage must alert normally
    sent.clear()
    pm.process_event("wan_suspect", 3, {"event": "wan_suspect"})
    assert sent == [{"cmd": "wan_confirm"}], sent
    _confirm_wan(pm, wait_for, seq=4)
    assert pm._wan_confirmed is True


def test_suspect_any_probe_ok_clears_silently(pm):
    for ip_ok, web_ok in ((True, False), (False, True), (True, True)):
        pm._wan_confirmed = False
        pm._wan_pending = None
        pm.delivered.clear()
        with pm._notify_lock:
            pm._notify_queue.clear()
            pm._info_pending = None
        try:
            open(pm.HISTORY_FILE, "w").write("[]")
        except OSError:
            pass
        _stub_probes(pm, ip_ok, web_ok)
        sent = _stub_esp_cmd(pm)
        pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
        assert sent == [{"cmd": "wan_clear"}], (ip_ok, web_ok, sent)
        time.sleep(0.3)
        assert pm.delivered == [], (ip_ok, web_ok, pm.delivered)
        with pm._notify_lock:
            assert pm._info_pending is None
        assert pm._load_history() == [], "false alarm must leave no history"
        assert pm._wan_confirmed is False
        assert pm._wan_pending is None


def test_wan_down_without_suspect_still_alerts(pm, wait_for):
    """ESP auto-confirmed while this Pi was deaf: adopt + alert (late > never)."""
    sent = _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_down", 5, {"event": "wan_down", "data": "src=auto"})
    assert sent == [], "nothing to command — ESP already latched"
    _wait_tg(pm, wait_for, "Internet Down")
    assert pm._wan_confirmed is True
    assert pm._wan_pending is None
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan", hist


def test_duplicate_wan_down_dropped(pm, wait_for):
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=2)
    pm.process_event("wan_down", 3, {"event": "wan_down", "data": "src=pi"})
    time.sleep(0.3)
    n = sum(1 for d in pm.delivered if d[0] == "tg" and "Internet Down" in d[1])
    assert n == 1, f"duplicate wan_down re-alerted: {pm.delivered}"


def test_resuspect_after_confirm_rearms_quietly(pm, wait_for):
    """ESP reboot loses its latch and re-suspects: re-confirm, no 2nd alert."""
    _stub_probes(pm, False, False)
    sent = _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=2)
    n = len(pm.delivered)
    sent.clear()
    pm.process_event("wan_suspect", 9, {"event": "wan_suspect"})
    assert sent == [{"cmd": "wan_confirm"}], sent
    assert pm._wan_pending is None
    time.sleep(0.3)
    assert len(pm.delivered) == n, "re-suspect must not re-notify"


def test_wan_cleared_resets_silently(pm):
    pm._wan_confirmed = True
    pm._wan_pending = {"at": time.time(), "seq": 1}
    pm.process_event("wan_cleared", 3, {"event": "wan_cleared", "data": "src=self"})
    time.sleep(0.2)
    assert pm.delivered == []
    assert pm._wan_confirmed is False
    assert pm._wan_pending is None


@pytest.mark.parametrize("evt,payload", [
    ("wan_restored", {"event": "wan_restored", "data": "downtimeMs=125000"}),
    ("esp_booted", {"event": "esp_booted", "data": "poweron"}),
    ("online_confirmed", {"event": "online_confirmed"}),
])
def test_pending_cleared_by_recovery_boot_or_wake(pm, evt, payload, monkeypatch):
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert pm._wan_pending is not None
    monkeypatch.setattr(pm, "pve_verify", lambda **kw: None)  # only schedules verify
    pm.process_event(evt, 2, payload)
    assert pm._wan_pending is None
    assert pm._wan_confirmed is False
    assert not any(d[0] == "tg" and "Internet Down" in d[1]
                   for d in pm.delivered), pm.delivered


def test_next_suspect_supersedes_pending(pm):
    _stub_probes(pm, False, False)
    sent = _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    first = dict(pm._wan_pending)
    pm.process_event("wan_suspect", 2, {"event": "wan_suspect"})
    assert pm._wan_pending is not None and pm._wan_pending["seq"] == 2
    assert pm._wan_pending["at"] >= first["at"]
    assert sent == [{"cmd": "wan_confirm"}, {"cmd": "wan_confirm"}], sent
    assert pm._wan_confirmed is False
    assert pm.delivered == []


def test_pending_expires_after_ttl(pm):
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert pm._wan_pending is not None
    pm._wan_pending["at"] = time.time() - pm.WAN_CONFIRM_PENDING_TTL - 1
    pm._maybe_adopt_wan_confirmed_from_state({"seq": 1})
    assert pm._wan_pending is None
    assert pm._wan_confirmed is False
    assert pm._load_history() == []
    assert pm.delivered == []


def test_wan_down_taxonomy_is_critical(pm):
    klass, fmt = pm.EVENT_TAXONOMY["wan_down"]
    assert klass == "critical", f"confirmed WAN-down must be immediate, got {klass}"
    pm._esp32_state = {"wanTimeoutMs": 600000}
    msg = fmt({})
    assert "Internet Down" in msg and "shut down" in msg, msg


def test_confirm_uses_live_wantimeout(pm):
    pm._esp32_state = {"wanTimeoutMs": 5 * 60000}
    _, fmt = pm.EVENT_TAXONOMY["wan_down"]
    assert "~5 minutes" in fmt({}), fmt({})
    pm._esp32_state = {}
    assert "minutes" in fmt({}), fmt({})


def test_online_confirmed_clears_wan_confirm_flag(pm, wait_for):
    """After a wake completes, the next real WAN outage must alert again
    (regression: the latch used to live forever after a WAN shutdown+wake,
    silencing every later internet outage)."""
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=2)
    assert pm._wan_confirmed is True
    # wake completes -> ESP emits online_confirmed
    pm._pve_probe = lambda: ("up", 3600, "1h")
    pm.process_event("online_confirmed", 3, {"event": "online_confirmed"})
    assert pm._wan_confirmed is False, "next outage must not be treated as already-confirmed"
    assert pm._wan_pending is None
    before = sum(1 for d in pm.delivered if d[0] == "tg" and "Internet Down" in d[1])
    pm.process_event("wan_suspect", 4, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=5)
    assert wait_for(
        lambda: sum(1 for d in pm.delivered
                    if d[0] == "tg" and "Internet Down" in d[1]) > before,
        timeout=3.0), pm.delivered


def test_esp_booted_clears_wan_confirm_flag(pm):
    """An ESP reboot mid-outage resets the outage memory: a fresh suspect
    after boot is a fresh (alertable) situation."""
    pm._wan_confirmed = True
    pm._wan_pending = {"at": time.time(), "seq": 1}
    pm.process_event("esp_booted", 4, {"event": "esp_booted", "data": "poweron"})
    assert pm._wan_confirmed is False
    assert pm._wan_pending is None


def test_wan_restored_clears_confirm_flag(pm, wait_for):
    """After a restore the next suspect is a new outage: full alert again."""
    _stub_probes(pm, False, False)
    _stub_esp_cmd(pm)
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=2)
    pm.process_event("wan_restored", 3,
                     {"event": "wan_restored", "data": "downtimeMs=125000"})
    assert pm._wan_confirmed is False
    assert pm._wan_pending is None
    before = sum(1 for d in pm.delivered if d[0] == "tg" and "Internet Down" in d[1])
    pm.process_event("wan_suspect", 4, {"event": "wan_suspect"})
    _confirm_wan(pm, wait_for, seq=5)
    assert wait_for(
        lambda: sum(1 for d in pm.delivered
                    if d[0] == "tg" and "Internet Down" in d[1]) > before,
        timeout=3.0), pm.delivered
