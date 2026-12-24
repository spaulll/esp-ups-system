#!/usr/bin/env python3
"""
UPS Monitor v2 — Pi brain (control plane only, never mutates state).

The ESP32 is the single source of truth. This process:
  - reconciles /state + /events?since= from the ESP32 every 15s
  - receives fast-path webhook nudges on :9997 (auth'd, idempotent)
  - notifies via Telegram with ntfy fallback
  - answers commands (/status /diag /on /off /mainsdelay /wantimeout)

Self-contained: deploy-pi.sh injects creds into the pushed copy at deploy
time. The Pi has no .env and no EnvironmentFile — creds are embedded here.
"""
import errno
import hmac
import html
import json
import logging
import os
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import http.client
import http.server

# ===================== CONFIG (injected at deploy time) =====================
ESP32_IP           = "__ESP32_IP__"
ESP32_PORT         = 80
POLL_INTERVAL      = 15
ESP32_TIMEOUT      = 10
SENSOR_DEAD_SEC    = 45          # unreachable this long -> sensor_blind alert

PROXMOX_IP         = "__PROXMOX_IP__"
PROXMOX_PORT       = 8006
PROXMOX_NODE       = "__PROXMOX_NODE__"
PVE_TOKEN          = "__PVE_TOKEN__"
PVE_TIMEOUT        = 6
PVE_OFFLINE_CONSECUTIVE = 2   # consecutive 'down' probes before "Confirmed Offline"

TG_BOT_TOKEN       = "__TG_BOT_TOKEN__"
TG_CHAT_ID         = "__TG_CHAT_ID__"
# Optional: numeric Telegram user ID allowed to issue commands. Empty
# (default) = any member of TG_CHAT_ID may issue commands.
TG_OWNER_ID        = "__TG_OWNER_ID__"
if TG_OWNER_ID.startswith("__") and TG_OWNER_ID.endswith("__"):
    TG_OWNER_ID = ""   # unfilled placeholder -> owner check disabled
TG_POLL_TIMEOUT    = 30   # long-poll wait: idle getUpdates re-issues (and re-resolves
                           # api.telegram.org) this often; Telegram still returns
                           # instantly when a command arrives, so no latency cost
TG_PROXY          = "__TG_PROXY__"

NTFY_URLS          = ["__NTFY_URL__"]
NTFY_TOPIC         = "__NTFY_TOPIC__"
NTFY_TIMEOUT       = 6

NOTIFY_TOKEN       = "__NOTIFY_TOKEN__"
WEBHOOK_PORT       = 9997

MAINS_DELAY_DEFAULT_MIN = int("__MAINS_DELAY_MIN__")
WAN_TIMEOUT_DEFAULT_MIN = int("__WAN_TIMEOUT_MIN__")
INFO_COALESCE_SEC       = 90      # info events batch into one summary

STATE_DIR    = "/var/lib/ups-monitor"
SEQ_FILE     = os.path.join(STATE_DIR, "last-seq.json")
TG_OFFSET    = os.path.join(STATE_DIR, "tg-offset.json")
MISSED_FILE  = os.path.join(STATE_DIR, "missed-ledger.json")
COUNTERS_FILE = os.path.join(STATE_DIR, "daily-counters.json")
OUTAGE_FILE  = os.path.join(STATE_DIR, "outage.json")
HISTORY_FILE = os.path.join(STATE_DIR, "outage-history.json")
MAINS_STABLE_FILE = os.path.join(STATE_DIR, "mains-stable.json")
PENDING_CONF_FILE = os.path.join(STATE_DIR, "pending-confirmations.json")
LIVE_MSG_FILE = os.path.join(STATE_DIR, "live-messages.json")
HISTORY_MAX  = 10
# Sub-WAN_ALERT_MIN_SEC restores are local TCP flaps, not user-meaningful
# outages (DNS hiccups, single-poll blips). Dropped silently — never notified,
# never recorded in /history.
WAN_ALERT_MIN_SEC = 60
# Send/edit/delete must not reuse the 35s long-poll timeout: with Telegram
# blackholed, a few queued alerts would starve the notify heartbeat and get
# the service watchdog-restarted (losing the RAM queue).
TG_SEND_TIMEOUT = 10
# A Pi-probed WAN confirm is pending until the ESP confirms via a wan_down
# event or /state's confirmed field; bounded so a lost confirm cannot wedge.
WAN_CONFIRM_PENDING_TTL = 120
# Per-target budget for the Pi-side WAN double-check (IP probe + web probe
# run sequentially, so a suspect costs at most ~2x this on the reconciler).
WAN_PROBE_TIMEOUT = 5
LOG_FILE     = "/var/log/ups-monitor.log"
# ============================================================================


class _SecureFileHandler(logging.FileHandler):
    """FileHandler that creates and keeps LOG_FILE root-only (0600).

    logrotate's copytruncate preserves that mode across rotations; tightening
    on every open also repairs logs left world-readable by older versions.
    """

    def _open(self):
        fd = os.open(self.baseFilename,
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding)


def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[_SecureFileHandler(LOG_FILE), logging.StreamHandler()],
    )


log = logging.getLogger(__name__)

if TG_PROXY and TG_PROXY.startswith("socks"):
    try:
        import socks  # noqa: F401
    except ImportError:
        log.error("TG_PROXY set but PySocks missing — disabling proxy")
        TG_PROXY = None

# ===================== SHARED STATE =====================
_lock        = threading.Lock()
_esp32_state = {}
_last_seq    = 0
_seq_loaded  = False   # True only when a valid on-disk sequence was loaded
_sensor_dead_since = None
# True once a sensor_blind has actually been announced for the current
# outage. A single missed /state poll arms _sensor_dead_since but stays
# silent — sensor_back fires only if the user was told we were blind,
# otherwise every transient WiFi/ESP hiccup produces a confusing "Back"
# with no preceding "Blind".
_sensor_blind_announced = False
_daily_counters = {"date": None, "mains_down": 0, "shutdowns": 0, "blips": 0}

# outage tracking for the online confirmation: mains_down stamps the start,
# mains_restored stashes its downtimeMs as fallback (firmware skips the
# restored event while the node is down, so the wake path usually needs the
# computed start->online span). Consumed once by the online verify.
_last_mains_down_at = None
_last_mains_downtime_sec = None

# Wall-clock of the last CONFIRMED mains transition (mains_down or
# mains_restored, i.e. GPIO stable ≥3s — blips excluded). Persisted to
# MAINS_STABLE_FILE: the ESP's own age is RAM-only and resets on every
# reboot/OTA, so /diag's "last change" needs a Pi-side stamp to survive.
# Stamped at event-processing time (replay included — bounded skew).
_mains_last_change = None
_mains_last_src = None
# Poll skew budget for the reconcile heal below (poll is 15s + jitter).
_STABLE_SKEW_SEC = 30

# WAN double-check bookkeeping. `_wan_confirmed` is True only once the ESP
# has confirmed the current WAN outage (wan_down event or /state latch) and
# we alerted/opened history. `_wan_pending` is a bounded probe->confirm
# handoff: both Pi probes failed and we asked the ESP to confirm, but the
# ESP has not confirmed yet (no alert/history/latch until it does). Pending
# is cleared by wan_cleared / wan_restored / esp_booted / online_confirmed,
# the next suspect, or a 120s TTL. `_wan_confirmed` is cleared by
# wan_restored / wan_cleared / esp_booted / online_confirmed.
_wan_confirmed = False
_wan_pending = None

# Guards against duplicate PVE offline verification when a retry event and a
# fresh shutdown_*_start race (or replay in the same reconcile batch).
OFFLINE_VERIFY_DEDUPE_SEC = 30
_offline_verify_at = 0.0

# Firmware MAX_WOL counts WOL re-sends AFTER the initial burst: 1 initial
# burst + up to 5 re-sends (6 bursts total) before wake_failed.
WOL_MAX_RESENDS = 5

# notification engine
_notify_queue = []          # list of (event_key, class, payload_dict)
_notify_lock  = threading.Lock()
_info_pending = None        # {events: [..], since: ts, notify_at: ts}

# live countdown updater
_cd_last_sent = 0.0         # last time we pushed a live countdown update
_cd_msg_id = None           # message_id of the single live countdown card
_esp_state_ts = 0.0         # wall-clock when _esp32_state was last refreshed

# live /status reply (edited in place while a countdown runs)
_status_msg_id = None
_status_last_sent = 0.0

# pending live-command confirmations: cmd -> {"message_id","label","human","mins","sent"}
# Persisted to PENDING_CONF_FILE so a restart mid-command can still flip the
# waiting message to failed/confirmed instead of leaving it waiting forever.
_pending_conf = {}
_pending_conf_lock = threading.Lock()

# ===================== FILE PERSISTENCE =====================
def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

def _save_json(path, data):
    # Unique temp file per write: several threads persist the same files
    # (history, live ids), and a shared "<path>.tmp" could interleave bytes.
    tmp = None
    try:
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    except Exception as e:
        log.warning(f"failed to persist {path}: {e}")
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _persist_pending_conf_locked():
    """Persist pending confirmations; caller must hold _pending_conf_lock."""
    entries = []
    for cmd, conf in _pending_conf.items():
        if not isinstance(conf, dict):
            continue
        entries.append({
            "cmd": cmd,
            "message_id": conf.get("message_id"),
            "label": conf.get("label", "power" if cmd == "mainsdelay" else "internet"),
            "human": conf.get("human", ""),
            "mins": conf.get("mins"),
            "sent": conf.get("sent", 0),
        })
    _save_json(PENDING_CONF_FILE, entries)


def _load_pending_conf():
    """Restore pending confirmations after restart; malformed files -> empty."""
    loaded = {}
    try:
        raw = _load_json(PENDING_CONF_FILE, [])
    except Exception:
        raw = []
    if isinstance(raw, dict):
        items = []
        if "cmd" in raw:
            items = [raw]
        else:
            for cmd, conf in raw.items():
                if isinstance(conf, dict):
                    item = dict(conf)
                    item.setdefault("cmd", cmd)
                    items.append(item)
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    for item in items:
        try:
            if not isinstance(item, dict):
                continue
            cmd = item.get("cmd")
            if cmd not in ("mainsdelay", "wantimeout"):
                continue
            mid = item.get("message_id")
            if not isinstance(mid, int) or isinstance(mid, bool):
                continue
            sent = float(item.get("sent", 0))
            mins = int(item.get("mins", 0))
            if sent <= 0 or sent > time.time() + 300:
                continue
            label = item.get("label")
            if not isinstance(label, str) or not label:
                label = "power" if cmd == "mainsdelay" else "internet"
            human = item.get("human")
            if not isinstance(human, str) or not human:
                human = f"{mins} min"
            loaded[cmd] = {"message_id": mid, "label": label, "human": human,
                           "mins": mins, "sent": sent}
        except Exception:
            continue
    with _pending_conf_lock:
        _pending_conf.clear()
        _pending_conf.update(loaded)


def _save_live_msgs():
    """Persist live countdown/status message ids for restart cleanup/adopt."""
    try:
        with _lock:
            data = {"cd_msg_id": _cd_msg_id, "status_msg_id": _status_msg_id}
        _save_json(LIVE_MSG_FILE, data)
    except Exception as e:
        log.warning(f"failed to persist live message ids: {e}")


def _load_live_msgs():
    """Restore live message ids after a restart (malformed file -> blank)."""
    global _cd_msg_id, _status_msg_id, _cd_last_sent, _status_last_sent
    try:
        data = _load_json(LIVE_MSG_FILE, {})
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    def _mid(v):
        return v if isinstance(v, int) and not isinstance(v, bool) else None
    with _lock:
        _cd_msg_id = _mid(data.get("cd_msg_id"))
        _status_msg_id = _mid(data.get("status_msg_id"))
        _cd_last_sent = 0.0
        _status_last_sent = 0.0

