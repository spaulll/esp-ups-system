"""Phase 4: adaptive live-countdown cadence.

The countdown card must be a single edited message with cadence that is fast
at the start (5s), slows through the middle, and returns to 5s in the final
2 minutes.
"""
from conftest import stub_esp
import time
import pytest


def test_interval_fast_at_start(pm):
    # elapsed 30s into a 10-min delay -> first minute, 5s cadence
    assert pm._cd_interval(30_000, 600_000) == 5


def test_interval_slows_in_middle(pm):
    # middle of a 10-min delay (5 min elapsed) -> slower than 5s
    mid = pm._cd_interval(300_000, 600_000)
    assert mid > 5
    # and it never gets absurdly slow
    assert mid <= 45


def test_interval_fast_in_final_two_minutes(pm):
    # 8m50s elapsed of a 10-min delay -> 70s remain (<2min) -> 5s
    assert pm._cd_interval(530_000, 600_000) == 5


def test_interval_monotonic_through_middle(pm):
    # cadence should grow (get slower) as we move through the middle zone
    earlier = pm._cd_interval(90_000, 600_000)
    later = pm._cd_interval(300_000, 600_000)
    assert later >= earlier


def test_status_live_edits_during_countdown(pm):
    """/status during a countdown sends once, then the reply is edited live."""
    stub_esp(pm, state={"mainsFailSinceMs": 30_000, "mainsDelayMs": 600_000,
                        "mainsUp": False, "wanUp": True})
    pm.reconcile_once()   # populate _esp32_state from stub
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()

    # /status while counting down -> sends once, registers for live edits
    assert pm.handle_command("/status", None) is None
    assert len(pm._tg_send_msg_calls) == 1
    with pm._lock:
        assert pm._status_msg_id is not None

    # next live tick -> edits the same reply, no second send
    pm._status_last_sent = 0
    pm._status_live_tick()
    assert len(pm._tg_send_msg_calls) == 1, "must not send a second /status"
    assert len(pm._tg_edit_msg_calls) == 1


def test_status_normal_single_reply_when_no_countdown(pm):
    """/status with no countdown is a normal one-shot reply."""
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "fw": "V7.0"})
    pm.reconcile_once()
    pm._tg_send_msg_calls.clear()
    reply = pm.handle_command("/status", None)
    assert reply is not None and "Mains" in reply
    assert pm._tg_send_msg_calls == [], "no live registration when mains is up"


def test_updater_sends_then_edits_single_message(pm):
    # simulate mains down so _build_countdown_card returns a card
    stub_esp(pm, state={"mainsFailSinceMs": 10_000, "mainsDelayMs": 600_000,
                        "mainsUp": False})
    pm.reconcile_once()   # populate _esp32_state from stub
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    pm._cd_msg_id = None
    pm._cd_last_sent = 0

    # first updater tick with an active countdown -> sends the card once
    pm._countdown_tick()
    sends = pm._tg_send_msg_calls
    assert len(sends) == 1, f"expected 1 send, got {len(sends)}"
    assert "Power down" in sends[0][1]

    # immediately tick again -> edits the SAME message, no second send
    pm._cd_last_sent = 0
    pm._countdown_tick()
    assert len(pm._tg_send_msg_calls) == 1, "must not send a second card"
    edits = pm._tg_edit_msg_calls
    assert len(edits) >= 1, "expected the card to be edited in place"
    assert edits[-1][1] == 42, "edit must target the sent message id"


# --- Phase 2.7/2.8: WAN countdown and live-message safety ---

