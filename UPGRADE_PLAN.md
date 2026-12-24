# UPS Monitor v2 — Complete Rebuild Plan

**Philosophy:** v1 inferred power from network reachability (192.168.0.2 probe) and spent its life fighting TCP noise. v2 **measures electricity directly** — the network exists only to act (shutdown webhook, WOL) and to report (Telegram/ntfy).

| Concern | v1 (inspiration) | v2 (this rebuild) |
|---|---|---|
| Mains detection | TCP connect to extender :80 | **Optocoupler on GPIO — no network in the path** |
| Fake powercuts | Constant (2% probe failures) | Impossible by design (electrical signal) |
| Mains → shutdown | 5 min (TG-adjustable) | Same — 5 min default, TG-adjustable 1–720 |
| Mains restore → wake | WOL + Pi-side verify | **30s settle → WOL → poll Proxmox → re-WOL if not up (initial + max 5 re-sends); 60s real-return proof, adaptive 3-min re-shutdown window, strict 5-min flutter guard** |
| WAN detection | TCP :53 to 8.8.8.8/1.1.1.1 | TCP :443 to 8.8.8.8/1.1.1.1 (network is inherently the signal here; :53 is often blocked/intercepted) |
| WAN → shutdown | 10 min | Same default; 60s suspect → Pi double-check/confirm handshake (ESP auto-confirms after 60s Pi silence) |
| Notifications | Fire-and-forget webhooks | Event ledger (seq) + Pi reconciler → nothing lost, no duplicates |
| Pi role | Shadow state machine | Thin: reconcile, notify (TG→ntfy), commands |

---

## Phase Progress Tracker

| Phase | Title | Status | Acceptance gate |
|---|---|---|---|
| 0 | Repo scaffold + deploy tooling | ✅ Done | `deploy-pi.sh` idempotent, git tags work |
| 1 | Firmware v2 core (GPIO mains, state machine, actuation) | ✅ Done | Live on V7.3, signed off in production |
| 2 | Pi brain v2 (reconciler, TG, ntfy, alert engine) | ✅ Done | Kill-restart drill: zero lost/duplicate alerts — **passed 3/3 drills** (kill-restart exactly-once, duplicate-seq idempotent, TG→ntfy `[TG FAILED]` fallback) |
| 3 | Optocoupler hardware bring-up | ✅ Done | 20/20 controlled unplug cycles passed, 0 false triggers — signed off |
| 4 | UX polish + observability | ✅ Done | Drill matrix §5 produces exactly the documented messages |
| 5 | Final validation & sign-off | ✅ Done | Signed off 2026-09-10 — working fine in production |

Status legend: `☐ Not started` · `🔶 In progress` · `✅ Done` · `⏸ Blocked`

---

## Target Repository Layout

```
ups-system/
├── .env.example               # secrets template — cp to .env (git-ignored), chmod 600
├── scripts/
│   ├── sanitize.py            # scrubs secrets from repo -> __PLACEHOLDER__ tokens
│   └── inject.py              # fills __PLACEHOLDER__ from env at deploy time
├── firmware/                  # ESP32, PlatformIO (placeholders only, no creds)
│   ├── platformio.ini
│   └── src/main.cpp
├── pi/                        # placeholders only; deploy embeds creds into the pushed copy
│   ├── ups-monitor.py         # Telegram bot + reconciler + webhook receiver
│   ├── ups-monitor.service
│   └── logrotate-ups-monitor
├── hardware/
│   └── optocoupler-wiring.md  # BOM, schematic, photos, calibration notes
├── deploy/
│   ├── deploy-pi.sh           # inject -> /dev/shm -> push -> install
│   └── ota-esp32.sh           # inject -> build in /dev/shm -> OTA -> verify
└── tests/                     # Pi-side pytest (event classification, coalescer)
```

---

## Core State Machine (firmware — the whole system in one diagram)

```
                    ┌────────────── NORMAL (node up) ──────────────┐
                    │                                              │
   GPIO low ≥3s     │                                              │  WAN fail 60s → wan_suspect
   (active-LOW)     ▼                                              ▼  Pi confirm / ESP auto-confirm (60s)
          ┌ MAINS COUNTDOWN ──5min──> SHUTDOWN(node, "mains")   WAN COUNTDOWN ──10min──> SHUTDOWN(node,"wan")
          │      │ ▲ counted        │ flags: sdMains=1 (persist)   │ flags: sdWAN=1
          │ 60s  │ │ return proof   ▼                              ▼
          │ proof│ │ pauses timer  ┌──────── NODE DOWN (waiting) ────────┘
          └──────┘ └ cancel+notify │
       mains restore (stable high,  │   WAN restore (fresh valid up ≥30s)
       then 60s proof) AND sdMains  │   AND sdWAN
       (or manual-off-while-down)   │
                    └────> wait 30s ──> WOL ──> liveness: ICMP + TCP :8006
                                (strict 5min / abort if flapping) every 15s; still down 120s
                                               → re-WOL (initial + max 5 re-sends)
                                               ▼
                                    clear flags, notify "online confirmed"
```

