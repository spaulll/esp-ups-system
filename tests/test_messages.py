"""Message snapshots for user-visible taxonomy output (Phase 0.3 baseline).

These are characterization snapshots of exact rendered strings. Any
hardening phase that intentionally changes a message, escaping rule, or
attempt wording must update its snapshot in the same commit so every UX
change is explicit and reviewed.
"""
import pytest

# event -> (expected class, [({payload}, expected rendered message), ...])
TAXONOMY_SNAPSHOTS = {
    "esp_booted": ("info", [
        ({}, "🟢 <b>Sensor Online</b>\n\nUPS monitor started and is watching power now."),
        ({"data": "poweron"}, "🟢 <b>Sensor Online</b>\n\nUPS monitor started and is watching power now.\nReason: power-on"),
        ({"data": "task_wdt"}, "🟢 <b>Sensor Online</b>\n\nUPS monitor started and is watching power now.\nReason: a watchdog timer"),
    ]),
    "mains_blip": ("info", [
        ({}, "⚡ <b>Power Blip</b>\n\nA brief power dip was detected. No action needed — power recovered on its own."),
        ({"data": "1x"}, "⚡ <b>Power Blip</b>\n\nA brief power dip was detected (1 time). No action needed — power recovered on its own."),
        ({"data": "2x"}, "⚡ <b>Power Blip</b>\n\nA brief power dip was detected (2 times). No action needed — power recovered on its own."),
    ]),
    "mains_down": ("critical", [
        ({}, "🔴 <b>Utility Power Lost</b>\n\nThe server will shut down in a few minutes if power doesn't return.\n\nTap /status to watch the countdown."),
        ({"data": "mins=5"}, "🔴 <b>Utility Power Lost</b>\n\nThe server will shut down in 5 minutes if power doesn't return.\n\nTap /status to watch the countdown."),
        ({"data": "mins=1"}, "🔴 <b>Utility Power Lost</b>\n\nThe server will shut down in 1 minute if power doesn't return.\n\nTap /status to watch the countdown."),
    ]),
    "mains_restored": ("critical", [
        ({}, "🟢 <b>Power Restored</b>\n\nUtility power is back.\nMonitoring back to normal."),
        ({"data": "downtimeMs=125000"}, "🟢 <b>Power Restored</b>\n\nUtility power is back. It was out for 2m 5s.\nMonitoring back to normal."),
        ({"data": "garbage"}, "🟢 <b>Power Restored</b>\n\nUtility power is back.\nMonitoring back to normal."),
    ]),
    "wan_restored": ("critical", [
        ({}, "🟢 <b>Internet Restored</b>\n\nThe internet connection is back.\nMonitoring back to normal."),
        ({"data": "downtimeMs=125000"}, "🟢 <b>Internet Restored</b>\n\nThe internet connection is back. It was out for 2m 5s.\nMonitoring back to normal."),
        ({"data": "garbage"}, "🟢 <b>Internet Restored</b>\n\nThe internet connection is back.\nMonitoring back to normal."),
    ]),
    "wan_down": ("critical", [
        ({}, "🌐 <b>Internet Down — Confirmed</b>\n\nThe internet has been down for about a minute (double-checked). The server will shut down in ~10 minutes if it does not return."),
        ({"data": "src=auto"}, "🌐 <b>Internet Down — Confirmed</b>\n\nThe internet has been down for about a minute (double-checked). The server will shut down in ~10 minutes if it does not return."),
    ]),
    "shutdown_mains_start": ("critical", [
        ({}, "🔴 <b>Shutting Down — Power Timeout</b>\n\nPower has been out past the limit. Sending shutdown to the server now."),
    ]),
    "shutdown_wan_start": ("critical", [
        ({}, "🔴 <b>Shutting Down — No Internet</b>\n\nInternet has been down past the limit. Sending shutdown to the server now."),
    ]),
    "shutdown_manual_start": ("critical", [
        ({}, "🔴 <b>Shutting Down — Manual</b>\n\nYou asked for shutdown. Server going down now.\n\nUse /on to wake it later."),
    ]),
    "shutdown_retry": ("warning", [
        ({}, "🔁 <b>Shutdown Retry</b>\n\nNo shutdown acknowledgement yet — retrying the request. Confirmation follows when it's actually offline."),
        ({"data": "trigger=manual"}, "🔁 <b>Shutdown Retry</b>\n\nNo shutdown acknowledgement yet — retrying the request. Confirmation follows when it's actually offline."),
    ]),
    "shutdown_webhook_ok": ("info", [
        ({}, "✅ Shutdown request accepted by the server."),
    ]),
    "shutdown_webhook_failed": ("info", [
        ({}, "⚠️ <b>Shutdown Not Acknowledged</b>\n\nServer didn't answer — retrying."),
        ({"data": "attempt=1"}, "⚠️ <b>Shutdown Not Acknowledged</b>\n\nServer didn't answer on attempt 1 of 6 — retrying."),
        ({"data": "attempt=3"}, "⚠️ <b>Shutdown Not Acknowledged</b>\n\nServer didn't answer on attempt 3 of 6 — retrying."),
        ({"data": "attempt=6"}, "⚠️ <b>Shutdown Not Acknowledged</b>\n\nServer didn't answer on attempt 6 of 6 — giving up."),
        ({"data": "garbage<&>"}, "⚠️ <b>Shutdown Not Acknowledged</b>\n\nServer didn't answer — retrying."),
    ]),
    "shutdown_complete": ("info", [
        ({}, "🔄 <b>Shutdown In Progress</b>\n\nThe server acknowledged the shutdown request and is powering off. This can take a few minutes — confirmation follows when it's actually offline."),
    ]),
    "webhook_gave_up": ("critical", [
        ({}, "🚨 <b>Shutdown Couldn't Be Confirmed</b>\n\nThe server never acknowledged after 6 tries. It may already be off, or the shutdown service is down. The wake-up logic stays armed."),
    ]),
    "wake_sequence_start": ("critical", [
        ({}, "🟡 <b>Preparing to Wake</b>\n\nWaiting for power to settle before sending the wake signal. The server can take a few minutes to come up — confirmation follows when it's actually online."),
    ]),
    "wol_dispatched": ("warning", [
        ({}, "🟡 <b>Wake Signal Sent</b>\n\nPower has settled — wake signal sent to the server. It can take a few minutes to come up; confirmation follows when it's actually online."),
    ]),
    "wake_aborted": ("warning", [
        ({}, "🟡 <b>Wake Cancelled</b>\n\nPower dropped again while waiting for it to settle, so no wake signal was sent and the server stays off.\n\nUse /on again once power is steady."),
        ({"data": "reason=mains_down"}, "🟡 <b>Wake Cancelled</b>\n\nPower dropped again while waiting for it to settle, so no wake signal was sent and the server stays off.\n\nUse /on again once power is steady."),
    ]),
    "wol_rexmitted": ("warning", [
        ({}, "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn't come up yet. Still trying."),
        ({"data": "attempt=1/5"}, "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn't come up yet — re-send 1 of 5. Still trying."),
        ({"data": "attempt=2/5"}, "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn't come up yet — re-send 2 of 5. Still trying."),
        ({"data": "attempt=5/5"}, "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn't come up yet — re-send 5 of 5. Still trying."),
    ]),
    "wake_failed": ("critical", [
        ({}, "🚨 <b>Server Didn't Wake</b>\n\nAfter the initial wake plus 5 re-sends the server is still off. It needs manual attention.\n\nTry /on once it has power."),
    ]),
    "online_confirmed": ("critical", [
        ({}, "✅ <b>Server Is Back Online</b>\n\nThe server is up and responding."),
    ]),
    "manual_on": ("info", [
        ({}, "✅ <b>Manual Wake</b>\n\nWake requested — waiting for power to settle before sending the wake signal. Confirmation follows when it's actually online."),
    ]),
    "manual_override": ("warning", [
        ({}, "⚠️ <b>Auto-Shutdown Disabled</b>\n\nYou pressed /on during the outage, so the automatic shutdown is suspended. Use /off if you want it down."),
        ({"data": "suppress_auto_shutdown"}, "⚠️ <b>Auto-Shutdown Disabled</b>\n\nYou pressed /on during the outage, so the automatic shutdown is suspended. Use /off if you want it down."),
    ]),
    "gpio_test": ("info", [
        ({}, "🧪 <b>Bench Test</b>\n\nMains input test applied: value set."),
        ({"data": "value=1"}, "🧪 <b>Bench Test</b>\n\nMains input test applied: simulated power loss."),
        ({"data": "value=0"}, "🧪 <b>Bench Test</b>\n\nMains input test applied: simulated power present."),
        ({"data": "value=-1"}, "🧪 <b>Bench Test</b>\n\nMains input test applied: real input restored."),
    ]),
    "power_unstable": ("warning", [
        ({}, "⚠️ <b>Power is unstable</b>\n\nThe electricity keeps going on and off. I've left the server OFF until the power settles, so the UPS battery isn't wasted.\nI'll boot it automatically once power stays steady for a few minutes."),
    ]),
    "mains_delay_set": ("info", [
        ({}, "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits the new delay after power loss."),
        ({"data": "12min"}, "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits 12 minutes after power loss."),
        ({"data": "mins=18"}, "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits 18 minutes after power loss."),
        ({"data": "12 min"}, "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits 12 minutes after power loss."),
        ({"data": "12"}, "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits 12 minutes after power loss."),
    ]),
    "wan_timeout_set": ("info", [
        ({}, "⏱️ <b>Internet Delay Updated</b>\n\nShutdown after internet loss now waits the new delay."),
        ({"data": "15min"}, "⏱️ <b>Internet Delay Updated</b>\n\nShutdown after internet loss now waits 15 minutes."),
        ({"data": "mins=15"}, "⏱️ <b>Internet Delay Updated</b>\n\nShutdown after internet loss now waits 15 minutes."),
        ({"data": "1"}, "⏱️ <b>Internet Delay Updated</b>\n\nShutdown after internet loss now waits 1 minute."),
    ]),
}


