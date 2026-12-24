<div align="center">

# ⚡ ESP UPS System

**Your homelab notices a power cut, shuts the server down safely, and turns it back on when power returns, without you having to do anything.**

![ESP32](https://img.shields.io/badge/ESP32-PlatformIO-E7352C?logo=espressif&logoColor=white)
![Raspberry Pi](https://img.shields.io/badge/Raspberry%20Pi-Python%203-A22846?logo=raspberrypi&logoColor=white)
![Proxmox](https://img.shields.io/badge/Proxmox-auto%20shutdown%20%26%20wake-E57000?logo=proxmox&logoColor=white)
![Telegram](https://img.shields.io/badge/Alerts-Telegram%20%2B%20ntfy-26A5E4?logo=telegram&logoColor=white)
![Tests](https://img.shields.io/badge/tests-409%20passing-brightgreen)

</div>

---

## 🤔 What is this?

A UPS keeps your server running for a while when the power goes out, but the battery only lasts so long. If nothing shuts the server down in time, it crashes when the battery dies, and it stays off after the power comes back.

This project handles that automatically:

1. 🔌 **Detects a power cut within 3 seconds**, by sensing the wall power electrically.
2. 📱 **Sends you a Telegram message** with a live countdown.
3. 🛑 **Shuts the server down safely** if the power stays out (after 5 minutes by default).
4. 🔄 **Turns the server back on** with Wake-on-LAN once the power is back and steady.
5. ✅ **Confirms each step** ("Confirmed Offline", "Confirmed Online") by checking the server itself.

It does the same if your **internet** stays down for too long (10 minutes by default).

---

## 🗺️ How it fits together

```mermaid
flowchart LR
    WALL["⚡ Wall power"] --> CHG["🔌 5V USB charger<br/>plugged into the wall"]
    CHG --> OPTO["💡 Optocoupler<br/>safe electrical isolation"]
    OPTO -->|"GPIO 13"| ESP["🧠 ESP32<br/>makes every decision"]
    ESP -->|"safe shutdown"| SRV["🖥️ Proxmox server"]
    ESP -->|"Wake-on-LAN"| SRV
    ESP <-->|"events and commands"| PI["🍓 Raspberry Pi<br/>the messenger"]
    PI --> TG["📱 Telegram"]
    PI -.->|"if Telegram fails"| NTFY["🔔 ntfy"]
    TG -->|"/status /on /off"| PI

    subgraph UPS["🔋 Running on UPS battery"]
        ESP
        PI
        SRV
    end
```

| Part | Job |
|---|---|
| 🧠 **ESP32** | Watches the power and the internet, runs the countdowns, shuts the server down and wakes it up. It works on its own, even if the Pi is offline. |
| 🍓 **Raspberry Pi** | Sends you the messages and passes your Telegram commands to the ESP32. It never makes power decisions. |
| 💡 **Optocoupler + USB charger** | The charger goes dark the moment wall power is lost, and the optocoupler passes that signal to the ESP32 without connecting it to mains. |

> **Why sense electricity directly?** Version 1 guessed whether power was out by pinging a device on the network. Network hiccups caused constant false "power cut" alerts. Version 2 measures the power itself, so a network glitch can't trigger a shutdown.

---

## ⏱️ What happens in a power cut

```mermaid
flowchart TD
    A["⚡ Power goes out"] --> B{"Still out<br/>after 3 seconds?"}
    B -->|No| BLIP["😌 Just a blip<br/>counted, no alarm"]
    B -->|Yes| C["🔴 Telegram: Utility Power Lost<br/>5-minute countdown starts"]
    C --> D{"Power back and steady<br/>for 60 seconds?"}
    D -->|Yes| OK["🟢 Power Restored<br/>countdown cancelled"]
    D -->|"No, time is up"| E["🔴 Safe shutdown sent to the server"]
    E --> F["✅ Proxmox Confirmed Offline"]
    F --> G{"Power back?"}
    G -->|Yes| H["⏳ Wait 30 seconds<br/>for power to settle"]
    H --> I["🟡 Wake signal sent"]
    I --> J["✅ Proxmox Confirmed Online"]
```

What you see on your phone:

```text
🔴 Utility Power Lost
The server will shut down in 5 minutes if power doesn't return.
Tap /status to watch the countdown.

🔴 Shutting Down — Power Timeout
Power has been out past the limit. Sending shutdown to the server now.

✅ Proxmox Confirmed Offline

🟡 Preparing to Wake
Waiting for power to settle before sending the wake signal.

✅ Proxmox Confirmed Online
⏱ Power was out for 23m 40s in total.
```

---

## ✨ Features

- 🎯 **No false alarms.** Power is measured electrically, dips under 3 seconds are only counted as blips, and a return must hold for 60 seconds before the countdown is cancelled.
- 🌐 **Internet watchdog.** If the internet is down for 10 minutes, the server shuts down too. Both the ESP32 and the Pi check before an outage counts as real.
- 🌩️ **Handles flickering power.** If the power keeps flickering, the server stays off until power has been steady for 5 minutes, so it doesn't boot into an unstable supply.
- 🔁 **Keeps trying to wake the server.** If the server doesn't come up, the wake signal is re-sent up to 5 more times.
- 📲 **Live countdown.** `/status` updates the same message every few seconds, so your chat doesn't fill up.
- 🔕 **Fewer notifications.** Minor updates are grouped into one message, and important alerts are sent right away.
- 🛟 **Backup alerts.** If Telegram is unreachable, alerts go to ntfy instead. Anything that fails both is listed by `/missed`.
- 💾 **Survives reboots.** Settings, countdowns and the event log are saved, so restarting the ESP32 or the Pi doesn't lose state or send duplicate alerts.
- 🔐 **No secrets in the code.** Passwords and tokens live only in a private `.env` file and are added at deploy time.

---

## 💬 Telegram commands

Type `/` in the bot chat to see the menu.

| Command | What it does |
|---|---|
| `/status` | 📊 Power, internet and server status, with a live countdown during an outage |
| `/on` | ▶️ Wake the server, or cancel a shutdown that's counting down |
| `/off` | ⏹️ Shut the server down. It stays off until you send `/on` (if sent during a power cut, it wakes when power returns) |
| `/mainsdelay 10` | ⏲️ Wait 10 minutes after a power cut before shutting down (1–720, `reset` = 5) |
| `/wantimeout 20` | 🌐 Wait 20 minutes after an internet outage before shutting down (5–120, `reset` = 10) |
| `/history` | 🗂️ Recent power and internet outages |
| `/missed` | 📭 Alerts that couldn't be delivered |
| `/diag` | 🔧 Technical details for troubleshooting |

---

## 🧰 What you need

| Item | Notes |
|---|---|
| ESP32 dev board | Any common ESP32 board with WiFi |
| PC817 optocoupler module | Ready-made module; see [wiring notes](hardware/optocoupler-wiring.md) |
| 5V USB charger | Plug it into the **wall**, not into the UPS, so it loses power in a cut |
| Raspberry Pi | Any model that runs Python 3 and systemd |
| Proxmox server | Wake-on-LAN enabled in the BIOS, plus the small shutdown agent in [`proxmox/`](proxmox/) |
| UPS | Powers the server, the Pi, the ESP32 and your router |

> ⚠️ **Safety first:** never connect mains voltage to the ESP32 or the optocoupler. The USB charger provides the isolation. See [`hardware/optocoupler-wiring.md`](hardware/optocoupler-wiring.md).

---

## 🚀 Getting started

```bash
# 1. Add your settings (tokens, IPs, WiFi). This file never goes into git.
cp .env.example .env && chmod 600 .env
nano .env

# 2. Run the checks
python3 -m pytest -q
python3 scripts/sanitize.py        # must report "clean"

# 3. Deploy (both scripts refuse to run on a dirty git tree)
./deploy/deploy-pi.sh --dry-run    # check without touching the Pi
./deploy/deploy-pi.sh              # install the Pi bot, roll back on failure
./deploy/ota-esp32.sh              # build and flash the ESP32 over WiFi
```

Both deploy scripts create a git tag only after a verified success. The ESP32 update refuses to run during an outage, a countdown, or a wake.

---

## 📁 Repository layout

```text
firmware/   🧠 ESP32 firmware (PlatformIO): power sensing, countdowns, shutdown, Wake-on-LAN
pi/         🍓 Raspberry Pi bot: Telegram, ntfy, event sync, server checks, systemd unit
proxmox/    🖥️ Shutdown agent that runs on the Proxmox server (port 9999)
hardware/   💡 Optocoupler wiring notes
deploy/     🚀 Deploy scripts for the Pi and the ESP32
scripts/    🔐 Secret scanner, secret injection, safe .env parser, ESP32 update pre-check
tests/      🧪 409 automated tests
```

The `legacy` branch holds the old v1 system for reference.

---

<details>
<summary><b>🔬 Technical details (for maintainers)</b></summary>

**Source of truth:** [`UPGRADE_PLAN.md`](UPGRADE_PLAN.md) holds the full state machine, edge cases, event list (Appendix A) and timing table (Appendix B).

### Roles
- **ESP32** is the authority: GPIO 13 active-LOW sensing (50ms samples, 3s stability), countdowns, shutdown webhook, WOL, and an event ledger (`seq` + `GET /events?since=N`) saved in NVS.
- **Pi** is the control plane only: it reconciles `/state` + `/events` every 15s, handles Telegram/ntfy and PVE API verification, and never changes ESP state on its own. Webhooks from the ESP are fast-path nudges carrying `&seq=` and a shared token. The ledger is the authority.

### Timings
| Rule | Value |
|---|---|
| Power cut confirmed | 3s stable |
| Shutdown delay after a power cut | 5 min (`/mainsdelay` 1–720); 3 min within 1h of a completed wake |
| Power return proof | 60s; the countdown pauses meanwhile and resumes if power drops again |
| WAN probe | TCP `8.8.8.8:443` / `1.1.1.1:443` every 15s |
| WAN handshake | 60s suspect → Pi double-check → confirm (ESP auto-confirms after 60s of Pi silence) |
| Shutdown delay after a WAN outage | 10 min (`/wantimeout` 5–120); restore needs 30s sustained |
| Shutdown webhook | retried every 10s, 6 attempts |
| Wake | 30s settle → WOL ×3 → ping + TCP `:8006` every 15s → re-WOL every 120s, max 5 re-sends |
| Wake right after a shutdown | WOL is held until the node is really off (no ping twice), up to 30 min |
| Flicker guard | more than 2 flips → 5 min continuous power required; abort if down for more than 10s |

### Manual commands
- `/off` latches a manual shutdown that never auto-restores. Sent during a power cut, the server comes back when power returns.
- `/on` during a countdown suspends auto-shutdown until both power and internet have fully recovered.

### Secrets and deploy safety
- Sources contain only `__PLACEHOLDER__` tokens. Real values live in the git-ignored `.env` (`0600`).
- `scripts/load_env.py` parses `.env` without shell evaluation, and `scripts/inject.py` fills placeholders. It rejects empty required values and values containing quotes or backslashes.
- Injected copies and `firmware.bin` exist only in `/dev/shm` and are deleted on exit. The OTA password reaches only the `pio` upload process, never argv or logs.
- `scripts/sanitize.py` scans the working tree, staged files and unpushed commits. Run it before every commit and push.
- Pi install: monitor `root:root 0700`, state dir `0700`, logs `0600`, timestamped backups. Deploy checks that the service stays up for 30s and restores the backup automatically on failure.
- `scripts/ota_preflight.py` fails closed on bad or non-UPS `/state` and blocks OTA during any incident, countdown, wake/shutdown, or GPIO test override.

### Local network (this install)
- Pi `192.168.0.169`, ESP32 `192.168.0.178`, Proxmox `192.168.0.50` (agent `:9999`, API `:8006`)

</details>
