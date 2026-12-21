"""Telegram message safety & display rollover fixes (Task 12).

- truncation for Telegram's 4096-char limit
- HTML parse-mode escaping (no stray < > & from device data)
- optional owner-only command gate
- daily counters roll over at midnight for display
"""
import time


def test_truncate_tg_short_unaffected(pm):
    assert pm._truncate_tg("hi") == "hi"


def test_truncate_tg_long_truncates(pm):
    long_text = "x" * 5000
    out = pm._truncate_tg(long_text)
    assert len(out) <= 4000
    assert out.endswith("…")


def test_sanitize_keeps_own_tags_escapes_others(pm):
    text = "<b>Mains</b> down <script>alert(1)</script> & more"
    out = pm._tg_sanitize(text)
    assert "<b>Mains</b>" in out
    assert "&lt;script&gt;" in out
    assert "&amp; more" in out
    assert "<script>" not in out


def test_sanitize_escapes_device_data(pm):
    text = "Reason: <unknown> · 100%"
    out = pm._tg_sanitize(text)
    assert "&lt;unknown&gt;" in out


def test_sender_allowed_any_when_no_owner(pm):
    pm._tg_owner_id_saved = getattr(pm, "TG_OWNER_ID", "")
    pm.TG_OWNER_ID = ""
    try:
        assert pm._sender_allowed({"from": {"id": 999}}) is True
        assert pm._sender_allowed({}) is True
    finally:
        pm.TG_OWNER_ID = pm._tg_owner_id_saved


def test_sender_allowed_only_owner_when_set(pm):
    pm._tg_owner_id_saved = getattr(pm, "TG_OWNER_ID", "")
    pm.TG_OWNER_ID = "123"
    try:
        assert pm._sender_allowed({"from": {"id": 123}}) is True
        assert pm._sender_allowed({"from": {"id": 999}}) is False
        assert pm._sender_allowed({}) is False
    finally:
        pm.TG_OWNER_ID = pm._tg_owner_id_saved


def test_counters_roll_over_for_display_at_midnight(pm):
    pm._daily_counters = {"date": "2000-01-01", "mains_down": 9,
                          "shutdowns": 3, "blips": 5}
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0"}
    text = pm.cmd_status()
    assert "0× power loss" in text, text
    assert "9×" not in text, text
    diag = pm.cmd_diag()
    assert "0× power loss" in diag, diag


import re


def test_truncate_tg_painful_unicode_and_markup_boundaries(pm):
    """Never split tags/entities; close open tags; stay within 4096 UTF-16."""
    raw = "<b>" + ("A & B <x> ✨ " * 600) + "</b>"
    out = pm._truncate_tg(pm._tg_sanitize(raw))
    assert len(out) <= 4000
    assert len(out.encode("utf-16-le")) // 2 <= 4000 <= 4096
    assert out.startswith("<b>") and out.endswith("</b>"), out[-40:]
    assert out.count("<b>") == 1 and out.count("</b>") == 1
    assert out[-2] == "…" or "…" in out
    # no partial entity tail (e.g. '&am' or '&#x2')
    assert not re.search(r"&[^;]*$", out), out[-30:]
    # no partial opening/closing tag
    assert not re.search(r"<[^>]*$", out), out[-30:]

    emoji = "😀" * 3000
    out_e = pm._truncate_tg(emoji)
    assert len(out_e.encode("utf-16-le")) // 2 <= 4000
    assert len(out_e) <= 4000 and out_e.endswith("…")

    exact = "x" * 4000
    assert pm._truncate_tg(exact) == exact
    over = pm._truncate_tg("x" * 4001)
    assert len(over) <= 4000 and over.endswith("…")


def test_truncate_tg_preserves_valid_tag_nesting_on_cut(pm):
    text = "<b><code>" + ("z" * 5000) + "</code></b>"
    out = pm._truncate_tg(pm._tg_sanitize(text))
    assert len(out.encode("utf-16-le")) // 2 <= 4000
    assert out.startswith("<b><code>") and out.endswith("</code></b>"), out[-30:]
    assert out.count("<b>") == out.count("</b>") == 1
    assert out.count("<code>") == out.count("</code>") == 1


def test_diag_down_rows_use_red_icons_and_node_status(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": False, "fw": "V9.0",
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False}
    pm._pve_probe = lambda: ("down", None, "Offline")
    diag = pm.cmd_diag()
    lines = diag.splitlines()
    mains_line = next(l for l in lines if "<b>Mains</b>" in l)
    wan_line = next(l for l in lines if "<b>WAN</b>" in l)
    node_line = next(l for l in lines if "<b>Node</b>" in l)
    assert "🔴" in mains_line and "🟢" not in mains_line, mains_line
    assert "🔴" in wan_line and "🟢" not in wan_line, wan_line
    assert "🔴" in node_line and "OFFLINE" in node_line, node_line


def test_diag_sensor_blind_shows_banner_and_no_live_green_power_rows(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V9.0",
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False}
    pm._sensor_dead_since = time.time() - 120
    pm._pve_probe = lambda: ("unknown", None, "Unavailable")
    diag = pm.cmd_diag()
    assert "Sensor unreachable" in diag and "may be stale" in diag, diag
    mains_line = next(l for l in diag.splitlines() if "<b>Mains</b>" in l)
    wan_line = next(l for l in diag.splitlines() if "<b>WAN</b>" in l)
    node_line = next(l for l in diag.splitlines() if "<b>Node</b>" in l)
    assert "🟢" not in mains_line and "cached" in mains_line, mains_line
    assert "🟢" not in wan_line and "cached" in wan_line, wan_line
    assert "🟡" in node_line and "UNAVAILABLE" in node_line, node_line


def test_sanitize_rejects_attributes_and_balances_tags(pm):
    out = pm._tg_sanitize(
        '<b onclick="x">hi</b> <a href="https://x">y</a> <code>open')
    assert "<b onclick" not in out and "<a href" not in out, out
    assert out.startswith("&lt;b onclick=&quot;x&quot;&gt;hi&lt;/b&gt;"), out
    assert "&lt;a href=&quot;https://x&quot;&gt;y&lt;/a&gt;" in out, out
    assert out.endswith("<code>open</code>"), out
    assert pm._tg_sanitize("</b> stray") == "&lt;/b&gt; stray"
