# Private HTTPS with Tailscale

This path keeps Redlyn inside your tailnet. Install Tailscale on the Docker host
and each iPhone. Sign them into the same tailnet, or grant the intended users
access. Allow those users to reach the server on TCP 443 in your tailnet policy.
Keep Tailscale connected on the phone when Redlyn syncs.

Enable MagicDNS and HTTPS certificates in the Tailscale administration settings.
Serve uses a certificate for the host's Tailscale DNS name. Use the exact HTTPS
URL it prints; an arbitrary `example.com` alias will not match that certificate.
Public certificate logs can disclose the certificate's hostname.

## Add a local body-limiting proxy

The path is phone → Tailscale Serve on the host → local nginx → Redlyn. nginx
adds a request-body limit and gives Redlyn a stable proxy address. There is no
need to trust the whole tailnet as a proxy network.

Start with the [quickstart](quickstart.md). In the repository folder, create `tailscale-nginx.conf`:

```nginx
events {}
http {
    server {
        listen 8081;
        client_max_body_size 40m;
        if ($http_x_forwarded_for = "") { return 400; }
        location / {
            proxy_pass http://redlyn:8080;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $http_x_forwarded_for;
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
    ports:
      - "127.0.0.1:8081:8081"
    volumes:
      - ./tailscale-nginx.conf:/etc/nginx/nginx.conf:ro
    networks:
      default:
        ipv4_address: 172.30.90.2

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.90.0/24
          gateway: 172.30.90.1
```

Choose an unused subnet. Set this exact trust entry in `.env`:

```dotenv
FORWARDED_ALLOW_IPS=172.30.90.2
```

Serve sets `X-Forwarded-For` to the connecting tailnet client's address. nginx
passes that value through without appending a host gateway. Redlyn trusts nginx
and sees the client. The host's local processes and containers on this dedicated
network are part of the trust boundary. Do not expose nginx's HTTP listener to
the LAN or attach unrelated containers.

Start the containers after recreating the original network once:

```sh
docker compose config --quiet
docker compose down
docker compose up -d --build --wait redlyn
docker compose run --rm --no-deps proxy nginx -t
docker compose up -d proxy
```

On the host, run:

```sh
sudo tailscale serve --bg http://127.0.0.1:8081
tailscale serve status
```

Follow any prompt to enable HTTPS. `--bg` saves the Serve configuration so it
resumes when Tailscale restarts. On macOS, the installed Tailscale distribution
must provide the `tailscale` command and support Serve.

Copy Serve's HTTPS URL into `PUBLIC_URL` in `.env`, without a trailing path.
Recreate Redlyn and reload nginx:

```sh
docker compose up -d --force-recreate redlyn
docker compose exec proxy nginx -s reload
```

Open that URL with `/api/health` appended in Safari on the connected iPhone.
Then use the base URL in Redlyn's **Self-hosted** screen. No public router port
forward is needed. Use Serve, not Funnel, for this private route.

Never expose Redlyn's HTTP port 8080 directly, even to tailnet clients. That
would bypass the TLS and proxy boundary. Never use `FORWARDED_ALLOW_IPS=*`.

If access stops, check the phone's VPN connection, the host's sleep state,
tailnet grants, device key expiry and `tailscale serve status`. A cloud-hosted
connector cannot normally reach this private address. Email confirmation links
also need a browser with tailnet access. The Redlyn iPhone app can use it normally.
