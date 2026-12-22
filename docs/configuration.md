# Configuration (model endpoints · accounts · data storage)

Several unrelated settings that all live on the Settings page or in `data/config.json`, collected here for convenience: model endpoint URLs, accounts and password reset, data storage, execution targets, notifications, compute/energy, cloud-doc export and scheduled reminders. Deployment and access (ports, reverse proxy, certificates) are covered in [deployment.md](deployment.md).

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

- Add a host on the Servers page (address / port / auth / interpreter / workdir): the ▾ button next to the workdir tests the connection with the username / password or key currently in the form and lists remote directories; pick a directory or "choose current directory" to fill it in, or type the path manually. Click "Test connection" on the card afterwards to confirm the environment. See [deployment.md](deployment.md).
- Each run records the git commit, `pip freeze` and `nvidia-smi` for reproducibility and artifact traceability.

### Choosing and switching

| Situation | What to do |
|---|---|
| First try / CPU-only work | Pick "this machine" when creating the experiment |
| Real GPU training | Pick an SSH host at creation; existing experiments can switch for one run via the badge at the top of the page |
| Parameter grid on one experiment | The grid batch follows the experiment's target; no host picker for local experiments |
| Change the default target | Switch via the badge and save, or recreate; stored as `experiments.exec_target` / `default_host_id` (migration v16; existing rows keep their SSH host) |

---

## 5. Compute & energy (electricity emission factor)

Settings entry: **Settings → Compute & energy**. There is one field: **electricity emission factor (kgCO₂e/kWh)**.

- Leave it empty to show GPU energy (kWh) only, without converting to carbon; `0` is treated as unset. Valid range is 0–1000; invalid values are rejected.
- Stored per account in `data/users/<uid>/config.json` under `energy.emission_factor`, falling back to the global default in `data/config.json` (default `null`).
- Only when an emission factor is set do experiment reports, the print page and the project stage report include carbon (kgCO₂e) in the "Compute & energy" section. The factor's source and value are the user's responsibility; no regional grid factor is built in.
- Energy only covers GPU power samples of runs created by this app: adjacent power samples are integrated with the trapezoidal rule; when raw samples are compacted into `gpu_samples_daily` after 7 days, `energy_wh` is preserved. Missing samples show "—", never fabricated data, and CPU / storage / network / cooling are excluded.
- A GPU driver that does not expose `power.draw` / `power.limit` falls back to the original util / memory query automatically; if power is estimated from util × power_limit it is explicitly labelled "estimated".

---

## 6. Notifications & literature radar

Settings entry: **Settings → Notification alerts**. Global Webhook and per-user subscriptions are separate:

- **Global Webhook**: enabled flag, URL (compatible with WeCom / DingTalk bots), event list (comma-separated; default `finished,failed,criteria_failed,regression`) and quiet hours (e.g. `22:00-08:00`). Configuration is per account; a failed send never affects the experiment.
- **Literature radar new papers**: by default only an in-app notification is sent (bell), and papers are never auto-saved. To also send a Webhook, enable it and add `litwatch` to the event list; email requires opting in explicitly in the personal settings. Radar subscriptions are created / closed in the "Literature" tab of a project (at most 10 per project, at most 10 items pushed per run).
- **Personal subscriptions (run events)**: choose finished / failed / guard-triggered or auto-remediated runs, optionally with email, plus an optional personal Webhook (empty falls back to the global URL). A given run is notified once.
- **Mail channel**: SMTP is configured in "Settings → Mail" (see section 2 above); when mail is disabled, reminders and subscriptions do not send email.
- **Run guardrails**: not configured here. They live on each experiment as run limits (`guard_json.limits`: `max_runtime_sec` / `max_cost` / `max_deadline`), set in the experiment page's "Cost & usage · Reproduction" guard section, off by default. See the J6 section of the [User guide](使用指南.html).

---

## 7. Cloud-doc export (Feishu / Tencent Docs / WeCom / DingTalk)

Settings entry: **Settings → Cloud docs export**. Each platform is independent; configure one to enable it. Credentials are encrypted per account under `cloud_docs` in `data/users/<uid>/config.json`, shown only as a mask, and saving with a masked value keeps the original secret.

| Platform | Required fields | Platform-side setup |
|---|---|---|
| Feishu | App ID, App Secret, target folder token | Create a custom app; grant `drive:drive` (or `docs:document.media:upload`); create a version and get admin approval. The folder token is the `fld...` id in the folder URL |
| Tencent Docs | Client ID, Access Token, Open ID, folder ID (optional) | Create an app and obtain OAuth tokens; tokens expire after 30 days |
| WeCom | Corp ID, app Secret | Create a self-built app with document permission; doc type 3=document, 4=spreadsheet |
| DingTalk | AppKey, AppSecret, knowledge-base ID, operator userId | Create an internal app with knowledge-base / document permission |

Notes:

- Saving only checks that fields are filled; "Test credentials" calls each platform's auth API for real. Tencent Docs tokens are issued by Tencent, so the test only checks fields.
- Feishu errors such as `91204` (no folder permission) or `99991672` (missing app permission) usually mean the app needs permission AND a newly published version; the UI translates them into actionable Chinese guidance.
- The folder must be visible to the app; add the app as a group bot and share the folder with that group as editable, then copy the `fld...` token. See [配置与运维.md](配置与运维.md) for the full step-by-step Chinese guide.
- Reports over 60,000 characters are truncated in cloud docs with a note; export Markdown from the experiment page for the full text.
- To override a platform API base, set `cloud_docs.<provider>.api_base` in `data/config.json`; normally not needed.

---

## 8. Scheduled email reminders

Settings entry: **Settings → Scheduled email reminders**. Up to 10 reminders per account:

| Field | Meaning |
|---|---|
| Frequency | Daily / weekly (pick weekday) / once (pick date) |
| Time | Server local time, `HH:MM` |
| Scope | All projects or specific projects |
| Recipient | Empty = the account email |
| Content | Running / finished in last 24h / failed in last 24h, multi-select |

Behaviour:

- A background thread polls every 30 seconds (`reminders.poll_seconds`); a due reminder is still sent up to 3 hours late, then skipped so a restart never floods old reminders.
- One trigger sends one email; after a successful send `last_sent_at` is recorded; a "once" reminder disables itself.
- The email includes elapsed time of running experiments, recently finished / failed times and direct links to each experiment.
- Depends on SMTP in **Settings → Mail**; when mail is disabled, reminders are not sent and the page shows a notice.
- "Send test now" sends to the recipient in the current form; scheduled delivery still uses the saved settings.
- Reminders live in `users.profile_json.reminders`; no new table, and accounts are isolated.
