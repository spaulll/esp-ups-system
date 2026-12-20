"""Phase 2.10: state-file robustness and restart-safe seeding."""
import time

import pytest

from conftest import stub_esp


BAD_SHAPES = ["", "{not json", "[]", "null", '"oops"', "123"]


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def test_all_state_loaders_survive_corrupt_and_wrong_shape_files(pm):
    state_paths = [
        pm.SEQ_FILE, pm.TG_OFFSET, pm.MISSED_FILE, pm.COUNTERS_FILE,
        pm.OUTAGE_FILE, pm.HISTORY_FILE, pm.MAINS_STABLE_FILE,
        pm.PENDING_CONF_FILE, pm.LIVE_MSG_FILE,
    ]
    for payload in BAD_SHAPES:
        for path in state_paths:
            _write(path, payload)
        pm._load_seq()
        pm._load_tg_offset()
        pm._load_missed()
        pm._load_counters()
        pm._load_outage()
        pm._load_history()
        pm._load_mains_stable()
        pm._load_pending_conf()
        pm._load_live_msgs()
        # safe defaults, no exception
        assert pm._last_seq == 0 and pm._seq_loaded is False
        assert pm._load_tg_offset() == 0
        assert pm._load_missed() == {"missed": []}
        assert pm._load_history() == []
        assert pm._load_outage() is None
        assert pm._daily_counters["mains_down"] == 0
        with pm._pending_conf_lock:
            assert pm._pending_conf == {}
        with pm._lock:
            assert pm._cd_msg_id is None and pm._status_msg_id is None


def test_seq_loader_tracks_valid_load_and_rejects_bad_values(pm):
    _write(pm.SEQ_FILE, '{"seq": 7}')
    pm._load_seq()
    assert pm._last_seq == 7 and pm._seq_loaded is True

    _write(pm.SEQ_FILE, '{"seq": "9"}')
    pm._load_seq()
    assert pm._last_seq == 9 and pm._seq_loaded is True

    _write(pm.SEQ_FILE, '{"seq": 0}')
    pm._load_seq()
    assert pm._last_seq == 0 and pm._seq_loaded is True

    for bad in ('{"seq": -1}', '{"seq": true}', '{"seq": 1.5}',
                '{"seq": "x"}', '{"other": 1}', "{}"):
        _write(pm.SEQ_FILE, bad)
        pm._load_seq()
        assert pm._last_seq == 0, bad
        assert pm._seq_loaded is False, bad

    pm._last_seq = 3
    pm._save_seq()
    assert pm._seq_loaded is True
    assert pm._load_json(pm.SEQ_FILE, {}) == {"seq": 3}


@pytest.mark.parametrize("payload", BAD_SHAPES + [
    '{"seq": "bad"}', '{"seq": -5}', '{"seq": 1.5}',
])
def test_corrupt_seq_file_seeds_from_esp_without_ring_replay(pm, payload, wait_for):
    _write(pm.SEQ_FILE, payload)
    pm._load_seq()
    assert pm._seq_loaded is False and pm._last_seq == 0
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 42},
             events=[{"seq": 40, "event": "mains_down", "data": "mins=5"},
                     {"seq": 41, "event": "mains_blip", "data": "1x"},
                     {"seq": 42, "event": "esp_booted", "data": "poweron"}])
    pm.reconcile_once()
    assert pm._last_seq == 42
    assert pm._load_json(pm.SEQ_FILE, {}) == {"seq": 42}
    time.sleep(0.25)
    assert pm.delivered == [], f"ring history replayed: {pm.delivered}"
    # next reconcile uses the seeded mark and does not re-seed
    assert wait_for(lambda: pm._seq_loaded is True)


def test_tg_offset_loader_shape_safe(pm):
    for payload in BAD_SHAPES + ['{"offset": "bad"}', '{"offset": -1}',
                                 '{"offset": true}', '{"offset": 1.5}']:
        _write(pm.TG_OFFSET, payload)
        assert pm._load_tg_offset() == 0, payload
    _write(pm.TG_OFFSET, '{"offset": 123}')
    assert pm._load_tg_offset() == 123
    _write(pm.TG_OFFSET, '{"offset": "45"}')
    assert pm._load_tg_offset() == 45
    pm._save_tg_offset(99)
    assert pm._load_tg_offset() == 99


def test_missed_loader_filters_garbage_and_append_recovers(pm):
    _write(pm.MISSED_FILE, '{"missed": [{"at": 1, "text": "ok"}, "bad", 5, '
                          'null, [], {"at": 2, "text": "ok2"}]}')
    data = pm._load_missed()
    assert [e["text"] for e in data["missed"]] == ["ok", "ok2"]
    pm._append_missed({"at": 3, "text": "new"})
    assert [e["text"] for e in pm._load_missed()["missed"]] == ["ok", "ok2", "new"]

    for payload in BAD_SHAPES + ['{"missed": "nope"}', '{"missed": {"a": 1}}']:
        _write(pm.MISSED_FILE, payload)
        assert pm._load_missed() == {"missed": []}, payload
    pm._append_missed({"at": 4, "text": "after reset"})
    assert len(pm._load_missed()["missed"]) == 1


