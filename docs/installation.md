# Installation

## Requirements

- Docker and Docker Compose
- An OIDC provider (PocketID, Authentik, Keycloak, etc.)

## Quick start

### Option A - pre-built image

```bash
curl -O https://raw.githubusercontent.com/notarobot63/excerpta/main/docker-compose.prod.yml
curl -O https://raw.githubusercontent.com/notarobot63/excerpta/main/.env.example
cp .env.example .env
# Edit .env
docker compose -f docker-compose.prod.yml up -d
```

### Option B - build locally

```bash
git clone https://github.com/notarobot63/excerpta.git
cd excerpta
cp .env.example .env
# Edit .env
GIT_COMMIT=$(git describe --tags --always | sed 's/^v//') docker compose up --build -d
```

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `SECRET_KEY` | Yes | Session secret key - `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `BASE_URL` | Yes | Full public URL (e.g. `https://links.example.com`) |
| `OIDC_CLIENT_ID` | Yes | OIDC application client ID |
| `OIDC_CLIENT_SECRET` | Yes | OIDC application client secret |
| `OIDC_ISSUER` | Yes | OIDC issuer URL (e.g. `https://auth.example.com`) |
| `FRESHRSS_SYNC_INTERVAL` | No | FreshRSS sync interval in minutes (default: 30; 0 disables the automatic sync) |

## Administrator

Without `ADMIN_EMAIL`, the **first account to sign in** becomes administrator: sign in before opening the instance to others. With `ADMIN_EMAIL`, only the account whose provider-verified email matches does. Admin rights removed in the admin panel do not come back at the next sign-in. A **deleted** account, however, becomes administrator again if it signs in with that email: change `ADMIN_EMAIL` in that case.

## Reverse proxy

The compose files publish port `8070` on `127.0.0.1` only. If the reverse proxy runs on another machine, add `BIND_ADDRESS=0.0.0.0` to `.env` and restrict access to the port with your firewall: that connection is plain HTTP.

Excerpta itself refuses requests over 2 MB (11 MB for the import). Caddy example:

```
links.example.com {
    reverse_proxy localhost:8070
}
```

Nginx example:

```nginx
server {
    listen 443 ssl;
    server_name links.example.com;

    location / {
        proxy_pass http://localhost:8070;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

> The `X-Forwarded-For` header is required for rate limiting to work correctly per client IP.

Which hops are trusted is set by `FORWARDED_ALLOW_IPS`, read by uvicorn. The
image default trusts loopback and private networks
(`127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7`), which covers
a proxy on the same host or in the same Docker network. If your proxy reaches the
container from another address (a Tailscale `100.64.0.0/10` address, for
instance), add it: otherwise every visitor shares the proxy's address and its
rate limits. Never set `*`: uvicorn then trusts the first `X-Forwarded-For`
entry, which the client writes, and rate limiting can be bypassed.

## Updating

```bash
# Pre-built image
docker compose -f docker-compose.prod.yml pull && \
  docker compose -f docker-compose.prod.yml up -d

# Local build
git pull && GIT_COMMIT=$(git describe --tags --always | sed 's/^v//') docker compose up --build -d
```

### Migrating to the unprivileged image (one-off)

The image no longer runs as `root` but under UID `10001`. The volume of an
instance created before this change still belongs to `root`: without taking
ownership, the application starts and then exits on
`attempt to write a readonly database`. With the container stopped:

```bash
docker stop excerpta
docker run --rm --volumes-from excerpta alpine chown -R 10001:0 /app/data
docker compose -f docker-compose.prod.yml up -d
```

A fresh instance gets the right ownership from the start, nothing to do.

## Persistent data

Data (SQLite database) lives in a Docker volume, mounted on `/app/data` in the `excerpta` container. To back it up to the current directory:

```bash
docker stop excerpta
docker run --rm --volumes-from excerpta \
  -v "$(pwd)":/backup \
  alpine tar czf /backup/excerpta-backup.tar.gz -C /app data
docker start excerpta
```

Check that the archive does contain `data/excerpta.db`: `tar tzf excerpta-backup.tar.gz`

> Earlier versions of this page used `-v excerpta_data:/data`. Docker Compose prefixes the volume with the project name (`excerpta_excerpta_data`, for instance), so that command silently produced an empty archive. If you relied on it, make a new backup.