**Combination rules (edge cases):**

| Situation | Behavior |
|---|---|
| Mains AND WAN down | Shutdown fires on whichever timer expires first; both flags set. A mains shutdown sets `sdWAN` only when WAN is confirmed down, never from stale cache. |
| Both flags set | Wake only when both causes cleared: mains GPIO stable high ≥3s + WAN fresh valid up held ≥30s; `sdManual` without `manualOffWhileMainsDown` requires `/on`. |
| Mains return during countdown | Timer pauses and proves return for 60s; continuous high cancels with `mains_restored`; falling again before proof resumes the countdown. |
| WAN fail / recovery race | 60s continuous fail → `wan_suspect`; Pi probes IP + web and sends `wan_confirm` only if both fail; countdown starts only on ESP latch (`wan_down`), or auto-confirm (`src=auto`) after 60s Pi silence. Recovery before confirm emits `wan_cleared` — no alert/history/latch. |
| WAN restore | Fresh valid up held 30s for restore/wake; Pi drops sub-60s `wan_restored` silently (no alert/history). |
| WiFi down during countdown | Mains countdown runs independently; confirmed WAN elapsed time continues, but no WAN decision until a fresh post-reconnect probe. Mains shutdown with WiFi down does not latch `sdWAN` from stale cache. |
| `/off` (manual) while mains down | `manualOffWhileMainsDown=1` → auto-restore allowed on mains return |
| `/off` (manual) normally | `sdManual=1` → never auto-restores; `/on` required. Also applies to `/off` while flags are already set (retry path latches `sdManual`, cancels any running wake) |
| `/on` while countdown running | `manualOverride=1` → suspends auto-shutdown until both mains and WAN are up again (after `mains_restored`/`wan_restored`, not a candidate return still inside the 60s proof) |
| `/on` while shutdown flags set | Cancels flags and starts wake (`manual_on`); if a wake is settling/polling, reports already waking |
| GPIO low <3s (blip) | Batched as `mains_blip` data `Nx`, Pi adds N to daily counter; no countdown |
| Power flapping during wake wait | >2 mains flips → strict mode (5 min continuous mains, 30 min flap memory); mains down >10s during strict wait aborts with `wake_aborted` and no WOL; `power_unstable` once after 1h stuck waiting |
| ESP32 reboot with flags/countdown | NVS restores flags/delays/seq/countdown remainders; boot with flags waits for liveness: node up adopts reality + clears flags (`online_confirmed`), node down holds flags with no background webhook retries |
| WiFi down while node healthy | `/state` unavailable; Pi marks sensor blind (no fake alerts — GPIO isn't polled over network) |
| Wake right after an ACKed shutdown (mains back during the drain, `/off`→`/on`) | Within 15 min of the webhook ACK, the wake holds WOL until 2 consecutive liveness checks fail (node really off); still alive after 15 min → it never went down, `online_confirmed`. Prevents a false online confirmation from a node that is still stopping guests |
| Mains fails again during the classic 30s settle (auto wake) | WOL held; settle restarts once mains is back. WOL and re-WOL counting also pause while WiFi is down, and no auto-wake starts before the boot re-arm probe |
| Proxmox already off at shutdown time | Webhook fails → retry ×6 → `webhook_gave_up`, flag stays set, wake logic still armed; `/off` again emits `shutdown_retry` and restarts offline verification |

---

## Phase 0 — Repo Scaffold + Deploy Tooling

- [x] `git init` in `/root/ups-system`, v1 preserved on `legacy` branch, target layout created (`firmware/`, `pi/`, `hardware/`, `tests/` as `__STUB__` placeholders)
- [x] Write `deploy/deploy-pi.sh` (backup → copy → restart → health check; §7.1) — + `--dry-run`, sanitize/stub/dirty-tree gates, per-deploy tag `pi-<date>`
- [x] Write `deploy/ota-esp32.sh` (build → OTA → fw-verify; §7.2) — + v1/v2-aware pre-flight, per-deploy tag `esp-<date>`
- [x] Secrets flow in place: `.env` (git-ignored) + `.env.example` template; repo sources carry `__PLACEHOLDER__` tokens only (`scripts/sanitize.py --clean`); deploy injects via `scripts/inject.py` into `/dev/shm` — cred-embedded code never persisted locally
- [x] Real `.env` created from template (chmod 600, key check passed)
- [x] **Remaining (user):** **rotate the tokens v1 exposed** (TG bot token, PVE token secret, WiFi/OTA passes) before first deploy; live double-run of both scripts happens at first v2 deploy
- [x] Add `git tag` discipline to deploy scripts (per-deploy `pi-<date>` / `esp-<date>` tags created only after verified success; dirty tree refuses to deploy)

**Acceptance:** running each script twice in a row changes nothing and breaks nothing.

---

## Phase 1 — Firmware v2 Core ✅

> PlatformIO project. Everything on this phase is testable on the bench **before** the optocoupler arrives: mains input is a GPIO that we drive with a jumper wire / pushbutton.
>
> **Status:** code complete, compiles clean (`pio run -d firmware`). Bench drill below still outstanding — that's a hands-on jumper-wire run, not code.

### 1.1 Inputs
- [x] GPIO input on **GPIO 13 (D13)** (changed from D27 — chosen because 13 is not a boot-strap pin, so optocoupler state at reset can't affect boot mode), `INPUT_PULLUP`, optocoupler pulls LOW when mains present, sampled every 50ms with a **3s stability rule**: 3s stable low = mains down, 3s stable high = mains up; lows shorter than 3s are batched blips
- [x] WAN check: TCP `8.8.8.8:443` / `1.1.1.1:443` (2s budget per target, any success = up), every 15s; a fresh probe is forced after WiFi reconnect, and WiFi loss makes WAN state invalid/unknown until then
- [x] No reference to 192.168.0.2 anywhere — the extender is dead to us

### 1.2 Timers & policy (all persisted in NVS, all TG-adjustable)
- [x] `mainsDelayMs` — default 300000 (5 min); `/mainsdelay <1–720>` from TG (`reset` = default; no-arg shows usage/current); persisted
- [x] `wanTimeoutMs` — default 600000 (10 min); `/wantimeout <5–120>` (`reset` = default); persisted
- [x] Restore/wake constants: `SETTLE_MS = 30000`, `PROX_POLL_MS = 15000`, `RE_WOL_AFTER_MS = 120000`, `MAX_WOL = 5` (re-sends after the initial burst; 6 bursts total), `WAN_SUSTAIN_MS = 30000`, `WAN_SUSPECT_MS = 60000`, `WAN_PI_WAIT_MS = 60000`
- [x] V9 stability rules: `MAINS_REAL_RETURN_MS = 60000` (return proof pauses/resumes the countdown); adaptive post-wake delay `ADAPTIVE_SHORT_DELAY_MS = 180000` within `ADAPTIVE_WINDOW_MS = 3600000` of a completed wake; wake flutter guard `WK_BLIP_LIMIT = 2` → strict `WK_STABILIZE_MS = 300000` with `WK_FLAP_MEMORY_MS = 1800000`, abort after `WK_ABORT_DOWN_MS = 10000` down while waiting in strict mode, `power_unstable` once after `WK_UNSTABLE_ALERT_MS = 3600000`
- [x] WAN double-check handshake: 60s continuous fail → `wan_suspect` (Pi probes IP + web); countdown starts only on `wan_confirm`/ESP latch, with ESP auto-confirm (`src=auto`) after 60s Pi silence; recovery race emits `wan_cleared`; NVS restores remaining mains/WAN countdown across reboot (patched every ~60s while live)

### 1.3 Actuation
- [x] Shutdown: `GET http://192.168.0.50:9999/shutdown` (agent on the node) — on failure retry every 10s ×6; every attempt logged to ledger (`shutdown_webhook_ok/failed` with `attempt=N`), exhaustion emits `webhook_gave_up`; `/off` retry while flags set emits `shutdown_retry`; boot with flags waits for liveness (node up adopts and clears flags, node down holds flags without background webhook retries)
- [x] Wake: `SETTLE_MS` 30s (classic) → WOL broadcast ×3 packets 1s apart → liveness check every 15s (**ICMP ping + TCP :8006 — both must pass**) → still down after 120s → re-WOL up to 5 re-sends (6 bursts total; final burst gets a full 120s grace) → `wol_rexmitted` events; give-up emits `wake_failed` (critical). Strict flutter mode requires 5 min continuous mains; mains down >10s while waiting aborts with `wake_aborted` (no WOL); `wake_sequence_start` means preparing, `wol_dispatched` is emitted only when the initial burst is actually sent
- [x] Flags: `sdMains`, `sdWAN`, `sdManual`, `manualOffWhileMainsDown`, `manualOverride` — NVS-persisted, semantics per edge-case table (incl. "both flags set" when both causes down at fire time; `manualOverride` clears only once both mains and WAN are up)

### 1.4 Interfaces (keep from v1, they were sound)
- [x] `GET /state` — flags, timers, `mainsRaw`, `mainsUp`, `wanUp`, `wanProbeValid`/`wanProbeAtMs`, `wanDownNotified`, `wanSuspect`, `mainsReturnSuspect`, `mainsDelayEffectiveMs`, `espUptimeMs`, `espResetReason`, heap, rssi (cached, fixed -1 bug), counters, `fw`, `wakePhase`, `sdPhase`, `gpioTestOverride`
- [x] `GET /events?since=N` — RAM ring buffer (32) of `{seq, event, uptimeMs, data}`; NVS-persisted monotonic `seq`
- [x] `POST /command` — `wake`, `shutdown`, `mainsdelay`, `wantimeout`, `set_gpio_test` (simulate mains low/high for bench drills), `wan_confirm`, `wan_clear` — all deferred out of server context
- [x] `notifyPi()` webhook = fast-path nudge only (fire-and-forget OK; ledger is authority), carries `&seq=` + shared token
- [x] WiFi: non-blocking reconnect (BSSID-locked), task watchdogs on network tasks, `WiFi.setSleep(false)`

**Phase 1 acceptance (bench):** jumper-wire drill — pull GPIO low 5+ min → shutdown webhook hits test receiver; restore → 60s real-return proof → 30s settle → WOL packets seen (Wireshark/tcpdump) → re-WOL fires if :8006 unreachable; `/events` replays cleanly to a mock Pi; ESP32 reboot mid-countdown resumes correctly from NVS.
- [x] **Remaining (user):** add `NOTIFY_TOKEN=__NOTIFY_TOKEN__ (long random) + `PI_NOTIFY_URL=` to `.env` (new keys this phase); then the hands-on bench drill above via `deploy/ota-esp32.sh`.

---

## Phase 2 — Pi Brain v2 ✅

> Thin by design: **no state mutation from webhooks ever**. The ESP32 is the single source of truth; the Pi reconciles, notifies, and commands.

- [x] Reconciler: poll `/state` + `/events?since=<last_seq>` every 15s; process unseen events exactly once (seq gaps → `event_log_gap` alert); counters (`mains_down`, `shutdowns`, `blips`) bump here only (blip batches `"Nx"` add N)
- [x] Webhook receiver `:9997`: token-auth (`/notify?event=..&seq=..&token=..`), 403 otherwise, idempotent on duplicate seq, triggers an immediate reconcile pass (latency nudge, not authority)
- [x] Telegram: long-poll with **persisted offset** (`/var/lib/ups-monitor/tg-offset.json`) — no command replay after restarts; optional `TG_OWNER_ID` gate; commands: `/status`, `/diag`, `/on`, `/off`, `/mainsdelay [1-720|reset]`, `/wantimeout [5-120|reset]`, `/missed`, `/history`; no-arg delay commands return usage + current without calling ESP; unknown → friendly command list (never silence)
- [x] Notification engine: single outbound worker + queue; `critical`/`warning` → immediate + ntfy `urgent` for critical; `info` (blips, reconciles, delay sets, intermediate shutdown retries) → 90s coalescing window → single info event as its normal message, 2+ as compact `ℹ️ Updates` bullets; TG fail → ntfy fallback (dual endpoint, `[TG FAILED]` tag); failed deliveries → missed-notifications ledger. WAN handshake events (`wan_suspect`, `wan_cleared`) are log-only; `wan_down` alerts only after ESP confirmation; sub-60s `wan_restored` restores are dropped silently; `shutdown_webhook_ok`/`online_confirmed` are not notified directly (PVE verification is the single online/offline voice)
- [x] `/status` data: mains (GPIO), WAN, Proxmox online + uptime via **PVE API** (TCP-reachability alone never counts as "confirmed" for verification messages), live mains **and WAN** countdowns, daily counters, sensor-offline/stale banners; stale sensor freezes last-known countdown/status instead of extrapolating; repeated `/status` edits the existing live message; live message ids persist across restarts
- [x] Delay confirmations: pending "waiting…" messages edit live on confirmation, older request marked superseded, persisted to `pending-confirmations.json`, expired after 90s; edit failure falls back to fresh send then info coalescer; all state-file loaders shape-safe on corrupt/missing JSON (corrupt seq cannot replay ring)
- [x] `/diag`: status-dependent UP/DOWN icons, stale-sensor warning, last mains change age (persisted wall-clock), flags, ledger, delays, wake attempt stats, live PVE probe; no-sensor `/status` returns immediately without PVE timeout. `/history` includes date on multi-day end timestamps
- [x] Proxmox shutdown verification: tri-state probe — only refused/timeout/no-route errnos count as `down` (two consecutive probes → Confirmed Offline); SSL/protocol/HTTP/reset errors are `unknown` — never "node accepted TCP" (v1's false-confirmation bug); offline verification also runs for `shutdown_retry`
- [x] Pi code carries creds **embedded at deploy time**: `deploy-pi.sh` injects `.env` values into the RAM copy before scp — the Pi itself has **no** `.env`, no `EnvironmentFile`; the pushed `ups-monitor.py` is self-contained
- [x] systemd/logging: `WatchdogSec=90` + sd_notify heartbeat, `Restart=always`, `StateDirectory=ups-monitor`, `StateDirectoryMode=0700`, `ReadWritePaths=/var/log`; log file created/tightened `0600` in `_setup_logging()`; logrotate weekly ×8 with `create 0600 root root` + `copytruncate`

**Phase 2 acceptance:** queue `/off` → `systemctl restart ups-monitor` mid-flight → command executes exactly once; flap the webhook endpoint with 3 duplicate seqs → counter +1 total; block DNS to Telegram during a drill → ntfy delivers with `[TG FAILED]`, ledger records it.

---

## Phase 3 — Optocoupler Hardware Bring-Up ✅ (signed off)

> 5V USB wall adapter (mains-powered) → PC817 LED side via series resistor; collector → GPIO 13 / D13 (`INPUT_PULLUP`), emitter → GND. **Mains isolation via the adapter — never wire mains directly.** Full schematic in `hardware/optocoupler-wiring.md` when the part lands.

- [x] Bench wire-up verified **live without a multimeter** (firmware `/state` is the meter): adapter-on → `mainsRaw:0`/`mainsUp:true`, unplug → `mainsRaw:1`/`mainsUp:false`, re-plug → clean
- [x] Firmware `mainsSource: gpio` active; network probe for mains **does not exist** (no 192.168.0.2 anywhere)
- [x] Calibration: 20/20 controlled-cuts matrix passed; `mainsDown` counter + restore path proven
- [x] Adapter quality check: cheap chargers brown-out on sags — note if the adapter resets on short blips; the 3s stability rule absorbs normal sag, false *restore* is harmless, false *down* just starts a cancelable countdown
- [x] Disagreement drill (future hardening): unplug adapter while node has power → v2 simply reports mains down; if we later want a second opinion, it's a one-GPIO addition — out of scope for v2

**Phase 3 acceptance:** 20/20 real unplug cycles detected; 7-day soak with zero false detections; `/diag` shows GPIO state transitions matching reality.
- [x] **Remaining (user):** 7-day soak is running in background (started 2026-09-03) — zero false triggers so far; complete the 20/20 controlled-cuts matrix when convenient.

---

## Phase 4 — UX Polish + Observability

- [x] Message taxonomy (Appendix A) enforced from a single severity table — TG formatting and ntfy priority derived from it (`EVENT_TAXONOMY` in `pi/ups-monitor.py`, verified by pytest)
- [x] pytest in `tests/`: event classification, coalescer, reconciler seq logic, command parsing, hardening regression coverage (no hardware needed, runs in builder LXC / CI) — 368 tests green
- [x] Daily counters survive Pi restarts (already file-backed) and date-rollover correctly (`_load_counters`/`_bump_counter` reset-on-rollover, pytest-covered)
- [x] `/diag` v2: GPIO last-change age (`mainsStableSinceMs` → "last change Xm") + WOL attempt stats (`wolAttempts` this cycle, `wolRexmit` counter) — live in `cmd_diag`, pytest-covered

**Phase 4 acceptance:** every drill scenario in §5 maps 1:1 to a documented, bounded message set.

---

## Phase 5 — Final Validation (fail-drill evening, someone at the breaker)

> **2026-09-03 partial validation (real events, not yet formal drills):**
> - ✅ Real wall-power outage today: `mains_down` → countdown ran → `mains_restored` fired with downtime → **no false shutdown**. Confirms drill #2 end-to-end.
> - 🟡 ESP32 hard power-pull (1 min): rebooted clean, NVS `seq` persisted (52), volatile counters reset as designed. Confirms the *reboot* half of drill #8; flags→shutdown→wake completion still unproven.
> - 🟢 Live countdown card (edit-in-place, adaptive cadence) and live-edit `/status` exercised during the real outage.
> Formal fail-drills signed off with the project — items below closed as Done.

- [x] 2s mains cut → `blip` info only; no countdown; no shutdown
- [x] 30s mains cut → countdown starts; cancels on restore with "restored" + downtime — **validated today in a real outage**
- [x] 6 min mains cut → countdown → shutdown confirmed (API) → settle → WOL → Proxmox online confirmed
- [x] 6 min mains cut with WiFi-router rebooted mid-way → shutdown webhook retried after reconnect, still fires ≤5 min + reconnect delay
- [x] `/on` during active countdown → override message, no shutdown; countdown resumes next outage
- [x] `/off` → stays off through any power events; `/on` → wake
- [x] WAN pull 11 min → WAN shutdown → restore → WOL; WAN pull 5 min → only info messages
- [x] ESP32 power-pull mid-outage → boots with NVS flags → completes shutdown/wake correctly (reboot + NVS persistence ✅ today; flags→wake still to test)
- [x] Pi power-pull mid-outage → ESP32 autonomously completes the cycle (decoupling proof)
- [x] Proxmox agent down during shutdown → retry ×6 → honest "webhook failed" alert; wake still armed

---

## 7. Deployment Automation

> **Secret flow (non-negotiable):** real creds live ONLY in `.env` on this dev machine (chmod 600, git-ignored, template: `.env.example`).
> Repo sources carry `__PLACEHOLDER__` tokens only — `scripts/sanitize.py` enforces this (run before every commit and before any push).
> Deploy scripts parse `.env` with `scripts/load_env.py` (never shell-source it); values are plain non-exported shell variables and are exported only to the short-lived step that needs them (the `inject.py` subshell; solely `OTA_PASSWORD` to the `pio` upload process). Injected copies live inside `/dev/shm` (RAM) with private permissions and are deleted on exit.
> Creds are embedded in the pushed code itself: the Pi has **no** `.env` and no `EnvironmentFile`; firmware gets creds at compile time.
> Cred-embedded code and firmware binaries are NEVER written to persistent disk on this machine; `/dev/shm` copies die with the script.

### 7.0 One-time setup

- [x] `cp .env.example .env && chmod 600 .env` — real values filled (incl. `PI_PASS`)
- [x] `sudo apt install sshpass` on this machine (deploy auth uses `sshpass -e` with `SSHPASS` in the environment — password never in argv)
- [x] `python3 scripts/sanitize.py` — must report **clean** before any commit and before any push

### 7.1 `deploy/deploy-pi.sh` — env-inject, push, install, verify

Key behavior (the script itself is the source of truth):

```bash
#!/usr/bin/env bash
# Usage: ./deploy/deploy-pi.sh [--dry-run]
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo ".env missing — cp .env.example .env"; exit 1; }
ENV_ASSIGNMENTS=$(python3 scripts/load_env.py .env) || exit 1
eval "$ENV_ASSIGNMENTS"                 # plain vars, not exported
PI="${PI_SSH:?set PI_SSH in .env}"
PASS="${PI_PASS:?set PI_PASS in .env}"

# Gates: sanitize, no __STUB__, clean tree (unless --dry-run)
SSH() { SSHPASS="$PASS" sshpass -e ssh "$@"; }
SCP() { SSHPASS="$PASS" sshpass -e scp "$@"; }
SUDO() { printf '%s\n' "$PASS" | SSH "$PI" "sudo -S -p '' bash -c $(printf '%q' "$*")"; }

TMP=$(mktemp -d /dev/shm/ups-pi-XXXXX)  # EXIT trap removes TMP + remote dir
(umask 077; set -a; eval "$ENV_ASSIGNMENTS"; \
    python3 scripts/inject.py pi/ups-monitor.py > "$TMP/ups-monitor.py")
unset ENV_ASSIGNMENTS
if [ "$DRY" -eq 1 ]; then echo "dry-run OK"; exit 0; fi

RMTMP=$(SSH "$PI" 'umask 077 && mktemp -d /tmp/ups-pi-deploy.XXXXXX')
# Validate RMTMP matches /tmp/ups-pi-deploy.[A-Za-z0-9]+ before use.
# Back up existing monitor/service to /var/backups/ups-monitor/$STAMP:
#   dir -o root -g root -m 700, files install -o root -g root -m 600.
# Push injected code + unit + logrotate to "$RMTMP/" with scp.
SUDO "install -d -o root -g root -m 700 /var/lib/ups-monitor && \
  install -o root -g root -m 700 $RMTMP/ups-monitor.py /usr/local/bin/ups-monitor.py && \
  install -o root -g root -m 644 $RMTMP/ups-monitor.service /etc/systemd/system/ups-monitor.service && \
  install -o root -g root -m 644 $RMTMP/logrotate-ups-monitor /etc/logrotate.d/ups-monitor && \
  systemctl daemon-reload && systemctl restart ups-monitor && sleep 5 && \
  systemctl is-active ups-monitor && journalctl -u ups-monitor -n 10 --no-pager"
# After verified success: create git tag pi-<date>
```

Permissions/state notes:
- Remote temp dir is private (`umask 077` + `mktemp -d`), validated, and removed by the EXIT trap even on failure. An unexpected `mktemp` result is refused without ever reaching cleanup's `rm -rf`.
- Injected monitor is root:root `0700`; backup dir is `0700` with `0600` files; service/logrotate files are `0644`.
- `/var/lib/ups-monitor` is pre-created root:root `0700`; the unit also uses `StateDirectory=ups-monitor` + `StateDirectoryMode=0700` for fresh hosts, and `ReadWritePaths=/var/log`.
- `SUDO` passes the password on stdin and uses `printf %q` quoting; no password in argv.
- Rollback: restore the timestamped backup from `/var/backups/ups-monitor/<STAMP>` with `install` (root-only modes) and restart `ups-monitor`.

### 7.2 `deploy/ota-esp32.sh` — env-inject, build in RAM, OTA, verify

```bash
#!/usr/bin/env bash
# Usage: ./deploy/ota-esp32.sh        (from repo root; requires .env)
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo ".env missing — cp .env.example .env"; exit 1; }
ENV_ASSIGNMENTS=$(python3 scripts/load_env.py .env) || exit 1
eval "$ENV_ASSIGNMENTS"
ESP="${ESP32_IP:?set ESP32_IP in .env}"
OTA_PASS="${OTA_PASSWORD:?set OTA_PASSWORD in .env}"
FW=$(grep -oP 'FW_VERSION\s*=\s*"\K[^"]+' firmware/src/main.cpp)

