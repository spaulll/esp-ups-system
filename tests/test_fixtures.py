"""Self-checks for the shared test harness (Phase 0.2)."""
import os
import time


def test_state_files_are_isolated_in_temp_dir(pm, tmp_path):
    assert pm.STATE_DIR.startswith(str(tmp_path))
    for attr in ("SEQ_FILE", "TG_OFFSET", "MISSED_FILE", "COUNTERS_FILE",
                 "OUTAGE_FILE", "HISTORY_FILE", "MAINS_STABLE_FILE",
                 "LOG_FILE"):
        path = getattr(pm, attr)
        assert os.path.dirname(path) == pm.STATE_DIR, (attr, path)
        assert not path.startswith("/var/"), path
    pm._save_seq()
    assert os.path.exists(pm.SEQ_FILE), "state write must land in the temp dir"


def test_telegram_stubs_capture_and_can_fail(pm):
    assert pm._tg_send_msg("<b>one</b>") == 42
    assert pm._tg_send_msg("two") == 43
    assert pm._tg_send_msg_calls == [
        ("send", "<b>one</b>"), ("send", "two"),
    ]
    assert pm._tg_edit_msg(42, "<b>edited</b>") is True
    assert pm._tg_edit_msg_calls == [("edit", 42, "<b>edited</b>")]
    assert pm._tg_del_msg(42) is True
    assert pm._tg_del_msg_calls == [("delete", 42)]

    pm.tg_send_msg_fail = True
    assert pm._tg_send_msg("fails") is None
    pm.tg_edit_msg_fail = True
    assert pm._tg_edit_msg(42, "nope") is False
    pm.tg_del_msg_fail = True
    assert pm._tg_del_msg(43) is False


def test_clock_fixture_controls_module_time(pm, clock):
    assert pm.time is clock
    start = clock.now
    assert pm.time.time() == start
    clock.advance(120)
    assert pm.time.time() == start + 120
    assert pm._today() == time.strftime(
        "%Y-%m-%d", time.localtime(start + 120))


def test_default_network_stubs_never_hit_hardware(pm):
    assert pm._esp_state() is None
    assert pm._esp_events(0) == []
    assert pm._esp_command({"cmd": "wake"}) is False
    assert pm._pve_probe()[0] == "unknown"
    assert pm._wan_probe_ip() is False
    assert pm._wan_probe_web() is False