def _safe_nonneg_int(value):
    """Best-effort non-negative int from persisted JSON; None if malformed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not (value == value) or value in (float("inf"), float("-inf")):
            return None
        if not value.is_integer():
            return None
        n = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or not re.fullmatch(r"\+?\d+", text):
            return None
        try:
            n = int(text)
        except Exception:
            return None
    else:
        return None
    return n if n >= 0 else None


def _load_seq():
    """Load last processed ESP seq; corrupt/wrong-shape -> 0 (unseeded)."""
    global _last_seq, _seq_loaded
    data = _load_json(SEQ_FILE, None)
    seq = _safe_nonneg_int(data.get("seq")) if isinstance(data, dict) else None
    if seq is None:
        _last_seq = 0
        _seq_loaded = False
    else:
        _last_seq = seq
        _seq_loaded = True


def _save_seq():
    global _seq_loaded
    _seq_loaded = True
    _save_json(SEQ_FILE, {"seq": _last_seq})


def _load_tg_offset():
    data = _load_json(TG_OFFSET, None)
    offset = (_safe_nonneg_int(data.get("offset"))
              if isinstance(data, dict) else None)
    return 0 if offset is None else offset


def _save_tg_offset(offset):
    _save_json(TG_OFFSET, {"offset": offset})


def _load_missed():
    """Missed-notification ledger; malformed shapes reset to empty."""
    data = _load_json(MISSED_FILE, None)
    if not isinstance(data, dict):
        return {"missed": []}
    entries = data.get("missed")
    if not isinstance(entries, list):
        return {"missed": []}
    clean = [e for e in entries if isinstance(e, dict)]
    return {"missed": clean[-50:]}


def _append_missed(entry):
    data = _load_missed()
    data["missed"].append(entry)
    data["missed"] = data["missed"][-50:]
    _save_json(MISSED_FILE, data)

def _today():
    return time.strftime("%Y-%m-%d")


def _counters_current():
    """Return today's counters, rolling over at midnight even before the
    first bump of the new day (display must never show yesterday's numbers)."""
    global _daily_counters
    with _lock:
        if _daily_counters.get("date") != _today():
            _daily_counters = {"date": _today(), "mains_down": 0,
                               "shutdowns": 0, "blips": 0}
        return dict(_daily_counters)

def _load_counters():
    global _daily_counters
    data = _load_json(COUNTERS_FILE, None)
    if isinstance(data, dict) and data.get("date") == _today():
        def _ct(key):
            n = _safe_nonneg_int(data.get(key))
            return n if n is not None else 0
        _daily_counters = {"date": _today(), "mains_down": _ct("mains_down"),
                           "shutdowns": _ct("shutdowns"), "blips": _ct("blips")}
    else:
        _daily_counters = {"date": _today(), "mains_down": 0, "shutdowns": 0, "blips": 0}

def _bump_counter(key, amount=1):
    global _daily_counters
    try:
        n = int(amount)
    except Exception:
        n = 1
    if n < 1:
        n = 1
    with _lock:
        if _daily_counters.get("date") != _today():
            _daily_counters = {"date": _today(), "mains_down": 0, "shutdowns": 0, "blips": 0}
        _daily_counters[key] = _daily_counters.get(key, 0) + n
        _save_json(COUNTERS_FILE, _daily_counters)

def _parse_blip_count(data):
    """Blip batch size from '2x' (event dict or raw value); fallback 1."""
    try:
        raw = data.get("data") if isinstance(data, dict) else data
        n = int(str(raw).strip().rstrip("xX"))
        return n if n > 0 else 1
    except Exception:
        return 1

# ===================== SYSTEMD WATCHDOG (sd_notify) =====================
def _sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except Exception as e:
        log.debug(f"sd_notify failed: {e}")

def watchdog_thread():
    while True:
        stale = _watchdog_stale()
        if stale:
            # Withhold the systemd heartbeat so WatchdogSec=90 restarts us.
            # A wedged loop previously went unnoticed forever (the notify
            # below fired even with every worker dead).
            log.error(f"watchdog: stale threads {stale} — withholding sd_notify")
        else:
            _sd_notify("WATCHDOG=1")
        time.sleep(30)

# ===================== THREAD LIVENESS =====================
# Loops beat each iteration; the watchdog withholds its systemd heartbeat
# while any loop is stale, so a wedged telegram/reconciler/notify/countdown
# thread gets restarted instead of silently wedged. The webhook server is
# request-driven (idle = healthy), so it is deliberately not tracked here.
_hb_lock = threading.Lock()
_heartbeats = {}
WATCHDOG_STALE_SEC = 120


def _beat(name):
    with _hb_lock:
        _heartbeats[name] = time.time()


def _watchdog_stale(now=None, stale_after=WATCHDOG_STALE_SEC):
    """Names of loop threads with no recent heartbeat (missing = stale)."""
    now = now if now is not None else time.time()
    with _hb_lock:
        beats = dict(_heartbeats)
    return [n for n in ("reconciler", "telegram", "notify", "countdown")
            if beats.get(n) is None or now - beats[n] > stale_after]

# ===================== HTTP HELPERS =====================
def _urlopen(url, timeout=5, data=None, method="GET"):
    req = urllib.request.Request(url, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode()

def _https_get_insecure(host, port, path, timeout=5, headers=None):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    try:
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read().decode()
    finally:
        conn.close()

# ===================== PVE / PROXMOX =====================
_PVE_DOWN_ERRNOS = {
    errno.ECONNREFUSED, errno.ETIMEDOUT, errno.ENETUNREACH,
    errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN,
}


def _pve_error_means_down(exc):
    """True only for connection-refused/timeout/no-route-style errors.

    SSL/certificate failures, protocol errors, resets/aborts and generic
    HTTP exceptions mean the API is unhappy — never proof the node is off.
    """
    if isinstance(exc, ssl.SSLError):
        return False
    if isinstance(exc, (ConnectionRefusedError, TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, ConnectionError):
        # Reset/aborted/broken-pipe: unknown, not proof of "Confirmed Offline".
        return False
    if isinstance(exc, OSError):
        code = getattr(exc, "errno", None)
        if code in _PVE_DOWN_ERRNOS:
            return True
        if code is None:
            # e.g. plain OSError("no route") without an errno attached
            msg = str(exc).lower()
            return any(k in msg for k in ("no route", "unreachable", "timed out"))
        return False
    return False


def _pve_probe():
    """Returns (status, uptime_sec, uptime_str); status ∈ up/down/unknown.

    API-only, never TCP-only. 'down' only when the API is unreachable in
    ways that mean the node is powered off (connection refused / timeout /
    no route). HTTP 401/403/5xx, SSL/protocol errors, connection resets and
    garbage responses are 'unknown' — the node may well be up and the API
    just unhappy.
    """
    try:
        path = f"/api2/json/nodes/{PROXMOX_NODE}/status"
        status, body = _https_get_insecure(
            PROXMOX_IP, PROXMOX_PORT, path, timeout=PVE_TIMEOUT,
            headers={"Authorization": PVE_TOKEN})
        if status == 200:
            data = json.loads(body)
            secs = int(data.get("data", {}).get("uptime", -1))
            if secs < 0:
                return "unknown", None, "Unavailable"
            return "up", secs, fmt_uptime(secs)
        if status in (401, 403):
            return "unknown", None, "Unauthorized"
        return "unknown", None, "Unavailable"
    except Exception as e:
        if _pve_error_means_down(e):
            log.debug(f"pve probe: node unreachable ({e})")
            return "down", None, "Offline"
        log.debug(f"pve probe: unknown failure ({e})")
        return "unknown", None, "Unavailable"

def fmt_uptime(secs):
    if secs is None or secs < 0:
        return "Unavailable"
    d, rem = divmod(int(secs), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d: parts.append(f"{d}d")
    if h: parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)

def fmt_downtime(secs):
    secs = int(max(0, secs))
    if secs < 60:
        return f"{secs}s"
    m, s = divmod(secs, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"

def _human_reason(label):
    """Map internal trigger names to plain-language Reason lines.

    Verification messages used to expose raw event keys
    ("Trigger: shutdown_mains_start") — cryptic on a phone. This keeps
    the cause but in human words, with the live delay so "more than
    X min" always matches the configured threshold.
    """
    try:
        with _lock:
            s = dict(_esp32_state)
    except Exception:
        s = {}
    if label == "shutdown_mains_start":
        mins = None
        for key in ("mainsDelayEffectiveMs", "mainsDelayMs"):
            try:
                raw = s.get(key)
                if raw is not None and not isinstance(raw, bool):
                    n = int(float(raw) // 60000)
                    if n > 0:
                        mins = max(1, n)
                        break
            except Exception:
                continue
        if mins is None:
            mins = MAINS_DELAY_DEFAULT_MIN
        return f"Reason: Mains power was down for more than {mins} min"
    if label == "shutdown_wan_start":
        mins = None
        try:
            raw = s.get("wanTimeoutMs")
            if raw is not None and not isinstance(raw, bool):
                n = int(float(raw) // 60000)
                if n > 0:
                    mins = max(1, n)
        except Exception:
            pass
        if mins is None:
            mins = WAN_TIMEOUT_DEFAULT_MIN
        return f"Reason: Internet was down for more than {mins} min"
    if label == "shutdown_manual_start":
        return "Reason: Manual shutdown requested (/off)"
    if label == "online_confirmed":
        return "Reason: Server was woken and is responding again"
    # fallback: prettify any future/unknown trigger instead of leaking snake_case
    pretty = str(label).replace("_", " ").strip() or "unknown"
    return f"Reason: {pretty}"

def _remember_outage(evt, data):
    """Stamp outage timing for the later online confirmation.

    Persisted to OUTAGE_FILE: a Pi restart mid-outage must not lose the
    start stamp the online message's total-downtime math needs.
    """
    global _last_mains_down_at, _last_mains_downtime_sec
    changed = False
    if evt == "mains_down":
        with _lock:
            _last_mains_down_at = time.time()
        changed = True
    elif evt == "mains_restored":
        try:
            raw = (data.get("data") if isinstance(data, dict) else data) or ""
            ms = int(str(raw).split("=")[-1])
            with _lock:
                _last_mains_downtime_sec = ms // 1000
            changed = True
        except Exception:
            pass
    if changed:
        _save_outage()


def _load_outage():
    """Restore outage timing after a Pi restart (missing/corrupt -> blank)."""
    global _last_mains_down_at, _last_mains_downtime_sec
    _last_mains_down_at = None
    _last_mains_downtime_sec = None
    data = _load_json(OUTAGE_FILE, None)
    if not isinstance(data, dict):
        return
    raw_at = data.get("down_at")
    if raw_at is not None and not isinstance(raw_at, bool):
        try:
            at = float(raw_at)
            if 0 < at <= time.time():
                _last_mains_down_at = at
        except Exception:
            pass
    raw_sec = data.get("downtime_sec")
    if raw_sec is not None and not isinstance(raw_sec, bool):
        try:
            sec = int(raw_sec)
            if sec >= 0:
                _last_mains_downtime_sec = sec
        except Exception:
            pass


def _save_outage():
    with _lock:
        data = {"down_at": _last_mains_down_at,
                "downtime_sec": _last_mains_downtime_sec}
    _save_json(OUTAGE_FILE, data)

# ===================== MAINS LAST-CHANGE (persisted) =====================
# src provenance: "event" (exact transition stamp) and "history" (same
# transition's recorded end) are facts; "seed" (ESP boot age guess) loses
# to facts at load. Old files without src count as "seed".
def _load_mains_stable():
    """Restore the last-transition stamp after a Pi restart.

    Missing file, or a seeded guess with history facts available ->
    backfill from /history's newest mains entry (bad -> blank, ESP poll
    seeds later).
    """
    global _mains_last_change, _mains_last_src
    try:
        data = _load_json(MAINS_STABLE_FILE, {})
        at = data.get("at")
        _mains_last_change = float(at) if at is not None else None
        _mains_last_src = data.get("src", "seed")
        if _mains_last_change is not None and not (0 < _mains_last_change <= time.time()):
            _mains_last_change = None
    except Exception:
        _mains_last_change = None
        _mains_last_src = None
    if _mains_last_change is None or _mains_last_src == "seed":
        hist_at = _backfill_mains_stable_from_history()
        if hist_at is not None:
            with _lock:
                _mains_last_change = hist_at
                _mains_last_src = "history"
            _save_mains_stable()


def _backfill_mains_stable_from_history():
    """Newest mains entry's end (restore) — or start if still open."""
    try:
        now = time.time()
        for e in reversed(_load_history()):
            if not isinstance(e, dict) or e.get("cause") != "mains":
                continue
            at = e.get("end") or e.get("start")
            at = float(at)
            return at if 0 < at <= now else None
        return None
    except Exception:
        return None


def _save_mains_stable():
    with _lock:
        at = _mains_last_change
        src = _mains_last_src
    _save_json(MAINS_STABLE_FILE, {"at": at, "src": src})


def _note_mains_change():
    """Stamp a confirmed mains transition (down or restored)."""
    global _mains_last_change, _mains_last_src
    with _lock:
        _mains_last_change = time.time()
        _mains_last_src = "event"
    _save_mains_stable()


def _track_mains_stable_from_esp(state):
    """Heal the stamp from ESP polls (backup to the event path).

    Covers first run with no events yet (seed from ESP age) and
    transitions lost to an event_log_gap (ring overwrite). Never adopts
    the post-boot age: after an ESP reboot E ~= uptime, which looks
    "newer" but is just the reboot — only a real post-boot transition
    (E clearly below uptime) newer than our record is adopted.
    Seeds carry src="seed" so history facts upgrade them at next load.
    """
    global _mains_last_change, _mains_last_src
    try:
        stable_ms = state.get("mainsStableSinceMs", -1)
        up_ms = state.get("espUptimeMs", 0)
        if not isinstance(stable_ms, (int, float)) or not isinstance(up_ms, (int, float)):
            return
        if not (0 <= stable_ms < 2**31) or up_ms < 0:
            return
        now = time.time()
        esp_age = stable_ms / 1000.0
        uptime = up_ms / 1000.0
        with _lock:
            cur = _mains_last_change
        if cur is None:
            with _lock:
                _mains_last_change = now - esp_age
                _mains_last_src = "seed"
            _save_mains_stable()
        elif esp_age < uptime - _STABLE_SKEW_SEC and (now - esp_age) > cur + _STABLE_SKEW_SEC:
            with _lock:
                _mains_last_change = now - esp_age
                _mains_last_src = "seed"
            _save_mains_stable()
    except Exception as e:
        log.warning(f"mains stable track failed: {e}")

# ===================== OUTAGE HISTORY (last-N, persisted) =====================
def _load_history():
    data = _load_json(HISTORY_FILE, [])
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict)][-HISTORY_MAX:]


def _save_history(entries):
    _save_json(HISTORY_FILE, entries[-HISTORY_MAX:])


HISTORY_STALE_SEC = 24 * 3600


def _open_index(entries, cause):
    """Index of the newest open entry for cause (None-cause entries match)."""
    for i in range(len(entries) - 1, -1, -1):
        e = entries[i]
        if e.get("end") is None and e.get("cause") in (cause, None):
            return i
    return None


def _close_entry(entry, span, now):
    entry["end"] = now
    if span is not None:
        entry["downtime_sec"] = span
    else:
        try:
            entry["downtime_sec"] = int(now - float(entry["start"]))
        except Exception:
            entry["downtime_sec"] = None


def _history_open(cause, shutdown=False):
    """Open an outage entry for cause, or fold into its already-open one.

    A mains outage followed by its shutdown is ONE outage — the shutdown
    only flips the flag, it never starts a second entry.
    Each cause has its own entry and causes may overlap (a power cut that
    also takes the ISP's ONT down): opening one cause never closes another
    that is still out, and never borrows its start time. A same-cause entry
    left open >24h (missed restore) is closed as stale and a fresh one opens.
    """
    entries = _load_history()
    now = time.time()
    i = _open_index(entries, cause)
    if i is not None:
        e = entries[i]
        try:
            age = now - float(e["start"])
        except Exception:
            age = None
        if age is not None and 0 <= age < HISTORY_STALE_SEC:
            e["cause"] = cause
            e["shutdown"] = bool(e.get("shutdown") or shutdown)
            _save_history(entries)
            return
        _close_entry(e, None, now)
    entries.append({"start": now, "end": None, "cause": cause,
                    "shutdown": bool(shutdown), "downtime_sec": None})
    _save_history(entries)


def _history_close(downtime_sec=None, min_sec=0, cause=None):
    """Close open outage entries.

    With cause, only that cause's open entry ends — a restore of one kind
    never closes or pops an unrelated outage. Without cause (the server is
    confirmed back online) every open entry ends; downtime_sec then applies
    to the newest one only.
    min_sec drops short flaps entirely (no entry left behind): used for WAN
    so a 14s TCP hiccup never becomes a /history line. Mains keeps min 0 —
    every confirmed mains cut is worth recording.
    Unknown span stays honest.
    """
    entries = _load_history()
    try:
        span = int(downtime_sec) if downtime_sec is not None else None
    except Exception:
        span = None
    if cause is not None:
        idx = _open_index(entries, cause)
        targets = [idx] if idx is not None and entries[idx].get("cause") == cause else []
    else:
        targets = [i for i, e in enumerate(entries) if e.get("end") is None]
    if not targets:
        return
    newest = targets[-1]
    if span is not None and span < min_sec:
        del entries[newest]
        _save_history(entries)
        return
    now = time.time()
    for i in targets:
        _close_entry(entries[i], span if i == newest else None, now)
    _save_history(entries)

def _consume_outage_line():
    """Total mains downtime for the online message, once. Empty if unknown.

    Prefers the live start->now span (covers shutdown->wake, where firmware
    never emits mains_restored); falls back to the stashed restored span.
    Only emitted when a real mains outage was seen — a WAN/manual wake
    with no mains_down stays silent instead of lying.
    """
    global _last_mains_down_at, _last_mains_downtime_sec
    with _lock:
        start = _last_mains_down_at
        fallback = _last_mains_downtime_sec
        _last_mains_down_at = None
        _last_mains_downtime_sec = None
    _save_outage()
    # The online confirmation means the outage is over — close the history
    # entry with the same total the message shows. The mains timing is only
    # applied to an open mains entry; any other open cause is still closed
    # (it must not stay "ongoing" forever) using its own start time.
    if start is not None:
        secs = int(time.time() - start)
        if secs >= 5:
            _history_close(secs, cause="mains")
            _history_close()
            return f"\n⏱ Power was out for {fmt_downtime(secs)} in total."
    if fallback:
        _history_close(fallback, cause="mains")
        _history_close()
        return f"\n⏱ Power was out for {fmt_downtime(fallback)} in total."
    # No mains memory: still close any open entry (WAN/manual) so it never
    # shows "ongoing" forever. No duration line is emitted.
    _history_close()
    return ""

def pve_verify(expect_up, label, timeout_sec=180, interval=10):
    """Confirm offline/online via the PVE API (never TCP alone), background thread.

    Confirmations are critical (immediate + urgent): they close the loop on a
    shutdown/wake the user is watching — parking them in the 90s info
    coalescer produced "shutdown 04:50, confirmed 04:52" confusion.
    """
    def run():
        start = time.time()
        consec_down = 0
        while time.time() - start < timeout_sec:
            status, _uptime_sec, up_str = _pve_probe()
            if expect_up and status == "up":
                outage_line = _consume_outage_line()
                # Fresh boot reports 0m/1m uptime — noise, not information.
                # Show uptime only once the node has been up a while.
                uptime_line = ""
                try:
                    if _uptime_sec is not None and int(_uptime_sec) >= 120:
                        uptime_line = f"\n⌚ Uptime: {up_str}"
                except Exception:
                    uptime_line = ""
                notify_event("system_info", "critical",
                             f"✅ <b>Proxmox Confirmed Online</b>\n\n"
                             f"{_human_reason(label)}{outage_line}{uptime_line}")
                return
            if not expect_up:
                if status == "down":
                    consec_down += 1
                    if consec_down >= PVE_OFFLINE_CONSECUTIVE:
                        notify_event("system_info", "critical",
                                     f"✅ <b>Proxmox Confirmed Offline</b>\n\n{_human_reason(label)}")
                        return
                else:
                    # unknown (API hiccup) must not count toward offline proof
                    consec_down = 0
            time.sleep(interval)
        state_word = "online" if expect_up else "offline"
        notify_event("system_info", "critical",
                     f"⚠️ <b>Verification Timeout</b>\n\n{_human_reason(label)}\n"
                     f"Proxmox did not confirm {state_word} within {timeout_sec}s.")
    threading.Thread(target=run, daemon=True).start()

# ===================== ESP32 CLIENT =====================
def _esp_state():
    try:
        _, body = _urlopen(f"http://{ESP32_IP}:{ESP32_PORT}/state", timeout=ESP32_TIMEOUT)
        return json.loads(body)
    except Exception as e:
        log.warning(f"esp /state poll failed: {e}")
        return None

def _esp_events(since):
    try:
        _, body = _urlopen(
            f"http://{ESP32_IP}:{ESP32_PORT}/events?since={since}", timeout=ESP32_TIMEOUT)
        return json.loads(body)
    except Exception as e:
        log.warning(f"esp /events poll failed: {e}")
        return None

def _esp_command(cmd_dict):
    try:
        url = f"http://{ESP32_IP}:{ESP32_PORT}/command"
        data = json.dumps(cmd_dict).encode()
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=ESP32_TIMEOUT) as r:
            return r.status == 200
    except Exception as e:
        log.error(f"esp command failed: {e}")
        return False

# ===================== EVENT TAXONOMY (single authority) =====================
# class: critical -> immediate; warning -> immediate; info -> coalesce
# style: emoji-first severity, bold title, plain-language body (no internal
# field names), optional actionable hint. Same text flows to ntfy (stripped).
EVENT_TAXONOMY = {
    "esp_booted": (
        "info",
        lambda d: "🟢 <b>Sensor Online</b>\n\nUPS monitor started and is watching power now."
                  + (f"\nReason: {_plain_reset(d.get('data') or 'unknown')}" if d.get('data') else "")),
    "mains_blip": (
        "info",
        lambda d: "⚡ <b>Power Blip</b>\n\nA brief power dip was detected"
                  + (f" ({_parse_blip(d.get('data'))})" if d.get('data') else "")
                  + ". No action needed — power recovered on its own."),
    "mains_down": (
        "critical",
        lambda d: "🔴 <b>Utility Power Lost</b>\n\nThe server will shut down in "
                  + (_parse_mins(d.get('data')) if d.get('data') else "a few minutes")
                  + " if power doesn't return.\n\nTap /status to watch the countdown."),
    "mains_restored": (
        "critical",
        lambda d: "🟢 <b>Power Restored</b>\n\nUtility power is back."
                  + (f" It was out for {_fmt_downtime_span(d)}." if _fmt_downtime_span(d) else "")
                  + "\nMonitoring back to normal."),
    "wan_restored": (
        # Gate is enforced in process_event (sub-threshold drops never reach
        # here) — this text only renders for real ≥60s outages. Kept
        # critical so a genuine internet outage+restore is immediate.
        "critical",
        lambda d: "🟢 <b>Internet Restored</b>\n\nThe internet connection is back."
                  + (f" It was out for {_fmt_downtime_span(d)}." if _fmt_downtime_span(d) else "")
                  + "\nMonitoring back to normal."),
    "wan_down": (
        # Fires ONLY on double-checked confirmation (Pi probes + ESP latch),
        # never on a bare suspect — the ~1min early alert. TG-first delivery
        # usually falls back to local ntfy here (TG needs the WAN that's down).
        "critical",
        lambda d: "🌐 <b>Internet Down — Confirmed</b>\n\nThe internet has been"
                  " down for about a minute (double-checked). The server will shut down in "
                  + _wan_shutdown_in()
                  + " if it does not return."),
    "shutdown_mains_start": (
        "critical",
        lambda d: "🔴 <b>Shutting Down — Power Timeout</b>\n\nPower has been out past the limit."
                  + " Sending shutdown to the server now."),
    "shutdown_wan_start": (
        "critical",
        lambda d: "🔴 <b>Shutting Down — No Internet</b>\n\nInternet has been down past the limit."
                  + " Sending shutdown to the server now."),
    "shutdown_manual_start": (
        "critical",
        lambda d: "🔴 <b>Shutting Down — Manual</b>\n\nYou asked for shutdown. Server going down now.\n\nUse /on to wake it later."),
    "shutdown_retry": (
        "warning",
        lambda d: "🔁 <b>Shutdown Retry</b>\n\nNo shutdown acknowledgement yet"
                  " — retrying the request. Confirmation follows when it's"
                  " actually offline."),
    "shutdown_webhook_ok": (
        # Dropped in process_event (never notified) — agent ACK noise.
        # Kept here so the taxonomy stays exhaustive for old firmware.
        "info",
        lambda d: "✅ Shutdown request accepted by the server."),
    "shutdown_webhook_failed": (
        # Coalesced info: intermediate retries shouldn't spam 5 immediate
        # alerts; webhook_gave_up stays critical/immediate for the final word.
        "info",
        lambda d: _fmt_shutdown_webhook_failed(d.get("data"))),
    "shutdown_complete": (
        # Legacy (pre-V7.2 firmware emitted this on webhook ACK, i.e.
        # "shutdown initiated" — not "server off"). Kept so old firmware
        # never lies loudly; V7.2+ doesn't emit it at all — the Pi's PVE-API
        # "Confirmed Offline" verification is the sole offline authority.
        "info",
        lambda d: "🔄 <b>Shutdown In Progress</b>\n\nThe server acknowledged the"
                  " shutdown request and is powering off. This can take a few"
                  " minutes — confirmation follows when it's actually offline."),
    "webhook_gave_up": (
        "critical",
        lambda d: "🚨 <b>Shutdown Couldn't Be Confirmed</b>\n\n"
                  + "The server never acknowledged after 6 tries. It may already be off,"
                  + " or the shutdown service is down. The wake-up logic stays armed."),
    "wake_sequence_start": (
        "critical",
        lambda d: "🟡 <b>Preparing to Wake</b>\n\nWaiting for power to settle"
                  " before sending the wake signal. The server can take a few"
                  " minutes to come up — confirmation follows when it's actually online."),
    "wol_dispatched": (
        "warning",
        lambda d: "🟡 <b>Wake Signal Sent</b>\n\nPower has settled — wake signal"
                  " sent to the server. It can take a few minutes to come up;"
                  " confirmation follows when it's actually online."),
    "wake_aborted": (
        "warning",
        lambda d: "🟡 <b>Wake Cancelled</b>\n\nPower dropped again while waiting"
                  " for it to settle, so no wake signal was sent and the server"
                  " stays off.\n\nUse /on again once power is steady."),
    "wol_rexmitted": (
        "warning",
        lambda d: "📡 <b>Wake Signal Re-sent</b>\n\nServer hasn't come up yet"
                  + (f" — {_parse_wol_attempt(d.get('data'))}." if d.get('data') else ".")
                  + " Still trying."),
    "wake_failed": (
        "critical",
        lambda d: "🚨 <b>Server Didn't Wake</b>\n\nAfter the initial wake plus "
                  + f"{WOL_MAX_RESENDS} re-sends the server is still off."
                  + " It needs manual attention.\n\nTry /on once it has power."),
    "online_confirmed": (
        # Never notified directly (see process_event): the PVE-verified
        # "Proxmox Confirmed Online" is the sole online voice — honest
        # (API-checked), carries outage total, hides fresh-boot uptime.
        # Kept here so the taxonomy stays exhaustive.
        "critical",
        lambda d: "✅ <b>Server Is Back Online</b>\n\nThe server is up and responding."),
    "manual_on": (
        "info",
        lambda d: "✅ <b>Manual Wake</b>\n\nWake requested — waiting for power"
                  " to settle before sending the wake signal. Confirmation"
                  " follows when it's actually online."),
    "manual_override": (
        "warning",
        lambda d: "⚠️ <b>Auto-Shutdown Disabled</b>\n\nYou pressed /on during the outage, so"
                  + " the automatic shutdown is suspended. Use /off if you want it down."),
    "gpio_test": (
        "info",
        lambda d: "🧪 <b>Bench Test</b>\n\nMains input test applied: "
                  + (_parse_gpio_test(d.get('data')) if d.get('data') else "value set") + "."),
    "power_unstable": (
        "warning",
        lambda d: "⚠️ <b>Power is unstable</b>\n\n"
                  "The electricity keeps going on and off. I've left the server OFF "
                  "until the power settles, so the UPS battery isn't wasted.\n"
                  "I'll boot it automatically once power stays steady for a few minutes."),
    "mains_delay_set": (
        "info",
        lambda d: "⏱️ <b>Power Delay Updated</b>\n\nAuto-shutdown now waits "
                  + (_parse_mins(d.get('data')) if d.get('data') else "the new delay")
                  + " after power loss."),
    "wan_timeout_set": (
        "info",
        lambda d: "⏱️ <b>Internet Delay Updated</b>\n\nShutdown after internet loss now waits "
                  + (_parse_mins(d.get('data')) if d.get('data') else "the new delay") + "."),
}


def _plain_reset(reason):
    """Map firmware reset-reason strings to plain words."""
    return {
        "poweron": "power-on", "software": "software restart", "panic": "a crash",
        "int_wdt": "a watchdog timer", "task_wdt": "a watchdog timer", "wdt": "a watchdog timer",
        "deepsleep": "deep sleep", "brownout": "a power dip", "sdio": "SDIO",
    }.get(str(reason).strip(), str(reason))


def _parse_mins(data):
    """'mins=18' / '12min' / '12 min' / '12' -> '18 minutes'.

    Anything non-numeric stays verbatim (escaped later) rather than crashing
    the taxonomy formatter.
    """
    s = str(data).strip()
    m = re.fullmatch(r"(?:mins\s*=\s*)?(\d+)(?:\s*min(?:ute)?s?)?", s, re.I)
    if m:
        n = int(m.group(1))
        return f"{n} minute{'s' if n != 1 else ''}"
    return str(data)


MAX_WEBHOOK_RETRY = 6


def _parse_webhook_attempt(data):
    """'attempt=3' -> int 3; malformed -> None (never leak raw field)."""
    try:
        raw = str(data).strip().split("=", 1)[-1].strip()
        n = int(raw)
        if 1 <= n <= 1000:
            return n
    except Exception:
        pass
    return None


def _fmt_shutdown_webhook_failed(data):
    n = _parse_webhook_attempt(data)
    if n is None:
        body = "Server didn't answer — retrying."
    elif n >= MAX_WEBHOOK_RETRY:
        body = (f"Server didn't answer on attempt {n} of {MAX_WEBHOOK_RETRY}"
                " — giving up.")
    else:
        body = (f"Server didn't answer on attempt {n} of {MAX_WEBHOOK_RETRY}"
                " — retrying.")
    return f"⚠️ <b>Shutdown Not Acknowledged</b>\n\n{body}"


def _parse_blip(data):
    """'2x' -> '2 times'."""
    try:
        n = int(str(data).rstrip("x"))
        return f"{n} time{'s' if n != 1 else ''}"
    except (TypeError, ValueError):
        return str(data)


def _parse_wol_attempt(data):
    """'attempt=2/5' -> 're-send 2 of 5' (never leak raw attempt=)."""
    try:
        raw = str(data).strip().split("=", 1)[-1]
        num_s, total_s = raw.split("/", 1)
        num, total = int(num_s), int(total_s)
        if total > 0 and 0 < num <= total:
            return f"re-send {num} of {total}"
    except Exception:
        pass
    return "wake signal re-sent"


def _parse_gpio_test(data):
    """'value=1' -> 'simulated power loss' (1) / 'normal' (0) / 'real input' (-1)."""
    try:
        v = int(str(data).split("=")[-1].strip())
        return {1: "simulated power loss", 0: "simulated power present",
                -1: "real input restored"}.get(v, f"value {v}")
    except (TypeError, ValueError):
        return str(data)


def _fmt_webhook_failed_compact(data):
    n = _parse_webhook_attempt(data)
    if n is None:
        body = "server didn't answer, retrying"
    elif n >= MAX_WEBHOOK_RETRY:
        body = (f"server didn't answer on attempt {n} of {MAX_WEBHOOK_RETRY},"
                " giving up")
    else:
        body = (f"server didn't answer on attempt {n} of {MAX_WEBHOOK_RETRY},"
                " retrying")
    return f"⚠️ <b>Shutdown Not Acknowledged</b> — {body}."


# Compact one-line wording used when several info events are batched into an
# Updates digest. Single events keep their normal full card (see _notify_worker).
INFO_COMPACT = {
    "esp_booted": lambda d: "🟢 <b>Sensor Online</b> — UPS monitor started"
        + (f" (reason: {_plain_reset(d.get('data'))})" if d.get('data') else "") + ".",
    "mains_blip": lambda d: "⚡ <b>Power Blip</b> — brief power dip"
        + (f" ({_parse_blip(d.get('data'))})" if d.get('data') else "")
        + ", recovered on its own.",
    "shutdown_webhook_ok": lambda d: "✅ Shutdown request accepted by the server.",
    "shutdown_webhook_failed": lambda d: _fmt_webhook_failed_compact(d.get('data')),
    "shutdown_complete": lambda d: "🔄 <b>Shutdown In Progress</b> — server acknowledged"
        " shutdown; confirmation follows when it's offline.",
    "manual_on": lambda d: "✅ <b>Manual Wake</b> — wake requested; waiting for power"
        " to settle before sending the signal.",
    "gpio_test": lambda d: "🧪 <b>Bench Test</b> — mains input: "
        + (_parse_gpio_test(d.get('data')) if d.get('data') else "value set") + ".",
    "mains_delay_set": lambda d: "⏱️ <b>Power Delay</b> — auto-shutdown after "
        + (_parse_mins(d.get('data')) if d.get('data') else "the new delay") + ".",
    "wan_timeout_set": lambda d: "⏱️ <b>Internet Delay</b> — auto-shutdown after "
        + (_parse_mins(d.get('data')) if d.get('data') else "the new delay")
        + " without internet.",
}


def _compact_info_text(text):
    """Fallback: flatten any info message to one safe digest line."""
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    if not lines:
        return str(text).strip()
    if len(lines) == 1:
        return lines[0]
    title, body = lines[0], " ".join(lines[1:])
    sep = " — " if "<b>" in title else " "
    return f"{title}{sep}{body}"


def _info_compact(event, data, text):
    """Compact one-line digest text for an info event, with safe fallback."""
    fmt = INFO_COMPACT.get(event)
    if fmt is not None:
        try:
            return fmt(data or {})
        except Exception:
            log.exception(f"compact info formatter failed for {event}")
    return _compact_info_text(text)


def _wan_shutdown_in():
    """Remaining WAN countdown for the confirmed-down alert ("~10 minutes").

    Read live from the ESP state so a retuned /wantimeout is reflected;
    falls back to the compiled default when no state is cached yet.
    """
    try:
        with _lock:
            s = dict(_esp32_state)
        mins = int((s.get("wanTimeoutMs") or WAN_TIMEOUT_DEFAULT_MIN * 60000) // 60000)
    except Exception:
        mins = WAN_TIMEOUT_DEFAULT_MIN
    return f"~{mins} minutes"


def _fmt_downtime_span(d):
    """'downtimeMs=123000' (event dict or raw string) -> '2m 3s'.

    Empty string when unparseable — a malformed ledger payload must
    degrade to "is back" without downtime, never crash the reconciler.
    """
    try:
        raw = (d.get("data") if isinstance(d, dict) else d) or ""
        ms = int(str(raw).split("=")[-1])
        return fmt_downtime(ms // 1000)
    except Exception:
        return ""

# events that also trigger PVE verification
# NB: wake_sequence_start is deliberately NOT here — at wake start the node
# is still offline, so verifying from there only duplicates the
# online_confirmed verification (two "Confirmed Online" for one wake).
VERIFY_OFFLINE = {"shutdown_mains_start", "shutdown_wan_start", "shutdown_manual_start"}
VERIFY_ONLINE  = {"online_confirmed"}


def _schedule_offline_verify(label):
    """Start one PVE offline verification, deduped across retry/start races."""
    global _offline_verify_at
    now = time.time()
    if now - _offline_verify_at < OFFLINE_VERIFY_DEDUPE_SEC:
        log.debug(f"skipping duplicate offline verification ({label})")
        return
    _offline_verify_at = now
    pve_verify(expect_up=False, label=label)

# ===================== NOTIFICATION ENGINE =====================
def notify_event(event, klass, text, compact=None):
    """Queue a notification. critical/warning -> immediate; info -> coalesce."""
    if compact is None:
        compact = _compact_info_text(text)
    with _notify_lock:
        _notify_queue.append({"event": event, "class": klass, "text": text,
                              "compact": compact})
    _notify_worker_wake()

_wake_event = threading.Event()

def _notify_worker_wake():
    _wake_event.set()

def _tg_opener():
    if TG_PROXY:
        from urllib.request import ProxyHandler, build_opener
        return build_opener(ProxyHandler({"http": TG_PROXY, "https": TG_PROXY}))
    return urllib.request.build_opener()

def _tg_send(text):
    text = _truncate_tg(_tg_sanitize(text))
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    data = json.dumps({"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _tg_opener().open(req, timeout=TG_SEND_TIMEOUT) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except Exception as e:
        log.warning(f"telegram send failed: {e}")
        return False


def _tg_send_msg(text):
    """Send a message and return its message_id, or None on failure."""
    text = _truncate_tg(_tg_sanitize(text))
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    data = json.dumps({"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _tg_opener().open(req, timeout=TG_SEND_TIMEOUT) as r:
            res = json.loads(r.read().decode())
            if res.get("ok"):
                return res.get("result", {}).get("message_id")
    except Exception as e:
        log.warning(f"telegram send failed: {e}")
    return None


def _tg_edit_msg(message_id, text):
    """Edit an existing bot message in place. Returns True on success."""
    text = _truncate_tg(_tg_sanitize(text))
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/editMessageText"
    data = json.dumps({
        "chat_id": TG_CHAT_ID, "message_id": message_id,
        "text": text, "parse_mode": "HTML",
    }).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _tg_opener().open(req, timeout=TG_SEND_TIMEOUT) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except Exception as e:
        log.warning(f"telegram edit failed: {e}")
        return False


def _tg_del_msg(message_id):
    """Delete a bot message. Returns True on success."""
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/deleteMessage"
    data = json.dumps({"chat_id": TG_CHAT_ID, "message_id": message_id}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _tg_opener().open(req, timeout=TG_SEND_TIMEOUT) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except Exception as e:
        log.warning(f"telegram delete failed: {e}")
        return False

def _strip_html(text):
    text = re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s[^>]*)?>", "", text)
    return html.unescape(text)


_SAFE_TAGS = re.compile(r"<(/?)(b|i|u|s|code|pre)>")

def _tg_sanitize(text):
    """Escape anything that would break Telegram's HTML parse mode.

    Allows only our exact simple formatting tags (no attributes), escapes any
    other '<', '>' or '&', and auto-closes tags left open. Stray or malformed
    device data can never make Telegram reject the message (which would
    silently fall back to ntfy).
    """
    out = []
    pos = 0
    stack = []
    for m in _SAFE_TAGS.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        closing = bool(m.group(1))
        tag = m.group(2)
        if closing:
            if stack and stack[-1] == tag:
                stack.pop()
                out.append(m.group(0))
            else:
                out.append(html.escape(m.group(0)))
        else:
            stack.append(tag)
            out.append(m.group(0))
        pos = m.end()
    out.append(html.escape(text[pos:]))
    if stack:
        out.append("".join(f"</{t}>" for t in reversed(stack)))
    return "".join(out)


def _utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


_TG_TOKEN_RE = re.compile(
    r"</?[a-zA-Z][^>]*>|&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z]+);|.", re.S)
_TG_TAG_RE = re.compile(r"</?\s*([a-zA-Z][a-zA-Z0-9]*)")


def _truncate_tg(text, limit=4000):
    """Truncate safely for Telegram (<=4096 UTF-16 units; default 4000).

    Never splits an HTML tag or entity. If truncation lands inside open
    formatting tags, closes them after the ellipsis so the result is valid
    Telegram HTML. Cost is measured in UTF-16 code units so even emoji-heavy
    messages stay within Telegram's actual limit.
    """
    try:
        limit = max(1, min(int(limit), 4096))
    except Exception:
        limit = 4000
    if _utf16_len(text) <= limit:
        return text
    ell = "…"
    if limit <= _utf16_len(ell):
        return text[:max(0, limit)]
    budget = limit - _utf16_len(ell)
    out = []
    used = 0
    stack = []

    def closer_cost(st):
        return sum(_utf16_len(f"</{t}>") for t in reversed(st))

    for m in _TG_TOKEN_RE.finditer(text):
        tok = m.group(0)
        cost = _utf16_len(tok)
        tm = _TG_TAG_RE.match(tok)
        if tm:
            name = tm.group(1).lower()
            closing = tok.startswith("</")
            if closing:
                new_stack = list(stack)
                if name in new_stack:
                    # pop nearest matching open tag
                    for i in range(len(new_stack) - 1, -1, -1):
                        if new_stack[i] == name:
                            new_stack.pop(i)
                            break
                if used + cost + closer_cost(new_stack) <= budget:
                    out.append(tok)
                    used += cost
                    stack = new_stack
                else:
                    break
            else:
                new_stack = stack + [name]
                if used + cost + closer_cost(new_stack) <= budget:
                    out.append(tok)
                    used += cost
                    stack = new_stack
                else:
                    break
            continue
        if used + cost + closer_cost(stack) <= budget:
            out.append(tok)
            used += cost
        else:
            break
    closers = "".join(f"</{t}>" for t in reversed(stack))
    result = "".join(out) + ell + closers
    if _utf16_len(result) > limit:
        # Extremely tight custom limit: drop ellipsis before exceeding limit.
        result = "".join(out) + closers
    return result

def _ntfy_parts(text):
    """Split message HTML into ntfy title + body lines (after HTML stripping)."""
    body = _strip_html(text)
    if len(body) > 4000:
        body = body[:4000] + "\n… [truncated]"
    lines = [l.strip() for l in body.splitlines() if l.strip()]
    title = lines[0] if lines else "UPS Notification"
    payload = "\n".join(lines[1:]) or title
    return title, payload


def _ntfy_send(text, urgent=False, tg_failed=False):
    title, payload_text = _ntfy_parts(text)
    payload = payload_text.encode()
    priority, tag = ("urgent", "rotating_light") if urgent else ("default", "information_source")
    safe_title = re.sub(r"[^\x20-\x7e]", "", title).strip() or "UPS Notification"
    if tg_failed:
        safe_title = "[TG FAILED] " + safe_title
    headers = {"Title": safe_title[:200], "Priority": priority, "Tags": tag}
    for base in NTFY_URLS:
        try:
            req = urllib.request.Request(
                f"{base}/{NTFY_TOPIC}", data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=NTFY_TIMEOUT) as r:
                if r.status == 200:
                    return True
        except Exception as e:
            log.warning(f"ntfy via {base} failed: {e}")
    return False

def _deliver(text, urgent):
    try:
        if _tg_send(text):
            return True
    except Exception as e:
        log.warning(f"telegram send raised: {e}")
    log.warning("Telegram delivery failed — falling back to ntfy")
    ok = _ntfy_send(text, urgent=urgent, tg_failed=True)
    if not ok:
        _append_missed({"at": time.time(), "text": text[:500]})
        log.error("ntfy also failed — recorded in missed ledger")
    return ok

def _notify_worker():
    global _info_pending
    while True:
        _beat("notify")
        _wake_event.wait(2)
        _wake_event.clear()
        while True:
            with _notify_lock:
                if _notify_queue:
                    item = _notify_queue.pop(0)
                else:
                    item = None
                    break
            _beat("notify")
            text = item["text"]
            if item["class"] in ("critical", "warning"):
                _deliver(text, urgent=(item["class"] == "critical"))
            else:
                _handle_info(text, item.get("compact"))
        # info coalescer: flush batch once its 90s window expires
        now = time.time()
        with _notify_lock:
            if _info_pending and now >= _info_pending["notify_at"]:
                pending = _info_pending
                _info_pending = None
            else:
                pending = None
        if pending:
            msgs = pending["events"]
            if len(msgs) == 1:
                # One info event is just a normal message — no digest wrapper.
                msg = msgs[0]
            else:
                compacts = pending.get("compacts") or [
                    _compact_info_text(m) for m in msgs]
                msg = (f"ℹ️ <b>Updates</b> · {time.strftime('%H:%M')}\n\n"
                       + "\n".join(f"• {m}" for m in compacts))
            _deliver(msg, urgent=False)

def _handle_info(text, compact=None):
    global _info_pending
    if compact is None:
        compact = _compact_info_text(text)
    now = time.time()
    with _notify_lock:
        if _info_pending is None:
            _info_pending = {"events": [text], "compacts": [compact],
                             "since": now, "notify_at": now + INFO_COALESCE_SEC}
        else:
            _info_pending["events"].append(text)
            _info_pending.setdefault("compacts", []).append(compact)

# ===================== RECONCILER =====================
_reconcile_lock = threading.Lock()

# events that confirm a live "waiting" command message (edited in place)
CONFIRM_EVENTS = {"mains_delay_set": "mainsdelay", "wan_timeout_set": "wantimeout"}


def _edit_or_replace(message_id, text):
    """Update a live waiting message; if edit fails, try delete + fresh send.

    Returns True when the user got the update (edit or replacement send).
    Never raises and never leaves a pending 'waiting…' message as the only
    outcome when a replacement send can still deliver the truth.
    """
    try:
        if _tg_edit_msg(message_id, text):
            return True
    except Exception as e:
        log.warning(f"telegram edit failed for pending message: {e}")
    try:
        if message_id is not None:
            _tg_del_msg(message_id)
    except Exception as e:
        log.warning(f"telegram delete failed for pending message: {e}")
    try:
        return _tg_send_msg(text) is not None
    except Exception as e:
        log.warning(f"telegram replacement send failed for pending message: {e}")
        return False


def _edit_superseded(message_id, text):
    """Best-effort update of an older waiting message that was superseded."""
    try:
        if _tg_edit_msg(message_id, text):
            return True
    except Exception as e:
        log.warning(f"telegram supersede edit failed: {e}")
    try:
        if message_id is not None:
            _tg_del_msg(message_id)
    except Exception as e:
        log.warning(f"telegram supersede delete failed: {e}")
    return False


def _maybe_confirm_pending(evt, data):
    """If a delay-set command is pending confirmation, edit its live message.

    Pending is cleared before trying Telegram so a failed edit can never leave
    a permanently pending 'waiting…' entry. If the edit fails, replace the
    message with a fresh confirmation; only when both fail return False so the
    event falls through to the normal info summary instead of being lost.
    """
    cmd = CONFIRM_EVENTS.get(evt)
    if not cmd:
        return False
    m = re.match(r"\s*(?:mins\s*=\s*)?(\d+)", str(data.get("data", "") if isinstance(data, dict) else data))
    event_mins = int(m.group(1)) if m else None
    with _pending_conf_lock:
        conf = _pending_conf.get(cmd)
        # An older request's ack (/mainsdelay 10 then 20) must not "confirm"
        # the newer value: leave it pending and let this event be an Update.
        if conf is not None and event_mins is not None and conf.get("mins") not in (None, event_mins):
            return False
        conf = _pending_conf.pop(cmd, None)
        if conf is not None:
            _persist_pending_conf_locked()
    if not conf:
        return False
    text = f"✅ {conf['label'].capitalize()} delay confirmed: <b>{conf['human']}</b>"
    ok = False
    try:
        ok = _edit_or_replace(conf.get("message_id"), text)
    except Exception as e:
        log.warning(f"confirming pending {cmd} message failed: {e}")
    if ok:
        log.info(f"confirmed {cmd} -> {conf['human']} (edited live message)")
    else:
        log.warning(f"could not update confirmation message for {cmd}; "
                    f"falling through to info summary")
    return ok


def _event_downtime_sec(data):
    """'downtimeMs=103199' (event dict or raw string) -> 103. None if bad."""
    try:
        raw = (data.get("data") if isinstance(data, dict) else data) or ""
        return int(str(raw).split("=")[-1]) // 1000
    except Exception:
        return None


def _wan_probe_ip(timeout=WAN_PROBE_TIMEOUT):
    """TCP 8.8.8.8:443 — raw IP egress, no DNS (port 53 is often blocked)."""
    try:
        socket.create_connection(("8.8.8.8", 443), timeout=timeout).close()
        return True
    except Exception as e:
        log.debug(f"wan ip probe failed: {e}")
        return False


def _wan_probe_web(timeout=WAN_PROBE_TIMEOUT):
    """TCP google.com:443 — exercises DNS + HTTPS egress in one connect."""
    try:
        socket.create_connection(("google.com", 443), timeout=timeout).close()
        return True
    except Exception as e:
        log.debug(f"wan web probe failed: {e}")
        return False


def _clear_wan_pending(reason):
    """Drop an unconfirmed WAN handoff (no alert/history was opened for it)."""
    global _wan_pending
    if _wan_pending is not None:
        log.info(f"wan pending confirmation cleared ({reason})")
        _wan_pending = None


def _wan_pending_expired(now=None):
    if _wan_pending is None:
        return False
    now = time.time() if now is None else now
    try:
        sent_at = float(_wan_pending.get("at", 0))
    except Exception:
        return True
    return (now - sent_at) > WAN_CONFIRM_PENDING_TTL


def _confirm_wan_outage(seq=None, data=None):
    """Latch, record, and alert a confirmed WAN outage exactly once."""
    global _wan_confirmed, _wan_pending
    if _wan_confirmed:
        log.debug(f"dropping duplicate wan_down (seq={seq})")
        return
    _wan_confirmed = True
    _wan_pending = None
    _history_open("wan")
    klass, fmt = EVENT_TAXONOMY["wan_down"]
    notify_event("wan_down", klass, fmt(data or {}))


def _maybe_adopt_wan_confirmed_from_state(state):
    """Resolve a pending WAN confirmation from ESP /state (authoritative).

    `wanDownNotified` is the explicit confirmed latch; `wanFailSinceMs` keeps
    older firmware compatible. Never alerts unless this Pi had a pending
    confirm, so unrelated /state polls stay quiet.
    """
    global _wan_pending
    if _wan_confirmed or _wan_pending is None or not isinstance(state, dict):
        return
    confirmed = bool(state.get("wanDownNotified"))
    if not confirmed:
        try:
            confirmed = (state.get("wanFailSinceMs", 0) or 0) > 0
        except Exception:
            confirmed = False
    if confirmed:
        seq = _wan_pending.get("seq") if isinstance(_wan_pending, dict) else None
        _confirm_wan_outage(seq=seq, data={})
        return
    if _wan_pending_expired():
        log.warning("wan pending confirmation expired without ESP confirmation")
        _wan_pending = None


def _handle_wan_suspect(seq, data):
    """Pi half of the WAN handshake: double-check, then ask ESP to confirm.

    Both probes must fail before we ask the ESP to latch confirmed-down.
    The Pi does NOT alert / open history / latch `_wan_confirmed` until the
    ESP confirms via `wan_down` or `/state`'s confirmed field — a confirm
    arriving after recovery therefore can't create a false alert/latch.
    Runs synchronously: worst case ~2x WAN_PROBE_TIMEOUT on the reconciler,
    and a wedged Pi is covered by the ESP's auto-confirm anyway.
    """
    global _wan_pending
    if _wan_confirmed:
        # Already alerted for this outage; the ESP likely rebooted and lost
        # its latch (re-suspect). Quietly re-arm it — never re-notify.
        _wan_pending = None
        if not _esp_command({"cmd": "wan_confirm"}):
            log.error(f"wan re-confirm failed (seq={seq})")
        return
    # A fresh suspect supersedes any older unconfirmed attempt.
    _wan_pending = None
    ip_ok = _wan_probe_ip()
    web_ok = _wan_probe_web()
    if not ip_ok and not web_ok:
        _wan_pending = {"at": time.time(), "seq": seq}
        if not _esp_command({"cmd": "wan_confirm"}):
            log.error(f"wan_confirm failed (seq={seq}) — ESP auto-confirms on Pi silence")
        return
    # False alarm (ESP-local glitch): stand the ESP down, log only —
    # no alert, no /history entry.
    if not _esp_command({"cmd": "wan_clear"}):
        log.error(f"wan_clear failed (seq={seq})")
    log.info(f"wan suspect cleared as false alarm "
             f"(seq={seq} ip_ok={ip_ok} web_ok={web_ok})")


def _handle_wan_down(seq, data):
    """ESP latched confirmed WAN-down (Pi command, or auto-confirm while
    this Pi was deaf). Alert unless we already did at confirm time."""
    _confirm_wan_outage(seq=seq, data=data)


def process_event(evt, seq, data):
    global _last_seq, _seq_loaded, _wan_confirmed, _offline_verify_at
    global _last_mains_down_at, _last_mains_downtime_sec
    # Dropped noise: the agent ACK ("Shutdown request accepted") adds no
    # information — the "Shutting Down" command + PVE "Confirmed Offline"
    # pair already tells the story. Skip silently (seq still advances).
    # manual_on likewise: the /on command reply already told the user, and as
    # an info event it would arrive ~90s late, after "Wake Signal Sent".
    if evt in ("shutdown_webhook_ok", "manual_on"):
        log.debug(f"dropping noisy {evt} (seq={seq})")
        return
    # WAN handshake events bypass the taxonomy lookup: suspect is never
    # user-visible (the double-check decides), cleared is log-only.
    if evt == "wan_suspect":
        _handle_wan_suspect(seq, data)
        return
    if evt == "wan_down":
        _handle_wan_down(seq, data)
        return
    if evt == "wan_cleared":
        _wan_confirmed = False
        _clear_wan_pending("wan_cleared event")
        log.info(f"wan suspect cleared by ESP (seq={seq})")
        return
    # A wake/reboot ends the current WAN-outage memory. If we kept the
    # latch here, the NEXT real outage would be treated as "already confirmed"
    # and go completely silent (no alert, no history entry).
    if evt in ("online_confirmed", "esp_booted"):
        _wan_confirmed = False
        _clear_wan_pending(f"{evt} event")
    # Sub-threshold WAN restores are TCP flaps, not user-meaningful outages
    # (tonight's 14s "Internet Restored" with no outage anyone noticed).
    # Dropped silently: no message AND no /history entry (the shutdown's
    # open entry is discarded as a flap, not closed as an outage).
    # Once "Internet Down — Confirmed" went out, the user is owed a
    # "Restored" no matter how short: firmware measures downtime from the
    # confirm, so the real outage was already 60-120s longer than secs.
    if evt == "wan_restored" and not _wan_confirmed:
        secs = _event_downtime_sec(data)
        if secs is not None and secs < WAN_ALERT_MIN_SEC:
            log.debug(f"dropping sub-threshold {evt} ({secs}s, seq={seq})")
            _wan_confirmed = False
            _clear_wan_pending("wan_restored event")
            _history_close(secs, min_sec=WAN_ALERT_MIN_SEC, cause="wan")
            return
    taxonomy = EVENT_TAXONOMY.get(evt)
    if not taxonomy:
        log.warning(f"unknown event {evt} (seq={seq})")
        return
    # Delay-set confirmations edit the "waiting" message instead of being
    # batched into the slow info summary — no 1.5-min gap for command users.
    if _maybe_confirm_pending(evt, data):
        return
    klass, fmt = taxonomy
    _remember_outage(evt, data)
    if evt in ("mains_down", "mains_restored"):
        _note_mains_change()
    if evt == "mains_down":
        _history_open("mains")
    elif evt == "shutdown_mains_start":
        _history_open("mains", shutdown=True)
    elif evt == "shutdown_wan_start":
        _history_open("wan", shutdown=True)
    elif evt == "shutdown_manual_start":
        _history_open("manual", shutdown=True)
    elif evt == "mains_restored":
        _history_close(_event_downtime_sec(data), cause="mains")
        # The outage is over — drop the start stamp so a later unrelated
        # manual /off + /on can't report "Power was out for 2d 4h".
        with _lock:
            _last_mains_down_at = None
            _last_mains_downtime_sec = None
        _save_outage()
    elif evt == "wan_restored":
        _wan_confirmed = False
        _clear_wan_pending("wan_restored event")
        # Sub-threshold unconfirmed flaps returned early above; anything here
        # was alerted (or long enough), so it is always a real history entry.
        _history_close(_event_downtime_sec(data), cause="wan")
    if evt in VERIFY_ONLINE:
        # Single online voice: the ESP's own liveness message would double
        # the PVE-verified confirmation minutes later. Verify (which notifies)
        # is enough — "Waking..." + "Confirmed Online" tells the story.
        _offline_verify_at = 0.0   # recovered: future shutdowns verify fresh
        pve_verify(expect_up=True, label=evt)
        return
    if evt == "mains_down":
        _bump_counter("mains_down")
    elif evt == "mains_blip":
        _bump_counter("blips", _parse_blip_count(data))
    elif evt in ("shutdown_mains_start", "shutdown_wan_start", "shutdown_manual_start"):
        _bump_counter("shutdowns")
    text = fmt(data)
    notify_event(evt, klass, text,
                 compact=(_info_compact(evt, data, text) if klass == "info" else None))
    if evt in VERIFY_OFFLINE:
        _schedule_offline_verify(evt)
    elif evt == "shutdown_retry":
        # Firmware /off retry path re-arms the webhook without emitting a
        # fresh shutdown_*_start; still verify offline with the manual reason.
        _schedule_offline_verify("shutdown_manual_start")

def reconcile_once():
    global _last_seq, _seq_loaded, _sensor_dead_since, _esp_state_ts, _sensor_blind_announced
    try:
        _reconcile_once()
    except Exception:
        # Never allow an unexpected failure to kill the reconciler thread
        # (it would leave the whole system deaf until the systemd watchdog
        # restarts the service).
        log.exception("reconciler iteration failed")


def _reconcile_once():
    global _last_seq, _seq_loaded, _sensor_dead_since, _esp_state_ts, _sensor_blind_announced
    with _reconcile_lock:
        state = _esp_state()
        if state is not None and not isinstance(state, dict):
            log.warning(f"esp /state returned {type(state).__name__}, ignoring")
            state = None
        if state is not None:
            with _lock:
                announced = _sensor_blind_announced
                _esp32_state.clear()
                _esp32_state.update(state)
                _esp_state_ts = time.time()
                _sensor_dead_since = None
                _sensor_blind_announced = False
            esp_seq = _safe_nonneg_int(state.get("seq"))
            if esp_seq is None:
                log.warning("esp /state seq missing/malformed — keeping last seq")
            elif _last_seq > esp_seq:
                # The ESP's sequence restarted below ours (NVS wiped /
                # reflashed). If we kept our higher mark, /events?since=N
                # would return nothing forever and we'd be silently deaf.
                # Resync to 0, not esp_seq: the post-reset ring holds events
                # 1..esp_seq (esp_booted, maybe mains_down) that must still be
                # processed; anything older than the ring raises a gap alert.
                log.warning(f"ESP seq reset detected (pi={_last_seq}, esp={esp_seq}) — resyncing from 0")
                _last_seq = 0
                _save_seq()
            _track_mains_stable_from_esp(state)
            _maybe_adopt_wan_confirmed_from_state(state)
            if announced:
                notify_event("sensor_back", "info",
                             "🟢 <b>Sensor Back</b>\n\nESP32 reachable again — monitoring resumed.",
                             compact="🟢 <b>Sensor Back</b> — ESP32 reachable again, monitoring resumed.")
            # First-ever run (or corrupt/empty seq file): seed from the
            # ESP's current seq so we never replay ring buffer history as
            # fresh alerts. A valid on-disk seq (even 0) means seeded.
            if not _seq_loaded:
                if esp_seq is None:
                    log.warning("cannot seed ledger seq from malformed /state; skipping events")
                    return
                _last_seq = esp_seq
                _seq_loaded = True
                _save_seq()
        else:
            now = time.time()
            if _sensor_dead_since is None:
                _sensor_dead_since = now
            elif now - _sensor_dead_since >= SENSOR_DEAD_SEC and not _sensor_blind_announced:
                # Announce ONCE per blind episode — never every 45s.
                notify_event("sensor_blind", "warning",
                             "⚠️ <b>Sensor Blind</b>\n\nESP32 unreachable for 45s+. It keeps protecting the server on its own; alerts resume when it's reachable again.")
                _sensor_blind_announced = True
            return

        events = _esp_events(_last_seq)
        if not isinstance(events, list):
            if events is not None:
                log.warning(f"esp /events returned {type(events).__name__}, ignoring")
            return
        valid = []
        for e in events:
            if not isinstance(e, dict):
                log.warning("esp /events entry ignored (not an object)")
                continue
            seq = _safe_nonneg_int(e.get("seq"))
            if seq is None:
                log.warning("esp /events entry ignored (invalid seq)")
                continue
            if seq <= _last_seq:
                continue
            valid.append((seq, e))
        valid.sort(key=lambda item: item[0])
        if valid:
            first = valid[0][0]
            expected = _last_seq + 1
            if first > expected:
                notify_event("event_log_gap", "warning",
                             f"⚠️ <b>Event Log Gap</b>\n\nJumped from seq {_last_seq} to {first} — {first-expected} event(s) may be lost.")
            for seq, e in valid:
                if seq <= _last_seq:
                    continue  # duplicate seq within the same batch
                try:
                    process_event(e.get("event"), seq, e)
                except Exception:
                    # One bad event must never kill the reconciler thread or
                    # block every later event: log, advance past it, move on.
                    log.exception(f"process_event failed for seq={seq} event={e.get('event')!r}")
                _last_seq = max(_last_seq, seq)
            _save_seq()

def reconciler_loop():
    log.info("reconciler started")
    while True:
        _beat("reconciler")
        reconcile_once()
        time.sleep(POLL_INTERVAL)

# ===================== WEBHOOK RECEIVER (:9997) =====================
class NotifyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/notify":
            self.send_response(404); self.end_headers(); return
        params = urllib.parse.parse_qs(parsed.query)
        token = params.get("token", [""])[0]
        if not NOTIFY_TOKEN or not hmac.compare_digest(token.encode(), NOTIFY_TOKEN.encode()):
            self.send_response(403); self.end_headers(); self.wfile.write(b"forbidden")
            return
        evt = params.get("event", [""])[0]
        seq = params.get("seq", ["0"])[0]
        self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
        # fast-path nudge only — ledger is authority. If the nudged seq is
        # ahead of ours, run a reconcile immediately; duplicate seqs are a no-op.
        try:
            seq_int = int(seq)
        except ValueError:
            seq_int = 0
        if seq_int > _last_seq:
            threading.Thread(target=reconcile_once, daemon=True).start()

    def log_message(self, fmt, *args):
        pass

def webhook_server():
    log.info(f"webhook receiver on :{WEBHOOK_PORT}")
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT), NotifyHandler)
    srv.serve_forever()

# ===================== TELEGRAM COMMANDS =====================
TG_COMMANDS = [
    {"command": "status", "description": "Live power & server status"},
    {"command": "diag", "description": "Technical diagnostics"},
    {"command": "on", "description": "Wake the server"},
    {"command": "off", "description": "Shut the server down"},
    {"command": "mainsdelay", "description": "Set power-loss shutdown delay (1-720 min)"},
    {"command": "wantimeout", "description": "Set internet-loss shutdown delay (5-120 min)"},
    {"command": "missed", "description": "Show alerts that failed delivery"},
    {"command": "history", "description": "Recent power/internet outages"},
]


def register_commands():
    """Register the bot command menu with Telegram (so '/' shows the list)."""
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/setMyCommands"
    data = json.dumps({"commands": TG_COMMANDS}).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _tg_opener().open(req, timeout=TG_SEND_TIMEOUT) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except Exception as e:
        log.warning(f"register commands failed: {e}")
        return False
def _send_esp(cmd, extra=None):
    d = {"cmd": cmd}
    if extra: d.update(extra)
    return _esp_command(d)

def _bar(frac, width=10):
    frac = max(0.0, min(1.0, float(frac)))
    filled = round(frac * width)
    return "▰" * filled + "▱" * (width - filled)


def mains_down_notified():
    with _lock:
        return bool(_esp32_state.get("mainsFailSinceMs", 0))


def _as_ms(value, default=0):
    """Positive millisecond int from possibly-missing/malformed JSON."""
    try:
        if isinstance(value, bool):
            return default
        n = int(float(value))
        return n if n > 0 else default
    except Exception:
        return default


def _countdown_timers(state):
    """Active countdown timers: {'mains': (fail_ms, delay_ms), ...}.

    Suppressed by shutdown flags or manual override, matching /status.
    WAN requires wanFailSinceMs > 0; older firmware missing that field
    simply has no WAN timer (no crash, no invented countdown).
    """
    if not isinstance(state, dict) or not state:
        return {}
    if (state.get("sdMains") or state.get("sdWAN") or state.get("sdManual")
            or state.get("manualOverride")):
        return {}
    timers = {}
    mfail = _as_ms(state.get("mainsFailSinceMs"), 0)
    if mfail > 0:
        mdelay = (_as_ms(state.get("mainsDelayEffectiveMs"), 0)
                  or _as_ms(state.get("mainsDelayMs"), 0)
                  or MAINS_DELAY_DEFAULT_MIN * 60000)
        timers["mains"] = (mfail, mdelay)
    wfail = _as_ms(state.get("wanFailSinceMs"), 0)
    if wfail > 0:
        wdelay = (_as_ms(state.get("wanTimeoutMs"), 0)
                  or WAN_TIMEOUT_DEFAULT_MIN * 60000)
        timers["wan"] = (wfail, wdelay)
    return timers


def _countdown_elapsed_ms(raw_ms, delay_ms, state_ts, now, stale):
    """Elapsed = cached fail age + wall-clock since poll, clamped to delay.

    Sensor-stale state is frozen at its last-known age (no extrapolation).
    """
    if stale or not state_ts:
        elapsed = raw_ms
    else:
        elapsed = raw_ms + max(0.0, now - state_ts) * 1000.0
    return max(0.0, min(float(elapsed), float(delay_ms)))


def _countdown_active():
    """True while a real mains *or WAN* countdown is running."""
    with _lock:
        s = dict(_esp32_state)
    return bool(_countdown_timers(s))

def cmd_status():
    with _lock:
        s = dict(_esp32_state)
        ts = _esp_state_ts
        sensor_blind = _sensor_dead_since is not None
    counters = _counters_current()
    header = f"⚡ <b>UPS Monitor</b> · <i>{time.strftime('%H:%M:%S')}</i>\n────"

    if not s:
        # Fast path: an offline sensor must answer immediately, never wait on
        # a PVE probe timeout just to report we have no sensor data.
        return header + "\n\n⚠️ <b>Sensor offline</b>\n\nNo live data available right now."
    prox_status, _, prox_up = _pve_probe()
    if sensor_blind:
        header += "\n⚠️ <b>Sensor unreachable</b> — data below may be stale"
    mains = s.get("mainsUp", False)
    wan = s.get("wanUp", False)
    lines = [header]
    wan_note = " · <i>checking…</i>" if (not wan and s.get("wanSuspect") and not s.get("sdWAN")) else ""
    lines.append(f"{'🟢' if mains else '🔴'} <b>Mains</b>   <code>{'UP' if mains else 'DOWN'}</code>")
    lines.append(f"{'🟢' if wan else '🔴'} <b>WAN</b>     <code>{'UP' if wan else 'DOWN'}</code>{wan_note}")
    prox_icon = {"up": "🟢", "down": "🔴", "unknown": "🟡"}
    prox_word = {"up": "ONLINE", "down": "OFFLINE", "unknown": "UNAVAILABLE"}
    lines.append(f"{prox_icon[prox_status]} <b>Proxmox</b> <code>{prox_word[prox_status]}</code>"
                 + (f" · {prox_up}" if prox_status == "up" else ""))
    if s.get("gpioTestOverride", -1) != -1:
        lines.append("")
        lines.append("🧪 <b>TEST MODE</b> — mains input simulated, real outages invisible. "
                     "Restore live sensing on the ESP before trusting this status.")
    if s.get("manualOverride"):
        lines.append("")
        lines.append("⏸ <b>Auto-shutdown suspended (manual override)</b> — "
                     "use /off to shut the server down.")

    # Extrapolate elapsed from cached mainsFailSinceMs/wanFailSinceMs using
    # wall-clock, the same way the live countdown card does — so /status never
    # looks stale. Only render when a real countdown is active: flags/override
    # suppress it exactly like _countdown_active(). Stale sensor data freezes
    # the numbers at last-known (no advancing timer on cached state).
    timers = _countdown_timers(s)
    now = time.time()
    if "mains" in timers:
        mfail, mdelay = timers["mains"]
        if s.get("mainsReturnSuspect"):
            lines.append("")
            lines.append("🟡 <b>Power is back — checking stability…</b>")
            lines.append("    If it falls again, the countdown resumes where it paused.")
        else:
            m_elapsed = _countdown_elapsed_ms(mfail, mdelay, ts, now, sensor_blind)
            down_s = int(m_elapsed // 1000)
            remain = max(0, (mdelay - m_elapsed) // 1000)
            frac = max(0.0, min(1.0, m_elapsed / mdelay))
            lines.append("")
            lines.append(f"⏳ <b>Power down for {fmt_downtime(down_s)}</b>")
            lines.append(f"    Auto-shutdown in <b>{fmt_downtime(remain)}</b>")
            lines.append(f"    <code>{_bar(frac)}</code>  {int(frac * 100)}%")
    if "wan" in timers:
        wfail, wdelay = timers["wan"]
        w_elapsed = _countdown_elapsed_ms(wfail, wdelay, ts, now, sensor_blind)
        down_s = int(w_elapsed // 1000)
        remain = max(0, (wdelay - w_elapsed) // 1000)
        frac = max(0.0, min(1.0, w_elapsed / wdelay))
        lines.append("")
        lines.append(f"🌐 <b>Internet down for {fmt_downtime(down_s)}</b>")
        lines.append(f"    Auto-shutdown in <b>{fmt_downtime(remain)}</b>")
        lines.append(f"    <code>{_bar(frac)}</code>  {int(frac * 100)}%")
    if s.get("sdMains") or s.get("sdWAN") or s.get("sdManual"):
        reason = "manual /off"
        if s.get("sdMains") and s.get("sdWAN"): reason = "power + internet loss"
        elif s.get("sdMains"): reason = "power loss"
        elif s.get("sdWAN"): reason = "internet loss"
        lines.append("")
        if prox_status == "up":
            # Shutdown commanded but the node hasn't powered off yet (normal:
            # Proxmox with many LXCs takes minutes). Never claim "down" here.
            lines.append(f"🟡 <b>Shutting down…</b> · {reason} — waiting for the"
                         f" server to power off (can take a few minutes)")
        elif prox_status == "down":
            lines.append(f"🛡 <b>Server down</b> · {reason}")
        else:
            lines.append(f"🟡 <b>Server state unclear</b> · {reason} — API unreachable")
    elif prox_status in ("down", "unknown") and s.get("wakePhase") in (1, 2, 3):
        lines.append("")
        wp = s.get("wakePhase")
        if wp == 1:
            # WK_SETTLING: no WOL packet has been sent yet (30s settle, or up
            # to 5 min strict stability wait) — never claim the signal went out.
            lines.append("🟡 <b>Preparing to wake…</b> — waiting for power to"
                         " settle before sending the wake signal")
        elif wp == 2:
            lines.append("🟡 <b>Waking…</b> — wake signal sent, waiting for the"
                         " server to come up (can take a few minutes)")
        else:
            lines.append("🔴 <b>Wake failed</b> — server didn't come up after the"
                         " wake attempts. Try /on once it has power.")
    lines.append("")
    lines.append(f"📊 Today: {counters.get('mains_down',0)}× power loss · "
                 f"{counters.get('shutdowns',0)}× shutdown · {counters.get('blips',0)}× blips")
    return "\n".join(lines)


def cmd_diag():
    """Technical diagnostics; performs a live PVE probe (up to PVE_TIMEOUT)."""
    with _lock:
        s = dict(_esp32_state)
        sensor_blind = _sensor_dead_since is not None
    counters = _counters_current()
    prox_status, _, prox_up = _pve_probe()
    header = f"🔧 <b>Diagnostics</b> · <i>{time.strftime('%H:%M:%S')}</i>\n────"
    if sensor_blind:
        header += "\n⚠️ <b>Sensor unreachable</b> — data below may be stale"
    lines = [header]
    if not s:
        lines.append("\n⚠️ <b>Sensor offline</b>\n\nNo live data available right now.")
    else:
        fw = s.get('fw', '?')
        up = fmt_downtime(_as_ms(s.get('espUptimeMs'), 0) // 1000)
        reset = _plain_reset(s.get('espResetReason', 'unknown'))
        rssi = f"{s.get('rssi')} dBm" if isinstance(s.get('rssi'), (int, float)) else "—"
        lines.append(f"🧩 <b>Sensor</b>  {fw} · {up} up · {reset}")
        lines.append(f"📶 <b>WiFi</b>    {rssi}")
        stable_ms = s.get("mainsStableSinceMs", -1)
        # NB: pre-V7.5 firmware sent 0xFFFFFFFF (unsigned -1) when no GPIO
        # transition had happened since boot → 1193h 2m. Clamp it to unknown.
        esp_age_ok = isinstance(stable_ms, (int, float)) and 0 <= stable_ms < 2**31
        with _lock:
            wall = _mains_last_change
        if isinstance(wall, (int, float)) and wall <= time.time():
            # Persisted wall-clock survives ESP reboots/OTAs; the ESP's own
            # age resets on every boot. Falls back to ESP age below if blank.
            age = fmt_downtime(int(time.time() - wall))
        elif esp_age_ok:
            age = fmt_downtime(stable_ms // 1000)
        else:
            age = "unknown"
        # Status-dependent icons: never green on a DOWN row; sensor-blind
        # cached values are yellow (stale unknown) with the banner above.
        mains_up = bool(s.get('mainsUp'))
        wan_up = bool(s.get('wanUp'))
        mains_icon = "🟡" if sensor_blind else ("🟢" if mains_up else "🔴")
        wan_icon = "🟡" if sensor_blind else ("🟢" if wan_up else "🔴")
        node_icon = {"up": "🟢", "down": "🔴", "unknown": "🟡"}[prox_status]
        node_word = {"up": "ONLINE", "down": "OFFLINE", "unknown": "UNAVAILABLE"}[prox_status]
        stale_note = " (cached)" if sensor_blind else ""
        lines.append(f"{mains_icon} <b>Mains</b>   "
                     f"{'UP' if mains_up else 'DOWN'}{stale_note} · last change {age}")
        wan_line = f"{wan_icon} <b>WAN</b>     {'UP' if wan_up else 'DOWN'}{stale_note}"
        if not wan_up and s.get("wanSuspect") and not s.get("sdWAN"):
            wan_line += " · checking…"
        lines.append(wan_line)
        lines.append(f"{node_icon} <b>Node</b>    {node_word}"
                     + (f" · {prox_up}" if prox_status == "up" else ""))
        lines.append("────")
        mains_delay_ms = _as_ms(s.get('mainsDelayMs'), MAINS_DELAY_DEFAULT_MIN * 60000)
        wan_timeout_ms = _as_ms(s.get('wanTimeoutMs'), WAN_TIMEOUT_DEFAULT_MIN * 60000)
        lines.append(f"⏱ <b>Delays</b>  mains {mains_delay_ms // 60000}m · wan {wan_timeout_ms // 60000}m")
        flags = []
        if s.get("sdMains"): flags.append("sdMains")
        if s.get("sdWAN"): flags.append("sdWAN")
        if s.get("sdManual"): flags.append("sdManual")
        if s.get("manualOverride"): flags.append("manualOverride")
        lines.append(f"🚩 <b>Flags</b>   {', '.join(flags) if flags else 'none'}")
        override = s.get("gpioTestOverride", -1)
        if override != -1:
            lines.append(f"🧪 <b>Test</b>    OVERRIDE={override} — simulated input, real mains invisible")
        lines.append(f"📊 <b>Today</b>   {counters.get('mains_down', 0)}× power loss · {counters.get('shutdowns', 0)}× shutdown")
        lines.append("────")
        seq_raw = s.get('seq', '?')
        seq_val = _safe_nonneg_int(seq_raw)
        led = f"seq {seq_val if seq_val is not None else seq_raw}"
        if seq_val is not None and _last_seq >= seq_val:
            led += " · synced"
        lines.append(f"🧠 <b>Ledger</b>  {led}")
        counters = s.get("counters")
        if not isinstance(counters, dict):
            counters = {}
        wol_rexmit = _safe_nonneg_int(counters.get("wolRexmit")) or 0
        wol_attempts = _safe_nonneg_int(s.get("wolAttempts")) or 0
        lines.append(f"📡 <b>Wake</b>    {wol_attempts} this cycle · {wol_rexmit} re-sends")
    return "\n".join(lines)

def cmd_set_delay(cmd, mins_str):
    raw = "" if mins_str is None else str(mins_str).strip()
    lo, hi = (1, 720) if cmd == "mainsdelay" else (5, 120)
    if not raw:
        with _lock:
            state = dict(_esp32_state)
        try:
            cur_ms = state.get("mainsDelayMs" if cmd == "mainsdelay" else "wanTimeoutMs")
            default_min = MAINS_DELAY_DEFAULT_MIN if cmd == "mainsdelay" else WAN_TIMEOUT_DEFAULT_MIN
            cur_min = int((cur_ms if cur_ms is not None else default_min * 60000) // 60000)
        except Exception:
            cur_min = MAINS_DELAY_DEFAULT_MIN if cmd == "mainsdelay" else WAN_TIMEOUT_DEFAULT_MIN
        return (f"Usage: /{cmd} <{lo}–{hi}|reset> — current: {cur_min} min")
    if raw.lower() == "reset":
        mins = MAINS_DELAY_DEFAULT_MIN if cmd == "mainsdelay" else WAN_TIMEOUT_DEFAULT_MIN
    else:
        try:
            mins = int(raw)
        except ValueError:
            return "❌ Minutes must be a number."
    if not (lo <= mins <= hi):
        return f"❌ {cmd} range is {lo}–{hi}."
    label = "power" if cmd == "mainsdelay" else "internet"
    human = f"{mins} min"
    # Register the pending confirmation BEFORE sending the command: the ESP
    # can ack within milliseconds via its webhook nudge, and if we register
    # late the event races ahead into the slow info summary. Register first.
    sent_id = _tg_send_msg(f"⏳ Setting {label} delay to <b>{human}</b>… waiting for confirmation")
    old = None
    if sent_id is not None:
        with _pending_conf_lock:
            old = _pending_conf.get(cmd)
            _pending_conf[cmd] = {"message_id": sent_id, "label": label,
                                  "human": human, "mins": mins, "sent": time.time()}
            _persist_pending_conf_locked()
        if old and old.get("message_id") != sent_id:
            _edit_superseded(
                old.get("message_id"),
                f"⏳ Superseded by newer request — setting {label} delay to "
                f"<b>{human}</b> now.")
    ok = _esp_command({"cmd": cmd, "minutes": mins})
    if not ok:
        # command failed — edit the waiting message immediately
        with _pending_conf_lock:
            conf = _pending_conf.get(cmd)
            if conf is not None and conf.get("message_id") == sent_id:
                _pending_conf.pop(cmd, None)
                _persist_pending_conf_locked()
            else:
                conf = None
        if conf is not None:
            text = (f"❌ Couldn't reach the sensor to set {label} delay. Use /diag.")
            try:
                if not _tg_edit_msg(sent_id, text):
                    _tg_send_msg(text)
            except Exception:
                log.warning("failed to report unreachable ESP to Telegram")
        elif sent_id is None:
            return "❌ ESP32 unreachable."
        return None
    return None   # live message gets edited to "confirmed" when the ESP acks

def _tg_get(path, params):
    """GET a Telegram API path with optional SOCKS proxy."""
    qs = urllib.parse.urlencode(params)
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{path}?{qs}"
    with _tg_opener().open(url, timeout=TG_POLL_TIMEOUT + 5) as r:
        return json.loads(r.read().decode())

def _tg_poll():
    offset = _load_tg_offset()
    while True:
        _beat("telegram")
        if not _commands_registered:
            _ensure_commands_registered()
        try:
            data = _tg_get("getUpdates", {"timeout": TG_POLL_TIMEOUT, "offset": offset + 1})
            if not data.get("ok"):
                time.sleep(2); continue
            for u in data.get("result", []):
                offset = u["update_id"]
                _save_tg_offset(offset)
                msg = u.get("message") or {}
                chat = msg.get("chat", {})
                if str(chat.get("id")) != TG_CHAT_ID:
                    continue
                if not _sender_allowed(msg):
                    continue
                text = (msg.get("text") or "").strip()
                if not text.startswith("/"):
                    continue
                parts = text.split(maxsplit=1)
                cmd = parts[0].lower().split("@")[0]
                arg = parts[1] if len(parts) > 1 else None
                reply = handle_command(cmd, arg)
                if reply:
                    _deliver(reply, urgent=False)
        except Exception as e:
            log.warning(f"tg poll error: {e}")
            time.sleep(3)

def _sender_allowed(msg):
    """Optional owner restriction: when TG_OWNER_ID is set, only that Telegram
    user may issue commands (any member of the chat would otherwise do)."""
    if not TG_OWNER_ID:
        return True
    return str((msg.get("from") or {}).get("id", "")) == str(TG_OWNER_ID)


def _esp_snapshot():
    with _lock:
        return dict(_esp32_state)


def cmd_on():
    """Handle /on — wake unless the node is provably already up.

    ESP flags alone can't prove "up": they only reflect shutdowns the ESP
    itself initiated. A manual shutdown outside the system leaves flags
    clear while Proxmox is actually offline (the exact "/status OFFLINE +
    /on already-up" contradiction). So the gate uses the PVE API — the
    same source /status displays. Countdown-override still fires first so
    /on during an outage suppresses the shutdown even while Proxmox is
    still (briefly) online.
    """
    s = _esp_snapshot()
    if s:
        # A wake already in progress: the ESP ignores duplicate wake commands
        # while settling/polling, so never send one or claim a new signal.
        if s.get("wakePhase") in (1, 2):
            return ("⏳ <b>Already waking</b> — a wake sequence is in progress."
                    " Confirmation follows when the server is actually online.")
        flags = s.get("sdMains") or s.get("sdWAN") or s.get("sdManual")
        if flags:
            # Shutdown flags are set: the node is down or going down. /on
            # cancels the pending shutdown and wakes — never claim it stays up.
            prox_status, _, _ = _pve_probe()
            ok = _send_esp("wake")
            if not ok:
                return "❌ ESP32 unreachable."
            if prox_status == "unknown":
                return ("⚠️ Wake commanded — couldn't verify the server's state"
                        " (API unreachable). Any pending shutdown is cancelled.\n\n"
                        "The wake signal goes out once power settles — the server can"
                        " take a few minutes to come up. Confirmation follows when it's"
                        " actually online.")
            return ("✅ Wake commanded — any pending shutdown is cancelled.\n\n"
                    "The wake signal goes out once power settles — the server can take"
                    " a few minutes to come up. Confirmation follows when it's"
                    " actually online.")
        counting = (_as_ms(s.get("mainsFailSinceMs"), 0) > 0
                    or _as_ms(s.get("wanFailSinceMs"), 0) > 0)
        if counting and not s.get("manualOverride"):
            ok = _send_esp("wake")
            if not ok:
                return "❌ ESP32 unreachable."
            return ("✅ Override sent — auto-shutdown suspended for this outage.\n\n"
                    "The server stays up. Use /off if you want it down.")
    prox_status, _, _ = _pve_probe()
    if prox_status == "up":
        return "ℹ️ Server is already up — nothing to wake."
    ok = _send_esp("wake")
    if not ok:
        return "❌ ESP32 unreachable."
    if prox_status == "unknown":
        return ("⚠️ Couldn't verify the server's state (API unreachable) — "
                "requesting the wake signal anyway.\n\nThe server can take a few "
                "minutes to come up once power settles. Confirmation follows when"
                " it's actually online.")
    return ("✅ Wake commanded.\n\nThe wake signal goes out once power settles —"
            " the server can take a few minutes to come up. Confirmation follows"
            " when it's actually online.")


def cmd_off():
    """Handle /off — shutdown unless the node is provably already down.

    Uses the PVE API (same source as /status): an externally-stopped node
    reports "already down" instead of firing a pointless shutdown, while a
    node that is still up always gets the command even if ESP flags look
    stale (e.g. a shutdown webhook that never acked).
    """
    prox_status, _, _ = _pve_probe()
    if prox_status == "down":
        return "ℹ️ Server is already down."
    if prox_status == "unknown":
        return ("⚠️ Can't verify the server is powered off (API unreachable). "
                "Won't risk a shutdown — try again in a moment.")
    ok = _send_esp("shutdown")
    if not ok:
        return "❌ ESP32 unreachable."
    return ("✅ Shutdown commanded.\n\nServer is powering off — this can take a"
            " few minutes with many services. Confirmation follows when it's"
            " actually offline.")


def cmd_missed():
    """Show alerts that reached neither Telegram nor ntfy (newest first)."""
    entries = _load_missed().get("missed", [])
    if not entries:
        return "✅ No missed notifications — everything got through."
    lines = ["📭 <b>Missed Notifications</b> (newest first)\n────"]
    for e in reversed(entries[-10:]):
        try:
            ts = time.strftime("%m-%d %H:%M", time.localtime(float(e.get("at", 0))))
        except Exception:
            ts = "--"
        text = _strip_html(str(e.get("text", ""))).replace("\n", " ")
        if len(text) > 160:
            text = text[:160] + "…"
        # No pre-escaping here: _deliver -> _tg_send -> _tg_sanitize escapes
        # exactly once; double-escaping made &amp; / &#x27; show literally.
        lines.append(f"• <code>{ts}</code> {text}")
    return "\n".join(lines)


def cmd_history():
    """Recent outages, newest first — no chat scrolling needed."""
    entries = _load_history()
    if not entries:
        return "📭 No outages recorded yet."
    lines = ["🗂 <b>Outage History</b> (newest first)\n────"]
    cause_word = {"mains": "power", "wan": "internet", "manual": "manual"}
    for e in reversed(entries[-HISTORY_MAX:]):
        if not isinstance(e, dict):
            continue
        try:
            start_ts = float(e["start"])
            start_dt = time.localtime(start_ts)
            start_s = time.strftime("%m-%d %H:%M", start_dt)
        except Exception:
            start_ts = None
            start_dt = None
            start_s = "--"
        if e.get("end"):
            try:
                end_ts = float(e["end"])
                end_dt = time.localtime(end_ts)
                # Same-day end reads clean ("04:10"); multi-day adds the date
                # so "23:50 → 00:10" can never be misread as 10 minutes.
                if (start_dt is not None
                        and time.strftime("%Y-%m-%d", start_dt)
                        == time.strftime("%Y-%m-%d", end_dt)):
                    end_s = time.strftime("%H:%M", end_dt)
                else:
                    end_s = time.strftime("%m-%d %H:%M", end_dt)
            except Exception:
                end_s = "?"
            dur = e.get("downtime_sec")
            span = fmt_downtime(dur) if isinstance(dur, (int, float)) and dur >= 0 else "?"
            when = f"{start_s} → {end_s} ({span})"
        else:
            when = f"{start_s} → ongoing"
        flag = " · shutdown" if e.get("shutdown") else ""
        lines.append(f"• {when} — {cause_word.get(e.get('cause'), '?')}{flag}")
    return "\n".join(lines)


def handle_command(cmd, arg):
    global _status_msg_id, _status_last_sent
    if cmd == "/status":
        text = cmd_status()
        # live-edit: during a countdown, send once and keep the reply updated.
        # A repeated /status edits the existing live message in place (or
        # deletes it before replacement) so old messages are never orphaned.
        if _countdown_active():
            with _lock:
                existing = _status_msg_id
            if existing is not None:
                try:
                    ok = _tg_edit_msg(existing, text)
                except Exception as e:
                    log.warning(f"status live edit raised: {e}")
                    ok = False
                if ok:
                    with _lock:
                        _status_last_sent = time.time()
                    return None
                try:
                    _tg_del_msg(existing)
                except Exception as e:
                    log.warning(f"status old delete raised: {e}")
                with _lock:
                    _status_msg_id = None
                _save_live_msgs()
            try:
                mid = _tg_send_msg(text)
            except Exception as e:
                log.warning(f"status live send raised: {e}")
                mid = None
            if mid is not None:
                with _lock:
                    _status_msg_id = mid
                    _status_last_sent = time.time()
                _save_live_msgs()
                return None
            log.warning("failed to send live /status reply")
            return text
        return text
    if cmd == "/diag":
        return cmd_diag()
    if cmd == "/on":
        return cmd_on()
    if cmd == "/off":
        return cmd_off()
    if cmd in ("/mainsdelay", "/wantimeout"):
        return cmd_set_delay(cmd.lstrip("/"), arg)
    if cmd == "/missed":
        return cmd_missed()
    if cmd == "/history":
        return cmd_history()
    return ("Available: /status /diag /on /off /missed /history "
            "/mainsdelay [1-720|reset] /wantimeout [5-120|reset]")

COMMANDS_REGISTER_RETRY_SEC = 300
_commands_registered = False
_commands_register_retry_at = 0.0


def _ensure_commands_registered(force=False):
    """Register the bot menu; retry periodically without blocking polling."""
    global _commands_registered, _commands_register_retry_at
    if _commands_registered:
        return True
    now = time.time()
    if not force and now < _commands_register_retry_at:
        return False
    _commands_register_retry_at = now + COMMANDS_REGISTER_RETRY_SEC
    try:
        if register_commands():
            _commands_registered = True
            log.info("bot commands registered with Telegram")
            return True
    except Exception as e:
        log.warning(f"register commands raised: {e}")
    return False


def telegram_loop():
    log.info("telegram loop started")
    if not _ensure_commands_registered(force=True):
        log.warning("could not register bot commands — will retry; menu may be missing")
    _tg_poll()


def _build_countdown_card():
    """Live countdown card (mains and/or WAN), or None if none is running.

    Sensor-stale cached state renders a FROZEN last-known card with an
    explicit warning — never a timer that keeps extrapolating blind data.
    """
    with _lock:
        s = dict(_esp32_state)
        ts = _esp_state_ts
        sensor_blind = _sensor_dead_since is not None
    timers = _countdown_timers(s)
    if not timers:
        return None
    now = time.time()
    blocks = []
    if "mains" in timers:
        mfail, mdelay = timers["mains"]
        if s.get("mainsReturnSuspect"):
            # Power came back but is being proven (60s rule): show an honest
            # "checking" message, never a growing timer.
            blocks.append(
                "🟡 <b>Power is back — checking stability…</b>\n"
                "Electricity returned but must stay steady before I trust it.\n"
                "If it falls again, the countdown resumes where it paused.")
        else:
            elapsed = _countdown_elapsed_ms(mfail, mdelay, ts, now, sensor_blind)
            remain = max(0, mdelay - elapsed)
            down = int(elapsed // 1000)
            left = int(remain // 1000)
            frac = elapsed / mdelay if mdelay else 0
            blocks.append(
                f"🔴 <b>Power down for {fmt_downtime(down)}</b>\n"
                f"   Auto-shutdown in <b>{fmt_downtime(left)}</b>\n"
                f"   <code>{_bar(frac)}</code>  {int(frac * 100)}%")
    if "wan" in timers:
        wfail, wdelay = timers["wan"]
        elapsed = _countdown_elapsed_ms(wfail, wdelay, ts, now, sensor_blind)
        remain = max(0, wdelay - elapsed)
        down = int(elapsed // 1000)
        left = int(remain // 1000)
        frac = elapsed / wdelay if wdelay else 0
        blocks.append(
            f"🌐 <b>Internet down for {fmt_downtime(down)}</b>\n"
            f"   Auto-shutdown in <b>{fmt_downtime(left)}</b>\n"
            f"   <code>{_bar(frac)}</code>  {int(frac * 100)}%")
    card = "\n\n".join(blocks)
    if sensor_blind:
        card = ("⚠️ <b>Sensor unreachable — last known countdown</b>\n"
                + card)
    return card


def _cd_interval(elapsed_ms, delay_ms):
    """Adaptive update cadence: 5s at start, slowing through the middle,
    back to 5s in the final 2 minutes (decision window)."""
    remain = delay_ms - elapsed_ms
    if remain <= 120000:          # last 2 min -> fast
        return 5
    if elapsed_ms <= 60000:       # first minute -> fast, shows it's live
        return 5
    ramp_start, ramp_end = 60000, delay_ms - 120000
    if ramp_end > ramp_start:
        f = (elapsed_ms - ramp_start) / (ramp_end - ramp_start)
    else:
        f = 0.0
    return int(round(5 + 40 * min(1.0, max(0.0, f))))   # 5s .. 45s


def _active_cd_interval():
    """Tightest adaptive cadence among active timers (mains and/or WAN).

    Uses elapsed time extrapolated from the last poll (same math as the
    rendered cards) so cadence tracks the true remaining time between polls.
    """
    with _lock:
        s = dict(_esp32_state)
        ts = _esp_state_ts
        sensor_blind = _sensor_dead_since is not None
    now = time.time()
    vals = []
    for _kind, (raw_ms, delay_ms) in _countdown_timers(s).items():
        elapsed = _countdown_elapsed_ms(raw_ms, delay_ms, ts, now, sensor_blind)
        vals.append(_cd_interval(elapsed, delay_ms))
    return min(vals) if vals else 5


def _countdown_tick():
    """One update cycle for the live countdown card. Returns True if a card is live."""
    global _cd_last_sent, _cd_msg_id
    # If the user has a live /status reply open, let IT be the single updater
    # instead of also ticking a separate countdown card (no message spam).
    with _lock:
        status_live = _status_msg_id is not None
    if status_live:
        if _cd_msg_id is not None:
            try:
                _tg_del_msg(_cd_msg_id)
            except Exception as e:
                log.warning(f"countdown card delete failed: {e}")
            _cd_msg_id = None
            _cd_last_sent = 0
            _save_live_msgs()
        else:
            _cd_last_sent = 0
        return True
    card = _build_countdown_card()
    now = time.time()
    if card:
        if _cd_msg_id is None:
            # countdown started (or adopted state had no id) -> send once
            try:
                mid = _tg_send_msg(card)
            except Exception as e:
                log.warning(f"countdown card send failed: {e}")
                mid = None
            _cd_msg_id = mid
            _cd_last_sent = now
            if mid is not None:
                _save_live_msgs()
        else:
            interval = _active_cd_interval()
            if now - _cd_last_sent >= interval:
                # Telegram rejects rapid or identical edits; never resend on a
                # failed edit (a new message would spam the chat). Just retry
                # the edit next cycle.
                try:
                    _tg_edit_msg(_cd_msg_id, card)
                except Exception as e:
                    log.warning(f"countdown card edit failed: {e}")
                _cd_last_sent = now
        return True
    # countdown over (restored / shutdown / override) -> clean up the card
    if _cd_msg_id is not None:
        try:
            _tg_del_msg(_cd_msg_id)
        except Exception as e:
            log.warning(f"countdown card cleanup delete failed: {e}")
        _cd_msg_id = None
        _save_live_msgs()
    _cd_last_sent = 0
    return False


def _status_live_tick():
    """Edit the /status reply in place while a countdown runs."""
    global _status_msg_id, _status_last_sent
    with _lock:
        mid = _status_msg_id
    if mid is None:
        return
    now = time.time()
    if _countdown_active():
        with _lock:
            last = _status_last_sent
        if now - last >= 5:   # fixed 5s cadence for a live status
            try:
                _tg_edit_msg(mid, cmd_status())
            except Exception as e:
                log.warning(f"status live edit failed: {e}")
            with _lock:
                _status_last_sent = now
    else:
        # countdown ended -> one final refresh so the reply is not stale, then stop
        try:
            ok = _tg_edit_msg(mid, cmd_status())
        except Exception as e:
            log.warning(f"status final edit failed: {e}")
            ok = False
        if not ok:
            try:
                _tg_del_msg(mid)
            except Exception as e:
                log.warning(f"status final cleanup delete failed: {e}")
        with _lock:
            _status_msg_id = None
            _status_last_sent = 0.0
        _save_live_msgs()


def countdown_updater():
    """Live countdown card: ONE message edited in place at an adaptive cadence."""
    log.info("countdown updater started")
    while True:
        _beat("countdown")
        try:
            _expire_pending_confirmations()
        except Exception:
            log.exception("pending confirmation expiry failed")
        try:
            _countdown_tick()
        except Exception:
            log.exception("countdown tick failed")
        try:
            _status_live_tick()
        except Exception:
            log.exception("status live tick failed")
        time.sleep(2)


def _expire_pending_confirmations(now=None):
    """Flip stale 'waiting…' command messages to failed after 90s."""
    now = time.time() if now is None else now
    stale = []
    with _pending_conf_lock:
        for cmd, conf in list(_pending_conf.items()):
            try:
                sent = float(conf.get("sent", 0))
            except Exception:
                sent = 0
            if now - sent > 90:
                stale.append((cmd, conf))
                _pending_conf.pop(cmd, None)
        if stale:
            _persist_pending_conf_locked()
    for cmd, conf in stale:
        text = (f"❌ {conf.get('label', 'delay').capitalize()} delay not confirmed"
                f" — ESP unreachable? Use /diag to check.")
        if not _edit_or_replace(conf.get("message_id"), text):
            log.warning(f"could not report expired confirmation for {cmd}")


# ===================== MAIN =====================
def main():
    _setup_logging()
    _load_seq()
    _load_counters()
    _load_outage()
    _load_mains_stable()
    _load_pending_conf()
    _load_live_msgs()
    for _t in ("reconciler", "telegram", "notify", "countdown"):
        _beat(_t)
    _sd_notify("READY=1")
    threading.Thread(target=watchdog_thread, daemon=True).start()
    threading.Thread(target=reconciler_loop, daemon=True).start()
    threading.Thread(target=webhook_server, daemon=True).start()
    threading.Thread(target=_notify_worker, daemon=True).start()
    threading.Thread(target=countdown_updater, daemon=True).start()
    telegram_loop()

if __name__ == "__main__":
    main()
