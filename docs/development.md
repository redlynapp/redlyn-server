# How the code is laid out

Python 3.12, FastAPI, and SQLite with Alembic migrations. One process, one Docker image.

## Run it without Docker

```sh
python3.12 -m venv .venv
.venv/bin/pip install -e '.[test,dev]'
export DATA_DIR=./data PUBLIC_URL=http://localhost:8080
.venv/bin/alembic upgrade head
.venv/bin/uvicorn --factory redlyn.main:create_app --reload --port 8080
```

Every route is at `http://localhost:8080/api/docs`. [How the app and the server talk](API.md) explains the rules behind them.

## Where things are

```
redlyn/
  main.py          builds the app: settings, database, error handling, routes
  core/            shared parts: settings, database, sign-in, errors, limits, sync rules, AI, outside calls
  models/          every table
  migrations/      one straight line of database changes
  auth/            accounts, sign-in, devices
  trips/ places/ sorting/ driving/
  garage/ fuel/ documents/ reports/
  importer/        past drives from a CSV
  settings/ entitlements/ jobs/ emailer/ push/
  mcp/ oauth/      the read-only connector
  tesla/           the odometer link
  assistants/ ai_settings/
tests/
```

## Rules worth knowing

- Every query is limited to the signed-in person. Another person's id is a `404`.
- Synced rows are only written through `core/syncing.py`, so edits merge and every phone hears about them.
- Outside calls go through `core/http.py` and `core/ai.py`. That's what lets the tests block them. One exception: Apple's own library checks its certificates when it verifies an App Store purchase (`entitlements/storekit.py`).
- Money is stored as whole cents and thousandths of a dollar.
- Prompts, trip addresses and tokens don't go in the log. Two things do, on purpose: a new server prints its one-time setup code, with `ADMIN_EMAIL`, until the first account exists. A proxy's own access log can also hold web addresses with sign-in codes in them.

## Tests

```sh
.venv/bin/python -m pytest
.venv/bin/ruff check .
```

Each test gets its own temporary database. Every outside service is a fake from `tests/fakes.py`, and a call nobody expected fails the test.

## Changing the database

Never edit a migration that's been released. Add the next one:

```sh
DATA_DIR=./data .venv/bin/alembic revision --autogenerate --rev-id 0026 -m "what changed"
```

Read what it made. All waiting migrations run in one step at startup, so a server that stops halfway hasn't changed anything. An older version can't open a newer database.

## Packages

Direct packages are pinned in `pyproject.toml`. `requirements.lock` pins every package in the Docker image, and the command to rebuild it is at the top of that file.