def test_history_loader_filters_non_dicts_and_operations_are_safe(pm):
    _write(pm.HISTORY_FILE, '["bad", 3, null, {"cause": "mains"}, []]')
    assert pm._load_history() == [{"cause": "mains"}]
    pm._history_open("wan")
    hist = pm._load_history()
    assert hist[-1]["cause"] == "wan"
    assert len(hist) == 2
    for payload in BAD_SHAPES + ['{"entries": []}', '{"start": 1}']:
        _write(pm.HISTORY_FILE, payload)
        assert pm._load_history() == [], payload
    pm._history_open("mains")
    pm._history_close(0)
    assert len(pm._load_history()) == 1
    assert "Outage History" in pm.cmd_history()


def test_counters_loader_sanitizes_values_and_rolls_over(pm):
    _write(pm.COUNTERS_FILE, '{"date": "%s", "mains_down": "3", '
                             '"shutdowns": -2, "blips": true}' % pm._today())
    pm._load_counters()
    assert pm._daily_counters == {"date": pm._today(), "mains_down": 3,
                                  "shutdowns": 0, "blips": 0}
    _write(pm.COUNTERS_FILE, '{"date": "%s", "mains_down": 4, '
                             '"shutdowns": 2, "blips": "x"}' % pm._today())
    pm._load_counters()
    assert pm._daily_counters["mains_down"] == 4
    assert pm._daily_counters["blips"] == 0
    _write(pm.COUNTERS_FILE, '{"date": "2000-01-01", "mains_down": 9, '
                             '"shutdowns": 9, "blips": 9}')
    pm._load_counters()
    assert pm._daily_counters == {"date": pm._today(), "mains_down": 0,
                                  "shutdowns": 0, "blips": 0}
    # bump still works after corrupt file
    _write(pm.COUNTERS_FILE, "[]")
    pm._bump_counter("blips", 3)
    assert pm._daily_counters["blips"] == 3


def test_outage_loader_wrong_shapes_and_types(pm):
    for payload in BAD_SHAPES + [
        '{"down_at": "bad", "downtime_sec": "bad"}',
        '{"down_at": true, "downtime_sec": true}',
        '{"down_at": [1], "downtime_sec": {"x": 1}}',
        '{"down_at": -5, "downtime_sec": -1}',
    ]:
        _write(pm.OUTAGE_FILE, payload)
        pm._load_outage()
        assert pm._last_mains_down_at is None, payload
        assert pm._last_mains_downtime_sec is None, payload
    now = time.time()
    _write(pm.OUTAGE_FILE, '{"down_at": %s, "downtime_sec": 12}' % (now - 10))
    pm._load_outage()
    assert abs(pm._last_mains_down_at - (now - 10)) < 1
    assert pm._last_mains_downtime_sec == 12


def test_mains_stable_loader_survives_wrong_shapes(pm):
    for payload in BAD_SHAPES + ['{"at": "bad", "src": "event"}',
                                 '{"at": [1], "src": "event"}']:
        _write(pm.MAINS_STABLE_FILE, payload)
        _write(pm.HISTORY_FILE, "{}")
        pm._load_mains_stable()   # must never raise
        assert pm._mains_last_change is None, payload


def test_register_commands_retries_without_blocking_startup(pm):
    calls = []
    results = iter([False, True])
    orig = pm.register_commands
    pm.register_commands = lambda: calls.append(1) or next(results, True)
    try:
        assert pm._ensure_commands_registered(force=True) is False
        assert len(calls) == 1
        # immediate retry is rate-limited (no blocking/hammering)
        assert pm._ensure_commands_registered() is False
        assert len(calls) == 1
        # once the retry window passes, a later loop tick retries and succeeds
        pm._commands_register_retry_at = time.time() - 1
        assert pm._ensure_commands_registered() is True
        assert len(calls) == 2
        # success is cached
        pm._commands_register_retry_at = 0.0
        assert pm._ensure_commands_registered() is True
        assert len(calls) == 2
    finally:
        pm.register_commands = orig


def test_tg_poll_attempts_command_registration_without_blocking(pm):
    calls = []
    orig_ensure = pm._ensure_commands_registered
    orig_get = pm._tg_get
    pm._commands_registered = False
    pm._ensure_commands_registered = lambda force=False: calls.append(force) or False

    def fake_get(*a, **k):
        raise KeyboardInterrupt

    pm._tg_get = fake_get
    try:
        with pytest.raises(KeyboardInterrupt):
            pm._tg_poll()
    finally:
        pm._ensure_commands_registered = orig_ensure
        pm._tg_get = orig_get
    assert calls == [False], calls