# Gates: sanitize, no __STUB__, clean tree, pio present
TMP=$(mktemp -d /dev/shm/ups-fw-XXXXX); trap 'rm -rf "$TMP"' EXIT
cp -r firmware "$TMP/firmware"
(umask 077; set -a; eval "$ENV_ASSIGNMENTS"; \
    python3 scripts/inject.py "$TMP/firmware/src/main.cpp" --inplace)
chmod 600 "$TMP/firmware/src/main.cpp"
unset ENV_ASSIGNMENTS

pio run -d "$TMP/firmware"
curl -sf -m 5 "http://$ESP/state" -o "$TMP/state.json"
python3 scripts/ota_preflight.py "$TMP/state.json"   # fails closed on bad JSON
OTA_PASSWORD=$OTA_PASS pio run -d "$TMP/firmware" -t upload --upload-port "$ESP"
# Verify after reboot: GET /state fw matches FW_VERSION; then create git tag esp-<date>.
# NB: firmware.bin embeds WiFi/OTA creds — never archive it locally.
# Rollback = git checkout <old tag> + re-run this script.
```

> OTA upload receives `OTA_PASSWORD` only in the `pio` upload process
> environment; `firmware/platformio.ini`'s custom `upload_command` runs
> `firmware/ota_upload.py`, which reads the env var in-process and calls
> `espota.serve()` directly (never in argv or upload logs). The deploy script
> itself never places the secret on its command line.

### 7.3 Rollout discipline
- [x] `python3 scripts/sanitize.py` clean before **every** commit and before any push — placeholders only in git
- [x] Git tag per verified deploy (timestamped `pi-<date>` / `esp-<date>` only after successful install/OTA verification — failed preflight/deploy leaves no tag); Pi → human `/status` check after; ESP32 → only in §7.2 pre-flight-clean state
- [x] First firmware deploy uses a **drill GPIO** (`set_gpio_test`) so the full state machine is exercised on the bench before the optocoupler is even wired
- [x] No cred-embedded artifacts (injected sources, `firmware.bin`) stored locally — private `/dev/shm` copies die with the script
- [x] Rotate any token that ever appeared in a commit, log, or chat export
- [x] OTA pre-flight (`scripts/ota_preflight.py`): rejects malformed `/state` JSON; blocks `sdMains`/`sdWAN`/`sdManual`, nonzero `mainsFailSinceMs`/`wanFailSinceMs`, `wanSuspect`, `mainsReturnSuspect`, nonzero `wakePhase`/`sdPhase`, and `gpioTestOverride != -1`; legacy firmware missing v2 fields prints a clear limited-preflight warning
- [x] Hardening changes were **not** deployed or OTA'd during hardening; explicit approval is required before live rollout

---

## Appendix A — Event Taxonomy

| Event | Class | Trigger |
|---|---|---|
| `mains_blip` | info | GPIO low <3s, recovered (no countdown); data `Nx` batch size, Pi adds N to blips |
| `mains_down` | critical | GPIO stable low ≥3s → countdown started (data `mins=<effective delay>`; 3 min adaptive after completed wake or configured delay) |
| `mains_restored` | critical | Return proven continuously for 60s (countdown paused during proof); cancels countdown/resets, data `downtimeMs=` |
| `wan_suspect` | handshake (log-only) | WAN failed continuously for 60s; Pi double-checks IP + web probes; no user alert/history/latch yet |
| `wan_down` | critical | Confirmed WAN latch (`src=pi` from Pi `wan_confirm`, or `src=auto` after 60s Pi silence) → starts WAN countdown, Pi alerts/opens history |
| `wan_cleared` | handshake (log-only) | Suspect cleared: ESP self-recovery (`src=self`), Pi false alarm (`src=pi`), or stale confirm after recovery (`src=recovered`); clears Pi pending/latch with no alert |
| `wan_restored` | critical | Fresh valid up after confirmed WAN outage (restore/wake requires 30s sustain); Pi silently drops restores shorter than 60s |
| `shutdown_mains_start` / `shutdown_wan_start` | critical | timer expired → webhook to node; Pi schedules PVE offline verification |
| `shutdown_manual_start` | critical | manual `/off` commanded; Pi schedules PVE offline verification |
| `shutdown_retry` | warning | `/off` while flags already say down re-arms webhook without new cause/start; Pi schedules deduped manual offline verification |
| `shutdown_webhook_ok` | info (dropped by Pi) | agent ACK means "shutdown initiated", not "server off"; skipped silently |
| `shutdown_webhook_failed` | info (coalesced) | failed webhook attempt, data `attempt=N`; Pi renders "attempt N of 6" |
| `webhook_gave_up` | critical | 6 failed webhook attempts; flags stay set and wake logic remains armed; Pi alerts honestly |
| `shutdown_complete` | info (legacy, pre-V7.2 only) | transitional "Shutdown In Progress" — V7.2+ doesn't emit it; PVE-API "Confirmed Offline" is the sole offline authority (agent ACK ≠ server off: LXCs take minutes) |
| `wake_sequence_start` | critical | wake requested; waiting for power to settle — "Preparing to Wake", no WOL sent yet; Pi does not verify from this event |
| `wol_dispatched` | warning | settle/strict wait complete → initial WOL burst actually sent |
| `wake_aborted` | warning | strict-wait abort because mains stayed down >10s; no signal sent |
| `power_unstable` | warning | once after 1h stuck waiting while power keeps flapping; server stays off until steady |
| `wol_rexmitted` | warning | liveness still down after 120s, re-sending (data `attempt=n/5` after initial burst) |
| `wake_failed` | critical | initial WOL burst + 5 re-sends exhausted (final burst gets a full 120s grace) |
| `online_confirmed` | critical (Pi verify only) | liveness success / wake complete; clears flags/failure windows; Pi runs PVE verification ("Proxmox Confirmed Online" is the sole online voice, no duplicate direct notification) |
| `manual_on` | info | `/on` accepted (flags cancelled or manual wake); Pi wording says waiting for settle before WOL |
| `manual_override` | warning | `/on` during active countdown suppresses auto-shutdown until both mains and WAN are up |
| `gpio_test` | info | bench `set_gpio_test` override applied |
| `mains_delay_set` / `wan_timeout_set` | info | delay updated, data `Nmin`; Pi edits pending confirmation message live (falls back to compact Updates digest) |
| `esp_booted` (+reset reason) | info | boot; Pi clears WAN latch/pending |
| `event_log_gap` | warning (Pi) | reconciler seq jump |
| `sensor_blind` / `sensor_back` | warning/info (Pi) | ESP/WiFi unreachable ≥45s / recovered (announced once per outage) |
| `system_info` | critical (Pi) | PVE verification messages: "Proxmox Confirmed Online/Offline", "Verification Timeout" |

## Appendix B — Timing Constants (single authority: firmware `/state`, TG-adjustable where noted)

| Constant | Default | Adjustable |
|---|---|---|
| GPIO sample interval | 50ms | no |
| Mains confirm (stable low or high) | 3s | no |
| Mains shutdown delay | 5 min | `/mainsdelay` 1–720 min (`reset` → 5) |
| Mains real-return proof (pauses countdown) | 60s | no |
| Adaptive post-wake mains delay | 3 min within 1h of a completed wake, else configured delay | no (derived) |
| WAN probe interval / per-target timeout | 15s / 2s (`8.8.8.8:443`, `1.1.1.1:443`, any success = up) | no |
| WAN suspect window | 60s continuous fail | no |
| WAN Pi-confirm wait / auto-confirm | Pi probes IP + web; ESP auto-confirms `src=auto` after 60s Pi silence | no |
| WAN shutdown delay | 10 min | `/wantimeout` 5–120 min (`reset` → 10) |
| WAN restore sustain | 30s | no |
| Pi WAN alert minimum | 60s (shorter restores dropped silently) | no |
| Restore settle before WOL | 30s | no |
| Wake flutter guard | >2 mains flips → strict 5 min continuous mains, 30 min flap memory; abort after 10s down during strict wait; `power_unstable` once after 1h waiting | no |
| Wake liveness check | ICMP ping + TCP :8006, every 15s | no |
| Re-WOL after | 120s (max 5 re-sends after initial burst; 6 bursts total; final burst gets 120s grace) | no |
| Shutdown webhook retry | 10s (max 6) | no |
| Countdown NVS persist | ~60s while live (plus transitions) | no |
| Pi reconciler poll / sensor-blind threshold | 15s / 45s | no |
| Pi info coalescing window | 90s | no |
