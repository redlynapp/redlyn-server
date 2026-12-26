# Backups, restores and upgrades

The persistent data is `/data/redlyn.sqlite` and `/data/files`, plus SQLite's
WAL and shared-memory files when present. Back up the whole directory. A copied
main database file alone can miss committed writes that are still in the WAL.

Keep `/data` on local disk. Store completed backups elsewhere, with encryption
and limited access. A backup includes location history and uploaded documents.
Keep `.env`, deployment files and certificate or tunnel credentials too: they are
not inside Redlyn's volume. Store them apart from the data. `.env` holds the keys
that unlock saved AI keys and the Tesla sign-in, so one stolen copy shouldn't have
both.

## A consistent full backup

Run from the repository folder using the same Docker context and Compose project name as the
installation. Add the same `-p` or `-f` options to every Compose command if your
deployment needs them. This recipe works with either a named volume or a bind
mount. It stops Redlyn so the database and uploaded files cannot change midway,
then saves the exact image too, which a restore needs. The data and image go in
`backups/data/`, and the settings and keys go in `backups/config/`. Paste the whole
block, with its outer parentheses: they keep a failed step from closing your terminal.

```sh
(
set -eu
umask 077
stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup_dir="$PWD/backups/data/$stamp"
config_dir="$PWD/backups/config/$stamp"
mkdir -p "$backup_dir" "$config_dir"
container=$(docker compose ps -aq redlyn)
test -n "$container"
image=$(docker inspect --format '{{.Image}}' "$container")
printf '%s\n' "$image" > "$backup_dir/image-id.txt"
git rev-parse HEAD > "$backup_dir/source-revision.txt" 2>/dev/null || echo unknown > "$backup_dir/source-revision.txt"
for path in .env docker-compose.yml docker-compose.override.yml Caddyfile nginx.conf tunnel-nginx.conf tailscale-nginx.conf traefik.yml traefik-dynamic.yml tunnel.env certs; do
    if [ -e "$path" ]; then
        cp -R "$path" "$config_dir/"
    fi
done
docker compose stop -t 60 redlyn
docker run --rm --user 0 --volumes-from "$container":ro \
    --entrypoint python "$image" -c '
import sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
    archive.add("/data", arcname="data")
' > "$backup_dir/data.tar.gz"
tar -tzf "$backup_dir/data.tar.gz" > "$backup_dir/contents.txt"
docker compose up -d --no-recreate --no-build --wait redlyn
docker image tag "$image" "redlyn-backup:$stamp"
docker image save --output "$backup_dir/image.tar" "redlyn-backup:$stamp"
gzip "$backup_dir/image.tar"
gzip -t "$backup_dir/image.tar.gz"
docker compose exec -T redlyn python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/health").read().decode())'
printf 'Settings and keys: %s\nImage tag: %s\nBackup directory: %s\n' "$config_dir" "redlyn-backup:$stamp" "$backup_dir"
)
```

It's a good backup only if it ends with the `Backup directory` line. If a step
fails before that, delete that partial folder, check disk space and run
`docker compose start redlyn`. Do not delete SQLite sidecar files to repair a
backup. Test a restore before relying on it.

Now move both folders off this computer, to two different places: the data somewhere
encrypted, the settings where you keep passwords.

The source revision records the current checkout (`unknown` if you downloaded the
code without Git), which may differ from an older running image. The saved image ID is the authoritative runtime reference.
Also retain HTTPS proxy state such as Caddy's data or Traefik's ACME volume if
you need to preserve certificate state. Never prune the recovery image before
verifying the saved copy.

## A live database-only snapshot

Python's SQLite backup API can snapshot a running database consistently:

```sh
docker compose exec -T redlyn python - <<'PY'
import sqlite3
import tempfile
from pathlib import Path

folder = Path(tempfile.mkdtemp(prefix="db-backup-", dir="/data"))
target = folder / "redlyn.sqlite"
with sqlite3.connect("file:/data/redlyn.sqlite?mode=ro", uri=True) as source:
    with sqlite3.connect(target) as destination:
        source.backup(destination)
        assert destination.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
print(target)
PY
```

This is equivalent in purpose to SQLite's `.backup` command. The image has
Python's `sqlite3` module; it does not install the `sqlite3` command-line tool.
Copy the printed file off the host and remove the temporary backup directory
afterward. This snapshot does not coordinate uploads or deletions in `files/`.
Use the stopped full backup for recovery of the whole application.

## Restore into a fresh volume

Restoring replaces the server's current state with the backup's state. Keep a
fresh backup of the current installation first. Stop the stack and keep phones
disconnected during recovery. Old phone data can sync again when clients return.

