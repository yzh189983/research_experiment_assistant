> **Language / 语言**：[中文](README.md) ｜ English

# Research Experiment Assistant

A local tool that turns "a research idea" into "a completed experiment report": write down an idea, and it generates the plan and code, deploys the run over SSH, watches logs and metrics throughout, then summarizes and verifies the results when the run finishes.

```
Idea → Experiment Plan → Executable Code → SSH Deployment → Live Monitoring → Automatic Summary
```

## Quick Start

```bash
# 1. Install dependencies
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 2. Start the service
.venv/bin/python app.py
# or
./rekit server start
```

Open `https://127.0.0.1:7788` (self-signed certificate — click "Advanced" → "Proceed" in your browser). An `admin` account is created on first start; view its initial password with `./rekit admin-password`. You can also register on the login page.

Recommended setup order:

1. On the **Settings** page, pick a provider (built-in presets for Zhipu, DeepSeek, Qwen, Kimi, MiniMax, OpenAI, Ollama and vLLM, or any custom OpenAI-compatible endpoint), fill in the `api_key` and click "Test Connectivity". Local/LAN services that don't authenticate can leave the key empty; the URL stops at `/v1`.
2. On the **Servers** page, add an SSH host and click "Test Connection".
3. Go back to the homepage, write your idea, and create an experiment.

It also runs without an LLM configured — placeholder plans and code are generated so you can verify the pipeline. Everything can be done from the terminal instead: `./rekit auto -i @idea.md`.

## Deployment & Access (local / LAN / public)

By default the app listens only on `server.host = 127.0.0.1`, port `7788`, over HTTPS with a self-signed certificate (SAN: `localhost`, `127.0.0.1`). Changes to `data/config.json` require `./rekit server restart`.

**Same machine** — open `https://127.0.0.1:7788` and accept the certificate warning. The web terminal uses WSS, so plain HTTP is not recommended.

**LAN** — add `{"server": {"host": "0.0.0.0"}}` to `data/config.json`, restart, then open `https://<lan-ip>:7788` from other devices. Allow the port in the macOS firewall / `ufw` / cloud security group. The certificate only covers localhost, so a warning is expected; switching to `scheme: http` + `force_https: false` removes it but puts sessions and the terminal in cleartext.

**Public** — keep the app bound to `127.0.0.1` and put nginx or Caddy in front. Forward `Host` and `X-Forwarded-Proto`, forward `Upgrade` / `Connection` for `/ws/` (the terminal), and set `{"security": {"trust_proxy": true}}` — without it the forced-HTTPS redirect loops with 308.

Before exposing it: change the admin password, set `{"auth": {"allow_registration": false}}`, expose only port 443, and back up `data/`.

## Accounts & Password Reset

- The login page has Login / Register tabs: visitors can sign up with username, email and password (disable via `auth.allow_registration`).
- A "Forgot password?" link on the login page lets users request a reset link to their registered email, valid for 30 minutes and usable once. Resetting immediately invalidates the old password and API token.
- Mail is **enabled by default**, sending from the configured system mailbox (currently a 163 mailbox, `smtp.163.com:465` with SSL/TLS). Admins can change host/port/user/password/from in "Settings → Mail Service", with STARTTLS 587 or SSL/TLS 465, plus a "Send test email" button.
- The SMTP password is encrypted at rest, shown masked, and blank means unchanged; restart to apply. Turning mail off (`enabled=false`) hides the reset entry.
- **For QQ / 163 and similar providers, the SMTP "password" must be an app authorization code — not your web login password** (enable SMTP under webmail "Settings → POP3/SMTP/IMAP" to get one). Using the login password yields `535 authentication failed`.
- Tokens are stored only as SHA-256 digests, time-limited and single-use; the reset page returns the same message for any address to prevent account enumeration.
- Passwords are hashed with **Argon2id** (falling back to werkzeug scrypt when `argon2-cffi` cannot be installed); old hashes are upgraded transparently on the next successful sign-in, so nobody has to change a password.
- Share-link passwords use the same KDF: 10 wrong attempts lock the link for 10 minutes, and even the correct password is refused while locked; legacy hashes are upgraded after a successful check.

## Read-only API (for scripts / CLI)

