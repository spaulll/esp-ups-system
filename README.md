# UPS Monitor v2

Optocoupler-based UPS power monitor for a Proxmox homelab. Rebuild of the
v1 system (branch [`legacy`](../../tree/legacy)) — v1 inferred mains state from
network reachability (TCP probe to 192.168.0.2) which produced constant fake
powercut alerts. v2 measures electricity directly on a GPIO; the network is
used only for actuation (shutdown webhook, WOL) and reporting (Telegram/ntfy).

**Read [`UPGRADE_PLAN.md`](UPGRADE_PLAN.md) first** — it is the single source
of truth for scope, phased TODOs, acceptance gates, locked timings (Appendix B),
event taxonomy (Appendix A), and deployment automation.

## Architecture

```
Wall mains ──→ 5V USB adapter ──→ PC817 optocoupler ──→ ESP32 GPIO 13 (D13)
                                                           │
                                      ┌────────────────────┤
                                      ▼                    ▼
                                  Pi brain            Telegram / ntfy
                                 (reconciler,          (notification)
                                  webhook, PVE,
                                  countdown cards)
```

- **ESP32** (autonomy authority): GPIO 13 mains detection, 60s return proof, V9 power-stability rules, event ledger, WOL/shutdown, WiFi BSSID-locked
- **Pi** (control plane, thin): `/state` + `/events` reconciler, Telegram bot, ntfy fallback, PVE verification — never mutates state
- **Notifications**: Telegram primary, ntfy fallback, info coalescing (90s window), live countdown cards and live `/status`

## Branch layout

| Branch | Purpose |
|---|---|
| `main` | v2 rebuild — all work happens here |
| `legacy` | sanitized v1 snapshot: firmware `main.cpp`, Pi `ups-monitor.py`, `README.md` (v1 system doc) |

## Current state

| Area | Status |
|---|---|
| Firmware v2 (GPIO D13, V9 stability rules, event ledger, WOL/shutdown) | ✅ Implemented — RAM PlatformIO build clean |
| Pi control plane (reconciler, Telegram/ntfy, PVE verification) | ✅ Implemented — 409 pytest green |
| Optocoupler hardware bring-up | ✅ Wired, verified — 20/20 matrix passed |
| Production hardening (Phases 0–3) | ✅ Implemented and committed |
| Documentation + automated verification (Phase 4) | ✅ Docs synced, automated checks green |
| Live rollout | ✅ Running in production; every deploy/OTA is operator-gated (explicit approval) |

## Repository layout

```
scripts/       sanitize.py, inject.py, load_env.py (safe .env parser), ota_preflight.py
firmware/      ESP32 PlatformIO project (GPIO mains sense, V9 state machine, WOL, shutdown agent)
pi/            Pi brain: Telegram bot, event reconciler, ntfy fallback, PVE verification, service + logrotate
hardware/      Optocoupler wiring notes (PC817 + 5V adapter, isolated)
deploy/        deploy-pi.sh, ota-esp32.sh (inject creds into /dev/shm copies at push time)
tests/         Pi/deploy/service/sanitize pytest suite
```

Secrets live only in a git-ignored `.env` (chmod 600, template `.env.example`).
Sources carry `__PLACEHOLDER__` tokens. Deploy scripts parse `.env` with
`scripts/load_env.py` (no shell evaluation), export values only to the
short-lived step that needs them (`inject.py` subshell; `OTA_PASSWORD` only
to the `pio` upload process, whose custom in-process uploader reads it from
env — never argv or upload logs), build injected copies in `/dev/shm`, and
clean them up on exit. Cred-embedded code and firmware binaries are never persisted
on this machine.

Deploy hardening: the Pi monitor is installed root:root `0700`, backups are
`0700` directories with `0600` files, `/var/lib/ups-monitor` is `0700` (also
`StateDirectory=ups-monitor` in the unit), and logs are `0600` with logrotate
`copytruncate`. Timestamped deploy tags are created only after verified
success (failed preflight/deploy leaves no tag). OTA pre-flight
(`scripts/ota_preflight.py`) fails closed on malformed `/state` JSON and
refuses active incidents, countdowns, wake/shutdown progress, or GPIO test
override.

## Key timings and behavior (V9)

See `UPGRADE_PLAN.md` Appendix B for the complete source-of-truth table.

