# Deployment & Access (local / LAN / public)

Out of the box the app listens on loopback only, which is all you need on your own machine. To reach it from another device, change one setting in `data/config.json` as described below.

> 中文版：[部署与访问.md](部署与访问.md)

## Defaults

- Binds to `server.host = 127.0.0.1` only
- Port `7788`
- HTTPS with a self-signed certificate (SAN: `localhost`, `127.0.0.1`)

Changes to `data/config.json` require `./rekit server restart`; verify with `./rekit server status`.

## Same machine

Open `https://127.0.0.1:7788` and accept the certificate warning ("Advanced" → "Proceed").

The web terminal uses WSS, so do not switch the scheme to plain HTTP: sessions and terminal traffic would be readable on the same network, and the session cookie loses its `Secure` flag.

> **Note on local execution**: choosing "this machine" as the execution target runs jobs under the OS account hosting the service, with access to `data/`; outputs land in `data/local-runs/u<uid>/`. If you expose this instance to other people or devices, only share it with people you trust — local execution is equivalent to letting them run code on that host. When disk fills up, clean finished run directories under `data/local-runs/` first.

## LAN (other computers / phones on the same network)

1. Add this to `data/config.json`:

```json
{ "server": { "host": "0.0.0.0" } }
```

2. `./rekit server restart`
3. Open `https://<lan-ip>:7788` from the other device. Find the IP with `ipconfig getifaddr en0` (macOS) or `ip addr` / `hostname -I` (Linux).
4. Allow the port: macOS "System Settings → Network → Firewall" for Python; Linux `sudo ufw allow 7788/tcp`; on a cloud host, open it in the security group.
5. The certificate only covers `localhost` / `127.0.0.1`, so a warning is still expected when using the IP — accept it. To remove the warning, set `server.scheme` to `http` and `force_https` to `false`, but that puts sessions and the terminal in cleartext; don't do it on an untrusted network.

## Public (reaching your own server from the internet)

Use a **reverse proxy with a real certificate** and keep the app bound to `127.0.0.1`; nginx or Caddy terminates 443.

### nginx

```nginx
server {
  listen 443 ssl http2;
  server_name rekit.example.com;
  ssl_certificate     /etc/letsencrypt/live/rekit.example.com/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/rekit.example.com/privkey.pem;

  location / {
    proxy_pass http://127.0.0.1:7788;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Real-IP $remote_addr;
  }
  # The web terminal is a WebSocket; it needs its own Upgrade forwarding
  location /ws/ {
    proxy_pass http://127.0.0.1:7788;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
  }
}
```

Also enable proxy trust in `data/config.json`, otherwise the app treats HTTPS requests as plain HTTP and issues another 308 redirect — the browser reports a redirect loop:

```json
{ "security": { "trust_proxy": true } }
```

### Caddy

Caddy is less work (certificates are automatic; enabling `trust_proxy` is still required):

```
rekit.example.com {
  reverse_proxy 127.0.0.1:7788
}
```

### What not to do

Exposing port `7788` directly: you need security-group rules, port forwarding and DNS records, the self-signed certificate warns forever, and you get no rate limiting or WAF. Use the reverse proxy above unless it is a temporary demo for one or two people.

## Before going public

- Confirm the admin password with `./rekit admin-password`, or change it right after signing in
- Disable self-registration: `{"auth": {"allow_registration": false}}` — otherwise anyone on the internet can create a member account
- Expose only 443 (plus 80 if you need the redirect); never expose 7788 as well
- The web terminal is powerful — make sure only trusted members can log in
- Back up `data/` regularly (`app.db`, `config.json`, certificates and keys): `./rekit backup` packs it with a sha256 manifest, and a daily automatic backup runs at midnight

## Acceptance checks

| Check | Expected |
|---|---|
| `https://domain` over mobile data | Login page loads, no certificate error |
| `http://domain` | Redirects to HTTPS once, no loop |
| Web terminal to an SSH host | Connects; `vim` / `htop` render correctly |
| Home page "recent activity" | Has data, so the database is writable |
| `./rekit server status` | Process alive, port as configured |

## Troubleshooting

**"Your connection is not private"**
The self-signed certificate only covers `localhost` / `127.0.0.1`; browsing by IP or domain will always warn. Accept it, or use the public reverse-proxy setup with Let's Encrypt.

**"Too many redirects" (308 loop)**
The proxy isn't forwarding `X-Forwarded-Proto`, or `security.trust_proxy` isn't enabled. With either missing, the app assumes plain HTTP and redirects to HTTPS again.

**Web terminal won't connect / spins forever**
Check that `/ws/` forwards `Upgrade` and `Connection: upgrade`. With only `location /` the pages load but the terminal handshake fails.

**LAN devices can't connect**
In order: is `server.host` set to `0.0.0.0`; was the service restarted; is 7788 allowed in the firewall / security group; are you using the machine's LAN IP rather than `127.0.0.1`?

**Config changes have no effect**
Settings are read at startup — run `./rekit server restart` after editing.