- `GET /api/timeline?limit=80`: recent cross-experiment activity (audit + event stream, JSON; requires a session or API token). The home page "recent activity" card is server-rendered, so this endpoint is for CLI tools, external dashboards and scripts only — it carries no page interaction and needs no front-end maintenance.

## Data Storage

By default all data lives in a local SQLite file (`data/app.db`, WAL mode) — zero setup. If you already run PostgreSQL / MySQL, you can point the app at it in two ways:

- **Web UI (recommended)**: admins open "Settings → Data Storage", pick a backend, fill in the connection details and save. The password is never shown in plain text — leaving it blank keeps the current one.
- **Config file**: add a `storage` section to `data/config.json` (example below).

If it is absent or `backend` is `sqlite`, the original SQLite file is used exactly as before.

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
- Create an empty database first (tables are created/migrated automatically) and install the matching driver:

  ```bash
  pip install -e ".[postgres]"   # PostgreSQL
  pip install -e ".[mysql]"      # MySQL
  ```

- The "Settings → Data Storage" card is admin-only (global config, affects every account); editing the file needs no admin but works the same way.
- Either way, **restart** the service to apply — saving keeps the running process on the old database, so it never drops mid-session. The schema matches the SQLite version; SQL is translated by an adapter layer, so no feature changes are needed.
- Avatars, generated code and secrets still live under `data/`; only business data (experiments, runs, metrics, messages, ...) uses the configured database.

## Core Features

**Experiment pipeline**

- Drag `.md/.txt/.tex/.csv/.docx/.pdf` manuscripts straight into the idea input
- Plans break down into hypotheses, datasets, metrics, baselines, ablations, criteria and risks; code is generated automatically and editable on the page
- SFTP upload → venv setup → dependency install → `nohup` background run; every 3 seconds it reads new logs, checks the process, samples GPUs and parses metrics
- On completion it aggregates metrics, judges hypotheses one by one, writes a conclusion with a paper-ready paragraph, and traces every number back to metrics and logs

**Credibility and rigor**

- Git snapshot lineage: every run locks a commit, with diff / restore / fork support
- Result verification, pre-registered criteria locking, multi-run statistics with significance tests, automatic failure diagnosis
- Five-tier AI trust ratings with sentence-level evidence, AI self-review, regression evaluation cases, a whitelisted tool sandbox and full audit logs
- Seed / `pip freeze` / `nvidia-smi` environment freezing

**Experiment assets and governance**

- Dataset versions: project datasets bump versions automatically (v1 → v2) from a content fingerprint; each run locks the versions you tick, and the report records a "data and code snapshot" table — if a version or fingerprint drifts, the page flags "data updated"
- Repro bundle: any run exports a zip with the code snapshot, `pip freeze`, dataset versions, `SEED` and a runnable `launch.sh`
- Metric guards: rules for "no improvement in N steps / threshold crossed / NaN" stop a run early; on failure it reallocates to a bigger-memory GPU, retries in place or just notifies, with a 10-minute per-experiment cooldown
- Statistics and effect size: multi-group comparison with Holm / Bonferroni correction and Cohen's d, written into both the report and conclusion cards
- Conclusion library and lineage: project conclusion cards capture applicability, counterexamples and evidence runs, and are searchable; fork lineage marks downstream conclusions as "evidence expired"
- Project board and team templates: missing criteria / pending summary / failures to handle / pending approvals on one screen; save any experiment as a template and batch creation pre-fills plan, code and criteria
- Notifications and GPU reconciliation: subscribe by email + Webhook for finish / failure / guard trips; GPU bookings are reconciled against actual runs for utilization, no-shows and overruns
- Experiment calendar: plan your own week on a month view (date / project / experiment / estimated hours), click a blank day to add, record a one-line result when done, and see completion rate and overdue plans at month end
- Cost accounting: once a host has a GPU price, each run's spend is estimated from "duration × cards × price" and rolled up per experiment / project / member / month, compared against the project's monthly budget with over-budget flagged
- Repro verification: upload someone else's repro bundle zip and the app checks code snapshot, dependencies, dataset versions and the start command, grading it "reproducible / conditionally reproducible / not directly comparable" and offering a generated setup.sh
- Cross-project conclusion search: full-text search conclusion cards by keyword or tag across projects, and jump from a hit back to its evidence run
- Power analysis: estimates how many more runs are needed to see a difference given the current variance, so three seeds do not become a conclusion
- Dataset version diff: compares row counts, added/removed fields, missing-rate shifts, class distribution (total variation distance) and content fingerprints, flagging "conditions changed" with warnings when the shift is large
- Failure knowledge base: groups errors by signature with occurrence count, fix success rate, average time to fix and the most common fixes, linking back to the runs
- Journal templates: export the report as LaTeX or PDF in NeurIPS / ACL / CVPR layout; PDF needs pandoc + a TeX engine on the server, otherwise the app tells you to compile the .tex locally
- Template parameters: team templates and scripts accept `{{seed}}` / `{{lr}}` placeholders, filled in a small form when creating from a template and overridden per combination from the batch parameter matrix
- Batch queue: runs beyond the concurrency cap wait in a queue and are released as earlier runs finish; view or cancel them on the project board
- Experiment calendar: plan your own month on a calendar (date / project / experiment / estimated hours); click a blank day to create a plan, note the actual outcome when done, and see completion rate and overdue items at month end

