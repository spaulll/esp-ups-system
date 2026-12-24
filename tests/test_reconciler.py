"""Phase 4: reconciler seq logic.

Exactly-once processing, gap detection, first-run seeding, sensor_blind.
"""
import os
import time

from conftest import stub_esp


def test_processes_unseen_events_exactly_once(pm):
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 2},
             events=[{"seq": 1, "event": "mains_down", "uptimeMs": 0, "data": "mins=5"},
                     {"seq": 2, "event": "mains_blip", "uptimeMs": 0, "data": "1x"}])
    pm.reconcile_once()
    assert pm._last_seq == 2
    # exactly-once: seq advanced; second pass does not re-process
    first_count = len(pm.delivered)
    pm.reconcile_once()
    assert len(pm.delivered) == first_count
    assert pm._last_seq == 2


def test_seq_gap_triggers_event_log_gap_warning(pm, wait_for):
    pm._save_seq()  # existing seq file -> not first-run seeding
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 10},
             events=[{"seq": 10, "event": "mains_down", "uptimeMs": 0, "data": "mins=5"}])
    pm.reconcile_once()
    assert pm._last_seq == 10
    assert wait_for(lambda: any(d[0] == "tg" and "Event Log Gap" in d[1] for d in pm.delivered)), pm.delivered


def test_first_run_seeds_seq_without_replaying_history(pm):
    if os.path.exists(pm.SEQ_FILE):
        os.remove(pm.SEQ_FILE)
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 42},
             events=[{"seq": 42, "event": "esp_booted", "uptimeMs": 0, "data": "poweron"}])
    pm.reconcile_once()
    assert pm._last_seq == 42
    time.sleep(0.3)
    assert pm.delivered == [], "must not replay ring history on first run"


def test_sensor_blind_after_dead_threshold(pm, wait_for):
    stub_esp(pm, state=None)
    pm.reconcile_once()                     # first failure: record, no alert
    assert pm.delivered == []
    pm._sensor_dead_since = time.time() - pm.SENSOR_DEAD_SEC - 1
    pm.reconcile_once()
    assert wait_for(lambda: any(d[0] == "tg" and "Sensor Blind" in d[1] for d in pm.delivered)), pm.delivered


def test_sensor_blind_announces_once_per_episode(pm, wait_for):
    """Regression: the blind alert used to re-fire every ~45s. It must
    announce exactly once until the sensor comes back (B6)."""
    stub_esp(pm, state=None)
    pm.reconcile_once()                     # first failure: arms, no alert
    pm._sensor_dead_since = time.time() - pm.SENSOR_DEAD_SEC - 1
    pm.reconcile_once()                     # threshold crossed -> announce
    assert wait_for(lambda: any(d[0] == "tg" and "Sensor Blind" in d[1]
                               for d in pm.delivered)), pm.delivered
    n = sum(1 for d in pm.delivered if d[0] == "tg" and "Sensor Blind" in d[1])
    # keep failing for many more cycles: still one alert
    for _ in range(5):
        pm._sensor_dead_since = time.time() - pm.SENSOR_DEAD_SEC - 1
        pm.reconcile_once()
    time.sleep(0.3)
    total = sum(1 for d in pm.delivered if d[0] == "tg" and "Sensor Blind" in d[1])
    assert total == n, f"blind alert repeated: {total} (expected {n})"


def test_status_marks_stale_data_when_sensor_blind(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0"}
    pm._sensor_dead_since = time.time() - 100
    text = pm.cmd_status()
    assert "Sensor unreachable" in text and "stale" in text, text
    pm._sensor_dead_since = None
    assert "Sensor unreachable" not in pm.cmd_status()


def test_sensor_back_notifies_on_recovery(pm, wait_for):
    pm._sensor_dead_since = time.time() - pm.SENSOR_DEAD_SEC - 1
    pm._sensor_blind_announced = True   # a blind was actually sent earlier
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 1})
    pm.reconcile_once()
    # info-class event may be drained from the queue into the coalescer by the
    # worker at any moment — accept either the queued event or the pending text
    def seen():
        with pm._notify_lock:
            in_queue = any(e.get("event") == "sensor_back" for e in pm._notify_queue)
            pending = pm._info_pending is not None and \
                any("Sensor Back" in t for t in pm._info_pending["events"])
        return in_queue or pending or any("Sensor Back" in d[1] for d in pm.delivered)
    assert wait_for(seen), f"sensor_back not enqueued: {pm._notify_queue}"
    # also verify the state was cleared
    assert pm._sensor_dead_since is None


