# HTTPS with nginx

This recipe puts nginx directly on the public edge. It assumes you already
obtain and renew a trusted certificate for `redlyn.example.com`, for example
with your certificate manager's DNS challenge. Use [Caddy](caddy.md) if you
want certificate management included in the example.

Complete the [quickstart](quickstart.md) through the local health check. In
the repository folder, create `certs/`. Place the certificate chain at
`certs/fullchain.pem` and the private key at `certs/privkey.pem`. Restrict access
to the private key. The certificate must cover your domain and include the
intermediate chain.

## Configure

Create `nginx.conf`:

```nginx
events {}
http {
    server {
        listen 80;
        server_name redlyn.example.com;
        return 301 https://redlyn.example.com$request_uri;
    }
    server {
        listen 443 ssl;
        server_name redlyn.example.com;
        ssl_certificate /etc/nginx/certs/fullchain.pem;
        ssl_certificate_key /etc/nginx/certs/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        client_max_body_size 40m;
        location / {
            proxy_pass http://redlyn:8080;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Connection "";
            proxy_buffering off;
            proxy_read_timeout 600s;
        }
    }
}
```

`X-Forwarded-For` is replaced with the connecting client's address. Do not
preserve arbitrary incoming headers on a public edge. nginx's access log keeps
each request's address: the current app sends a VIN in the request body, but an
older one asked `GET /api/garage/vin/<VIN>`, so turn the access log off
(`access_log off;`) or keep it as private as the database if older phones use
this server. The long read timeout
allows manual questions and connector responses time to finish.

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
      - "80:80"
      - "443:443"
    volumes:
      - ./nginx.conf:/etc/nginx/nginx.conf:ro
      - ./certs:/etc/nginx/certs:ro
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

Use an unused subnet. This file replaces any other HTTPS override; do not run
two guides' proxies on the same ports. Set `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
FORWARDED_ALLOW_IPS=172.30.90.2
```

Recreate the original network once, without deleting volumes:

```sh
docker compose config --quiet
docker compose down
docker compose up -d --build --wait redlyn
docker compose run --rm --no-deps proxy nginx -t
docker compose up -d proxy
curl --fail --show-error https://redlyn.example.com/api/health
```

Never expose port 8080 directly. It is HTTP and bypasses the proxy's TLS,
request limit and forwarding-header handling. Only nginx is trusted here.
Do not set `FORWARDED_ALLOW_IPS=*`.

Renew the certificate before expiry, then check and reload nginx:

```sh
docker compose exec proxy nginx -t
docker compose exec proxy nginx -s reload
```

nginx resolves the `redlyn` service name when it loads this configuration.
Reload it after recreating Redlyn so a changed container address is picked up.
Test renewal as well as initial issuance. Keep HTTP-to-HTTPS redirects separate
from any HTTP certificate challenge route your certificate manager requires.

This configuration is for one public proxy. If another proxy or CDN is added,
configure its trust boundary explicitly. See [the two-proxy notes](caddy.md#two-proxies)
or use the [Cloudflare Tunnel configuration](cloudflare-tunnel.md).
