# Mac mini with Docker Desktop or OrbStack

Install Docker Desktop or OrbStack, start it, and enable its launch-at-login
option. Use one Docker runtime for this project. Switching runtimes or Docker
contexts can make existing containers and volumes appear to be missing.

Check the active context and engine:

```sh
docker context show
docker version
docker compose version
docker info --format '{{.OSType}} {{.Architecture}}'
```

Use Linux containers. Apple silicon normally builds ARM64; an Intel Mac builds
AMD64. The Dockerfile does not force an architecture. Avoid emulation unless
you have a specific compatibility need.

## Install and connect

Keep the repository in a local folder. Follow the [quickstart](quickstart.md)
and one HTTPS guide. Use the named data volume: it lives on a Linux filesystem
inside the runtime's VM. Do not bind `/data` to a network share or a folder
synced by a cloud file service.

[Tailscale](tailscale.md) is useful for private phone access.
[Cloudflare Tunnel](cloudflare-tunnel.md) works without inbound ports. Public
[Caddy](caddy.md) needs router forwarding to the Mac and permission through
the macOS firewall. The container-network proxy examples use a fixed proxy
address, so they do not rely on the runtime's host gateway address.

Never change the 8080 mapping to all interfaces to make the phone connect.
The phone needs the HTTPS proxy address. After configuring HTTPS, finish
[Self-hosted sign-in](quickstart.md#5-sign-in-on-the-iphone).

## Keep the server awake

In **System Settings → Energy** (the name varies by macOS version), enable
**Prevent automatic sleeping when the display is off**. The display may sleep;
the computer must stay awake. Enable automatic restart after power failure if
your model exposes that option.

For a temporary test, keep a Terminal window running:

```sh
caffeinate -i
```

This only prevents idle sleep while that command runs. It is not a permanent
startup service. Docker's `restart: unless-stopped` works only after its runtime
has started. Login, FileVault unlock and runtime startup can still need manual
attention after a reboot. Test an actual restart before relying on unattended
sync or daily emails.

## Protect the data

Do not reset or uninstall the runtime before exporting the data volume. Follow
the [backup guide](backups-and-upgrades.md) while the runtime is running and
Redlyn is stopped. Copy the completed archive to another device. A live copy of
the runtime's VM disk by a desktop backup tool is not the application backup
described here.

Keep the Docker context, Compose project name, `.env` and proxy configuration
with your recovery instructions. If the server looks empty after an update,
check the context and volume name before creating any new account.
