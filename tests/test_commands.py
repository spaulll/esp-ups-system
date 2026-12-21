"""Phase 4: Telegram command parsing and bounds checking.

Commands: /status /diag /on /off /mainsdelay [1-720|reset] /wantimeout [5-120|reset]
Unknown commands return a friendly list.
"""
import pytest


def _stub_esp_command(pm, ok=True):
    pm._esp_command = lambda cmd_dict: ok


def test_unknown_command_returns_friendly_list(pm):
    reply = pm.handle_command("/blah", None)
    assert "/status" in reply
    assert "/diag" in reply
    assert "/mainsdelay" in reply


def test_on_off_commands(pm):
    pm._pve_probe = lambda: ("down", None, "Offline")
    _stub_esp_command(pm, ok=True)
    assert "Wake commanded" in pm.handle_command("/on", None)
    _stub_esp_command(pm, ok=False)
    assert "unreachable" in pm.handle_command("/on", None)


def test_on_when_already_up_says_nothing_to_wake(pm):
    """/on when Proxmox is actually up should NOT claim 'wake commanded'."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0}
    pm._pve_probe = lambda: ("up", 100, "1m")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/on", None)
    assert "already up" in reply, reply
    assert sent == [], f"wake should not be sent when node is healthy: {sent}"


def test_on_when_prox_offline_but_no_esp_flags_sends_wake(pm):
    """Regression: node shut down outside the system (manual power-off).

    ESP flags stay clear, but /status shows OFFLINE via the PVE API. /on
    must wake — never answer 'already up' while Proxmox is down."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0}
    pm._pve_probe = lambda: ("down", None, "Offline")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/on", None)
    assert "Wake commanded" in reply, reply
    assert sent == [{"cmd": "wake"}], sent


def test_on_when_countdown_running_sends_wake(pm):
    """/on during a mains countdown must send wake (sets manual override),
    even though Proxmox is still (briefly) online."""
    pm._esp32_state = {"mainsUp": False, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 120000, "wanFailSinceMs": 0}
    pm._pve_probe = lambda: ("up", 100, "1m")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/on", None)
    assert "Override" in reply, reply
    assert "Wake commanded" not in reply, f"must not claim wake while node is up: {reply}"
    assert sent == [{"cmd": "wake"}], sent


def test_on_when_wan_countdown_running_sends_wake(pm):
    """/on during a WAN countdown must suspend it too (same as mains) —
    no bogus wake, reply must not claim 'Wake commanded'."""
    pm._esp32_state = {"mainsUp": True, "wanUp": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 300000}
    pm._pve_probe = lambda: ("up", 100, "1m")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/on", None)
    assert "Override" in reply, reply
    assert "Wake commanded" not in reply, f"must not claim wake while node is up: {reply}"
    assert sent == [{"cmd": "wake"}], sent


