# Helping with Redlyn

The best help is a clear report. [Open an issue](../../issues) and say what you did, what you expected and what happened. Ideas are welcome there too.

## Pull requests

We can't merge pull requests here yet. This repository is copied out of the one we build the app and the server in, so a change made only here would be written over by the next release.

If you've already fixed something, open an issue, explain the fix and link your branch. We'll make the change on our side and thank you in the [change list](CHANGELOG.md).

## Keep private things private

Use made-up names, places and drives in reports. Never post your `.env`, a setup code, a token, a database, a real address, a VIN, a plate or a receipt. Check screenshots and logs first.

Security problems go to **support@bruceworks.net**, not to an issue. See [SECURITY.md](SECURITY.md).

## Run the tests

You need Python 3.12.

```sh
python3.12 -m venv .venv
.venv/bin/pip install -e '.[test,dev]'
.venv/bin/python -m pytest
.venv/bin/ruff check .
```

The tests use a throwaway database and never call an outside service. This is part of the suite we run before a release. The rest is tied to the iPhone app and stays with it. [How the code is laid out](docs/development.md) has the details.

Be decent to people. We close threads that aren't.
