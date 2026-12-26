# Raspberry Pi on ARM64

Use a Pi with a 64-bit CPU and a 64-bit operating system, such as Raspberry Pi
OS Lite 64-bit. A Pi 4 or Pi 5 with 2 GB RAM or more is a reasonable starting
point for a small household. This is not a performance guarantee.

Check the running system:

```sh
uname -m
getconf LONG_BIT
docker info --format '{{.OSType}} {{.Architecture}}'
```

Expect `aarch64`, `64` and a Linux ARM64 Docker engine. A 64-bit-capable CPU
running a 32-bit OS is not this setup. Use Docker's Debian ARM64 installation
instructions for 64-bit Raspberry Pi OS, then install the Compose plugin.

## Build locally

Copy the repository to the Pi and follow the [quickstart](quickstart.md).
The Dockerfile uses `python:3.12-slim` and has no fixed platform. A native build
uses the host architecture:

```sh
docker compose build redlyn
docker compose up -d --wait
docker compose logs --tail=50 redlyn
```

The repository does not provide a verified published multi-architecture Redlyn
image. Build this source on ARM64. Do not force `linux/amd64` on the Pi. The
locked Python packages include image and HEIF libraries; if a wheel is missing
for your platform, the build can fail because the slim image has no full build
toolchain. Keep the error and package name when reporting that problem. Do not
silently remove dependency pins.

## Storage and network

Use a reliable local SSD for Docker data when possible. Large uploads and
SQLite writes can wear out an SD card. Keep free space available, use a stable
power supply and consider a UPS. Store completed backups on another device.
The live database must remain on local storage, not an SMB or NFS share.

Choose [Caddy](caddy.md), [Cloudflare Tunnel](cloudflare-tunnel.md) or
[Tailscale](tailscale.md), depending on your network. Their proxy containers
must also have ARM64 images. Check manifests or pull them on the Pi before
changing a working deployment. Use the exact trust setting from that guide.
Never expose HTTP port 8080 directly.

Finish [Self-hosted sign-in](quickstart.md#5-sign-in-on-the-iphone). Leave the
Pi on for sync and scheduled jobs. Check health after a reboot, and follow the
[backup and upgrade guide](backups-and-upgrades.md) before updating.
