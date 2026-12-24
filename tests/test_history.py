"""Persisted last-10 outage log, readable via /history."""


def test_history_empty(pm):
    assert "No outages" in pm.handle_command("/history", None)


def test_history_full_cycle_single_entry(pm, wait_for):
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    assert wait_for(lambda: any("Utility Power Lost" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    pm.process_event("shutdown_mains_start", 2, {"event": "shutdown_mains_start"})
    assert wait_for(lambda: any("Shutting Down" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    pm.process_event("mains_restored", 3,
                     {"event": "mains_restored", "data": "downtimeMs=125000"})
    assert wait_for(lambda: any("Power Restored" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    # down + shutdown folded into ONE entry, closed by the restore
    assert len(pm._load_history()) == 1
    reply = pm.handle_command("/history", None)
    assert "power" in reply and "shutdown" in reply, reply
    assert "2m 5s" in reply, reply
    assert "ongoing" not in reply, reply


def test_history_manual_shutdown_without_prior_down(pm, wait_for):
    pm.process_event("shutdown_manual_start", 1, {"event": "shutdown_manual_start"})
    assert wait_for(lambda: any("Manual" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    reply = pm.handle_command("/history", None)
    assert "manual" in reply and "shutdown" in reply, reply
    assert "ongoing" in reply, reply


def test_online_consume_closes_history(pm, wait_for):
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    assert wait_for(lambda: any("Utility Power Lost" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    import time as _t
    pm._last_mains_down_at = _t.time() - 100
    pm._save_outage()
    assert "Power was out" in pm._consume_outage_line()
    reply = pm.handle_command("/history", None)
    assert "ongoing" not in reply, reply
    assert "1m" in reply, reply


def test_history_caps_at_ten(pm):
    for i in range(12):
        pm._history_open("mains", shutdown=bool(i % 2))
        pm._history_close(60 + i)
    assert len(pm._load_history()) == 10
    assert "Outage History" in pm.handle_command("/history", None)


def test_history_in_menu_and_help(pm):
    assert any(c["command"] == "history" for c in pm.TG_COMMANDS)
    assert "/history" in pm.handle_command("/bogus", None)


def test_mains_restored_clears_stale_outage_memory(pm, wait_for):
    """A recovered mains outage must not linger in memory: an unrelated manual
    /off + /on days later must NOT report a fake long downtime (P5)."""
    import time as _t
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    pm.process_event("mains_restored", 2,
                     {"event": "mains_restored", "data": "downtimeMs=30000"})
    with pm._lock:
        assert pm._last_mains_down_at is None
        assert pm._last_mains_downtime_sec is None
    # later manual /off -> /on (online_confirmed verifies via PVE)
    pm.process_event("shutdown_manual_start", 3, {"event": "shutdown_manual_start"})
    pm._pve_probe = lambda: ("up", 3600, "1h")
    pm.process_event("online_confirmed", 4, {"event": "online_confirmed"})
    assert wait_for(lambda: any("Confirmed Online" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    text = " ".join(d[1] for d in pm.delivered if d[0] == "tg")
    assert "Power was out for" not in text, f"stale outage leaked into online msg: {text}"
    hist = pm._load_history()
    assert hist[-1]["end"] is not None, "manual entry must close on online confirmation"
    assert hist[-1]["downtime_sec"] is not None and hist[-1]["downtime_sec"] < 60, hist


def test_wan_history_entry_closes_on_online_confirmed(pm, wait_for):
    """WAN-only outage history must not show 'ongoing' forever (P12)."""
    pm._wan_probe_ip = lambda timeout=5: False
    pm._wan_probe_web = lambda timeout=5: False
    pm._esp_command = lambda d: True
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    assert pm._wan_pending is not None and pm._wan_confirmed is False
    pm.process_event("wan_down", 2, {"event": "wan_down", "data": "src=pi"})
    assert wait_for(lambda: any("Internet Down" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    assert pm._load_history()[-1]["end"] is None
    pm._pve_probe = lambda: ("up", 3600, "1h")
    pm.process_event("online_confirmed", 3, {"event": "online_confirmed"})
    assert wait_for(lambda: any("Confirmed Online" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    hist = pm._load_history()
    assert hist[-1]["cause"] == "wan" and hist[-1]["end"] is not None, hist


def test_new_mains_outage_after_open_wan_entry_starts_fresh(pm, wait_for):
    """An open WAN entry must not swallow a later mains outage's start time."""
    pm._wan_probe_ip = lambda timeout=5: False
    pm._wan_probe_web = lambda timeout=5: False
    pm._esp_command = lambda d: True
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    pm.process_event("wan_down", 2, {"event": "wan_down", "data": "src=pi"})
    assert wait_for(lambda: any("Internet Down" in d[1]
                                for d in pm.delivered if d[0] == "tg")), pm.delivered
    pm.process_event("mains_down", 5, {"event": "mains_down", "data": "mins=5"})
    hist = pm._load_history()
    assert len(hist) == 2, f"expected wan entry + fresh mains entry: {hist}"
    assert hist[-1]["cause"] == "mains", hist
    assert hist[0]["end"] is None, "WAN is still down: its entry stays open"
    assert hist[-1]["start"] >= hist[0]["start"], hist


def test_power_cut_that_also_drops_wan_keeps_one_entry_per_cause(pm, wait_for):
    """mains_down -> wan_down -> shutdown_mains_start must not turn into
    'power 0s, internet 0s, power ongoing'."""
    pm._wan_probe_ip = lambda timeout=5: False
    pm._wan_probe_web = lambda timeout=5: False
    pm._esp_command = lambda d: True
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    first_start = pm._load_history()[0]["start"]
    pm.process_event("wan_suspect", 2, {"event": "wan_suspect"})
    pm.process_event("wan_down", 3, {"event": "wan_down", "data": "src=pi"})
    pm.process_event("shutdown_mains_start", 4, {"event": "shutdown_mains_start"})
    hist = pm._load_history()
    assert [h["cause"] for h in hist] == ["mains", "wan"], hist
    assert all(h["end"] is None for h in hist), hist
    assert hist[0]["start"] == first_start and hist[0]["shutdown"], hist
    pm.process_event("wan_restored", 5, {"event": "wan_restored", "data": "downtimeMs=300000"})
    hist = pm._load_history()
    assert hist[1]["end"] is not None and hist[1]["downtime_sec"] == 300, hist
    assert hist[0]["end"] is None, "power is still out"


def test_history_multiday_end_timestamp_includes_date(pm):
    import time as _t
    start = _t.mktime((2026, 3, 1, 23, 50, 0, 0, 0, -1))
    end = _t.mktime((2026, 3, 2, 0, 10, 0, 0, 0, -1))
    same_start = _t.mktime((2026, 3, 3, 11, 0, 0, 0, 0, -1))
    same_end = _t.mktime((2026, 3, 3, 11, 30, 0, 0, 0, -1))
    pm._save_history([
        {"start": start, "end": end, "downtime_sec": 1200,
         "cause": "mains", "shutdown": False},
        {"start": same_start, "end": same_end, "downtime_sec": 1800,
         "cause": "wan", "shutdown": False},
    ])
    reply = pm.handle_command("/history", None)
    assert "03-01 23:50 → 03-02 00:10 (20m 0s)" in reply, reply
    # same-day end stays compact (no redundant date)
    assert "03-03 11:00 → 11:30 (30m 0s)" in reply, reply


def test_history_malformed_timestamps_do_not_crash(pm):
    pm._save_history([
        {"start": "bogus", "end": 123, "downtime_sec": None, "cause": "mains"},
        {"start": None, "end": None, "cause": "wan"},
        {"start": 0, "end": "bad", "downtime_sec": 10, "cause": "manual"},
        {"start": 123, "end": 0, "downtime_sec": 10, "cause": "mains"},
    ])
    reply = pm.handle_command("/history", None)
    assert "Outage History" in reply, reply
    assert "→" in reply, reply


def test_short_wan_flap_does_not_discard_open_mains_history(pm):
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    pm.process_event("wan_restored", 2,
                     {"event": "wan_restored", "data": "downtimeMs=14000"})
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "mains", hist
    assert hist[0]["end"] is None, hist


def test_wan_restored_does_not_close_open_mains_history(pm):
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    pm.process_event("wan_restored", 2,
                     {"event": "wan_restored", "data": "downtimeMs=125000"})
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "mains", hist
    assert hist[0]["end"] is None, hist


def test_short_wan_flap_still_discards_open_wan_history(pm):
    pm._history_open("wan", shutdown=True)
    pm.process_event("wan_restored", 2,
                     {"event": "wan_restored", "data": "downtimeMs=14000"})
    assert pm._load_history() == []


def test_wan_restored_closes_open_wan_history(pm):
    pm._history_open("wan", shutdown=True)
    pm.process_event("wan_restored", 2,
                     {"event": "wan_restored", "data": "downtimeMs=125000"})
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan", hist
    assert hist[0]["end"] is not None and hist[0]["downtime_sec"] == 125, hist


def test_mains_restore_does_not_close_open_wan_history(pm):
    pm._history_open("wan", shutdown=True)
    pm.process_event("mains_restored", 2,
                     {"event": "mains_restored", "data": "downtimeMs=30000"})
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan", hist
    assert hist[0]["end"] is None, hist


def test_online_consume_uses_mains_timing_only_for_open_mains_entry(pm):
    import time as _t
    now = _t.time()
    pm._save_history([{
        "start": now - 300, "end": None, "cause": "wan",
        "shutdown": False, "downtime_sec": None,
    }])
    pm._last_mains_down_at = now - 50
    pm._save_outage()
    line = pm._consume_outage_line()
    assert "Power was out for" in line and "50s" in line, line
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "wan", hist
    assert hist[0]["end"] is not None, hist
    assert 290 <= hist[0]["downtime_sec"] <= 310, hist


def test_online_consume_fallback_does_not_apply_mains_span_to_open_manual(pm):
    import time as _t
    now = _t.time()
    pm._save_history([{
        "start": now - 30, "end": None, "cause": "manual",
        "shutdown": True, "downtime_sec": None,
    }])
    pm._last_mains_downtime_sec = 500
    pm._save_outage()
    line = pm._consume_outage_line()
    assert "8m 20s" in line, line
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["cause"] == "manual", hist
    assert hist[0]["end"] is not None, hist
    assert 25 <= hist[0]["downtime_sec"] <= 35, hist
