# Configuration (model endpoints · accounts · data storage)

Three unrelated settings that all live on the Settings page or in `data/config.json`, collected here for convenience: model endpoint URLs, accounts and password reset, and the data storage backend. Deployment and access (ports, reverse proxy, certificates) are covered in [deployment.md](deployment.md).

> 中文版：[配置与运维.md](配置与运维.md)

---

## 1. Model endpoint URLs (local / LAN / public)

On the **Settings** page pick a provider (built-in presets for Zhipu, DeepSeek, Qwen, Kimi, MiniMax, OpenAI, Ollama and vLLM, or any custom OpenAI-compatible endpoint), fill in the `api_key` and click "Test Connectivity".

Two hard rules:

- The URL stops at `/v1` — do not append `/chat/completions`, the app adds it itself.
- Include the scheme (`http://` or `https://`); it is rejected otherwise.

### Local

The model runs on the same machine, so use loopback:

| Service | URL |
|---|---|
| Ollama | `http://127.0.0.1:11434/v1` |
| vLLM | `http://127.0.0.1:8000/v1` |
| LM Studio | `http://127.0.0.1:1234/v1` |
| Xinference | `http://127.0.0.1:9997/v1` |

Local servers usually don't authenticate, so `api_key` can stay empty.

### LAN

The model runs on another machine on the same network; use its LAN IP, e.g. `http://192.168.1.20:11434/v1`.

The model server must listen on `0.0.0.0` rather than `127.0.0.1`:

- Ollama: `export OLLAMA_HOST=0.0.0.0` before starting
- vLLM: add `--host 0.0.0.0`

Allow the port in the firewall / security group on both machines.

### Public

Use a domain or public IP, preferably behind HTTPS and a reverse proxy with at least one layer of authentication. Never put the key in the URL (it ends up in logs and browser history). On a cloud host, open the port in the security group.

### If the connection test fails

1. Timeout: the server isn't running, the host/port is wrong, or the firewall blocks it.
2. `401` / `Unauthorized`: wrong or empty `api_key` (hosted services require one).
3. `404`: the URL has an extra path such as `/chat/completions`, or the model name doesn't exist on that server.
4. Reaching a local server by IP/domain: confirm it listens on `0.0.0.0`, not only `127.0.0.1`.

---

## 2. Accounts & password reset

### Sign-up and sign-in

The login page has Login / Register tabs: visitors can sign up with username, email and password. For public deployments, disable self-registration (`{"auth": {"allow_registration": false}}`) and create accounts as an admin.

The initial `admin` password is generated on first start — view it with `./rekit admin-password` and change it immediately after signing in.

### Forgot password

The "Forgot password?" link on the login page sends a reset link to the registered address:

- valid for 30 minutes, usable once;
- resetting immediately invalidates the old password and API token;
- only a SHA-256 digest of the token is stored server-side;
- the reset page returns the same message for any address, so it can't be used to enumerate accounts.

### Mail service

Mail is **enabled by default**, sending from the configured system mailbox (currently a 163 mailbox, `smtp.163.com:465` with SSL/TLS). Admins can change host / port / user / password / from in "Settings → Mail Service", with STARTTLS 587 or SSL/TLS 465, plus a "Send test email" button.

- The SMTP password is encrypted at rest, shown masked, and blank means unchanged.
- Restart to apply.
- Turning mail off (`enabled=false`) hides the reset entry on the login page.

**For QQ / 163 and similar providers, the SMTP "password" must be an app authorization code — not your web login password** (enable SMTP under webmail "Settings → POP3/SMTP/IMAP" to get one). Using the login password yields `535 authentication failed`.

### Password and share-link details

- Passwords are hashed with **Argon2id** (falling back to werkzeug scrypt when `argon2-cffi` cannot be installed); old hashes are upgraded transparently on the next successful sign-in, so nobody has to change a password.
- Read-only share links use the same KDF: 10 wrong attempts lock the link for 10 minutes, and even the correct password is refused while locked; legacy hashes are upgraded after a successful check.

---

## 3. Data storage

### Default: local SQLite

All business data lives in `data/app.db` (WAL mode) with zero setup. If `storage` is absent or `backend` is `sqlite`, behaviour is exactly this.

### Switching to PostgreSQL / MySQL

If you already run PostgreSQL / MySQL, point the app at it in two ways:

- **Web UI (recommended)**: admins open "Settings → Data Storage", pick a backend, fill in the connection details and save. The password is never shown in plain text — leaving it blank keeps the current one.
- **Config file**: add a `storage` section to `data/config.json`.

```json
{
  "storage": {
    "backend": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database": "rekit",
    "user": "rekit",
    "password": "plain text is fine; encrypted at rest",
    "sslmode": "disable"
  }
}
```

- `backend`: `sqlite` (default) | `postgresql` | `mysql` (use port `3306` for MySQL).
- Create an empty database first (tables are created / migrated automatically) and install the matching driver:

  ```bash
  pip install -e ".[postgres]"   # PostgreSQL
  pip install -e ".[mysql]"      # MySQL
  ```

- The "Settings → Data Storage" card is admin-only (global config, affects every account); editing the file needs no admin but works the same way.

### Applying changes

Either way, **restart** the service to apply — saving keeps the running process on the old database, so it never drops mid-session. The schema matches the SQLite version; SQL is translated by an adapter layer, so no feature changes are needed.

Restart with `./rekit server restart`, verify with `./rekit server status`.

### What lives where

- In the database: business data — experiments, runs, metrics, messages, ...
- Under `data/`: avatars, generated code, secrets, config, certificates, and **local-run outputs** (`data/local-runs/u<uid>/`).

So back up `data/` even after moving to an external database. Before switching, run `./rekit backup` to snapshot the current database and keys.

---

## 4. Where runs execute: this machine vs SSH hosts

Every experiment has an execution target; both paths share the same deploy / log / metric pipeline.

### Local (no server needed)

- Each user gets an auto-created host row with `kind=local` (idempotent, visible on the Servers page, not deletable).
- Jobs run on **the machine hosting this service** — not on the computer where your browser runs. CPU, RAM and disk come from that host.
- Outputs are isolated per user: `data/local-runs/u<uid>/<experiment>/<run>/`.
- No SSH required; the web terminal shows a fallback notice for local hosts (connect an SSH host for an interactive shell).
- GPU price defaults to `0`, so the cost estimate only reports hours; set a price on the Servers page to see money.

### SSH host

- Add a host on the Servers page (address / port / auth / interpreter / workdir), then click "Test connection". See [deployment.md](deployment.md).
- Each run records the git commit, `pip freeze` and `nvidia-smi` for reproducibility and artifact traceability.

### Choosing and switching

| Situation | What to do |
|---|---|
| First try / CPU-only work | Pick "this machine" when creating the experiment |
| Real GPU training | Pick an SSH host at creation; existing experiments can switch for one run via the badge at the top of the page |
| Parameter grid on one experiment | The grid batch follows the experiment's target; no host picker for local experiments |
| Change the default target | Switch via the badge and save, or recreate; stored as `experiments.exec_target` / `default_host_id` (migration v16; existing rows keep their SSH host) |
