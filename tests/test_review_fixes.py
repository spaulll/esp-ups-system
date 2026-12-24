"""Regression tests for the production-readiness review fixes (Pi side +
static firmware contract checks for logic without a hardware harness)."""
import threading
from pathlib import Path

from conftest import stub_esp

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "firmware" / "src" / "main.cpp"


def _tg(pm, needle):
    return [d for d in pm.delivered if d[0] == "tg" and needle in d[1]]


def test_short_wan_restore_after_confirmed_alert_still_notifies(pm, wait_for):
    """Firmware measures wan_restored downtime from the confirm, so a 40s
    value can follow an alert the user already got: they are owed the
    'Restored' message and a closed history entry."""
    pm._wan_probe_ip = lambda timeout=5: False
    pm._wan_probe_web = lambda timeout=5: False
    pm._esp_command = lambda d: True
    pm._esp32_state = {"wanTimeoutMs": 600000}
    pm.process_event("wan_suspect", 1, {"event": "wan_suspect"})
    pm.process_event("wan_down", 2, {"event": "wan_down", "data": "src=pi"})
    assert wait_for(lambda: _tg(pm, "Internet Down")), pm.delivered
    pm.process_event("wan_restored", 3, {"event": "wan_restored", "data": "downtimeMs=40000"})
    assert wait_for(lambda: _tg(pm, "Restored")), pm.delivered
    hist = pm._load_history()
    assert len(hist) == 1 and hist[0]["end"] is not None, hist
    assert pm._wan_confirmed is False


def test_unconfirmed_short_wan_restore_still_dropped(pm, wait_for):
    pm.process_event("wan_restored", 3, {"event": "wan_restored", "data": "downtimeMs=14000"})
    pm._notify_worker_wake()
    assert not wait_for(lambda: _tg(pm, "Restored"), timeout=0.5)


def test_older_delay_ack_does_not_confirm_newer_request(pm):
    pm._esp_command = lambda d: True
    assert pm.handle_command("/mainsdelay", "10") is None
    assert pm.handle_command("/mainsdelay", "20") is None
    pm.process_event("mains_delay_set", 50, {"event": "mains_delay_set", "data": "10min"})
    with pm._pending_conf_lock:
        assert pm._pending_conf.get("mainsdelay", {}).get("mins") == 20
    pm.process_event("mains_delay_set", 51, {"event": "mains_delay_set", "data": "20min"})
    with pm._pending_conf_lock:
        assert "mainsdelay" not in pm._pending_conf
    edits = [c for c in pm._tg_edit_msg_calls if c[0] == "edit"]
    assert edits and "20 min" in edits[-1][2]


def test_manual_on_event_is_not_notified_late(pm, wait_for):
    pm.process_event("manual_on", 7, {"event": "manual_on"})
    with pm._notify_lock:
        assert not pm._notify_queue and not pm._info_pending


def test_save_json_concurrent_writers_never_corrupt(pm, tmp_path):
    path = str(tmp_path / "state" / "x.json")
    errors = []

    def writer(n):
        for i in range(50):
            pm._save_json(path, {"w": n, "i": i, "pad": "x" * 2000})

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = pm._load_json(path, None)
    assert isinstance(data, dict) and data["i"] == 49, data
    leftovers = [p for p in (tmp_path / "state").iterdir() if p.name != "x.json"]
    assert not leftovers and not errors, leftovers


def test_webhook_rejects_everything_when_token_empty(pm):
    import io

    class FakeHandler(pm.NotifyHandler):
        def __init__(self, path):
            self.path = path
            self.wfile = io.BytesIO()
            self.codes = []

        def send_response(self, code, message=None):
            self.codes.append(code)

        def end_headers(self):
            pass

    old = pm.NOTIFY_TOKEN
    try:
        pm.NOTIFY_TOKEN = ""
        h = FakeHandler("/notify?event=x&seq=1&token=")
        h.do_GET()
        assert h.codes == [403]
        pm.NOTIFY_TOKEN = "__TEST_ONLY_TOKEN__"
        h = FakeHandler("/notify?event=x&seq=1&token=wrong")
        h.do_GET()
        assert h.codes == [403]
    finally:
        pm.NOTIFY_TOKEN = old


def test_tg_sends_use_short_timeout_not_long_poll(pm):
    src = (ROOT / "pi" / "ups-monitor.py").read_text()
    assert src.count("timeout=TG_SEND_TIMEOUT") == 5
    assert pm.TG_SEND_TIMEOUT <= 15


# ---------- firmware static contract (no hardware harness) ----------

def test_fw_wake_requires_down_proof_after_acked_shutdown():
    fw = MAIN.read_text()
    assert "sdAckAt = millis();" in fw
    assert "wakeNeedDownProof = (sdAckAt != 0 && millis() - sdAckAt < SHUTDOWN_DRAIN_MAX_MS);" in fw
    assert "++wakeDownFails >= DOWN_PROOF_FAILS" in fw
    assert "SHUTDOWN_DRAIN_MAX_MS = 1800000" in fw


def test_fw_manual_override_clears_only_after_outage_really_over():
    fw = MAIN.read_text()
    assert ("if (manualOverride && mainsUp && wanUp && !mainsDownNotified && !wanDownNotified)"
            in fw)


def test_fw_off_retry_latches_manual_cause():
    fw = MAIN.read_text()
    retry = fw[fw.index("case CMD_SHUTDOWN:"):fw.index('addEvent("shutdown_retry"')]
    assert "sdManual = true;" in retry and "manualOffWhileMainsDown = !mainsUpNow();" in retry
    assert "if (!sdManual)" not in retry, "must re-evaluate on every /off"


def test_fw_no_auto_wake_before_boot_rearm_and_wol_needs_wifi():
    fw = MAIN.read_text()
    assert "if (!bootReArmPending && sdPhase != SHD_SENDING && restoreConditionsMet())" in fw
    assert "if (settled && WiFi.status() != WL_CONNECTED) settled = false;" in fw
    assert "(long)(now - wakeStabilizeUntil) >= 0" in fw
    assert "now >= wakeStabilizeUntil" not in fw
