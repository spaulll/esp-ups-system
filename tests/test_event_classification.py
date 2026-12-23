"""Phase 4: event classification per Appendix A.

Every event the ESP32 emits must resolve to (class, format) in the single
authority table, and each class must route correctly:
  critical -> immediate + ntfy urgent
  warning  -> immediate
  info     -> coalesced
"""
import time


def _wait_for(pm, predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        pm._notify_worker_wake()
        time.sleep(0.05)
    return predicate()


def test_taxonomy_covers_all_appendix_a_events(pm):
    """Appendix A lists these — all must be in EVENT_TAXONOMY."""
    required = {
        "esp_booted", "mains_blip", "mains_down", "mains_restored",
        "shutdown_mains_start", "shutdown_wan_start", "shutdown_complete",
        "wake_sequence_start", "wol_rexmitted", "wake_failed",
    }
    missing = required - set(pm.EVENT_TAXONOMY)
    assert not missing, f"Appendix A events missing from taxonomy: {missing}"


def test_unknown_event_is_logged_not_delivered(pm):
    pm.process_event("not_a_real_event", 99, {})
    assert pm.delivered == []


def test_critical_delivers_immediately(pm):
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    assert _wait_for(pm, lambda: any(d[0] == "tg" for d in pm.delivered)), pm.delivered


def test_critical_uses_urgent_for_ntfy(pm):
    pm.tg_fail = True
    pm.process_event("wake_failed", 2, {"event": "wake_failed"})
    assert _wait_for(pm, lambda: any(d[0] == "ntfy" for d in pm.delivered)), pm.delivered
    ntfy = [d for d in pm.delivered if d[0] == "ntfy"]
    assert ntfy[0][2] is True, "wake_failed is critical -> urgent"


def test_ntfy_fallback_marks_tg_failed(pm):
    # TG failure -> ntfy fallback must be invoked with tg_failed=True
    pm.tg_fail = True
    pm._deliver("🔴 test message", urgent=False)
    ntfy = [d for d in pm.delivered if d[0] == "ntfy"]
    assert ntfy, "expected ntfy fallback"
    # the stub records (kind, text, urgent, tg_failed)
    text, urgent, tg_failed = ntfy[0][1], ntfy[0][2], ntfy[0][3]
    assert tg_failed is True, f"tg_failed not passed to ntfy: {ntfy[0]}"
    # also verify the underlying _ntfy_send structure
    assert "test message" in text


def test_info_is_coalesced_not_immediate(pm):
    pm.process_event("mains_blip", 1, {"event": "mains_blip", "data": "1x"})
    time.sleep(0.3)
    # blip is info -> must NOT have delivered on its own
    assert pm.delivered == []


def test_info_batch_flushes_as_one_summary(pm):
    pm.process_event("esp_booted", 1, {"event": "esp_booted", "data": "poweron"})
    pm.process_event("mains_blip", 2, {"event": "mains_blip", "data": "1x"})
    time.sleep(0.3)
    assert pm.delivered == []

    with pm._notify_lock:
        if pm._info_pending:
            pm._info_pending["notify_at"] = time.time() - 1
    assert _wait_for(pm, lambda: any("<b>Updates</b>" in d[1] for d in pm.delivered)), pm.delivered
    tg = [d for d in pm.delivered if d[0] == "tg"]
    assert len(tg) == 1, f"expected exactly one digest, got {pm.delivered}"
    assert "Info Summary" not in tg[0][1]
    assert "• 🟢 <b>Sensor Online</b> — UPS monitor started (reason: power-on)." in tg[0][1]
    assert "• ⚡ <b>Power Blip</b> — brief power dip (1 time), recovered on its own." in tg[0][1]


def test_power_unstable_taxonomy_exists_and_is_warning(pm):
    assert "power_unstable" in pm.EVENT_TAXONOMY
    klass, fmt = pm.EVENT_TAXONOMY["power_unstable"]
    assert klass == "warning", f"unstable-power must be immediate, got {klass}"
    msg = fmt({})
    assert "Power is unstable" in msg, msg
    assert "server OFF" in msg, msg
    assert "UPS battery isn't wasted" in msg, msg
    for word in ("WOL", "flags", "countdown", "GPIO"):
        assert word not in msg, f"tech word leaked into UX: {word}"


def test_bump_counters_only_for_matching_events(pm):
    pm._daily_counters = {"date": pm._today(), "mains_down": 0, "shutdowns": 0, "blips": 0}
    pm.process_event("mains_down", 1, {"event": "mains_down", "data": "mins=5"})
    pm.process_event("mains_blip", 2, {"event": "mains_blip", "data": "1x"})
    pm.process_event("shutdown_mains_start", 3, {"event": "shutdown_mains_start"})
    assert pm._daily_counters["mains_down"] == 1
    assert pm._daily_counters["blips"] == 1
    assert pm._daily_counters["shutdowns"] == 1


def test_batched_blips_increment_counter_by_count(pm):
    """'2x' batch counts as two blips; malformed/zero falls back to 1."""
    pm._daily_counters = {"date": pm._today(), "mains_down": 0, "shutdowns": 0, "blips": 0}
    pm.process_event("mains_blip", 1, {"event": "mains_blip", "data": "2x"})
    assert pm._daily_counters["blips"] == 2
    pm.process_event("mains_blip", 2, {"event": "mains_blip", "data": "3x"})
    assert pm._daily_counters["blips"] == 5
    pm.process_event("mains_blip", 3, {"event": "mains_blip", "data": "garbage"})
    assert pm._daily_counters["blips"] == 6
    pm.process_event("mains_blip", 4, {"event": "mains_blip", "data": "0x"})
    assert pm._daily_counters["blips"] == 7
    pm.process_event("mains_blip", 5, {"event": "mains_blip"})
    assert pm._daily_counters["blips"] == 8


def test_wake_failed_message_counts_initial_plus_resends(pm):
    """Firmware MAX_WOL=5 is re-sends AFTER the initial burst (6 total)."""
    _, fmt = pm.EVENT_TAXONOMY["wake_failed"]
    msg = fmt({})
    assert "initial wake plus 5 re-sends" in msg, msg
    assert "5 wake attempts" not in msg, msg


def test_wol_rexmit_message_never_exposes_raw_attempt_field(pm):
    _, fmt = pm.EVENT_TAXONOMY["wol_rexmitted"]
    msg = fmt({"data": "attempt=2/5"})
    assert "re-send 2 of 5" in msg, msg
    assert "attempt=" not in msg, msg


def test_restored_format_millis_to_seconds(pm):
    _, fmt = pm.EVENT_TAXONOMY["mains_restored"]
    msg = fmt({"data": "downtimeMs=123000"})
    assert "2m 3s" in msg, msg


def test_shutdown_complete_is_honest_transitional_info(pm):
    """Regression: pre-V7.2 firmware emitted shutdown_complete on webhook ACK
    ('shutdown initiated') while Proxmox still needed minutes to power off —
    the old 'confirmed it is off' text lied. Must be info-class transitional,
    never claiming offline (PVE-API verification owns that)."""
    klass, fmt = pm.EVENT_TAXONOMY["shutdown_complete"]
    assert klass == "info", f"shutdown_complete must coalesce, got {klass}"
    msg = fmt({})
    assert "confirmed it is off" not in msg, msg
    assert "Shut Down" not in msg or "In Progress" in msg, msg
    # and it must NOT jump the queue: info coalesces, no immediate delivery
    pm.process_event("shutdown_complete", 1, {"event": "shutdown_complete"})
    time.sleep(0.3)
    assert pm.delivered == [], f"transitional info must coalesce: {pm.delivered}"


def test_wake_sequence_start_neutral_no_power_claim(pm):
    """Manual /on while mains was always UP must not hear 'Power is back'."""
    _, fmt = pm.EVENT_TAXONOMY["wake_sequence_start"]
    msg = fmt({})
    assert "Power is back" not in msg, msg
    assert "sending now" not in msg.lower(), msg
    assert "signal sent" not in msg.lower(), msg


def test_wol_events_align_with_dispatch_and_abort(pm):
    """wake_sequence_start is the waiting stage; only wol_dispatched claims
    the signal went out; a strict-wait abort is visible to the user."""
    klass, fmt = pm.EVENT_TAXONOMY["wol_dispatched"]
    assert klass == "warning", klass
    sent = fmt({})
    assert "Wake Signal Sent" in sent and "confirmation follows" in sent, sent
    assert "sending now" not in sent.lower(), sent

    klass, fmt = pm.EVENT_TAXONOMY["wake_aborted"]
    assert klass == "warning", klass
    aborted = fmt({"data": "reason=mains_down"})
    assert "Wake Cancelled" in aborted, aborted
    assert "no wake signal was sent" in aborted, aborted
    for word in ("reason=", "mainsDown", "GPIO", "strict"):
        assert word not in aborted, f"internal word leaked: {word}: {aborted}"


def test_online_confirmed_neutral_no_power_event(pm):
    """Manual /on recovery is not 'after the power event'."""
    _, fmt = pm.EVENT_TAXONOMY["online_confirmed"]
    msg = fmt({})
    assert "power event" not in msg, msg


def test_wake_start_does_not_trigger_duplicate_online_verify(pm):
    """wake_sequence_start + online_confirmed both verifying online produced
    two 'Confirmed Online' messages for one wake. Only online_confirmed may."""
    assert "wake_sequence_start" not in pm.VERIFY_ONLINE, pm.VERIFY_ONLINE
    assert "online_confirmed" in pm.VERIFY_ONLINE, pm.VERIFY_ONLINE


def test_shutdown_webhook_failed_is_coalesced_info_and_honest_on_final(pm):
    """Repeated webhook retries must not spam immediate warnings; the final
    attempt says giving up (no 'retrying') and webhook_gave_up stays critical."""
    klass, fmt = pm.EVENT_TAXONOMY["shutdown_webhook_failed"]
    assert klass == "info", f"intermediate retries must coalesce, got {klass}"
    mid = fmt({"data": "attempt=3"})
    assert "attempt 3 of 6" in mid and "retrying" in mid, mid
    assert "attempt=" not in mid, mid
    final = fmt({"data": "attempt=6"})
    assert "attempt 6 of 6" in final and "giving up" in final, final
    assert "retrying" not in final.lower(), final
    assert pm.EVENT_TAXONOMY["webhook_gave_up"][0] == "critical"
    assert pm.EVENT_TAXONOMY["webhook_gave_up"][1]({}) == (
        "🚨 <b>Shutdown Couldn't Be Confirmed</b>\n\nThe server never acknowledged"
        " after 6 tries. It may already be off, or the shutdown service is down."
        " The wake-up logic stays armed.")
    pm.process_event("shutdown_webhook_failed", 1,
                     {"event": "shutdown_webhook_failed", "data": "attempt=1"})
    time.sleep(0.3)
    assert pm.delivered == [], f"intermediate retry should coalesce: {pm.delivered}"
