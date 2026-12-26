# Security

Email **[support@bruceworks.net](mailto:support@bruceworks.net)** with "Redlyn security" in the subject. Please don't open a public issue for a security problem.

Tell us:

- which version you run (`/api/health` shows it),
- what someone could do with the problem,
- the shortest steps that show it, using made-up data.

Leave out passwords, tokens and real location data. If you need to send something private, ask first and we'll set up a safe way.

Only test servers you own or have permission to test. Don't open other people's accounts, and give us a fair chance to fix it before you write about it. There's no bounty, but we'll credit you if you'd like.

## Which versions get fixes

The newest release. Update before you report, in case it's already fixed.

## Running your own

Read [Security and privacy](docs/security.md) before you put a server on the internet. The short version: HTTPS only, never open port 8080, keep sign-ups closed, keep `.env` private, and back up `/data`.
