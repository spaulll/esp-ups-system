"""Shared fixtures for testing the Pi brain (ups-monitor.py) in isolation.

The module is loaded from injected source with synthetic credentials, safe
network defaults, a fresh temp STATE_DIR per test, and captured Telegram
stubs: no hardware, no real Telegram/ntfy/PVE/ESP traffic, and no reads or
writes under /var/lib/ups-monitor or /var/log.
"""
import logging
import os
import subprocess
import threading
import time
import types
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PI_MODULE = os.path.join(ROOT, "pi", "ups-monitor.py")

# Synthetic values only. The loader never inherits real credential env vars.
TEST_ENV = {
    "TG_BOT_TOKEN": "1234567890:TEST",
    "TG_CHAT_ID": "123456789",
    "TG_OWNER_ID": "",
    "TG_PROXY": "",
    "NTFY_URL": "http://10.10.10.241",
    "NTFY_TOPIC": "ups",
    "NOTIFY_TOKEN": "testtoken",
    "ESP32_IP": "192.168.0.178",
    "PROXMOX_IP": "192.168.0.50",
    "PROXMOX_NODE": "prox",
    "PVE_TOKEN": "dummy-pve-token",
    "MAINS_DELAY_MIN": "5",
    "WAN_TIMEOUT_MIN": "10",
}

# State file constants rebound into the per-test temp directory.
STATE_FILES = {
    "SEQ_FILE": "last-seq.json",
    "TG_OFFSET": "tg-offset.json",
    "MISSED_FILE": "missed-ledger.json",
    "COUNTERS_FILE": "daily-counters.json",
    "OUTAGE_FILE": "outage.json",
    "HISTORY_FILE": "outage-history.json",
    "MAINS_STABLE_FILE": "mains-stable.json",
}


def _load_pi_module():
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    env.update(TEST_ENV)

    r = subprocess.run(
        ["python3", os.path.join(ROOT, "scripts", "inject.py"), PI_MODULE],
        capture_output=True, text=True, env=env,
    )
    assert r.returncode == 0, f"inject failed: {r.stderr}"

    # main() configures logging; importing the module must never touch
    # /var/log or any host path.
    mod = types.ModuleType("upsmonitor")
    mod.__dict__.setdefault("__name__", "upsmonitor")
    with mock.patch.object(logging, "basicConfig"):
        exec(compile(r.stdout, "upsmonitor", "exec"), mod.__dict__)
    mod.log.handlers.clear()
    mod.log.addHandler(logging.NullHandler())
    mod.log.propagate = False
    return mod


def _bind_state_dir(mod, directory):
    """Point every module state path at a fresh temp directory."""
    os.makedirs(directory, exist_ok=True)
    mod.STATE_DIR = directory
    for attr, filename in STATE_FILES.items():
        setattr(mod, attr, os.path.join(directory, filename))
    # Rebase any additional *_FILE constant (e.g. future phases' state files)
    # so no test can touch /var/lib or /var/log on the host.
    for attr in dir(mod):
        if attr.endswith("_FILE") and attr not in STATE_FILES:
            val = getattr(mod, attr)
            if isinstance(val, str):
                setattr(mod, attr, os.path.join(directory, os.path.basename(val)))


def _install_safe_defaults(mod):
    """Replace every hardware/network boundary with a deterministic stub."""
    mod._esp_state = lambda: None
    mod._esp_events = lambda since: []
    mod._esp_command = lambda cmd_dict: False
    mod._pve_probe = lambda: ("unknown", None, "Unavailable")
    mod._wan_probe_ip = lambda timeout=5: False
    mod._wan_probe_web = lambda timeout=5: False


def _install_tg_stubs(mod):
    mod._tg_send_msg_calls = []
    mod._tg_edit_msg_calls = []
    mod._tg_del_msg_calls = []
    mod.tg_send_msg_fail = False
    mod.tg_edit_msg_fail = False
    mod.tg_del_msg_fail = False
    mod._tg_next_msg_id = 42

    def _tg_send_msg(text):
        mod._tg_send_msg_calls.append(("send", text))
        if mod.tg_send_msg_fail:
            return None
        mid = mod._tg_next_msg_id
        mod._tg_next_msg_id += 1
        return mid

    def _tg_edit_msg(mid, text):
        mod._tg_edit_msg_calls.append(("edit", mid, text))
        return not mod.tg_edit_msg_fail

    def _tg_del_msg(mid):
        mod._tg_del_msg_calls.append(("delete", mid))
        return not mod.tg_del_msg_fail

    mod._tg_send_msg = _tg_send_msg
    mod._tg_edit_msg = _tg_edit_msg
    mod._tg_del_msg = _tg_del_msg


