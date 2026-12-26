# Troubleshooting

Run commands from the repository folder in the deployment's Docker context. Use the same
Compose project name and files as at installation. Do not post `.env`, setup
codes, device tokens or unredacted location data in support requests.

## The app cannot reach the server

Check the service first:

```sh
docker compose ps
docker compose logs --tail=100 redlyn
docker compose exec -T redlyn python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/health").read().decode())'
```

Then check the route used by the phone:

```sh
curl --fail --show-error https://redlyn.example.com/api/health
```

Use your actual URL, or the HTTPS URL printed by Tailscale Serve. Open it in
Safari on the iPhone too. The response must be JSON with `name: "redlyn"`.
An HTML login page or proxy landing page is not the health response.

If the internal check works but HTTPS fails, check the proxy, DNS and firewall.
Verify both A and AAAA records. Test on cellular data to distinguish public
routing from local Wi-Fi or router hairpin problems. Remove stale DNS records.
With Tailscale, check VPN connectivity and grants. With Cloudflare, check the
tunnel and remove interactive Access challenges from this API route.

Use the base URL in the app, without `/api`. `localhost` on the phone means the
phone itself. `PUBLIC_URL` does not create DNS, a certificate or a listener.
Never expose HTTP port 8080 as a connectivity fix. The proxy recipes remove its
host mapping, so a host-side curl to port 8080 failing afterward is expected.

For `502` responses from nginx after a Redlyn recreation, reload its DNS lookup:

```sh
docker compose exec proxy nginx -t
docker compose exec proxy nginx -s reload
```

## TLS errors

Use HTTPS with a certificate trusted by iOS. Check that its hostname matches,
the certificate has not expired, the intermediate chain is served, and both
phone and host clocks are correct. A raw address usually does not match a
domain certificate. Tailscale Serve requires the hostname it actually issued.

Read the proxy's certificate logs. Public Caddy and Traefik issuance needs the
challenge ports routed correctly. For nginx, verify the mounted certificate
files and your renewal job. Do not use `curl -k` as proof of a working app
connection or disable certificate validation.

## First-account errors

On a server with no accounts, health shows `setupRequired: true` and
`signupsAllowed: false`. That's expected: the first account always needs the
setup code (`SETUP_TOKEN`, or the newest code in the log). Type it in the app's
Setup code field on **Create account**; see
[the first-account procedure](first-account.md). With `ADMIN_EMAIL` set, the email
must match too. `SIGNUPS_ALLOWED=true` does not remove that gate.

`signups_closed` after initial setup means new accounts are disabled. Existing
accounts must use **Sign in**. Changing an environment variable needs container
recreation, not just `docker compose restart`:

```sh
docker compose up -d --force-recreate redlyn
```

## 413 errors

There are two layers: the HTTPS proxy and Redlyn's route limits. Redlyn returns
JSON with `error: "too_large"`; a proxy can return its own error page. Check
both logs. Body caps apply even to chunked requests.

The code uses binary units: KiB is 1,024 bytes and MiB is 1,048,576 bytes.

| Request | Limit |
| --- | --- |
| Most routes | 64 KiB |
| `/api/sync/push` | 5 MiB route limit; middleware allows 64 KiB framing headroom above it |
| `/api/documents`, `/api/fuel/receipts`, and each photo in a stack (`/api/fuel/scans`) | 25 MiB per file; 256 KiB extra for multipart fields and framing |
| `/api/import/everlance` (a CSV of past trips) | 20 MiB; 64 KiB extra for the form. At most 50,000 rows |
| The rest of `/api/import` | 256 KiB |
| `/api/move-in` | 4 MiB |
| `/api/ingest/fuel` | 36,001,109 bytes (about 34.33 MiB), including base64 and JSON |
| App Store entitlement and notification endpoints | 256 KiB |
| `/mcp` and its subpaths | 1 MiB |
| `/oauth/*` | 128 KiB |