def test_transient_single_poll_failure_stays_silent(pm):
    """Regression: one slow poll (>10s timeout) followed by recovery must NOT
    produce 'Sensor Back' — no blind was ever announced, so there is nothing
    to come back from. (Live case: a single 'esp /state poll failed: timed
    out' with zero 'Sensor Blind' still yielded a 'Sensor Back' summary.)"""
    stub_esp(pm, state=None)
    pm.reconcile_once()                     # one failed poll: arms, no alert
    assert pm._sensor_dead_since is not None
    assert pm._sensor_blind_announced is False
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 1}, events=[])
    pm.reconcile_once()                     # recovery: must stay silent
    time.sleep(0.3)
    assert pm.delivered == [], f"transient blip must not notify: {pm.delivered}"
    with pm._notify_lock:
        assert pm._info_pending is None, "no back message may be pending"
    assert pm._sensor_dead_since is None


def test_bad_event_does_not_kill_reconciler(pm, wait_for):
    """One event whose formatter raises must neither kill the thread nor block
    the events after it — it is logged and skipped, seq still advances."""
    def boom(d):
        raise RuntimeError("boom")
    pm.EVENT_TAXONOMY["mains_down"] = ("critical", boom)
    pm._save_seq()  # existing seq file -> not first-run seeding
    stub_esp(pm, state={"mainsUp": False, "wanUp": True, "seq": 2},
             events=[{"seq": 1, "event": "mains_down", "data": "mins=5"},
                     {"seq": 2, "event": "shutdown_mains_start", "data": ""}])
    pm.reconcile_once()          # must not raise
    assert pm._last_seq == 2, f"seq must advance past bad event: {pm._last_seq}"
    assert wait_for(lambda: any(d[0] == "tg" and "Shutting Down" in d[1]
                               for d in pm.delivered)), pm.delivered
    # thread collectively alive: a second pass works
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 2}, events=[])
    pm.reconcile_once()
    assert pm._last_seq == 2


def test_esp_seq_reset_resyncs_without_going_deaf(pm, wait_for):
    """If the ESP's NVS is wiped, its seq restarts below the Pi's mark.
    The Pi must resync AND process the post-reset ring (seq 1..N), not skip
    it by jumping straight to the ESP's current seq."""
    stub_esp(pm, state={"mainsUp": False, "wanUp": True, "seq": 2},
             events=[{"seq": 1, "event": "esp_booted", "data": "reset=poweron"},
                     {"seq": 2, "event": "mains_down", "data": "mins=5"}])
    pm._last_seq = 100
    pm.reconcile_once()
    assert pm._last_seq == 2, f"must resync and replay: {pm._last_seq}"
    assert pm._load_json(pm.SEQ_FILE, {}) == {"seq": 2}
    assert wait_for(lambda: any("Power" in d[1] for d in pm.delivered)), pm.delivered


def test_unexpected_reconcile_error_does_not_raise(pm):
    """Even a fully unexpected error in the reconcile body is contained."""
    def bad_state():
        raise OSError("esp unreachable mid-read")
    pm._esp_state = bad_state
    stub_esp(pm, state=None, events=[])
    pm._esp_state = bad_state
    pm.reconcile_once()          # must not propagate


def test_reconcile_stamps_esp_state_time(pm):
    """reconcile_once must update _esp_state_ts — the live countdown card and
    /status extrapolate from it; a stale 0.0 freezes them and makes every
    card edit a Telegram 400 (message not modified)."""
    pm._esp_state_ts = 0.0
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 0}, events=[])
    before = time.time()
    pm.reconcile_once()
    assert pm._esp_state_ts >= before, \
        f"_esp_state_ts not stamped (still {pm._esp_state_ts})"