- **Mains**: active-LOW optocoupler on GPIO 13, sampled every 50ms; 3s stable
  low starts the countdown (default 5 min, `/mainsdelay` 1–720). A return
  pauses the countdown and must stay stable for 60s before cancelling; a short
  dip (<3s) is a blip. Within 1h of a completed wake, the effective re-shutdown
  delay drops to 3 min.
- **WAN**: TCP egress probes every 15s (`8.8.8.8:443` / `1.1.1.1:443`, 2s each).
  60s continuous failure emits `wan_suspect`; the Pi double-checks its own
  vantage point and confirms only if both probes fail. The countdown (default
  10 min, `/wantimeout` 5–120) starts only on confirmation; ESP auto-confirms
  after 60s of Pi silence. WiFi loss makes WAN unknown until a fresh probe;
  restore requires 30s sustain, and Pi drops sub-60s restores silently.
- **Shutdown/wake**: shutdown webhook retries every 10s ×6, with PVE API
  verification as the sole offline authority. Wake waits 30s settle → initial
  WOL burst ×3 → liveness (ICMP + TCP `:8006`) every 15s → re-WOL every 120s
  up to 5 re-sends (6 bursts total) → `wake_failed`. More than 2 mains flips
  while waiting enters strict mode (5 min continuous power, 30 min flap
  memory); mains down >10s during strict wait emits `wake_aborted` with no WOL;
  `power_unstable` is sent once after 1h stuck waiting. `wake_sequence_start`
  means "preparing"; `wol_dispatched` means the signal was actually sent.
- **Reboot safety**: flags, delays, event seq, and countdown remainders are
  NVS-persisted. Boot with flags waits for liveness: node up adopts reality
  and clears flags; node down holds flags with no background shutdown retries.

## Quick reference

- Pi (control plane): `pi@192.168.0.169` (wired LAN)
- ESP32 (sensor/actuator): `192.168.0.178` (OTA-enabled)
- Proxmox node: `192.168.0.50` (shutdown agent `:9999`, API `:8006`)

## Telegram commands

Available after typing `/` in the bot chat:

| Command | Description |
|---|---|
| `/status` | Live status; during mains/WAN countdown edits in place every 5s. Stale sensor data is frozen and labeled last-known. |
| `/diag` | Technical diagnostics: last mains change, flags, ledger, wake stats, PVE probe (up to 6s), stale-sensor banner |
| `/on` | Wake the server, cancel a pending shutdown, or suspend an active countdown (override lasts until both causes clear). Honest when already waking. |
| `/off` | Shut the server down (refuses if PVE API is unreachable; confirms offline via PVE API, not webhook ACK) |
| `/mainsdelay` | `[1–720\|reset]` — set power-loss delay; no argument shows usage/current; `reset` = 5 min |
| `/wantimeout` | `[5–120\|reset]` — set internet-loss delay; no argument shows usage/current; `reset` = 10 min |
| `/missed` | Show alerts that failed both Telegram and ntfy |
| `/history` | Recent outages newest first; multi-day end timestamps include the date |

Telegram message semantics: critical/warning events send immediately, info
events coalesce for 90s — one info event arrives as its normal message, while
2+ become a compact `ℹ️ Updates` bullet digest; Telegram failure falls back to
ntfy tagged `[TG FAILED]`. PVE-verified "Confirmed Online/Offline" is the single online/offline
voice (`shutdown_webhook_ok` and `online_confirmed` are not notified directly;
WAN suspect/cleared are log/handshake-only). Delay changes edit their pending
message; a newer request marks the older one superseded; unconfirmed requests
expire after 90s. Live message ids and pending confirmations persist across
restarts and are cleaned up or adopted at startup.

## Key invariants

- Mains sensed by **optocoupler on GPIO 13 (D13), active-LOW** — never via network
- ESP32 is the autonomy authority (countdowns, shutdown, WOL); the Pi is control plane only and never mutates ESP state
- Event flow: ESP32 event ledger (seq + `GET /events?since=N`) → Pi reconciler; webhooks are fast-path nudges, ledger is authority
- All secrets are `__PLACEHOLDER__` tokens in source, injected at deploy time from `.env`
- Run `python3 scripts/sanitize.py` before every commit and before any push