def test_off_when_already_down_says_so(pm):
    """/off when Proxmox is actually down should not send shutdown again."""
    pm._esp32_state = {"sdMains": True, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("down", None, "Offline")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/off", None)
    assert "already down" in reply, reply
    assert sent == [], f"shutdown should not be sent when node is down: {sent}"


def test_off_when_prox_offline_but_no_esp_flags_says_already_down(pm):
    """Mirror case: node stopped externally — /off reports already down
    instead of firing a pointless shutdown."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("down", None, "Offline")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/off", None)
    assert "already down" in reply, reply
    assert sent == [], sent


def test_off_when_prox_online_but_flags_stale_sends_shutdown(pm):
    """Shutdown webhook never acked (flags set, node still up) — /off must
    retry instead of trusting the stale flags."""
    pm._esp32_state = {"sdMains": True, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/off", None)
    assert "Shutdown commanded" in reply, reply
    assert sent == [{"cmd": "shutdown"}], sent


def test_mainsdelay_bounds(pm):
    _stub_esp_command(pm, ok=True)
    # valid: waiting message sent, no plain-text reply
    assert pm.handle_command("/mainsdelay", "1") is None
    assert pm.handle_command("/mainsdelay", "720") is None
    assert "range" in pm.handle_command("/mainsdelay", "0")
    assert "range" in pm.handle_command("/mainsdelay", "721")
    assert "number" in pm.handle_command("/mainsdelay", "abc")


def test_mainsdelay_reset(pm):
    _stub_esp_command(pm, ok=True)
    assert pm.handle_command("/mainsdelay", "reset") is None


def test_wantimeout_bounds(pm):
    _stub_esp_command(pm, ok=True)
    assert pm.handle_command("/wantimeout", "5") is None
    assert pm.handle_command("/wantimeout", "120") is None
    assert "range" in pm.handle_command("/wantimeout", "4")
    assert "range" in pm.handle_command("/wantimeout", "121")
    assert "number" in pm.handle_command("/wantimeout", "abc")


def test_wantimeout_reset(pm):
    _stub_esp_command(pm, ok=True)
    assert pm.handle_command("/wantimeout", "reset") is None


def test_delay_set_edits_waiting_message_on_confirm(pm):
    _stub_esp_command(pm, ok=True)
    # user sends /mainsdelay 12 -> a "waiting" message is sent, pending tracked
    assert pm.handle_command("/mainsdelay", "12") is None
    with pm._pending_conf_lock:
        conf = pm._pending_conf.get("mainsdelay")
    assert conf, "pending confirmation not registered"
    # ESP confirms via its ledger event -> the SAME message gets edited
    pm.process_event("mains_delay_set", 50, {"event": "mains_delay_set", "data": "12min"})
    edits = [c for c in pm._tg_edit_msg_calls if c[0] == "edit"]
    assert edits, "expected the waiting message to be edited"
    assert "12 min" in edits[-1][2]
    with pm._pending_conf_lock:
        assert "mainsdelay" not in pm._pending_conf, "pending not cleared after confirm"


def test_delay_set_pending_registered_before_esp_call(pm):
    """The pending conf must exist before the ESP command fires, else a fast
    ack (webhook -> reconcile) races ahead into the info summary."""
    order = []
    def slow_esp(cmd_dict):
        with pm._pending_conf_lock:
            has_pending = "mainsdelay" in pm._pending_conf
        order.append(("esp_call", has_pending))
        return True
    pm._esp_command = slow_esp
    pm.handle_command("/mainsdelay", "10")
    assert order and order[0] == ("esp_call", True), \
        f"pending not registered before esp command: {order}"


def test_delay_set_without_pending_falls_through_to_summary(pm):
    # no pending command — the event is a normal info summary
    pm.process_event("mains_delay_set", 50, {"event": "mains_delay_set", "data": "12min"})
    assert pm._tg_edit_msg_calls == [], "should not edit without a pending message"


def test_status_shows_checking_stability_when_return_suspect(pm):
    """During the 60s proof window the /status countdown must NOT grow a
    bar — it shows the honest 'checking stability' note instead."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V9.0",
                       "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 300000,
                       "mainsFailSinceMs": 10000, "mainsReturnSuspect": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False}
    text = pm.cmd_status()
    assert "checking stability" in text, text
    assert "Auto-shutdown in" not in text, text
    # once the proof passes, the normal bar returns
    pm._esp32_state["mainsReturnSuspect"] = False
    text2 = pm.cmd_status()
    assert "Auto-shutdown in" in text2, text2
    assert "checking stability" not in text2, text2


def test_countdown_card_mutates_to_checking_and_back(pm):
    """The LIVE card shows the countdown bar normally, morphs to the
    'checking stability' message while the return is being proven, and goes
    back to the bar if power falls again."""
    base = {"mainsUp": True, "wanUp": True, "fw": "V9.0",
            "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 300000,
            "mainsFailSinceMs": 10000, "mainsReturnSuspect": False,
            "sdMains": False, "sdWAN": False, "sdManual": False,
            "manualOverride": False}
    pm._esp32_state = dict(base)
    card_normal = pm._build_countdown_card()
    assert card_normal and "Power down for" in card_normal and "<code>" in card_normal
    pm._esp32_state["mainsReturnSuspect"] = True
    card_checking = pm._build_countdown_card()
    assert "checking stability" in card_checking, card_checking
    assert "<code>" not in card_checking, card_checking
    pm._esp32_state["mainsReturnSuspect"] = False
    assert "Power down for" in pm._build_countdown_card()


def test_status_uses_effective_short_delay_when_active(pm):
    """After a wake the ESP may report a shorter effective shutdown delay
    (adaptive re-shutdown). /status must show it, not the configured 5 min."""
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 180000,
                       "mainsFailSinceMs": 60000, "sdMains": False,
                       "sdWAN": False, "sdManual": False, "manualOverride": False}
    text = pm.cmd_status()
    assert "Auto-shutdown in" in text, text
    assert "2m" in text, text
    assert "5m" not in text, text


