# HTTPS with Caddy

This path runs Caddy and Redlyn in the same Compose project. Caddy obtains and
renews a public certificate. Use Caddy 2.10 or newer. The `caddy:2` image follows
the current major version; record its digest when you choose a release to keep.

Start with the [quickstart](quickstart.md). Point `redlyn.example.com` at your
server. Allow inbound TCP 80 and 443 to Caddy. Remove an incorrect DNS AAAA
record if IPv6 does not reach this host. This recipe assumes direct public
traffic, without a CDN or another proxy in front.

## Configure

In the repository folder, create `Caddyfile`:

```caddyfile
redlyn.example.com {
    request_body {
        max_size 40MB
    }
    reverse_proxy redlyn:8080
}
```

Create `docker-compose.override.yml`:

```yaml
services:
  redlyn:
    ports: !reset []
    networks:
      default:
        ipv4_address: 172.30.90.4
  proxy:
    image: caddy:2
    restart: unless-stopped
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy-data:/data
      - caddy-config:/config
    networks:
      default:
        ipv4_address: 172.30.90.2

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.90.0/24
          gateway: 172.30.90.1

volumes:
  caddy-data:
  caddy-config:
```

Use an unused private subnet. If this one overlaps your LAN, VPN or another
Docker network, change the subnet, the gateway, and both fixed addresses (the
proxy's and Redlyn's) together. Update the trust setting to match. Do not attach unrelated containers to this network.

Set these entries in `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
FORWARDED_ALLOW_IPS=172.30.90.2
```

This trusts only Caddy's fixed container address. Caddy replaces untrusted
forwarding headers at the public edge. Never use `FORWARDED_ALLOW_IPS=*`.

If Redlyn was already running on the original network, recreate that network
once. Plain `down` keeps named volumes; never add `-v`:

```sh
docker compose config --quiet
docker compose down
docker compose run --rm --no-deps proxy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker compose up -d --build --wait
docker compose logs --tail=50 proxy redlyn
curl --fail --show-error https://redlyn.example.com/api/health
```

Port 8080 now has no host mapping. Do not add one or forward it on the router.
Direct access would skip TLS, the body limit and the proxy's header handling.
Keep Caddy's data volume so certificate state survives recreation.

## Two proxies

When a second proxy is added, both trust layers need attention. The outer proxy
must discard client-supplied forwarding headers. The inner Caddy must trust only
the outer proxy, and Redlyn must trust both addresses in the forwarded chain.

For an example outer proxy at `172.30.90.3` and inner Caddy at `172.30.90.2`,
the inner Caddyfile is:

```caddyfile
{
    servers {
        trusted_proxies static 172.30.90.3/32
        trusted_proxies_strict
    }
}

http://:8081 {
    request_body {
        max_size 40MB
    }
    reverse_proxy redlyn:8080
}
```

The outer proxy terminates HTTPS and forwards to the inner Caddy's private
port 8081. Do not publish that listener. Set:

```dotenv
FORWARDED_ALLOW_IPS=172.30.90.2,172.30.90.3
```

These are example hop addresses, not universal defaults. Across machines, use
the outer proxy's actual private or VPN address and restrict the inner listener
to that source. A VPN transports the connection; it does not itself add an HTTP
proxy hop. Trust the proxy address, not every VPN member.

If Redlyn trusts only the inner hop, it may treat every visitor as the outer
proxy. One visitor's login attempts can then exhaust the shared rate limit.
After any change, send requests from two different networks and check that the
Redlyn access log shows different client addresses. See
[proxy troubleshooting](troubleshooting.md#rate-limit-lockouts).
