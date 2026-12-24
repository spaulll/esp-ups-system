# Proxmox shutdown agent

A small HTTP server on the Proxmox node. The ESP32 calls it when a power
cut or internet outage lasts too long.

| Request | Action |
|---|---|
| `GET /shutdown` | Replies `200 Shutting down...`, then runs `shutdown -h now` |
| `GET /reboot` | Replies `200 Rebooting...`, then runs `reboot` |
| anything else | `404` |

It listens on `0.0.0.0:9999` as root. A `200` only means "shutdown started".
The Pi confirms the node is really off through the Proxmox API.

These files are an exact copy of what runs on the node (`/usr/local/bin/`
and `/etc/systemd/system/`).

## Install

```bash
install -o root -g root -m 755 shutdown-webhook.py /usr/local/bin/shutdown-webhook.py
install -o root -g root -m 644 shutdown-webhook.service /etc/systemd/system/shutdown-webhook.service
systemctl daemon-reload
systemctl enable --now shutdown-webhook
```

Test it from the LAN without shutting anything down: `curl -i http://<node>:9999/`
should return `404`.

> ⚠️ The agent has no authentication. Any device on your LAN that can reach
> port 9999 can shut down or reboot the node, so keep it on a trusted network
> or firewall the port to the ESP32's IP only.