The ingest JSON route limit is `(25 * 1024 * 1024 * 4) // 3 + 1024 * 1024`,
or 36,001,109 bytes; the middleware adds another 64 KiB. Use the formula when comparing
with a proxy's decimal MB setting. The HTTPS guides allow about 40 MB at the
proxy, leaving room for the server's largest supported request.

Split a sync batch or reduce the file size. Raising the proxy limit does not
raise the server limit. There is no request-body-size environment setting.
`USER_STORAGE_MB` is a per-account storage quota, not an upload-size setting.
Self-hosted storage is unlimited by default. A quota error can also be 413;
deleted documents count toward that quota for their 30-day retention period.

## Rate-limit lockouts

Signup allows five attempts per hour per client address. Login allows 20 per
five minutes per client address, and five failed passwords per 15 minutes per
email. After the email limit, even the right password waits. The connector's
login shares these counters. Follow `Retry-After` and stop repeated retries.
IPv6 clients are grouped by `/64`.

If everyone is locked out at once, Redlyn may see only a proxy address. Check:

```sh
docker compose exec -T redlyn printenv FORWARDED_ALLOW_IPS
docker compose logs --tail=100 redlyn
```

Make health requests from two different networks and compare client addresses
in the Redlyn access log. Each should reflect the caller, not the proxy. Public
clients behind the same NAT can legitimately share an address.

For the provided single-proxy containers, the exact value is
`FORWARDED_ALLOW_IPS=172.30.90.2`. In a retained multi-proxy chain, trust every
proxy hop and configure the inner proxy to preserve only trusted outer headers.
See [Caddy's two-proxy example](caddy.md#two-proxies). The tunnel guides explicitly
normalize the chain and explain why only the inner address is trusted.

Never use `*`. It permits a caller reaching the backend to supply a made-up
client address. Recreate the container after fixing trust. A restart clears
in-memory counters but does not repair the configuration. Keep one process and
one Redlyn replica; rate counters and the scheduler are process-local.

## Time zone problems

The server stores instants in UTC. Reports, local-day boundaries and daily
emails use the account's `timezone` setting. New accounts start at `UTC`; the
iPhone sync setup supplies its current time zone. Work schedules also carry
their own time zone.

Check that onboarding completed and settings synced. Inspect the account's
settings record through the API if necessary. Use an IANA name such as
`Europe/London`, not `PST` or a fixed offset. There is no Redlyn `TZ` environment
setting. Changing the container clock does not change the account's calendar.
Keep the host clock synchronized. Check `JOBS_ENABLED`, the email hour, address
confirmation and the host's sleep state if only daily emails are wrong.

## Permission problems with /data

The Docker image runs as UID 10001. A new named volume inherits its ownership
from the image. A host bind mount may instead belong to root. For a new folder:

```sh
sudo mkdir -p /var/lib/redlyn
sudo chown 10001 /var/lib/redlyn
sudo chmod 700 /var/lib/redlyn
```

Check ownership from inside the container:

```sh
docker compose exec redlyn id
docker compose exec redlyn ls -ldn /data /data/files
```

For an existing dedicated Redlyn bind directory, stop the service and back up
the folder before correcting ownership recursively. Confirm the path first;
never apply a recursive ownership change to a shared parent directory. SQLite
needs to create WAL and shared-memory files beside its database. Check disk
space, read-only mounts, NAS ACLs and any host security policy as well.

Do not fix this with `chmod 777`, privileged mode or a permanently root server.
There are no `PUID` or `PGID` settings. Unprivileged LXC and rootless Docker can
map UID 10001 to a different host UID; inspect that mapping before changing
host ownership.

## Missing data after an update

Check `docker context show`, the Compose project name and the `/data` mount.
An empty new volume looks like a fresh server and can generate a setup code.
Do not create another account or delete volumes until you locate the original.
Use [the restore guide](backups-and-upgrades.md) when recovery is needed.