Choose the backup directory, load its saved image, and extract into a new named
volume. Replace the example backup path with the one you selected, and paste the
whole block with its outer parentheses:

```sh
(
set -eu
backup_dir="$PWD/backups/data/REPLACE_WITH_BACKUP_DIRECTORY"
test -s "$backup_dir/data.tar.gz"
test -s "$backup_dir/image.tar.gz"
docker compose stop
docker image load --input "$backup_dir/image.tar.gz"
image=$(cat "$backup_dir/image-id.txt")
docker image inspect "$image" > /dev/null
restore_volume="redlyn-restore-$(date -u +%Y%m%dT%H%M%SZ)"
docker volume create "$restore_volume"
docker run --rm -i --user 0 -v "$restore_volume:/data" \
    --entrypoint python "$image" -c '
import os, pathlib, sys, tarfile
root = pathlib.Path("/data")
if any(root.iterdir()):
    raise SystemExit("Refusing to restore into a nonempty volume.")
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    for member in archive:
        path = pathlib.PurePosixPath(member.name)
        if not path.parts or path.parts[0] != "data" or ".." in path.parts:
            raise SystemExit("Unexpected archive path.")
        archive.extract(member, path="/", filter="data")
for path in [root, *root.rglob("*")]:
    os.chown(path, 10001, -1)
' < "$backup_dir/data.tar.gz"
docker run --rm -v "$restore_volume:/data" --entrypoint python "$image" -c '
import sqlite3
with sqlite3.connect("file:/data/redlyn.sqlite?mode=ro", uri=True) as db:
    result = db.execute("PRAGMA integrity_check").fetchone()[0]
    print(result)
    if result != "ok":
        raise SystemExit(1)
'
printf 'Restored volume: %s\n' "$restore_volume"
)
```

Only restore archives you trust. The helper temporarily uses root to restore
ownership. The server still runs as UID 10001. If any check fails, do not point
Redlyn at the new volume.

Restore the backup's `.env` and deployment configuration from its folder in
`backups/config/` after reviewing paths and URLs. Keep a copy of the current configuration. To use the
new volume, change the **top-level** `redlyn-data` volume definition in your
deployment copy of `docker-compose.yml` to the following, replacing the name
with the printed volume name:

```yaml
volumes:
  redlyn-data:
    external: true
    name: REPLACE_WITH_RESTORED_VOLUME_NAME
```

Keep the service mount `redlyn-data:/data`. If a service-level bind mount or
override currently targets `/data`, replace that mount too. Leave the old
volume or folder untouched until recovery is verified.

Point the service's `image:` at the backup's tag (`redlyn-backup:` and the
backup folder's name). Then start without
building or pulling, so startup uses the image that matches the backup:

```sh
docker compose config --quiet
docker compose up -d --no-build --pull never --wait
docker compose logs --tail=50 redlyn
```

Reload nginx if it was kept running during a Redlyn recreation. Check health,
sign-in, a known trip and an uploaded file before reconnecting the other phones.
For a new host, also restore the source checkout and proxy configuration needed
by the Compose file. For an Unraid template, use the same stopped-backup and
fresh-target principle, then select the restored host folder in the UI.

## Upgrade a source-built image

1. Read the selected release's notes. Make the full backup above and save the
   old image. Keep the data, source revision and configuration together.
2. Fetch the repository's releases and select the intended tag or revision.
   Releases are tagged by version, like `v1.0.0`.
3. Build the selected source and recreate Redlyn:

```sh
docker compose build --pull redlyn
docker compose up -d --no-deps --wait redlyn
docker compose logs --tail=80 redlyn
docker compose exec -T redlyn python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/api/health").read().decode())'
```

Startup runs `alembic upgrade head` automatically. The tag in the supplied
Compose file is local; `docker compose pull redlyn` is not the upgrade method
for this source build. Reload nginx after container recreation, and check the
HTTPS route and phone sync. Preserve any deployment-only edits when updating
the checkout. An `.env` edit needs `up -d --force-recreate`, not just `restart`.

## Roll back

Stop the stack. Restore the pre-upgrade configuration, the saved old image and
the matching full `/data` backup into a fresh volume, using the restore steps
above. Start with `--no-build --pull never`. Do not run an old image against a
database that a newer release has migrated: an older image doesn't know the
newer migrations, so its startup `alembic upgrade head` stops with an error. Do not assume an Alembic downgrade
will preserve your data. Writes made after the backup are absent from the
restored server; account for that before reconnecting clients.