def test_snapshots_cover_entire_taxonomy(pm):
    assert set(TAXONOMY_SNAPSHOTS) == set(pm.EVENT_TAXONOMY)


def test_info_digest_formatters_cover_all_info_events(pm):
    info_events = {name for name, (klass, _fmt) in pm.EVENT_TAXONOMY.items()
                   if klass == "info"}
    missing = info_events - set(pm.INFO_COMPACT)
    assert not missing, f"info events missing compact digest wording: {missing}"
    for event in info_events:
        line = pm.INFO_COMPACT[event]({})
        assert line and "\n" not in line, (event, line)


@pytest.mark.parametrize("event", sorted(TAXONOMY_SNAPSHOTS))
def test_taxonomy_class_and_message_snapshots(pm, event):
    expected_class, cases = TAXONOMY_SNAPSHOTS[event]
    klass, fmt = pm.EVENT_TAXONOMY[event]
    assert klass == expected_class, event
    for payload, expected in cases:
        assert fmt(payload) == expected, (event, payload)


@pytest.mark.parametrize("raw,expected", [
    ("didn't", "didn&#x27;t"),
    ("A & B", "A &amp; B"),
    ("A & B \"C\"", "A &amp; B &quot;C&quot;"),
    ("<script>", "&lt;script&gt;"),
    ("<b>ok</b> & didn't", "<b>ok</b> &amp; didn&#x27;t"),
])
def test_tg_sanitize_escaping_snapshots(pm, raw, expected):
    assert pm._tg_sanitize(raw) == expected