class _FakeTime:
    """Controllable stand-in for the module's `time` global."""

    def __init__(self, real_time, start=None):
        self._real = real_time
        self._now = real_time.time() if start is None else float(start)

    @property
    def now(self):
        return self._now

    def set(self, value):
        self._now = float(value)

    def advance(self, seconds):
        self._now += float(seconds)

    def time(self):
        return self._now

    def sleep(self, seconds):
        self._real.sleep(seconds)

    def strftime(self, fmt, t=None):
        return self._real.strftime(
            fmt, self._real.localtime(self._now if t is None else t))

    def localtime(self, secs=None):
        return self._real.localtime(self._now if secs is None else secs)

    def monotonic(self):
        return self._real.monotonic()

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture(scope="session")
def pm(tmp_path_factory):
    """Loaded, stubbed Pi-brain module with a live notification worker."""
    mod = _load_pi_module()

    mod.delivered = []
    mod.tg_fail = False
    mod.ntfy_fail = False

    def _tg_send(text):
        if mod.tg_fail:
            raise OSError("telegram unreachable")
        mod.delivered.append(("tg", text))
        return True

    def _ntfy_send(text, urgent=False, tg_failed=False):
        if mod.ntfy_fail:
            return False
        mod.delivered.append(("ntfy", text, urgent, tg_failed))
        return True

    mod._tg_send = _tg_send
    mod._ntfy_send = _ntfy_send
    _install_safe_defaults(mod)
    _install_tg_stubs(mod)
    _bind_state_dir(mod, str(tmp_path_factory.mktemp("ups-state")))

    mod._test_defaults = {
        "time": mod.time,
        "TG_OWNER_ID": mod.TG_OWNER_ID,
        "_esp_state": mod._esp_state,
        "_esp_events": mod._esp_events,
        "_esp_command": mod._esp_command,
        "_pve_probe": mod._pve_probe,
        "_wan_probe_ip": mod._wan_probe_ip,
        "_wan_probe_web": mod._wan_probe_web,
        "_tg_send": mod._tg_send,
        "_ntfy_send": mod._ntfy_send,
        "_tg_send_msg": mod._tg_send_msg,
        "_tg_edit_msg": mod._tg_edit_msg,
        "_tg_del_msg": mod._tg_del_msg,
    }
    mod._test_taxonomy = dict(mod.EVENT_TAXONOMY)

    # single worker for the whole session — avoids double-delivery races
    t = threading.Thread(target=mod._notify_worker, daemon=True)
    t.start()
    mod._worker_thread = t
    return mod


@pytest.fixture(autouse=True)
def _clean(pm, tmp_path):
    """Reset stubs and in-memory state, with fresh temp state files."""
    for name, value in pm._test_defaults.items():
        setattr(pm, name, value)
    pm.EVENT_TAXONOMY.clear()
    pm.EVENT_TAXONOMY.update(pm._test_taxonomy)
    _bind_state_dir(pm, str(tmp_path / "state"))

    pm.delivered.clear()
    pm.tg_fail = False
    pm.ntfy_fail = False
    pm.tg_send_msg_fail = False
    pm.tg_edit_msg_fail = False
    pm.tg_del_msg_fail = False
    pm._tg_next_msg_id = 42
    pm._tg_send_msg_calls.clear()
    pm._tg_edit_msg_calls.clear()
    pm._tg_del_msg_calls.clear()

    pm._esp32_state.clear()
    pm._esp_state_ts = 0.0
    pm._last_seq = 0
    pm._seq_loaded = False
    pm._commands_registered = False
    pm._commands_register_retry_at = 0.0
    pm._mains_last_change = None
    pm._mains_last_src = None
    pm._last_mains_down_at = None
    pm._last_mains_downtime_sec = None
    pm._wan_confirmed = False
    pm._wan_pending = None
    pm._offline_verify_at = 0.0
    pm._sensor_dead_since = None
    pm._sensor_blind_announced = False
    pm._daily_counters = {"date": pm._today(), "mains_down": 0,
                          "shutdowns": 0, "blips": 0}
    pm._status_msg_id = None
    pm._status_last_sent = 0.0
    pm._cd_msg_id = None
    pm._cd_last_sent = 0.0
    with pm._notify_lock:
        pm._notify_queue.clear()
        pm._info_pending = None
    with pm._pending_conf_lock:
        pm._pending_conf.clear()
    with pm._hb_lock:
        pm._heartbeats.clear()
    yield


@pytest.fixture
def clock(pm):
    """Replace the module's time global with a controllable clock."""
    real = pm.time
    fake = _FakeTime(real)
    pm.time = fake
    try:
        yield fake
    finally:
        pm.time = real


def stub_esp(pm, state=None, events=None):
    """Replace ESP client functions with canned data."""
    pm._esp_state_orig = pm._esp_state
    pm._esp_events_orig = pm._esp_events
    pm._esp_state = (lambda: state) if state is not None else (lambda: None)
    pm._esp_events = (lambda since: [e for e in (events or []) if e.get("seq", 0) > since])


@pytest.fixture
def wait_for(pm):
    """Poll a predicate (with worker nudges) until it passes or timeout."""
    def _wait(predicate, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            pm._notify_worker_wake()
            time.sleep(0.05)
        return predicate()
    return _wait