def test_status_and_diag_return_strings(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0"}
    assert isinstance(pm.cmd_status(), str)
    assert isinstance(pm.cmd_diag(), str)
    assert "Mains" in pm.cmd_status()
    assert "V7.0" in pm.cmd_diag()


def test_status_warns_when_gpio_test_override_active(pm):
    """A stuck set_gpio_test override blinds mains sensing — /status must say so."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "gpioTestOverride": 0}
    assert "TEST MODE" in pm.cmd_status()


def test_status_quiet_when_live_sensing(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "gpioTestOverride": -1}
    assert "TEST MODE" not in pm.cmd_status()


def test_diag_shows_real_wol_rexmit_count(pm):
    """Regression: the WOL re-send figure must come from ESP state counters,
    not the Pi's daily counters (which never contain that key)."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "counters": {"wolRexmit": 7}}
    text = pm.cmd_diag()
    assert "7 re-sends" in text, text
    pm._esp32_state["counters"] = {}
    assert "0 re-sends" in pm.cmd_diag()


def test_diag_shows_gpio_test_override(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "gpioTestOverride": 1}
    assert "OVERRIDE=1" in pm.cmd_diag()
    pm._esp32_state["gpioTestOverride"] = -1
    assert "OVERRIDE" not in pm.cmd_diag()


def test_status_shutting_down_while_node_still_online(pm):
    """Shutdown commanded but Proxmox still up (normal: LXCs take minutes) —
    /status must say 'Shutting down…', never 'Server down'."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "sdMains": False, "sdWAN": False, "sdManual": True,
                       "mainsFailSinceMs": 0}
    pm._pve_probe = lambda: ("up", 100, "1m")
    text = pm.cmd_status()
    assert "Shutting down" in text, text
    assert "Server down" not in text, text


def test_status_server_down_only_when_actually_offline(pm):
    """Flags set + PVE API unreachable -> honest 'Server down'."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                       "sdMains": False, "sdWAN": False, "sdManual": True,
                       "mainsFailSinceMs": 0}
    pm._pve_probe = lambda: ("down", None, "Offline")
    text = pm.cmd_status()
    assert "Server down" in text, text
    assert "Shutting down" not in text, text


def test_status_waking_while_node_still_offline(pm):
    """Wake in progress + node offline -> /status is honest per phase:
    phase 1 (settling) prepares, phase 2 (polling) reports signal sent,
    phase 3 (failed) says so."""
    for phase in (1, 2):
        pm._esp32_state = {"mainsUp": True, "wanUp": True, "fw": "V7.0",
                           "sdMains": False, "sdWAN": False, "sdManual": False,
                           "wakePhase": phase, "mainsFailSinceMs": 0}
        pm._pve_probe = lambda: ("down", None, "Offline")
        text = pm.cmd_status()
        if phase == 1:
            assert "Preparing to wake" in text, text
            assert "signal sent" not in text, f"must not claim sent while settling: {text}"
        else:
            assert "Waking" in text and "wake signal sent" in text, text
    pm._esp32_state["wakePhase"] = 3
    text = pm.cmd_status()
    assert "Wake failed" in text, text


