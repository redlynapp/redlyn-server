<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="redlyn/branding/assets/redlyn-wordmark-white.svg">
    <img src="redlyn/branding/assets/redlyn-wordmark.svg" alt="Redlyn" width="260">
  </picture>
</p>
<h3 align="center">Your miles. Your machine.</h3>
<p align="center">The self-hosted server for <a href="https://redlyn.app">Redlyn</a>, the iPhone mileage and car log.</p>
<p align="center">
  <a href="#start-it">Start it</a> ·
  <a href="docs/README.md">Guides</a> ·
  <a href="#settings">Settings</a> ·
  <a href="#what-leaves-your-server">What leaves your server</a> ·
  <a href="docs/backups-and-upgrades.md">Backups</a>
</p>

![A small black computer with one red light, a car key and a roll of tape on a wooden workbench.](docs/images/bench.webp)

Redlyn logs your drives and sorts them into business, commute and personal. With this server, those drives, your receipts and your car records live on a computer you own. It's one Docker container and one folder of data.

**You don't need a server to use Redlyn.** The app keeps your drives on your iPhone and in your own iCloud by default. This is for people who already have a box at home and want it to run there.

**This repository is the server.** The iPhone app comes from the App Store, and its code isn't here.

## What it does

- Syncs one account across phones, and keeps separate accounts for the rest of the house.
- Sorts drives by your places, your work hours and the answers you've already given.
- Builds the mileage log and the Schedule C Part IV numbers as a PDF or a spreadsheet.
- Keeps service records, fuel, receipts, papers, reminders and recalls for each car.
- Lets Claude, or another app that speaks MCP, read your log. Read only.
- With your own keys: AI sorting, answers from your owner's manual, a daily email, and a Tesla's odometer.

Everything in the app's Lifetime plan is included when the app is connected to your own server. There's no subscription. AI, email and Tesla need your own keys, and those companies may bill you.

## Start it

You need Git, Docker with Compose (2.24.4 or newer), and a web address your phone can reach over HTTPS. The commands below also use Python 3 and curl.

```sh
git clone https://github.com/redlynapp/redlyn-server.git
cd redlyn-server
cp .env.example .env
chmod 600 .env
```

Change these lines in `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
ADMIN_EMAIL=you@example.com
SETUP_TOKEN=a-long-random-code
```

Make the code with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Then start it and check that it answers:

```sh
docker compose up -d --build --wait
curl --fail http://127.0.0.1:8080/api/health
```

Next, **put HTTPS in front**. Port 8080 is open to that one computer only, on purpose. Pick a guide: [Caddy](docs/caddy.md), [nginx](docs/nginx.md), [Traefik](docs/traefik.md), [Cloudflare Tunnel](docs/cloudflare-tunnel.md) or [Tailscale](docs/tailscale.md).

Last, open Redlyn on your iPhone, choose **Self-hosted**, type your address, and create your account with the setup code. The first account runs the server. After that, nobody else can sign up unless you set `SIGNUPS_ALLOWED=true`.

The [ten-minute quickstart](docs/quickstart.md) has every step. There are also guides for [Synology](docs/synology.md), [Unraid](docs/unraid.md), [Proxmox](docs/proxmox.md), [Raspberry Pi](docs/raspberry-pi.md) and a [Mac mini](docs/mac-mini.md).

## Settings

Settings live in `.env`. A fresh server needs only the three lines above. The rest is off until you add a key, and [`.env.example`](.env.example) explains each one. One thing can come from the app too: if you set `AI_KEY_SECRET`, an admin can add the server's AI key in the app, and that key is used instead of the one in `.env` until it's removed there.

| Setting | What it's for |
| --- | --- |
| `PUBLIC_URL` | The HTTPS address your phone uses |
| `SETUP_TOKEN` | The code for the first account. Leave it empty and the server prints one in its log |
| `ADMIN_EMAIL` | Only this email can make the first account |
| `SIGNUPS_ALLOWED` | Lets other people make accounts. Off by default |
| `FORWARDED_ALLOW_IPS` | Your HTTPS proxy's address. Each guide gives the exact value. Never `*` |
| `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` | AI sorting, manual answers and receipt reading |
| `RESEND_API_KEY`, `EMAIL_FROM` | The daily email |
| `TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET`, `TESLA_TOKEN_KEY` | The Tesla odometer, with your own Tesla developer app |

## What leaves your server

Nothing goes to us. No analytics, no license check, no sign-in with Redlyn. These are the places it can go:

| Goes to | What | When |
| --- | --- | --- |
| NHTSA (US government) | A VIN, or a car's year, make and model | When you look up a VIN, a car's specs or its manual, and for recall checks |
| Claude or OpenAI | To sort a drive: its places, addresses, times and miles, your saved places and work hours, and how you sorted past drives. To read a receipt: the photo or PDF. To answer about a car: your question, that car's records, and your manual's text or the whole PDF. It may search the web for the car's details and manual | Only with a key set, and only after each person says yes in the app |
| Claude, or another app you connect | Your drives with their addresses (or coordinates when there's no address), totals, reports, and your cars with VIN and plate. Read only | Only after you sign in and press **Allow**. This is separate from the AI switch |
| An assistant you name | A status: at work, driving, home or elsewhere. Your exact location only if you turn that on too | Only while you share it |
| Resend | The daily email, a test email, and the link that confirms an address | Only with a key set |
| Tesla | Your sign-in, and requests for your car list, whether the car is awake, and its data. The server keeps the odometer, battery level and charging state. It never wakes the car | Only with your own Tesla keys |

Whoever runs the server can read what's on it. If other people use yours, tell them that. More in [Security and privacy](docs/security.md).

## Back it up

The server's whole record is in `/data`: the database and every receipt, manual and photo. We don't have a copy, so we can't get it back for you. The [backup guide](docs/backups-and-upgrades.md) has commands to copy, restore, update and go back.

Never run `docker compose down -v`. The `-v` deletes your data.

## Help

- Stuck setting it up? Try [Troubleshooting](docs/troubleshooting.md), then [open an issue](../../issues).
- Found a security problem? Email **support@bruceworks.net**. Please don't open an issue. See [SECURITY.md](SECURITY.md).
- Want to work on it? See [CONTRIBUTING.md](CONTRIBUTING.md) and [how the code is laid out](docs/development.md).

## License

The server's code is under the [GNU AGPL, version 3](LICENSE). Run it, change it and share it. If you let other people use a changed version over a network, you have to offer them your changed source too.

The Redlyn name, the logo, the app icon and the pictures belong to Bruce Works LLC and aren't part of that license. You can keep them in place to run or share this server as it is. If you publish a changed version, give it your own name and logo.

The fonts are Saira, Saira Condensed and Instrument Sans, under the SIL Open Font License. Their licenses sit [beside](redlyn/branding/assets/fonts) [the files](redlyn/reports/fonts). The time zone names come from Ruby on Rails, under the [MIT License](redlyn/importer/RAILS-LICENSE.txt).

Redlyn is made by [Bruce Works LLC](https://bruceworks.net). It isn't connected to Apple, Tesla, Anthropic, OpenAI or the IRS.
