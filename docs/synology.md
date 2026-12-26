# Synology Container Manager

Use a Synology model that supports Container Manager and a 64-bit Linux
container runtime. Install Container Manager from Package Center. Keep the
database on a local NAS volume, not a remote SMB or NFS mount.

## Prepare a project

1. Copy the repository to a local shared folder such as
   `/volume1/docker/redlyn-source`. Include the whole repository:
   it's the build folder.
2. Copy `.env.example` to `.env`. Set `PUBLIC_URL`, `ADMIN_EMAIL`,
   `SETUP_TOKEN` and `SIGNUPS_ALLOWED=false` as in the [quickstart](quickstart.md).
   The app asks for the setup code when you create the first account.
3. Choose an [HTTPS guide](README.md#choose-an-https-path). DSM may already use
   ports 80 and 443. A [Cloudflare Tunnel](cloudflare-tunnel.md) or
   [Tailscale](tailscale.md) avoids a public-port conflict.

In **Container Manager → Project → Create**, use:

| Field | Value |
| --- | --- |
| Project name | `redlyn` |
| Path | The repository folder on the NAS |
| Source | The prepared Compose file |
| Image | Built from that folder; `redlyn-server:1.0.0` |
| Environment | `.env` beside the Compose file |
| Data | Named volume `redlyn-data` mounted at `/data` |

The source build is required. The local image name is not a promise that a
registry hosts it. Review the build log if the project fails before startup.

Container Manager's Compose version can differ from a current desktop CLI.
Check it over SSH with `docker compose version`. If the project UI does not
load an override, or cannot parse `!reset`, prepare a single Compose file in
the project editor: remove Redlyn's original `ports` section, then merge the
chosen guide's `proxy`, optional `tunnel`, networks and extra volumes into the
supplied Compose file. Keep Redlyn's build, image, `.env` and `/data` volume, and
give the `redlyn` service the guide's network and fixed address.
There must be only one top-level `services` section. Do not submit `!reset` to
an older parser or leave 8080 published as a workaround.

With a compatible CLI, the unmodified base file and guide's override can be
managed together over SSH instead:

```sh
cd /volume1/docker/redlyn-source
docker compose -p redlyn config --quiet
docker compose -p redlyn up -d --build
docker compose -p redlyn logs --tail=50 redlyn
```

Use `-p redlyn` consistently for later CLI commands if the UI created the
project with that name. Otherwise you can accidentally create another volume.
Do not manage the same container as both a standalone container and a project.

## Storage and access

The named volume is simplest. If you prefer a visible local folder, create it
over SSH and give the container's numeric owner access:

```sh
sudo mkdir -p /volume1/docker/redlyn-data
sudo chown 10001 /volume1/docker/redlyn-data
sudo chmod 700 /volume1/docker/redlyn-data
```

Replace only the `/data` volume entry in your deployment copy with:

```yaml
volumes:
  - /volume1/docker/redlyn-data:/data
```

This is the `redlyn` service's volume list, not the top-level volume definitions.
DSM ACLs must also permit UID 10001 to write. Do not make it world-writable.

Use the exact forwarding trust value in the selected HTTPS guide. Synology's
built-in reverse proxy is a different topology; do not assume it has the same
container address. Never expose port 8080 to the LAN or internet just to make
that proxy work.

Open the HTTPS health URL from the phone, then finish
[Self-hosted sign-in](quickstart.md#5-sign-in-on-the-iphone). Enable project
startup after reboot. Avoid project cleanup operations that delete volumes.
Stop Redlyn for a consistent [backup](backups-and-upgrades.md), including both
the database and files, before copying the result into a NAS backup job.
