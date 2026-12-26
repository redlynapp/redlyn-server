# Self-host Redlyn

Redlyn is a native iPhone mileage and car app. Its server stores accounts, trips,
places, garage records, documents and reports. The server uses Python 3.12,
FastAPI and SQLite. It runs in one Docker container. HTTPS may use a second
container.

Self-hosted mode is free. AI and daily email are optional services with their own
accounts and charges. Without an AI key, trip sorting uses rules.

## Requirements

- A Linux Docker host, a supported NAS, or a Mac running Linux containers.
- Docker Engine and Docker Compose. Use Compose 2.24.4 or newer for these proxy
  examples. They use `!reset` to remove the original port mapping.
- A copy of this repository. Run commands from its top folder unless a
  guide says otherwise. The supplied image is built locally as
  `redlyn-server:1.0.0`; these guides do not assume a published image registry.
- Local disk space for `/data`, including uploaded photos and PDFs. Do not use
  an SMB or NFS mount for the live SQLite database. A NAS's own local disk is fine.
- An HTTPS address that the iPhone can reach, with a certificate it trusts.
  A public domain needs DNS and reachable HTTPS. Tailscale can provide private
  access without opening router ports.
- Outbound internet access for image builds, certificate issuance, and any
  optional services you enable.

For a small household, start with two CPU cores, 2 GB of RAM and 10 GB of free
local disk. This is a planning allowance, not a measured minimum. Leave more
space for documents and backups. Large PDFs can use more memory.

## Choose a host

| You have | Start here |
| --- | --- |
| A Linux box with Docker | [Ten-minute quickstart](quickstart.md) |
| Synology with Container Manager | [Synology](synology.md) |
| Unraid | [Unraid template fields](unraid.md) |
| Proxmox | [VM or LXC](proxmox.md) |
| A 64-bit Raspberry Pi | [Raspberry Pi](raspberry-pi.md) |
| A Mac mini | [Docker Desktop or OrbStack](mac-mini.md) |

## Choose an HTTPS path

Use one path. Each guide specifies its network and exact `FORWARDED_ALLOW_IPS`.

| Path | Good fit | What it needs |
| --- | --- | --- |
| [Caddy](caddy.md) | Simple public HTTPS | Domain, inbound TCP 80 and 443 |
| [nginx](nginx.md) | You already manage certificates | Domain, certificate renewal, TCP 443 |
| [Traefik](traefik.md) | You prefer Traefik | Domain, inbound TCP 80 and 443 |
| [Cloudflare Tunnel](cloudflare-tunnel.md) | No inbound ports or carrier-grade NAT | Domain on Cloudflare, outbound tunnel |
| [Tailscale](tailscale.md) | Private household access | Tailscale on the host and each phone |

The examples use `redlyn.example.com`, generic account names and an example
private Docker subnet. Replace the domain with yours. The private addresses are
only a sample network plan; they are not a deployed server's addresses. Check for
subnet conflicts before using them.

Never publish Redlyn's port 8080 to the internet or forward it on your router.
It serves plain HTTP. Direct access bypasses TLS and proxy controls, and can
undermine client-address trust used by rate limits. The supplied Compose file
binds it to host loopback. The proxy guides remove that mapping entirely.

## Finish and maintain the server

- [Create the first account and add family members](first-account.md).
- [Back up, restore, upgrade and roll back](backups-and-upgrades.md).
- [Optional AI and daily email](ai-and-email.md).
- [Troubleshoot connection, upload and permission problems](troubleshooting.md).
- [Understand the data and secure the installation](security.md).

The settings and examples here follow the current
[server configuration](../redlyn/core/config.py),
[Compose file](../docker-compose.yml),
[Dockerfile](../Dockerfile) and [API guide](API.md).
AI can use Claude or OpenAI (`AI_PROVIDER`; see [AI and email](ai-and-email.md)). The
first account always needs the server's setup code, which the app asks for on
**Create account** (see [first-account.md](first-account.md)).
