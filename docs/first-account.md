# Create the first account

The first account becomes the server administrator. A fresh public server can
be found by scanners, so the server protects that first signup even when
`SIGNUPS_ALLOWED=true`. It checks and creates the first account under a database
write lock, so two simultaneous signups cannot both become the first admin.

## The setup code

The first account always needs the server's **setup code**, whatever else is set.
`ADMIN_EMAIL` alone is not enough, because an owner's email is easy to guess.

| `.env` on an empty server | The setup code is | Health fields |
| --- | --- | --- |
| `SETUP_TOKEN` set | That value | `signupsAllowed: false`, `setupRequired: true` |
| `SETUP_TOKEN` empty | A one-time code the server prints to its log at startup | `signupsAllowed: false`, `setupRequired: true` |

`ADMIN_EMAIL` is an extra check on top of the code: when it's set, only that email
can make the first account (letter case and surrounding spaces don't matter). It is
an allowlist, not mailbox verification.

### Option 1: set your own token (recommended)

Generate a long random token on a trusted machine:

```sh
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Put it in `.env`, with your email:

```dotenv
ADMIN_EMAIL=owner@example.com
SETUP_TOKEN=<the token you generated>
SIGNUPS_ALLOWED=false
```

Do not use an example token or publish the real one. Apply the change:

```sh
docker compose up -d --force-recreate redlyn
```

If using an nginx guide, reload its service after recreating Redlyn:

```sh
docker compose exec proxy nginx -s reload
```

### Option 2: use the code from the log

Leave `SETUP_TOKEN` empty. Read the generated code:

```sh
docker compose logs --tail=100 redlyn | grep "setup code"
```

Use the newest startup's code. It is generated in memory and changes when the
server process restarts before signup. Anyone with access to those logs can see
it. It stops being useful after the first account exists.

## Create the account in the app

In the app, choose **Self-hosted**, enter your HTTPS address, then **Create
account**. The app sees `setupRequired` and shows a **Setup code** field: type
the token or the code from the log (letter case doesn't matter), with the email
from `ADMIN_EMAIL` if you set one. A wrong or missing code gets a plain message
saying where to find it.

Create the account before sharing the URL with anyone.

## Without the app: API signup

Run this on a trusted computer with Python 3 and access to the server's HTTPS
URL. It prompts for secrets without putting them in command arguments or shell
history. It creates the account and signs out the temporary API device. It does
not print the returned device token.

```sh
python3 <<'PY'
import getpass
import json
import sys
import urllib.error
import urllib.request

sys.stdin = open("/dev/tty")
base = input("HTTPS base URL: ").strip().rstrip("/")
if not base.startswith("https://"):
    raise SystemExit("Use the HTTPS base URL, without /api.")
email = input("Account email: ").strip()
password = getpass.getpass("New account password: ")
if password != getpass.getpass("Repeat password: "):
    raise SystemExit("Passwords differ.")
code = getpass.getpass("SETUP_TOKEN or current log setup code: ")
body = json.dumps({
    "email": email,
    "password": password,
    "deviceName": "Initial setup",
    "setupToken": code,
}).encode()
request = urllib.request.Request(
    base + "/api/auth/signup", data=body,
    headers={"Content-Type": "application/json"}, method="POST",
)
try:
    with urllib.request.urlopen(request, timeout=60) as response:
        session = json.load(response)
except urllib.error.HTTPError as error:
    raise SystemExit(f"Signup failed ({error.code}): {error.read().decode()}")
print("Account created. Administrator:", session["user"]["isAdmin"])
logout = urllib.request.Request(
    base + "/api/auth/logout", data=b"", method="POST",
    headers={"Authorization": "Bearer " + session["token"]},
)
try:
    with urllib.request.urlopen(logout, timeout=30):
        pass
except urllib.error.URLError:
    print("Sign in, then revoke the 'Initial setup' device in the app.")
else:
    print("Temporary device signed out. Sign in on the iPhone.")
PY
```

Use a unique password. The server accepts 8–1024 characters and rejects several
common or trivial choices. Signup is limited to five attempts per hour per
client address; fix an error before repeatedly retrying.

After signup, `setupRequired` is false. With signups closed, `signupsAllowed`
is also false. You can clear `SETUP_TOKEN` and recreate the container; it is no
longer used. Changing `ADMIN_EMAIL` later does not change the existing admin or
reset a password.

## Add family members

Set `.env` to:

```dotenv
SIGNUPS_ALLOWED=true
```

Recreate Redlyn and reload nginx if applicable. Each person uses **Self-hosted**
with the same server URL, then **Create account** with their own credentials.
They receive separate accounts, not administrator rights or a shared trip
library. `ADMIN_EMAIL` does not restrict later signups. While this switch is on,
anyone who can reach the server can create an account; there is no invitation
allowlist for this step.

Once everyone has joined, restore `SIGNUPS_ALLOWED=false` and recreate again.
Existing accounts can still sign in. A private Tailscale route also requires
access for each family member's device.
