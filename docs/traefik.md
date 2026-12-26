# HTTPS with Traefik

This example runs Traefik v3 beside Redlyn. It uses the file provider, so it does
not need the Docker socket. Traefik obtains and renews the certificate through
an HTTP challenge. Point `redlyn.example.com` at the host and allow inbound TCP
80 and 443. Start with the [quickstart](quickstart.md).

## Configure

In the repository folder, create `traefik.yml`:

```yaml
entryPoints:
  web:
    address: ":80"
    http:
      redirections:
        entryPoint:
          to: websecure
          scheme: https
  websecure:
    address: ":443"
providers:
  file:
    filename: /etc/traefik/dynamic.yml
certificatesResolvers:
  public:
    acme:
      email: owner@example.com
      storage: /acme/acme.json
      httpChallenge:
        entryPoint: web
```

Create `traefik-dynamic.yml`:

```yaml
http:
  routers:
    redlyn:
      rule: "Host(`redlyn.example.com`)"
      entryPoints: [websecure]
      service: redlyn
      middlewares: [body-limit]
      tls:
        certResolver: public
  services:
    redlyn:
      loadBalancer:
        servers:
          - url: http://redlyn:8080
  middlewares:
    body-limit:
      buffering:
        maxRequestBodyBytes: 41943040
        memRequestBodyBytes: 1048576
```

The proxy caps bodies at 40 MiB. Redlyn still applies its smaller route limits.
Do not enable `forwardedHeaders.insecure`. With no extra trusted forwarding
sources, Traefik handles this as a direct public-edge connection.

Create `docker-compose.override.yml`:

```yaml
services:
  redlyn:
    ports: !reset []
    networks:
      default:
        ipv4_address: 172.30.90.4
  proxy:
    image: traefik:v3
    restart: unless-stopped
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./traefik.yml:/etc/traefik/traefik.yml:ro
      - ./traefik-dynamic.yml:/etc/traefik/dynamic.yml:ro
      - traefik-acme:/acme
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
  traefik-acme:
```

Check that the sample subnet is unused. Set `.env`:

```dotenv
PUBLIC_URL=https://redlyn.example.com
FORWARDED_ALLOW_IPS=172.30.90.2
```

Recreate the original network once. Keep all volumes:

```sh
docker compose config --quiet
docker compose down
docker compose up -d --build --wait
docker compose logs --tail=80 proxy redlyn
curl --fail --show-error https://redlyn.example.com/api/health
```

Keep the ACME volume; it contains certificate private keys. The example does
not enable a dashboard. Port 8080 is private to Docker. Never publish it: direct
HTTP access skips TLS and the proxy controls. Never trust `*` in Redlyn.

For an existing Traefik deployment, attach only the needed services to a private
shared Docker network. Give Traefik a fixed address and trust that exact address
in Redlyn. The service URL must still point to Redlyn's container port 8080.
An additional outer proxy requires trusted forwarding sources in Traefik and
all retained proxy hops in Redlyn; see [two proxies](caddy.md#two-proxies).
