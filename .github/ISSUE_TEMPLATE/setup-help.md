---
name: Help me set it up
about: You're installing, moving or updating a server and you're stuck
title: ""
labels: setup
assignees: ""
---

<!-- Never paste your .env, a setup code, a token or your real address. -->

**What are you trying to do, and where did you stop?**

**Which guide are you following?**

**Your setup**

- Computer and system:
- `docker compose version`:
- What's in front for HTTPS:
- New server, a move, or an update?

**What we'd ask next**

- Does `curl --fail http://127.0.0.1:8080/api/health` answer on the server itself?
  (After an HTTPS guide it won't, and that's normal. Use the check in that guide.)
- Does `https://your-address/api/health` open in Safari on the iPhone with Wi-Fi off?