@pytest.mark.parametrize("event,payload,expected", [
    ("mains_blip", {"data": "2x & <script>"},
     "⚡ <b>Power Blip</b>\n\nA brief power dip was detected"
     " (2x &amp; &lt;script&gt;). No action needed — power recovered on its own."),
    ("gpio_test", {"data": "value=1 & <script>"},
     "🧪 <b>Bench Test</b>\n\nMains input test applied: value=1 &amp; &lt;script&gt;."),
    ("mains_delay_set", {"data": "12<&>"},
     "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits 12&lt;&amp;&gt; after power loss."),
    ("wol_rexmitted", {"data": "attempt=<2>&\""},
     "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn&#x27;t come up yet"
     " — wake signal re-sent. Still trying."),
])
def test_event_message_escaping_snapshot(pm, event, payload, expected):
    """Device data flowing through a formatter is escaped exactly once."""
    _klass, fmt = pm.EVENT_TAXONOMY[event]
    assert pm._tg_sanitize(fmt(payload)) == expected


@pytest.mark.parametrize("raw,expected", [
    ("mins=18", "18 minutes"),
    ("mins = 7", "7 minutes"),
    ("12min", "12 minutes"),
    ("12 min", "12 minutes"),
    ("12 minutes", "12 minutes"),
    ("12", "12 minutes"),
    ("1", "1 minute"),
    (" 8 ", "8 minutes"),
    ("0", "0 minutes"),
    ("bogus<&>", "bogus<&>"),
])
def test_parse_mins_baseline_snapshot(pm, raw, expected):
    assert pm._parse_mins(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("1x", "1 time"),
    ("2x", "2 times"),
    ("0x", "0 times"),
    ("junk<&>", "junk<&>"),
])
def test_parse_blip_baseline_snapshot(pm, raw, expected):
    assert pm._parse_blip(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("1x", 1),
    ("2x", 2),
    (" 12x ", 12),
    ("0x", 1),
    ("garbage", 1),
    ("", 1),
    (None, 1),
])
def test_parse_blip_count_fallback(pm, raw, expected):
    assert pm._parse_blip_count(raw) == expected
    assert pm._parse_blip_count({"data": raw}) == expected


@pytest.mark.parametrize("raw,expected", [
    ("attempt=1/5", "re-send 1 of 5"),
    ("attempt=5/5", "re-send 5 of 5"),
    ("attempt=2/5", "re-send 2 of 5"),
    ("attempt=<2>&\"", "wake signal re-sent"),
    ("garbage", "wake signal re-sent"),
])
def test_parse_wol_attempt_user_friendly(pm, raw, expected):
    out = pm._parse_wol_attempt(raw)
    assert out == expected
    assert "attempt=" not in out