def test_wan_only_countdown_in_status_and_card(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": False, "fw": "V9.0",
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 120000,
                       "wanTimeoutMs": 600000, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    status = pm.cmd_status()
    assert "Internet down for 2m 0s" in status, status
    assert "Auto-shutdown in <b>8m 0s</b>" in status, status
    assert "Power down for" not in status, status
    card = pm._build_countdown_card()
    assert card and "Internet down for 2m 0s" in card, card
    assert "Auto-shutdown in <b>8m 0s</b>" in card, card
    assert "Power down for" not in card, card
    assert pm._countdown_active() is True


def test_both_mains_and_wan_countdowns_render_both(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": False, "fw": "V9.0",
                       "mainsFailSinceMs": 60000, "mainsDelayEffectiveMs": 180000,
                       "mainsDelayMs": 300000, "wanFailSinceMs": 120000,
                       "wanTimeoutMs": 600000, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    status = pm.cmd_status()
    assert "Power down for 1m 0s" in status and "2m 0s" in status, status
    assert "Internet down for 2m 0s" in status and "8m 0s" in status, status
    card = pm._build_countdown_card()
    assert "Power down for 1m 0s" in card and "Internet down for 2m 0s" in card, card


@pytest.mark.parametrize("flag", [
    {"manualOverride": True},
    {"sdMains": True}, {"sdWAN": True}, {"sdManual": True},
])
def test_wan_countdown_suppressed_by_override_or_shutdown_flags(pm, flag):
    state = {"mainsUp": True, "wanUp": False, "fw": "V9.0",
             "mainsFailSinceMs": 0, "wanFailSinceMs": 120000,
             "wanTimeoutMs": 600000, "manualOverride": False,
             "sdMains": False, "sdWAN": False, "sdManual": False}
    state.update(flag)
    pm._esp32_state = state
    pm._pve_probe = lambda: ("up", 100, "1m")
    assert pm._countdown_active() is False
    assert pm._build_countdown_card() is None
    status = pm.cmd_status()
    assert "Internet down for" not in status, status
    assert "Auto-shutdown in" not in status, status


def test_legacy_state_missing_wan_fields_has_no_wan_timer(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": False, "fw": "V7.0",
                       "wanSuspect": True, "sdWAN": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    assert pm._countdown_active() is False
    assert pm._build_countdown_card() is None
    status = pm.cmd_status()
    assert "Internet down for" not in status and "checking" in status, status


def test_wan_timer_without_timeout_uses_default_delay(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": False, "fw": "V9.0",
                       "wanFailSinceMs": 60000, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    card = pm._build_countdown_card()
    assert card and "Internet down for 1m 0s" in card, card
    assert "9m 0s" in card, card  # default WAN timeout is 10m


def test_wan_countdown_live_status_and_card_adoption(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": False, "fw": "V9.0",
                       "wanFailSinceMs": 120000, "wanTimeoutMs": 600000,
                       "manualOverride": False, "sdMains": False,
                       "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    assert pm.handle_command("/status", None) is None
    assert len(pm._tg_send_msg_calls) == 1
    mid = pm._status_msg_id
    pm._status_last_sent = 0
    pm._status_live_tick()
    edits = [c for c in pm._tg_edit_msg_calls if c[0] == "edit" and c[1] == mid]
    assert edits and "Internet down for" in edits[-1][2], edits
    assert len(pm._tg_send_msg_calls) == 1
    # card cadence follows WAN remaining time: near end -> 5s, middle -> slow
    assert pm._cd_interval(10_000, 600_000) == 5
    assert pm._cd_interval(300_000, 600_000) > 5


def test_stale_sensor_card_frozen_with_warning(pm):
    now = time.time()
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsFailSinceMs": 120000, "mainsDelayEffectiveMs": 600000,
                       "mainsReturnSuspect": False, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._esp_state_ts = now - 300  # would extrapolate to 7m if not frozen
    pm._sensor_dead_since = now - 30
    card = pm._build_countdown_card()
    assert "Sensor unreachable" in card and "last known countdown" in card, card
    assert "Power down for 2m 0s" in card, card
    assert "7m" not in card, card
    status = pm.cmd_status()
    assert "Sensor unreachable" in status, status
    assert "Power down for 2m 0s" in status and "7m" not in status, status


def test_repeated_status_edits_single_live_message(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsFailSinceMs": 60000, "mainsDelayEffectiveMs": 300000,
                       "mainsReturnSuspect": False, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    assert pm.handle_command("/status", None) is None
    first = pm._status_msg_id
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    assert pm.handle_command("/status", None) is None
    assert pm._status_msg_id == first
    assert len(pm._tg_send_msg_calls) == 0
    edits = [c for c in pm._tg_edit_msg_calls
             if c[0] == "edit" and c[1] == first]
    assert edits and "Power down for" in edits[-1][2], pm._tg_edit_msg_calls


def test_repeated_status_edit_failure_replaces_without_orphan(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsFailSinceMs": 60000, "mainsDelayEffectiveMs": 300000,
                       "mainsReturnSuspect": False, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    assert pm.handle_command("/status", None) is None
    first = pm._status_msg_id
    pm._tg_send_msg_calls.clear()
    pm._tg_del_msg_calls.clear()
    pm.tg_edit_msg_fail = True
    assert pm.handle_command("/status", None) is None
    assert any(c == ("delete", first) for c in pm._tg_del_msg_calls), pm._tg_del_msg_calls
    assert len(pm._tg_send_msg_calls) == 1
    assert pm._status_msg_id != first

    # raising edit/del must not crash and must still deliver a fresh copy
    first = pm._status_msg_id
    pm._tg_send_msg_calls.clear()
    def boom(*a, **k):
        raise RuntimeError("tg down")
    orig_edit, orig_del = pm._tg_edit_msg, pm._tg_del_msg
    pm._tg_edit_msg = boom
    pm._tg_del_msg = boom
    orig_send = pm._tg_send_msg
    new_id = [77]
    def fake_send(text):
        pm._tg_send_msg_calls.append(("send", text))
        return new_id[0]
    pm._tg_send_msg = fake_send
    try:
        assert pm.handle_command("/status", None) is None
    finally:
        pm._tg_edit_msg = orig_edit
        pm._tg_del_msg = orig_del
        pm._tg_send_msg = orig_send
    assert len(pm._tg_send_msg_calls) == 1
    assert pm._status_msg_id == 77 and first != 77


def test_live_message_ids_persist_and_adopt_after_restart(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsFailSinceMs": 60000, "mainsDelayEffectiveMs": 300000,
                       "mainsReturnSuspect": False, "manualOverride": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    assert pm.handle_command("/status", None) is None
    status_id = pm._status_msg_id
    pm._cd_msg_id = None
    # no /status live open -> countdown card sends and persists its id
    with pm._lock:
        pm._status_msg_id = None
    pm._save_live_msgs()
    pm._countdown_tick()
    card_id = pm._cd_msg_id
    assert card_id is not None
    persisted = pm._load_json(pm.LIVE_MSG_FILE, {})
    assert persisted.get("cd_msg_id") == card_id, persisted
    # simulate restart: wipe globals, restore from disk
    with pm._lock:
        pm._cd_msg_id = None
        pm._status_msg_id = None
        pm._cd_last_sent = 0.0
        pm._status_last_sent = 0.0
    pm._load_live_msgs()
    assert pm._cd_msg_id == card_id
    # adopt persisted card id (edit, do not send a duplicate)
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    pm._countdown_tick()
    assert pm._tg_send_msg_calls == [], "restored card must be adopted, not re-sent"
    assert any(c[0] == "edit" and c[1] == card_id
               for c in pm._tg_edit_msg_calls), pm._tg_edit_msg_calls
    # clean up restored status id when countdown is over
    with pm._lock:
        pm._status_msg_id = status_id
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V9.0"}
    pm._tg_del_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    pm._countdown_tick()
    assert any(c == ("delete", card_id) for c in pm._tg_del_msg_calls), pm._tg_del_msg_calls
    pm._cd_msg_id = None
    pm._status_live_tick()
    # status cleanup edits final state (or deletes on failure), then clears id
    assert pm._status_msg_id is None
    persisted = pm._load_json(pm.LIVE_MSG_FILE, {})
    assert persisted.get("cd_msg_id") is None, persisted


def test_live_and_pending_state_files_malformed_are_safe(pm):
    for fname in (pm.LIVE_MSG_FILE, pm.PENDING_CONF_FILE):
        with open(fname, "w") as f:
            f.write("{broken")
    pm._load_live_msgs()
    pm._load_pending_conf()
    with pm._lock:
        assert pm._cd_msg_id is None and pm._status_msg_id is None
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    with open(pm.LIVE_MSG_FILE, "w") as f:
        f.write('{"cd_msg_id": "bad", "status_msg_id": true}')
    pm._load_live_msgs()
    with pm._lock:
        assert pm._cd_msg_id is None and pm._status_msg_id is None
