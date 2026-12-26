# Security and privacy

Redlyn stores location history. Treat the host and its backups as sensitive
personal records, even when only one person uses the server.

## What is stored

The SQLite database holds accounts, password hashes, hashed device tokens,
trips and GPS points, addresses, saved places, work schedules, tags and notes.
It also stores car details, fuel and service records, reminders, settings,
report state, connector authorization records and AI usage metadata. Uploaded
photos, receipts and PDFs live under `/data/files`.

The server can read this data. This is not end-to-end encryption. A host
administrator or someone who steals the disk or backup can read it unless
storage encryption prevents access. The iPhone keeps its own local copy too.

Passwords use Argon2id. Device bearer tokens are stored as SHA-256 hashes.
Tokens do not expire automatically; they remain usable until revoked. HTTPS
protects them in transit to the TLS endpoint. A TLS-terminating proxy, including
Cloudflare Tunnel's public edge, can see the requests.

## Threat model

| Threat | Protection and remaining responsibility |
| --- | --- |
| A stranger claims the first admin account | The first account always needs the setup code. Set your own long `SETUP_TOKEN` (or keep the log's code private), add `ADMIN_EMAIL`, and create the account before sharing the URL. |
| Password guessing | Login limits apply by client address and account email. Preserve correct client addresses through proxies. Use unique passwords. |
| A stolen phone or device token | Revoke that device in the app. A password change can sign out other devices. Protect the phone with its normal device security. |
| Oversized uploads or abusive traffic | Proxy and server body limits help. Not every route has a rate limit, and this is not a general denial-of-service defense. |
| A compromised host, Docker administrator or backup | Application auth cannot protect data from host-level access. Restrict administration and encrypt disks and backups. |
| Another account on the same server | API records are scoped to their owner. Host administrators still control the underlying database and files. |
| An external AI or email service | Only enable the features whose data flows you accept. Tell other users which services receive their data. |

## Harden the installation

1. Keep the first-account gate configured until signup is complete. Keep
   `SIGNUPS_ALLOWED=false` except while intended users join. There is no later
   signup invitation allowlist.
2. Expose only the chosen HTTPS entry point. Never publish port 8080 directly.
   Docker-published ports can bypass host firewall expectations, including
   ordinary `ufw` rules. Remove the mapping rather than relying on that firewall.
3. Trust only the proxy addresses in your actual path. Never use
   `FORWARDED_ALLOW_IPS=*`. Configure inner proxies to accept forwarded headers
   only from their known outer proxy. Verify client addresses after changes.
4. Keep a dedicated proxy network. Do not grant unrelated containers access to
   Redlyn or its data. Do not mount the Docker socket in Redlyn. Keep its default
   non-root UID 10001 and avoid privileged mode.
5. Protect `.env`, tunnel tokens, certificates and setup logs. Limit Docker
   administrative access; Docker administrators can inspect container secrets.
   Do not commit keys. Rotate a key or token that has been exposed.
6. Keep the OS, container runtime and selected images updated. Review release
   changes, retain image digests, and take a tested backup before upgrades.
   Run one Redlyn process and one instance per data directory.
7. Prefer private Tailscale access if only your household needs the server.
   Public certificate issuance can disclose hostnames even when the service is
   private. Keep private names generic.
8. Monitor storage, failed logins and health. Limit log retention and access.
   Access logs can contain URLs with OAuth or email-confirmation parameters;
   avoid retaining those query strings in proxy logs. Review logs before sharing.

## Optional external services

The AI provider you configure (Anthropic or OpenAI) can receive trips with their
addresses, saved places, work hours, car records, whole manuals and receipts when
AI features run; [AI and email](ai-and-email.md#what-ai-is-sent) has the list. Live
Activity updates go through Apple's push service when the APNs key is set, and the
optional Tesla link talks to Tesla's sign-in and Fleet API. Resend and the
recipient's mail provider receive daily summaries, tests and confirmation links.
VIN, car model and recall lookups go to NHTSA. An App Store purchase sent to the
server is checked with Apple; a self-hosted server has no use for one.

Connector access lets an app a person signed in to read that account through the
server: drives with addresses or coordinates, totals, reports, and cars with their
VIN and plate. A named assistant's key can post a fuel receipt, and can read a
status only while the person shares it, with the exact location only if they turned
that on as well. Both are separate from the AI switch. Leaving an AI key
empty does not make every other enabled integration offline. See
[AI and email](ai-and-email.md) for configuration and costs.

The public health route exposes the server name, version, mode and signup/setup
state. Interactive API docs are enabled at `/api/docs`; they do not remove
authentication from protected routes. There is no environment flag to disable
them in this version.

## Deletion and recovery

Deleting a trip clears its addresses, coordinates, linked places, notes, purpose
and GPS points. Deleting a place clears its name, position, address and notes. The
copies kept for Undo are emptied too. An empty row stays so the delete can reach
every phone; for a trip it still has the times, miles, tag and car. A row from an
imported file that's waiting as a possible duplicate keeps its details until
someone adds or skips it. Deleted document files are retained for 30 days before
cleanup; cleanup needs scheduled jobs running. Old backups can still contain deleted
data. Set a backup retention policy that reflects this. Do not promise that
deleting an app record erases all copies from backups, phone storage, mailboxes
or external providers.

After a compromise, restrict access, revoke affected devices and provider keys,
and investigate the host before restoring service. A restored old database can
bring back previously revoked token hashes. Review devices and rotate access
again after recovery. Keep recovery copies protected and test the
[restore procedure](backups-and-upgrades.md).
