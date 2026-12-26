# Optional AI and daily email

Neither service is required for self-hosting. Keep the keys empty to start
without external AI or email charges. The server's keys belong in its private
`.env`. The one other way in is described under
[A key added in the app](#a-key-added-in-the-app).

## Choose an AI provider

The server can use Claude (Anthropic) or OpenAI. Pick with `AI_PROVIDER` and set
that provider's key:

```dotenv
# auto (the default) uses Claude if ANTHROPIC_API_KEY is set, else OpenAI if
# OPENAI_API_KEY is set. claude or openai picks one; it then needs its own key.
AI_PROVIDER=auto
ANTHROPIC_API_KEY=replace-with-your-key
OPENAI_API_KEY=
```

Apply it from the repository folder:

```sh
docker compose up -d --force-recreate redlyn
```

Reload nginx afterward if that is your proxy. The server never switches
providers after an error. An explicit `AI_PROVIDER`
without its key means rules only, even if the other key is set. A nonempty key
makes AI available to self-hosted accounts; nothing is sent until each person says
yes in the app (Settings, then AI; it names this provider and what goes to it).
If you change providers later, each person is asked again. Whether the key works
and has billing is checked when a request reaches the provider. An OpenAI key must be an API key
from the OpenAI platform; a ChatGPT subscription is not a server API key.

### A key added in the app

Set `AI_KEY_SECRET` to let keys be saved from the app (it encrypts them at rest;
the command to make one is in `.env.example`). Keep it with your other secrets: if
it's lost or changed, saved keys can't be read and have to be added again.

- **An admin** can add or replace the server's own key in Settings, then AI. That
  key and its provider are used instead of the ones in `.env`, right away and
  after a restart, until an admin removes it in the app.
- **Each person** can use their own Claude or OpenAI key instead of the server's.
  The provider bills them, and the server's dollar caps don't apply.

Default models:

| Provider | Trip sorting (`AI_FAST_MODEL`) | Manual answers and receipts (`AI_SMART_MODEL`) |
| --- | --- | --- |
| Claude | `claude-haiku-5-5` | `claude-sonnet-5-5` |
| OpenAI | `gpt-6-luna` | `gpt-6.2-sol` |

Leave `AI_FAST_MODEL` and `AI_SMART_MODEL` empty to use these. Set them only to a
model the selected provider offers with structured JSON output and image/PDF
input, and clear them when you switch providers. Leave `CHATGPT_PLAN_ENABLED`
false: turning it on only shows "not available yet" in the app's Connections and
enables nothing.

## What the spending limits cover

They guard the server's own key. There is no single limit over every AI feature,
so set one with your provider too.

| Feature | On the server's key | On a person's own key |
| --- | --- | --- |
| Importing a CSV of past trips | Rules only until you set `IMPORT_AI_COST_CAP_USD` and both `IMPORT_AI_*_USD_PER_MTOK` prices. Then it stops at the cap for each import, and at a monthly cap for each account (`IMPORT_AI_MONTHLY_CAP_USD`; empty means the same as the import cap) | Runs without those settings. Stops after 1,000 calls for each import |
| Scanning a stack of receipts | Photos aren't read until you set both `RECEIPT_AI_*_USD_PER_MTOK` prices. Then $5 for each stack and $20 a month for each account, unless you change them | Runs without those settings. No dollar cap |
| Sorting new drives, one receipt, car specs and questions about a car | No dollar cap | No dollar cap |

Prices are in USD per million tokens. Redlyn sets aside the worst-case cost before
each capped call, and stops when the next one might go over.

## What AI is sent

Rules still run first. AI receives only work that needs it, such as a trip the
rules cannot classify.

- **Sorting** sends the drive's places, addresses, times and miles, saved places,
  work hours, cars, and recent drives with how they were sorted.
- **Receipts** send the photo or PDF, and when the photo was taken.
- **Questions about a car** send the question, the car's specs, service, fuel,
  reminders, to-dos and recalls, and the uploaded manual: its text, or the whole
  PDF when it's a scan.
- **Car specs** send the car's year, make, model, trim and engine, and pages from
  the uploaded manual. The web search for specs or for a manual gets only the year,
  make, model and engine.
- **Logging car work in plain words** sends the sentence and the person's cars.

The VIN and plate fields aren't sent to AI. The app shows each person a short version of
this list before they say yes. Review it with everyone
using the server.

Without a key, accounts, sync, saved places, rule-based sorting, manual tagging,
garage records, manually entered fuel, document storage and reports still work.
Unresolved trips need a person's answer. The server can't answer questions from a
manual or read a receipt photo. A person can still choose Apple Intelligence in
the app, which sorts and reads receipts on their own iPhone. Daily email does not require an AI key. VIN and recall lookups
use their own external service and do not require AI.

## Daily email with Resend

Create a Resend account, verify a sending domain and obtain a sending API key.
Set these entries, replacing the sample sender with an address on your verified
domain:

```dotenv
RESEND_API_KEY=replace-with-your-key
EMAIL_FROM=Redlyn <redlyn@example.com>
JOBS_ENABLED=true
```

Recreate Redlyn. `PUBLIC_URL` must remain the reachable HTTPS base URL because
confirmation links use it. With no `RESEND_API_KEY`, the scheduled email job
skips sending. With `EMAIL_FROM` empty, the code uses Resend's restricted test
sender; configure a verified sender for family use. There is no SMTP setting.

In the app, open **Settings → Reports → Daily email**. Enable it, set the
recipient and hour, then send a test. The default is off; the default hour is
07:00 in the account's time zone. Messages summarize yesterday's drives,
unanswered items, totals and upcoming items. They can include sensitive trip
details, which pass through Resend and the recipient's mail service.

The account's own email is accepted as confirmed by the server. Another address
must follow a confirmation link and press the confirmation button. The link
expires after seven days. A test to an unconfirmed address returns
`email_unconfirmed` and sends the link again, unless one went out in the last ten
minutes. There's a daily limit too: three links to one address and six for one
account. Confirmation links to a private
Tailscale server need tailnet access in the browser too.

Keep `JOBS_ENABLED=true` on the single production instance. If the host is
asleep, scheduled work cannot run. The daily email has a six-hour sending
window starting at the chosen local hour, ending at midnight if earlier; it
does not send every missed day when a host returns.

## Rough costs

Budget separately for the host, domain, backups and optional providers. Reusing
a machine avoids a new server rental, but it still uses power and storage.
Without AI and Resend keys, Redlyn makes no billable calls to those providers.

Provider list prices checked on 2026-10-29:

| Service | Approximate price before tax |
| --- | --- |
| Anthropic Haiku 5.5, prompts up to 100,000 tokens | $0.10 per million input tokens; $0.50 per million output tokens |
| Anthropic Sonnet 5.5 | $2 per million input tokens; $10 per million output tokens |
| Resend free tier | $0, up to 3,000 emails per month and 100 per day |
| Resend Pro | $20 per month for 50,000 emails, with overage charges |

For scale, 1,000 Haiku calls of 2,000 input and 200 output tokens each would be
about $0.30. Twenty Sonnet calls of 20,000 input and 1,000 output tokens each
would be about $1. These are arithmetic examples, not measured Redlyn usage.
Thinking, images, longer manuals, retries and cache behavior change usage and
cost. Haiku's longer-prompt tier costs more. OpenAI prices weren't checked for this guide; see
OpenAI's pricing page. Check the providers' current price pages before adding
billing details.

One daily email to four people is about 120 messages in a 30-day month, plus
tests and confirmations. That fits the listed free quota if the same Resend
account has no other heavy use. Set provider-side budgets and monitor usage: the
[limits above](#what-the-spending-limits-cover) cover imports and stacks of
receipts, not everything. A chat-product subscription is not a server API key.
