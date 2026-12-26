# Unraid

You can use Docker Compose, following the [quickstart](quickstart.md), or create
a local Docker template. The template below uses an image you build yourself.
It does not assume a Community Applications listing or a published registry.

## Build and prepare storage

Copy the repository to local storage. From that folder, run:

```sh
docker build -t redlyn-server:1.0.0 .
```

Choose a local appdata pool. In this example its name is `cache`; substitute
your pool's actual name. Keep this appdata folder on that pool and exclude it
from moves while the container runs. Use the pool path directly, rather than
a remote share:

```sh
mkdir -p /mnt/cache/appdata/redlyn
chown 10001 /mnt/cache/appdata/redlyn
chmod 700 /mnt/cache/appdata/redlyn
docker network create --subnet 172.30.90.0/24 --gateway 172.30.90.1 redlyn-private
```

First check that the sample subnet is unused. Run these commands in Unraid's
administrative terminal. Do not run a broad permissions reset over appdata.

## Template fields

In **Docker → Add Container**, create a template with these fields:

| Field | Value |
| --- | --- |
| Name | `redlyn` |
| Repository | `redlyn-server:1.0.0` (already built locally) |
| Network Type | Custom: `redlyn-private` |
| Fixed IP address | `172.30.90.4` |
| Privileged | Off |
| Port mappings | None |
| Path: container | `/data` |
| Path: host | `/mnt/cache/appdata/redlyn` |
| Path access | Read/write |
| Variable `DATA_DIR` | `/data` |
| Variable `PUBLIC_URL` | `https://redlyn.example.com` |
| Variable `REDLYN_MODE` | `selfhost` |
| Variable `ADMIN_EMAIL` | `owner@example.com` (replace with your email) |
| Variable `SIGNUPS_ALLOWED` | `false` |
| Variable `FORWARDED_ALLOW_IPS` | `172.30.90.2` |
| Variable `JOBS_ENABLED` | `true` |
| Extra Parameters | `--restart=unless-stopped` |

Add `SETUP_TOKEN` (a long random string) as a variable, or leave it out and read
the one-time setup code from the container log; the app asks for it when you
create the first account ([first-account.md](first-account.md)). Optional keys,
including `AI_PROVIDER` and the AI keys, can be added as variables. Protect saved
template files containing secrets. There are no Redlyn `PUID`, `PGID` or `TZ`
settings. The image already runs as UID 10001.

## Connect the HTTPS proxy

Attach your proxy to `redlyn-private` with fixed address `172.30.90.2`. Use
`http://redlyn:8080` as its upstream and publish only the proxy's HTTPS ports.
The [Caddy site block](caddy.md#configure), [nginx server](nginx.md#configure)
or [Traefik dynamic configuration](traefik.md#configure) can be used as shown.

If you run that proxy with Compose while Redlyn is managed by the Unraid
template, omit the guide's `redlyn` service. Use this network definition in the
proxy's Compose file instead of its `ipam` block:

```yaml
networks:
  default:
    external: true
    name: redlyn-private
```

Keep the proxy's `ipv4_address: 172.30.90.2`. For the tunnel guide, also keep
the tunnel container at `.3` as shown there. Do not start a second Redlyn
container against the same data. Do not use host networking or publish 8080;
that would bypass TLS and the proxy's trust boundary.

Enable Redlyn's autostart in Unraid. Open the HTTPS health URL from the phone
and finish [Self-hosted sign-in](quickstart.md#5-sign-in-on-the-iphone).

For maintenance, use the Docker UI to stop Redlyn before backing up the entire
appdata directory. The [backup guide](backups-and-upgrades.md) explains why.
Rebuild the local image from the chosen source release and recreate the
container to upgrade; Unraid's registry update check cannot update a local
source build. Keep the old image and the matching data backup for rollback.
