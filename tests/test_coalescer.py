"""Phase 4: notification coalescer logic.

Critical/warning bypass the coalescing window; info events within the window
are batched and flush as one digest. A single info event delivers as its
normal message without any wrapper.
"""
import time


def _tgs(pm):
    return [d[1] for d in pm.delivered if d[0] == "tg"]


def _digests(pm):
    return [t for t in _tgs(pm) if "<b>Updates</b>" in t]


def _flush(pm, timeout=3.0):
    """Force the coalescing window to expire and wait for a NEW TG delivery."""
    before = len(_tgs(pm))
    deadline = time.time() + timeout
    while time.time() < deadline:
        with pm._notify_lock:
            if pm._info_pending:
                pm._info_pending["notify_at"] = time.time() - 1
        if len(_tgs(pm)) > before:
            return
        pm._notify_worker_wake()
        time.sleep(0.05)
    raise AssertionError(f"no new info delivery: {pm.delivered}")


def test_single_info_flushes_after_window_as_normal_message(pm):
    pm._handle_info("blip one")
    assert pm.delivered == []
    _flush(pm)
    tgs = _tgs(pm)
    assert len(tgs) == 1
    assert tgs[0] == "blip one"
    assert "<b>Updates</b>" not in tgs[0]
    assert "Info Summary" not in tgs[0]


def test_single_event_keeps_its_normal_card(pm):
    payload = {"event": "mains_blip", "data": "1x"}
    expected = pm.EVENT_TAXONOMY["mains_blip"][1](payload)
    pm.process_event("mains_blip", 1, payload)
    _flush(pm)
    tgs = _tgs(pm)
    assert len(tgs) == 1
    assert tgs[0] == expected
    assert "<b>Updates</b>" not in tgs[0]


def test_multiple_info_single_digest(pm):
    pm._handle_info("blip one")
    pm._handle_info("blip two")
    pm._handle_info("blip three")
    _flush(pm)
    digests = _digests(pm)
    assert len(digests) == 1
    digest = digests[0]
    assert digest.startswith("ℹ️ <b>Updates</b> · ")
    assert "Info Summary" not in digest
    assert "\n\n• blip one\n• blip two\n• blip three" in digest


def test_batched_info_events_use_compact_wording(pm):
    pm.process_event("mains_blip", 1, {"event": "mains_blip", "data": "2x"})
    pm.process_event("mains_delay_set", 2,
                     {"event": "mains_delay_set", "data": "mins=12"})
    pm.process_event("wan_timeout_set", 3,
                     {"event": "wan_timeout_set", "data": "mins=15"})
    _flush(pm)
    digests = _digests(pm)
    assert len(digests) == 1
    digest = digests[0]
    assert "• ⚡ <b>Power Blip</b> — brief power dip (2 times), recovered on its own." in digest, digest
    assert "• ⏱️ <b>Power Delay</b> — auto-shutdown after 12 minutes." in digest, digest
    assert "• ⏱️ <b>Internet Delay</b> — auto-shutdown after 15 minutes without internet." in digest, digest
    assert "\n\nA brief power dip" not in digest


def test_digest_renders_cleanly_for_ntfy(pm):
    single = "⚡ <b>Power Blip</b>\n\nA brief power dip was detected (1 time). No action needed — power recovered on its own."
    title, body = pm._ntfy_parts(single)
    assert title == "⚡ Power Blip", title
    assert "A brief power dip was detected (1 time)" in body, body
    assert "<b>" not in body

    digest = ("ℹ️ <b>Updates</b> · 21:12\n\n"
              "• ⚡ <b>Power Blip</b> — brief power dip (1 time), recovered on its own.\n"
              "• ⏱️ <b>Power Delay</b> — auto-shutdown after 5 minutes.")
    title, body = pm._ntfy_parts(digest)
    assert title == "ℹ️ Updates · 21:12", title
    assert body == ("• ⚡ Power Blip — brief power dip (1 time), recovered on its own.\n"
                    "• ⏱️ Power Delay — auto-shutdown after 5 minutes."), body
    assert "Info Summary" not in title + body


def test_critical_does_not_coalesce_into_info(pm):
    pm._handle_info("blip one")
    pm.notify_event("wake_failed", "critical", "URGENT")
    deadline = time.time() + 3
    while time.time() < deadline:
        if any("URGENT" in d[1] for d in pm.delivered):
            break
        pm._notify_worker_wake()
        time.sleep(0.05)
    assert any("URGENT" in d[1] for d in pm.delivered), pm.delivered
    # info still pending, not delivered with the critical
    assert _digests(pm) == []
    assert not any("blip one" in t for t in _tgs(pm))
    _flush(pm)
    assert any("blip one" in t for t in _tgs(pm)), pm.delivered


def test_info_after_flush_starts_new_batch(pm):
    pm._handle_info("batch one")
    _flush(pm)
    pm._handle_info("batch two")
    time.sleep(0.3)
    assert len(_tgs(pm)) == 1   # only the first batch so far
    _flush(pm)
    tgs = _tgs(pm)
    assert len(tgs) == 2, f"expected two batches, got {len(tgs)}"
    assert tgs[0] == "batch one"
    assert tgs[1] == "batch two"