def test_reconcile_ignores_non_object_state_without_crashing(pm):
    """Valid JSON with the wrong top-level shape must count as a failed poll,
    never raise into the reconciler loop."""
    called = []
    pm._esp_state = lambda: ["not", "a", "dict"]
    pm._esp_events = lambda since: called.append(since) or []
    pm.reconcile_once()
    assert pm._sensor_dead_since is not None
    assert pm._esp32_state == {}
    assert called == []


def test_reconcile_malformed_state_seq_does_not_block_events(pm, wait_for):
    """A bad /state seq must not raise before /events is polled or reset the
    ledger mark to zero (which would replay the ring buffer)."""
    pm._last_seq = 5
    pm._seq_loaded = True
    pm._save_seq()
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": "garbage"},
             events=[{"seq": 6, "event": "mains_down", "data": "mins=5"}])
    pm.reconcile_once()
    assert pm._last_seq == 6
    assert wait_for(lambda: any("Utility Power Lost" in d[1]
                                for d in pm.delivered)), pm.delivered


def test_reconcile_unseeded_malformed_seq_skips_ring_history(pm):
    """No valid seq on first run -> skip events rather than replay from 0."""
    pm._seq_loaded = False
    pm._last_seq = 0
    pm._esp_state = lambda: {"mainsUp": True, "wanUp": True, "seq": "bad"}
    pm._esp_events = lambda since: [
        {"seq": 1, "event": "mains_down", "data": "mins=5"},
    ]
    pm.reconcile_once()
    assert pm._last_seq == 0 and pm._seq_loaded is False
    time.sleep(0.25)
    assert pm.delivered == []


def test_first_run_seed_at_seq_zero_persists_file(pm):
    """Seeding at seq 0 must still mark the ledger seeded on disk so a later
    restart does not treat newer events as pre-history and drop them."""
    pm._seq_loaded = False
    pm._last_seq = 0
    stub_esp(pm, state={"mainsUp": True, "wanUp": True, "seq": 0}, events=[])
    pm.reconcile_once()
    assert pm._seq_loaded is True
    assert pm._load_json(pm.SEQ_FILE, None) == {"seq": 0}


def test_reconcile_skips_malformed_event_entries(pm, wait_for):
    """Garbage entries in /events are logged/skipped; valid later events are
    still processed and malformed seq types cannot kill the iteration."""
    pm._last_seq = 0
    pm._seq_loaded = True
    pm._save_seq()
    pm._esp_state = lambda: {"mainsUp": True, "wanUp": True, "seq": 2}
    pm._esp_events = lambda since: [
        "junk",
        {"seq": "bad", "event": "mains_blip"},
        {"event": "mains_blip", "data": "1x"},
        {"seq": 1, "event": "mains_blip", "data": "1x"},
        {"seq": 2, "event": "mains_down", "data": "mins=5"},
    ]
    pm.reconcile_once()
    assert pm._last_seq == 2
    assert wait_for(lambda: any("Utility Power Lost" in d[1]
                                for d in pm.delivered)), pm.delivered


def test_reconcile_drops_duplicate_seq_within_batch(pm):
    pm._last_seq = 0
    pm._seq_loaded = True
    pm._save_seq()
    pm._esp_state = lambda: {"mainsUp": True, "wanUp": True, "seq": 2}
    pm._esp_events = lambda since: [
        {"seq": 1, "event": "mains_blip", "data": "1x"},
        {"seq": 1, "event": "mains_blip", "data": "1x"},
        {"seq": 2, "event": "mains_blip", "data": "1x"},
    ]
    pm.reconcile_once()
    assert pm._last_seq == 2
    assert pm._counters_current()["blips"] == 2


def test_reconcile_ignores_non_list_events_payload(pm):
    pm._last_seq = 3
    pm._seq_loaded = True
    pm._save_seq()
    pm._esp_state = lambda: {"mainsUp": True, "wanUp": True, "seq": 3}
    pm._esp_events = lambda since: {"events": []}
    pm.reconcile_once()
    assert pm._last_seq == 3
