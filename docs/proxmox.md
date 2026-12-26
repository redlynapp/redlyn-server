# Proxmox: a VM or LXC with Docker

A small Linux VM is the simplest choice. It gives Docker its own kernel and
avoids nested-container storage and permission issues. An unprivileged LXC can
also work when its host configuration supports Docker.

## Linux VM

1. Create a VM with a supported 64-bit Debian or Ubuntu installation. Start
   with two CPU cores, 2 GB RAM and enough local disk for documents and backups.
   These are starting allowances, not measured requirements.
2. Enable start at boot. Keep its virtual disk on storage suitable for a local
   filesystem. Inside the guest, do not mount Redlyn's `/data` over SMB or NFS.
3. Install Docker Engine and Compose in the guest. Copy the repository there.
4. Follow the [quickstart](quickstart.md), then an HTTPS guide.

Run these checks inside the guest:

```sh
docker version
docker compose version
```

Run Redlyn inside the guest, not on the Proxmox management host. Forward public
80/443 to the proxy in the guest if using public HTTPS. With a tunnel or
Tailscale, public inbound forwarding is unnecessary. Apply firewall rules at
the guest and Proxmox boundaries.

## Unprivileged LXC

Use a supported 64-bit Linux container with its own local root disk. Stop it
before changing container options. In **Options → Features**, enable
**Nesting** and **keyctl** if required by the guest's Docker runtime. Keep it
unprivileged. Install Docker and Compose inside it, then use the quickstart.

Nested Docker shares the Proxmox host kernel. If storage-driver, AppArmor or
mount errors remain, use a VM instead of making the LXC privileged or disabling
its security profile. Do not install Docker on the Proxmox host to work around
a guest problem.

For a bind-mounted `/data`, ownership must be correct inside the LXC. UID 10001
inside an unprivileged container is mapped to a different host UID. Do not
blindly `chown 10001` on the Proxmox host. Prefer a Docker named volume inside
the guest. If passing a host directory through, inspect the actual LXC ID map
and set ownership for that map.

## Check and maintain

Use the exact `FORWARDED_ALLOW_IPS` from the chosen HTTPS guide. The Proxmox
host and network bridge are not HTTP proxies. Do not add their whole network to
the trusted list. Never publish Redlyn's HTTP port 8080 to solve routing issues.

Test the HTTPS health endpoint from the phone before signing in. Keep the guest
running for scheduled email and other background jobs. Stop Redlyn and take
the [application backup](backups-and-upgrades.md) before upgrades. A live guest
snapshot alone is not a coordinated database-and-files backup. Include any
passed-through disks in your backup plan; a guest backup may exclude them.
