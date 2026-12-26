# HTTPS with Cloudflare Tunnel

A tunnel works without inbound router ports, including behind carrier-grade
NAT. The phone connects to public HTTPS at Cloudflare. Cloudflare forwards
through `cloudflared` to a private nginx container, then Redlyn.

Cloudflare terminates TLS and can see requests, including location data. Choose
[Tailscale](tailscale.md) if you want a private route instead. Redlyn still
requires its own account and password on either route.

## Create the tunnel

1. Add your domain to Cloudflare and create a remotely managed Cloudflare Tunnel.
2. Add a published application route for `redlyn.example.com`. Set the origin
   service to **HTTP** and `proxy:8081`.
3. Copy the tunnel token into a new `tunnel.env` file as
   `TUNNEL_TOKEN=your-token`. Keep this file private. Do not put the token in
   shell history, the repository or screenshots.
4. Require HTTPS for this hostname at Cloudflare. Bypass caching for the entire
   hostname. Keep visitor IP headers enabled and Pseudo IPv4 header overwriting
   disabled. This recipe assumes no Worker rewrites in front of the tunnel.

The native app cannot complete an extra Cloudflare Access browser sign-in or
interactive challenge. Do not put either in front of this API. Use Tailscale
if that public-access tradeoff is unsuitable.

## Configure the containers

Start with the [quickstart](quickstart.md). In the repository folder, create `tunnel-nginx.conf`:

```nginx
events {}
http {
    server {
        listen 8081;
        allow 172.30.90.3;
        deny all;
        client_max_body_size 40m;
        if ($http_cf_connecting_ip = "") { return 400; }
        location / {
            proxy_pass http://redlyn:8080;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $http_cf_connecting_ip;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Connection "";
            proxy_buffering off;
            proxy_read_timeout 600s;
        }
    }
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
    image: nginx:stable
    restart: unless-stopped
    volumes:
      - ./tunnel-nginx.conf:/etc/nginx/nginx.conf:ro
    networks:
      default:
        ipv4_address: 172.30.90.2
  tunnel:
    image: cloudflare/cloudflared:latest
    restart: unless-stopped
    command: [tunnel, --no-autoupdate, run]
    env_file: tunnel.env
    networks:
      default:
        ipv4_address: 172.30.90.3

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.90.0/24
          gateway: 172.30.90.1
```

Use an unused subnet. Set `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
FORWARDED_ALLOW_IPS=172.30.90.2
```

This exact setting works because nginx replaces the entire forwarded chain with
Cloudflare's single `CF-Connecting-IP` value. nginx accepts connections only
from the tunnel container. Redlyn trusts only nginx. Redlyn does not interpret
`CF-Connecting-IP` itself. Do not copy this header rewrite onto a public nginx
listener, where callers could forge that header.

No Cloudflare public IP ranges belong in Redlyn's trust list for this topology.
If you preserve a multi-hop `X-Forwarded-For` chain instead, every actual proxy
hop needs explicit trust; see [two proxies](caddy.md#two-proxies).

Recreate the original Docker network once, keeping the data volume:

```sh
chmod 600 .env tunnel.env
docker compose config --quiet
docker compose down
docker compose up -d --build --wait redlyn
docker compose run --rm --no-deps proxy nginx -t
docker compose up -d proxy tunnel
docker compose logs --tail=50 tunnel proxy redlyn
curl --fail --show-error https://redlyn.example.com/api/health
```

No container in this recipe publishes a host port. Never publish 8080 or forward
it on your router. It would bypass the tunnel, TLS and header validation.
Never set `FORWARDED_ALLOW_IPS=*`.

Confirm that the tunnel is healthy in Cloudflare and test from the phone on
cellular data. Reload nginx after recreating Redlyn:

```sh
docker compose exec proxy nginx -s reload
```

Cloudflare can impose upload and request-duration limits of its own. A proxy
timeout during a long AI question may come from the edge even when Redlyn is
still working. Inspect both logs. Record image digests after choosing versions;
`latest` changes over time. Back up configuration separately from the data and
rotate the tunnel token if it leaks.