**Projects and Kaka**

- Projects / workspaces with owner / editor / viewer roles and per-account data isolation
- Admin operations dashboard (`/admin`, admin-only): platform-wide accounts / projects / experiments / runs / success rate / token spend / spend for the selected range (LLM cost + GPU card-hours × per-card host price, with an "N hosts unpriced" hint and an LLM/GPU split bar inside the KPI card), 7-14-30 day activity trend, DAU / WAU / MAU plus a 30-day activity heatmap, per-member usage (searchable, filter by role, active-only or 30-day dormant, with active streak and time-to-activation); an alert strip for stuck runs (heartbeat older than 90s), queue items waiting over an hour and experiments that failed 3+ times in 7 days without a successful run — rendered only when something is wrong; server connectivity (cross-account host list with owner, address, GPU, card-hours / cost / utilization for the range, experiments and runs, last run result, and running / active-today / active-this-week / idle / never-connected state, credentials never exposed); failure attribution (top-5 signatures with affected users and follow-up pass count, median finished-run duration, top-3 failing experiments); collaboration output (conclusions / endorsements / reviews / reproductions / share views / messages with a 30-day three-line trend); security overview (top-10 audit actions, password resets, share links openable without a password, accounts idle for 90+ days); model usage and AI breakdown (calls, tokens, cost, users and share per model, a token breakdown by stage, a model × stage matrix, each member's primary model, plus agent task success rate and Kaka usage); daily snapshots let account / project / cumulative-run KPIs show "vs yesterday"; CSV export for all three tables; and one-click password reset for any member (applied immediately, written to the audit log)
- Peer collaboration: add friends by research area and DM text / experiment cards / calendar cards / files; request a signed peer review whose opinion is sha256-signed into the report (immutable once submitted, revocable anytime); broadcast one message to up to 10 friends with per-recipient read receipts; reproduction requests capture status, environment and metric deltas, and logs with local paths or private IPs are rejected; skill tags (up to 8) drive friend filtering and pre-filled "ask for help" DMs; resource availability is off by default and exposes only card model, VRAM and the next 48h of free slots once enabled; conclusion cards can be sent for endorsements (reason required), and a weekly progress digest can be sent as a snapshot
- Kaka agent: drafts scripts before a run, watches for anomalies during a run, and summarizes results afterwards; click the cute mascot for a sidebar chat with history, and configure a separate model in Settings
- Project chat: typing `@` pops up a mention menu (Kaka + project members; arrow keys to navigate, Enter to insert, live filtering). `@Kaka` asks a question grounded in experiment records; progress and results are broadcast automatically
- Dataset collection: filter papers by year range, prioritize CCF-A / CAS Q1 venues, extract datasets and provide file-level download links from Hugging Face / Zenodo
- Project GPU queue: register server GPUs, book time slots as a team; a run automatically occupies its slot on start and releases it on finish/failure, with Kaka announcing idle GPUs in project chat; owners are reminded 10 minutes ahead, stale bookings expire after 15 minutes, and optional autostart can launch the run on time
- Read-only share links with passwords, expiry and redaction; visitors can leave comments

**Kaka in three stages**

- Before a run: on the experiment page use the Kaka workbench to draft the plan / script; click the mascot to open a sidebar chat with history
- During a run: while a run is `running`, the workbench shows a monitor summary and "Refresh Kaka monitor", while the right panel shows live logs, metric curves, GPU and process status
- After a run: when a run is `finished` without a conclusion, the workbench offers a single "Let Kaka summarize this result" action, producing an evidence-backed conclusion, criteria checks and a paper paragraph, broadcast to the project chat

**Project GPU queue in practice**

1. On the project page open the **Resources / Schedule** tab → "Register GPU": choose a server owned by a project member, then fill in the GPU index and memory (add the SSH host first on the Servers page)
2. "Book a slot": pick a GPU, set start/end time and optionally link an experiment. Overlapping slots are rejected; viewers are read-only
3. A booking is a reservation, not a launcher. Starting a run in the same project, same experiment and same user turns the earliest queued slot into "active"
4. When the run finishes or fails, the slot is released with the actual end time; if nobody else is queued, Kaka posts a "GPU idle" message to the project chat
5. Closing the loop: 10 minutes before the start the owner gets an in-app + email / Webhook reminder; 15 minutes after the start with no linked run the booking is marked as a no-show and released (counted in reconciliation). The project page can enable "start on time", which fires only when the booking also has an experiment and a command; a failed autostart counts as a no-show
6. Limits: bookings are never bound to another user's run, and autostart only uses the owner's own experiment and command

**Demo data (no SSH / LLM needed)**

```bash
python3 tools/demo_running.py --reset    # a "running" experiment to try the monitor panel and Kaka watch
python3 tools/demo_finished.py --reset   # a "finished, not yet summarized" experiment to try post-run summary
# Both titles start with [演示] and live in the personal project; --reset deletes the old one and creates a new one (id increments)

python3 scripts/seed_f13_f24_demo.py                 # seed every F13–F24 demo (default account: yang2026)
python3 scripts/seed_f13_f24_demo.py --user admin    # seed another account
python3 scripts/seed_f13_f24_demo.py --clean-only    # remove the demo projects only
# Creates "F13–F24 演示项目（可删）" and "F16 跨项目演示（可删）": GPU reservations (upcoming / no-show /
# overtime), cost 87.6 over a 50 budget, two dataset versions (TVD 0.13), 6 repeated runs (power hint),
# 3 failure signatures, a template with {{seed}}/{{lr}}, 8 calendar plans, 1 agent history task
```

**Productivity tools**

- Web terminal workbench: real PTY (xterm.js + WebSocket + paramiko) with `vim` / `htop` / `tail -f`,
  up to 6 sessions (incl. read-only) with per-session search and export, and an eight-tab sidebar —
  resources with GPU process attribution, file browser with preview, in-place editing and gated
  delete, resumable SFTP upload,
  process list with confirmed kill, command snippets plus natural-language-to-command, experiment
  runs with `run.log` tailing, environment snapshots with diff/export, port forwarding bound to
  `127.0.0.1`, session recording with keyword search, and a terminal agent for step-by-step tasks.
  High-risk commands require typing `yes` before insertion.
- Terminal agent: describe a goal in one line; it splits the work into steps and prepares each
  command. Nothing runs until you pick **Approve** in the dialog — **Reject** feeds your reason back
  for re-planning, **Skip** moves on. High-risk steps need `yes` typed first; the same pane keeps the
  task list (status + progress) and a file list (drill into folders, click a file to have the agent
  read it). There is no "trust me, just run it" switch: every step needs a human green light.
- File-write lock in the explorer: off by default, leaving download, upload and open-in-terminal only;
  turn it on to reveal delete and edit. Folder deletes are recursive and confirmed twice, the home
  directory itself can never be deleted, and saving an edit overwrites the remote file while keeping
  its mode bits (`Ctrl/⌘+S` to save, `Esc` to cancel). The switch lives in the server-side session, so
  the UI cannot bypass it.
- Report export to Markdown, Word and a print page (Save as PDF from the browser)
- `rekit` CLI covers creating experiments, planning, coding, running, logs and reports; restart the service with `./rekit server restart`
- Compact-card workbench, batch experiments and comparison, global timeline, webhook notifications
- The sweep matrix takes a target metric and direction, shades cells by quality, highlights the Top-3 and can re-run any parameter combination in one click
- One-click Chinese / English toggle in the top-right corner (the sentence-mapping table is fetched only for English, so the first paint does not pay for translation); static assets are content-hashed with long-lived cache headers, so a stylesheet change never needs a hard refresh
