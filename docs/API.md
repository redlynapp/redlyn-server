# How the app and the server talk

A running server lists its routes and fields at `/api/docs`. That page is made from the code, so it matches your version. Two things aren't on it: the connector at `/mcp`, and what goes inside a sync push. This page covers those, the rules behind the routes, and what each package is for. Section names match the notes in the code.

1. [Basics](#1-basics)
2. [Health and accounts](#2-health-and-accounts)
3. [Sync](#3-sync)
4. [Record types](#4-record-types)
5. [Trips](#5-trips)
6. [Sorting](#6-sorting)
7. [Places and work hours](#7-places-and-work-hours)
8. [Cars and the garage](#8-cars-and-the-garage)
9. [Documents](#9-documents)
10. [Fuel](#10-fuel)
11. [Reports and exports](#11-reports-and-exports)
12. [Month close](#12-month-close)
13. [Settings and account](#13-settings-and-account)
14. [Entitlements](#14-entitlements)
15. [Jobs and notifications](#15-jobs-and-notifications)
16. [Claude connector](#16-claude-connector)
17. [Import](#17-import)
18. [Tesla](#18-tesla)
19. [AI providers and settings](#19-ai-providers-and-settings)
20. [AI choice](#20-ai-choice)
21. [Assistants](#21-assistants)

## 1. Basics

- **Address.** Everything is under `PUBLIC_URL`. App routes start with `/api`. The connector uses `/mcp`, `/oauth/*` and `/.well-known/*`.
- **Sign-in.** Send `Authorization: Bearer <device token>`. You get a token from signup or login, one per device. It works until it's signed out.
- **JSON** keys are camelCase. Bodies are JSON unless a route takes a file.
- **Ids** are UUIDs in any letter case. The phone makes the id for anything it creates, so sending it twice can't make two.
- **Times** are UTC with whole seconds, like `2026-10-28T21:47:00Z`. Dates are `YYYY-MM-DD` and months are `YYYY-MM`.
- **Distances** are miles and **money** is US dollars, both as plain numbers. Round for display, never before sending.
- `null` clears a field that's allowed to be empty, and is refused for one that isn't. Leaving a field out leaves it alone. Unknown fields are ignored.

**Errors** always look like this. `error` is a code to act on. `message` is plain English that's safe to show.

```json
{ "error": "signups_closed", "message": "New accounts are turned off on this server." }
```

Someone else's record is always `404 not_found`, never `403`. `401 token_revoked` means that device was signed out. `429 rate_limited` comes with a `Retry-After` header.

**Lists and pagination.** Most lists return `{"items": [...], "nextCursor": "..."}`. Pass `?cursor=` for the next page and `?limit=` up to 200. A `null` cursor is the last page. Sync has its own, below.

**Limits** on sign-ins count each caller's own address, so `FORWARDED_ALLOW_IPS` has to be right. Body sizes are in [Troubleshooting](troubleshooting.md#413-errors).

**Versions.** New fields and routes can appear at any time. `GET /api/health` returns the version and a `features` list. Check `features` before you use something new.

## 2. Health and accounts

`GET /api/health` needs no sign-in:

```json
{ "name": "redlyn", "version": "1.0.0", "mode": "selfhost", "signupsAllowed": false, "setupRequired": true, "features": ["..."] }
```

`POST /api/auth/signup` takes `email`, `password`, `deviceName` and, for the server's first account, `setupToken`. The first account is the admin. `GET /api/devices` lists sign-ins and `DELETE /api/devices/{id}` ends one.

## 3. Sync

The phone keeps a full copy and works offline. The server holds the shared copy.

- **`POST /api/sync/push`** sends what changed on the phone: records made, edited or deleted, plus GPS points. Each change has a `type`, an `id`, the time of the edit (`updatedAt`) and only the `fields` that changed. Each one succeeds or fails on its own. At most 500 changes, 10,000 points and 5 MB at a time.
- **`GET /api/sync/pull`** returns everything that changed since your last `cursor`, oldest first: 500 at a time, or up to 1,000 with `limit`. `hasMore` says there's another page. Save the new cursor only after you've applied the page.

Records are written only through push. The other routes read, or do something only the server can: split a drive, store a file, build a report.

### Conflict rules

1. The later edit wins, field by field. Two edits to different fields both stay.
2. A person's answer always beats a rule's or an AI's, whatever the time.
3. To ask about a drive again, send its `tag` as `null` with `tagSource` set to `user`.
4. A time in the future counts as now.
5. A delete wins, and it's final. A deleted drive loses its places, addresses, coordinates, notes, purpose and GPS points, and a deleted place loses its name, position, address and notes. Copies kept for Undo are emptied too, and work hours that import review named after a deleted workplace lose that name. A drive you keep is its own record: it still says where it went. The row itself stays, with things like its times, miles, tag and car, so the delete can reach other phones.
6. Fields the server works out are ignored when sent.

If your cursor is ahead of the server, because it was restored from an older backup, a pull says `"reset": true` and starts over. The phone then sends back what the backup was missing.

## 4. Record types

`trip`, `place`, `workSchedule`, `car`, `document`, `serviceRecord`, `reminder`, `fuelFillup`, `todo`, `recall`, `sortingRule`, `settings`, `irsRate`, `monthClose`, `monthCloseOdometer`, `manualQuestion` and `teslaReading`.

Every record has `id`, `createdAt` and `updatedAt`. The fields and limits are in the code beside each package, in its `records.py`, `sync.py` or `schemas.py`.

## 5. Trips

`GET /api/trips` lists drives. A drive's points come from `GET /api/trips/{id}/points`. `POST /api/trips/{id}/split` cuts a drive at a stop. `POST /api/trips/{id}/join` puts two parts of one drive back together.

A trip's `tag` is `business`, `commute`, `personal` or `null`. `tagSource` says who decided and `tagReason` says why, in plain words.

## 6. Sorting

Highest first, and never over a person's own answer:

1. A business trip that covers the drive's start.
2. The person's own rules, for a route or a place.
3. A drive between Home and Work, on a work day, inside work hours plus some extra time. A known stop on the way splits the drive, and both parts are commute.
4. Their past answers at that spot, once there are enough and they agree.
5. Rules learned from their answers.
6. A calendar match from the phone, then AI if it's on.
7. A question. A person can choose to be asked less: then a drive that's still unsure gets a default answer, usually personal, and `tagSource` says `default`.

**Learning.** Tagging a drive between two saved places teaches a rule for that route. It gets surer each time the answer is the same.

The rules are plain functions with no database or clock, in `redlyn/sorting/engine.py`.

## 7. Places and work hours

A place has a name, a kind, a center and a radius (150 meters to start). A work schedule has days, hours, a time zone and `graceMinutes`: how early or late a commute can be and still count.

## 8. Cars and the garage

Cars, service, reminders, to-dos and recalls. `GET /api/garage/status` works out each car's odometer from its newest reading plus the miles driven since. `POST /api/garage/vin` looks up a VIN with NHTSA. Questions about an uploaded owner's manual come back with the page they stand on. `GET /api/cars/{id}/maintenance-report.pdf` is the service history.

## 9. Documents

`POST /api/documents` stores a photo or PDF up to 25 MB. A deleted file is kept for 30 days, then removed.

## 10. Fuel

Fill-ups, MPG and cost. `POST /api/fuel/receipts` reads one receipt photo with AI.

### Scanning a stack of receipts

`/api/fuel/scans` takes up to 400 photos. Each one is read, checked by the person, then saved as a fill-up with its photo.

- **On the server's key**, photos are read only once you set the AI prices in `.env`, and a stack can't spend more than its cap. On a person's own key those limits don't apply: it's their bill.
- **A photo that isn't saved doesn't stay.** Skipping one deletes it. A stack nobody touches for 30 days is thrown away with its unsaved photos, and their files are gone 30 days after that. Don't count on a warning first: it's a push notification, and those aren't available on your own server.

## 11. Reports and exports

Totals by day, week or month, the Schedule C Part IV lines, a year-end check, a spreadsheet and the PDF mileage log. A drive counts on the day it started, in the person's own time zone. Miles are added at full precision.

## 12. Month close

Closing a month saves its odometer readings, so the year ends with numbers you can stand behind. A month can be closed once it's over.

## 13. Settings and account

Preferences, IRS rates, connections, a full export at `/api/export`, and deleting the account. The daily email only goes to an address that's been confirmed.

## 14. Entitlements

With `REDLYN_MODE=selfhost` there's nothing to buy and nothing is locked. AI, email and Tesla still need their keys. The App Store routes are for a hosted service. They answer on your server too, but it never needs a purchase.

## 15. Jobs and notifications

One loop wakes every minute and runs what's due: the daily email, a weekly recall check, reminder dates, month close on the 1st, Tesla readings and cleanup. Each run is recorded, so a restart never sends the same email twice. Turn it off with `JOBS_ENABLED=false`, but only on a second copy of the server.

Reminders are scheduled on the phone. **Live Activities** started from the server need Apple's push key for the app itself, so they aren't available on your own server yet.

## 16. Claude connector

`/mcp` is a read-only MCP server. In Claude, add a custom connector with your address plus `/mcp`, then sign in with your Redlyn email and password.

It has six tools for a signed-in person: `list_trips`, `mileage_totals`, `unanswered_drives`, `garage_status`, `upcoming_reminders` and `period_report`. A seventh, `assistant_status`, answers only to a named assistant's own key ([Assistants](#21-assistants)). None of them can change anything. The numbers come from the same code as the app's, so they agree.

The answers hold real places: saved place names, addresses, and coordinates for a drive with no address. Cars come with their VIN and plate.

Sign-in is OAuth 2.1 with PKCE. Access lasts an hour and renews for 30 days. For another app, add its return address to `OAUTH_REDIRECT_URIS`.

## 17. Import

`POST /api/import/everlance` brings in past drives from a CSV of up to 20 MB and 50,000 rows. It's a form with:

- `file`: the CSV.
- `mode`: `everlance` (the default), `mileiq`, or `generic` for anything else.
- `columnMap`: optional. A JSON object of field names to your column headers.

A row needs miles and a start and end time. It also reads addresses, coordinates, the car, a category, a purpose and notes, under the common names other apps use.

Similar drives are grouped, so one answer sorts all of them, and `POST /api/import/{id}/undo` takes back your newest answer, then the one before it. A drive that looks like one you already have waits for you to add it or skip it. That choice is final. A row that can't be read is skipped and listed, never guessed at.

## 18. Tesla

A read-only link, using your own Tesla developer app. The odometer is read shortly after a drive, once a day, or when you ask, and only if the car is already awake. The server has no way to wake the car or send it a command. Setting it up is in [Tesla odometer](tesla.md).

## 19. AI providers and settings

`AI_PROVIDER` picks Claude or OpenAI, and the server never switches after an error. Every feature goes through `redlyn/core/ai.py`. Prompts are never logged. More in [AI and email](ai-and-email.md).

## 20. AI choice

Nothing goes to an AI until the person says yes in the app. The server checks this before every call, for the company that call goes to. Each person can use the server's key, their own key, or Apple Intelligence on their phone, or leave AI off.

## 21. Assistants

A person can make a named key for an assistant of their own. The key is shown once and works for that person only. It can do two things:

- **Send a fuel receipt** to `POST /api/ingest/fuel`.
- **Read a status**, if the person shares one, from `GET /api/assistant/status`: at work, driving, home or elsewhere. The exact location is a separate switch and is off unless they turn it on. It always ends by itself.

```sh
curl https://redlyn.example.com/api/ingest/fuel \
  -H "Authorization: Bearer $ASSISTANT_KEY" -H "Content-Type: application/json" \
  -d '{"externalId": "receipt-0001", "filledAt": "2026-10-28T17:05:00Z", "gallons": 12.4, "pricePerGallon": 4.10, "station": "Sample Fuel"}'
```

Sending the same `externalId` again changes nothing.
