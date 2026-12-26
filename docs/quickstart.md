# Linux quickstart

Allow about ten minutes once Docker, DNS and your HTTPS route
are ready. The first image build or certificate issuance may take longer.

## 1. Check the host

Install Docker Engine and the Compose plugin using the instructions for your
Linux distribution. These commands must work for your shell user:

```sh
docker version
docker compose version
```

Use Compose 2.24.4 or newer for the proxy guides. Keep the project and database
on local disk. Use one server process and one running Redlyn container per data
volume.

## 2. Set the first account

Get the code and make your settings file:

```sh
git clone https://github.com/redlynapp/redlyn-server.git
cd redlyn-server
umask 077
cp .env.example .env
chmod 600 .env
```

This copies a new configuration. Do not overwrite an existing installation's
`.env`. Edit these entries in `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
REDLYN_MODE=selfhost
ADMIN_EMAIL=owner@example.com
SETUP_TOKEN=<a long random string>
SIGNUPS_ALLOWED=false
FORWARDED_ALLOW_IPS=172.30.90.2
```

Use your own address and email. Make the setup token with
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Leave optional API
keys empty. The trust address above is for the fixed proxy container in the HTTPS
guides below.

The first account becomes the admin and always needs the setup code: your
`SETUP_TOKEN`, or, if you leave it empty, a one-time code the server prints to its
log. `ADMIN_EMAIL` is an extra check on top (only that email can make the first
account). Create the account promptly. Details: [first-account.md](first-account.md).

## 3. Build and check Redlyn

```sh
docker compose up -d --build --wait
docker compose ps
docker compose logs --tail=50 redlyn
curl --fail --show-error http://127.0.0.1:8080/api/health
```

Startup runs database migrations. With no accounts yet, health includes:

```json
{"name":"redlyn","version":"1.0.0","mode":"selfhost","signupsAllowed":false,"setupRequired":true}
```

`setupRequired: true` means the first
account needs the setup code; the app shows a field for it.

The named volume contains `/data/redlyn.sqlite` and `/data/files`. Its actual
Docker name usually includes the Compose project prefix. Keep the project name
and directory stable so future commands find the same volume.

## 4. Add HTTPS

For public access, point `redlyn.example.com` at the host's public address and
follow [Caddy](caddy.md). Forward only TCP 80 and 443 if the host is behind a
router. If inbound connections are unavailable, use
[Cloudflare Tunnel](cloudflare-tunnel.md) or [Tailscale](tailscale.md).

The HTTPS guide adds `docker-compose.override.yml` beside the supplied Compose
file. Compose loads it automatically. It removes the host's port 8080 mapping.
After that, check Redlyn internally with:

```sh
docker compose exec -T redlyn python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/health").read().decode())'
```

Check the public route without skipping certificate verification:

```sh
curl --fail --show-error https://redlyn.example.com/api/health
```

For Tailscale, use the HTTPS URL printed by Serve instead. Set `PUBLIC_URL` to
that same URL. Changing `.env` needs container recreation:

```sh
docker compose up -d --force-recreate redlyn
```

## 5. Sign in on the iPhone

1. Open Redlyn. On **Where your data lives**, choose **Self-hosted**.
2. Enter `https://redlyn.example.com` as **Server address**, then **Continue**.
   Use the base URL, without `/api` or `/api/health`.
3. Choose **Create account**. Use the exact email configured in `ADMIN_EMAIL`,
   a unique password, and the setup code (your `SETUP_TOKEN`, or the code from
   `docker compose logs redlyn | grep "setup code"`). If you created the account
   through the API already, choose **Sign in** instead.
4. Finish onboarding. Add a drive and confirm it syncs.

Test on cellular data as well as Wi-Fi. For a private Tailscale server, keep the
phone's Tailscale connection on. After the first account, new signups remain
closed. Set up a [backup](backups-and-upgrades.md) before adding more data.