def test_off_when_pve_unknown_refuses_to_risk_shutdown(pm):
    """API unreachable ≠ server down: /off must NOT say 'already down' and
    must NOT fire a shutdown on a possibly-running server."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("unknown", None, "Unavailable")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/off", None)
    assert "already down" not in reply, reply
    assert "Won't risk" in reply or "can't verify" in reply.lower(), reply
    assert sent == [], f"no shutdown may be sent on unknown state: {sent}"


def test_on_when_pve_unknown_still_wakes_but_says_so(pm):
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0}
    pm._pve_probe = lambda: ("unknown", None, "Unavailable")
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    reply = pm.handle_command("/on", None)
    assert "wake signal anyway" in reply, reply
    assert sent == [{"cmd": "wake"}], sent


def test_off_ack_sets_expectations(pm):
    """Immediate /off reply must warn power-off takes minutes and that
    confirmation follows — no 'confirmed off' claim."""
    pm._pve_probe = lambda: ("up", 100, "1m")
    pm._esp_command = lambda cmd: True
    reply = pm.handle_command("/off", None)
    assert "Shutdown commanded" in reply, reply
    assert "few minutes" in reply, reply
    assert "onfirmation follows" in reply, reply
    assert "confirmed" not in reply.lower().replace("confirmation follows", ""), reply


def test_on_ack_sets_expectations(pm):
    """Immediate /on reply must warn boot takes minutes and that
    confirmation follows."""
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": True,
                       "manualOverride": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0}
    pm._pve_probe = lambda: ("down", None, "Offline")
    pm._esp_command = lambda cmd: True
    reply = pm.handle_command("/on", None)
    assert "Wake commanded" in reply, reply
    assert "few minutes" in reply, reply
    assert "onfirmation follows" in reply, reply
    assert "signal sent" not in reply.lower(), f"must not claim sent before settle: {reply}"

def test_status_and_diag_tolerate_legacy_or_invalid_wan_probe_fields(pm):
    """Pi must render legacy /state without wanProbeValid/wanProbeAtMs and
    tolerate additive fields, including an explicitly invalid probe."""
    pm._pve_probe = lambda: ("up", 3600, "1h")
    legacy = {"mainsUp": True, "wanUp": True, "fw": "V9.0"}
    for state in (
        legacy,
        {**legacy, "wanProbeValid": True, "wanProbeAtMs": 1234},
        {**legacy, "wanProbeValid": False, "wanProbeAtMs": 0},
        {**legacy, "wanProbeValid": False, "wanUp": False},
    ):
        pm._esp32_state = state
        status = pm.cmd_status()
        diag = pm.cmd_diag()
        assert "WAN" in status and "WAN" in diag, (state, status, diag)


def test_diag_and_status_tolerate_malformed_numeric_fields(pm):
    pm._pve_probe = lambda: ("up", 3600, "1h")
    pm._esp32_state = {
        "mainsUp": True, "wanUp": False, "fw": "V9.1",
        "espUptimeMs": "bad", "mainsDelayMs": None, "wanTimeoutMs": "oops",
        "seq": "not-int", "wolAttempts": "x", "counters": "bad",
        "mainsFailSinceMs": "bad", "wanFailSinceMs": "bad",
        "mainsReturnSuspect": False, "wanSuspect": True,
        "sdMains": False, "sdWAN": False, "sdManual": False,
        "manualOverride": False,
    }
    diag = pm.cmd_diag()
    assert "Diagnostics" in diag and "Ledger" in diag, diag
    status = pm.cmd_status()
    assert "WAN" in status and "Mains" in status, status


def test_on_tolerates_malformed_countdown_fields(pm):
    pm._esp32_state = {
        "mainsUp": True, "wanUp": True,
        "sdMains": False, "sdWAN": False, "sdManual": False,
        "manualOverride": False,
        "mainsFailSinceMs": "bad", "wanFailSinceMs": None,
    }
    pm._pve_probe = lambda: ("up", 100, "1m")
    reply = pm.handle_command("/on", None)
    assert "already up" in reply, reply


def test_status_override_hides_countdown(pm):
    """manualOverride + nonzero mainsFailSinceMs shows suspension, never a timer."""
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 300000,
                       "mainsFailSinceMs": 120000, "manualOverride": True,
                       "mainsReturnSuspect": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    text = pm.cmd_status()
    assert "Auto-shutdown suspended (manual override)" in text, text
    assert "Auto-shutdown in" not in text, text
    assert "100%" not in text, text
    assert "checking stability" not in text, text


@pytest.mark.parametrize("flag", ["sdMains", "sdWAN", "sdManual"])
def test_status_shutdown_flags_hide_stale_countdown(pm, flag):
    """Flags set + nonzero fail timer must not render a contradictory countdown."""
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 300000,
                       "mainsFailSinceMs": 120000, "manualOverride": False,
                       "mainsReturnSuspect": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._esp32_state[flag] = True
    pm._pve_probe = lambda: ("up", 100, "1m")
    text = pm.cmd_status()
    assert "Auto-shutdown in" not in text, text
    assert "100%" not in text, text
    assert "Shutting down" in text, text


def test_status_normal_countdown_still_renders_bar(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": True, "fw": "V9.0",
                       "mainsDelayMs": 300000, "mainsDelayEffectiveMs": 300000,
                       "mainsFailSinceMs": 60000, "manualOverride": False,
                       "mainsReturnSuspect": False,
                       "sdMains": False, "sdWAN": False, "sdManual": False}
    pm._pve_probe = lambda: ("up", 100, "1m")
    text = pm.cmd_status()
    assert "Auto-shutdown in" in text and "<code>" in text, text


@pytest.mark.parametrize("phase", [1, 2])
def test_on_while_wake_in_progress_does_not_resend(pm, phase):
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": True, "sdWAN": False, "sdManual": False,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0,
                       "wakePhase": phase}
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    pm._pve_probe = lambda: ("down", None, "Offline")
    reply = pm.handle_command("/on", None)
    assert "Already waking" in reply and "onfirmation follows" in reply, reply
    assert "signal sent" not in reply.lower(), reply
    assert sent == [], f"duplicate wake must be skipped: {sent}"


@pytest.mark.parametrize("counting", [False, True])
def test_on_with_shutdown_flags_sends_wake_not_override(pm, counting):
    """Flags set (down or shutting down) take priority over countdown override."""
    pm._esp32_state = {"mainsUp": False, "wanUp": True,
                       "sdMains": True, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 120000 if counting else 0,
                       "wanFailSinceMs": 0}
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    pm._pve_probe = lambda: ("up", 100, "1m")
    reply = pm.handle_command("/on", None)
    assert "Wake commanded" in reply, reply
    assert "stays up" not in reply and "Override sent" not in reply, reply
    assert sent == [{"cmd": "wake"}], sent


@pytest.mark.parametrize("prox", ["up", "down", "unknown"])
def test_on_with_flags_is_honest_for_each_pve_state(pm, prox):
    pm._esp32_state = {"mainsUp": True, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": True,
                       "mainsFailSinceMs": 0, "wanFailSinceMs": 0}
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    pm._pve_probe = lambda: (prox, None if prox != "up" else 100, "x")
    reply = pm.handle_command("/on", None)
    assert "Wake commanded" in reply and "onfirmation follows" in reply, reply
    assert "few minutes" in reply, reply
    assert "signal sent" not in reply.lower(), reply
    if prox == "unknown":
        assert "API unreachable" in reply, reply
    assert sent == [{"cmd": "wake"}], sent


def test_on_override_online_still_applies_when_no_flags(pm):
    pm._esp32_state = {"mainsUp": False, "wanUp": True,
                       "sdMains": False, "sdWAN": False, "sdManual": False,
                       "manualOverride": False,
                       "mainsFailSinceMs": 120000, "wanFailSinceMs": 0}
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    pm._pve_probe = lambda: ("up", 100, "1m")
    reply = pm.handle_command("/on", None)
    assert "Override sent" in reply and "stays up" in reply, reply
    assert sent == [{"cmd": "wake"}], sent


@pytest.mark.parametrize("arg", [None, "", "   "])
def test_delay_command_no_arg_returns_usage_without_esp(pm, arg):
    pm._esp32_state = {"mainsDelayMs": 420000, "wanTimeoutMs": 900000}
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    for cmd, flag, lo, hi, cur in (
        ("/mainsdelay", "mainsdelay", "1", "720", "7"),
        ("/wantimeout", "wantimeout", "5", "120", "15"),
    ):
        before_calls = len(pm._tg_send_msg_calls)
        reply = pm.handle_command(cmd, arg)
        assert f"/{flag} <{lo}–{hi}|reset>" in reply, reply
        assert f"current: {cur} min" in reply, reply
        assert len(pm._tg_send_msg_calls) == before_calls, "must not send waiting message"
    assert sent == [], f"no-arg must not call ESP: {sent}"


def test_delay_command_reset_case_and_whitespace(pm):
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True
    assert pm.handle_command("/mainsdelay", "  ReSeT ") is None
    assert pm.handle_command("/wantimeout", " reset ") is None
    assert sent == [{"cmd": "mainsdelay", "minutes": 5},
                    {"cmd": "wantimeout", "minutes": 10}], sent


def test_repeated_delay_command_supersedes_old_waiting(pm):
    sent = []
    pm._esp_command = lambda cmd: sent.append(cmd) or True

    def run():
        assert pm.handle_command("/mainsdelay", "10") is None
        return dict(pm._pending_conf["mainsdelay"])

    first = run()
    assert first["mins"] == 10
    assert pm.handle_command("/mainsdelay", "12") is None
    with pm._pending_conf_lock:
        current = dict(pm._pending_conf["mainsdelay"])
    assert current["mins"] == 12 and current["message_id"] != first["message_id"], current
    old_edits = [c for c in pm._tg_edit_msg_calls
                 if c[0] == "edit" and c[1] == first["message_id"]]
    assert old_edits and "Superseded by newer request" in old_edits[-1][2], old_edits
    # confirming the newer request edits only the newer live message
    pm.process_event("mains_delay_set", 9,
                     {"event": "mains_delay_set", "data": "12min"})
    conf_edits = [c for c in pm._tg_edit_msg_calls
                  if c[0] == "edit" and c[1] == current["message_id"]]
    assert conf_edits and "12 min" in conf_edits[-1][2], conf_edits
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    # persisted file also no longer holds the old request
    raw = pm._load_json(pm.PENDING_CONF_FILE, [])
    assert raw == [], raw


def test_pending_confirmation_persists_and_restores_after_restart(pm):
    pm._esp_command = lambda cmd: True
    assert pm.handle_command("/mainsdelay", "15") is None
    with pm._pending_conf_lock:
        original = dict(pm._pending_conf["mainsdelay"])
    pm._pending_conf.clear()
    pm._load_pending_conf()
    with pm._pending_conf_lock:
        restored = dict(pm._pending_conf["mainsdelay"])
    assert restored["message_id"] == original["message_id"]
    assert restored["mins"] == 15 and restored["human"] == "15 min"
    assert restored["sent"] == original["sent"]


def test_restored_pending_expires_after_90s(pm):
    pm._esp_command = lambda cmd: True
    assert pm.handle_command("/mainsdelay", "15") is None
    with pm._pending_conf_lock:
        sent_at = pm._pending_conf["mainsdelay"]["sent"]
        mid = pm._pending_conf["mainsdelay"]["message_id"]
    pm._pending_conf.clear()
    pm._load_pending_conf()
    pm._expire_pending_confirmations(now=sent_at + 91)
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    edits = [c for c in pm._tg_edit_msg_calls if c[0] == "edit" and c[1] == mid]
    assert edits and "not confirmed" in edits[-1][2], edits


def test_confirmation_edit_failure_falls_back_to_fresh_send(pm):
    pm._esp_command = lambda cmd: True
    assert pm.handle_command("/mainsdelay", "12") is None
    pm.tg_edit_msg_fail = True
    pm.process_event("mains_delay_set", 1,
                     {"event": "mains_delay_set", "data": "12min"})
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    sends = [c[1] for c in pm._tg_send_msg_calls if c[0] == "send"]
    assert any("delay confirmed" in t and "12 min" in t for t in sends), sends
    with pm._notify_lock:
        assert pm._info_pending is None, "fallback sent, no duplicate summary"


def test_confirmation_total_edit_and_send_failure_falls_through(pm, wait_for):
    pm._esp_command = lambda cmd: True
    assert pm.handle_command("/mainsdelay", "12") is None
    pm.tg_edit_msg_fail = True
    pm.tg_send_msg_fail = True
    pm.process_event("mains_delay_set", 1,
                     {"event": "mains_delay_set", "data": "12min"})
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    assert wait_for(lambda: pm._info_pending is not None
                    and any("Power Delay Updated" in t
                            for t in pm._info_pending["events"])), pm._info_pending


def test_confirmation_after_expiry_falls_through_to_info(pm, wait_for):
    pm._esp_command = lambda cmd: True
    assert pm.handle_command("/mainsdelay", "12") is None
    with pm._pending_conf_lock:
        sent_at = pm._pending_conf["mainsdelay"]["sent"]
    pm._expire_pending_confirmations(now=sent_at + 91)
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    pm._tg_edit_msg_calls.clear()
    pm.process_event("mains_delay_set", 1,
                     {"event": "mains_delay_set", "data": "12min"})
    assert pm._tg_edit_msg_calls == [], "expired request must not edit as confirmed"
    assert wait_for(lambda: pm._info_pending is not None
                    and any("Power Delay Updated" in t
                            for t in pm._info_pending["events"])), pm._info_pending


def test_malformed_pending_conf_file_does_not_crash(pm):
    with open(pm.PENDING_CONF_FILE, "w") as f:
        f.write("{not valid json")
    pm._load_pending_conf()
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    with open(pm.PENDING_CONF_FILE, "w") as f:
        f.write('[1, "x", {"cmd": "mainsdelay", "message_id": "bad"},'
                ' {"cmd": "unknown", "message_id": 3, "sent": 1}]')
    pm._load_pending_conf()
    with pm._pending_conf_lock:
        assert pm._pending_conf == {}
    pm._expire_pending_confirmations()


def test_status_no_sensor_skips_pve_probe(pm):
    calls = []
    pm._esp32_state = {}
    pm._pve_probe = lambda: calls.append(1) or ("up", 1, "0m")
    text = pm.cmd_status()
    assert "Sensor offline" in text, text
    assert calls == [], "offline /status must not wait for PVE probe"
    assert pm.handle_command("/status", None) == text
    assert calls == []
