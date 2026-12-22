> **Language / 语言**：[中文](README.md) ｜ English

# Research Experiment Assistant

A local tool that turns "a research idea" into "a completed experiment report": write down an idea, and it generates the plan and code, deploys the run on this machine or over SSH, watches logs and metrics throughout, then summarizes and verifies the results when the run finishes.

```
Idea → Experiment Plan → Executable Code → Local / SSH Deployment → Live Monitoring → Automatic Summary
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
2. On the **Servers** page, add an SSH host and click "Test Connection". (No server? Skip this and pick "this machine" as the run target when creating an experiment — jobs then run on the host serving the app.)
3. Go back to the homepage, write your idea, and create an experiment.

It also runs without an LLM configured — placeholder plans and code are generated so you can verify the pipeline. Everything can be done from the terminal instead: `./rekit auto -i @idea.md`.

## Deployment & Access

By default the app listens only on `127.0.0.1:7788` (HTTPS with a self-signed certificate); changes to `data/config.json` require `./rekit server restart`.

Setup for local / LAN / public access — including nginx and Caddy examples, a pre-exposure checklist and troubleshooting — is in **[docs/deployment.md](docs/deployment.md)**.

## Configuration

Model endpoints (local / LAN / public), accounts and password reset (mail service, app passwords), and data storage (SQLite / PostgreSQL / MySQL) are documented in **[docs/configuration.md](docs/configuration.md)**.

## Read-only API (for scripts / CLI)

- `GET /api/timeline?limit=80`: recent cross-experiment activity (audit + event stream, JSON; requires a session or API token). The home page "recent activity" card is server-rendered, so this endpoint is for CLI tools, external dashboards and scripts only — it carries no page interaction and needs no front-end maintenance.

## Core Features

In one sentence: an idea goes in, an experiment report comes out — plan and code are generated, the run is deployed locally or over SSH, logs and metrics are watched live, and every number in the conclusion is traced back and verified.

- **Pipeline**: drop a manuscript to write the idea, optionally attach baseline code (files / folders / zip, structure preserved); plans and code are generated and editable, then deployed locally or over SFTP with logs, GPU and metrics polled every 3 seconds.
- **Credibility and rigor**: Git snapshots (diff / restore / fork), locked pre-registered criteria, result verification with evidence lookup, five-tier AI trust ratings, full audit trail.
- **Assets and governance**: dataset versions with drift warnings, auto-collected run artifacts and checkpoint resume, repro bundle export and verification, parameter-grid batches, metric guards and failure diagnosis, statistics and power analysis, conclusion library, cost estimates, cross-experiment comparison and metric export.
- **Experiment ledger**: hypothesis ledger (suggested verdicts, audited only when adopted), a project-wide matrix (Δ, criteria x/y, hypothesis hit rate, spend at a glance), failure clustering with batch re-run, parameter sensitivity with a next-round suggestion, step pipelines (downstream skipped when upstream fails), data > code > hyperparameter diff attribution, fixed-effect meta merge across experiments with I², and cost-per-point ranking.
- **Extended experiment capabilities**: scheduled regression watches, external run import (CSV / JSON / TensorBoard), human blind review with κ / ICC agreement, a metric dictionary (unit / direction / aliases), a pre-run environment check, and a Slurm backend.
- **Efficiency, evidence and delivery**: adaptive hyperparameter search with early stopping (HPO — random sampling, pruning, best-config re-run / save to conclusion library), dataset file manifests with cross-version overlap and cross-split leakage checks, literature cards and citation loop (search & save, BibTeX, `.bib`, report references), experiment iteration plans (goal → next-round suggestion → confirmed execution), a project-level stage report (many experiments on one page, HTML / Markdown / Word), and queue priority with run time windows.
- **The six gaps at both ends of an experiment (v20)**: an idea pool for research questions not yet greenlit (evaluate, annotate, promote to an experiment), dataset sync between local and executor hosts (progress, resume, sha256 verification), a pre-run smoke run (1–2 steps before queueing; excluded from metrics, statistics and reports), run ETA (remaining-time and cost ranges, deadline / budget / stall alerts), checkpoint registry (which weights are best, with step, metric and an exportable model card), and multi-seed replication (same config, N seeds, reporting n, mean ± std and whether the delta sits inside seed noise).
- **After the run: reading, presenting and guarding (v22)**: a literature radar that saves search queries, builds a baseline on the first check and puts new papers into a pending queue with in-app notifications only (no auto-save); an error-analysis workbench that samples wrong predictions from CSV / JSONL files with free-form tags, notes and review status, aligns two runs by `sample_id` to show fixed / newly broken cases, and can export or attach to the report / paper kit; ablation batches and an ablation table (baseline + per-item removal, one independent run per variant, multi-seed, Δ / 95% CI / cost and time deltas, included in reports and the paper kit); group-meeting presentation mode (experiment / project slide routes, a fixed template, keyboard paging and fullscreen, offline single-file HTML, optional PPTX; in-place editing of titles, text, bullets and table cells with autosave to a personal version, a WYSIWYG format toolbar with font family, font size 8–96, bold / italic / underline / strikethrough, text color, highlight, alignment and clear formatting, per-part entrance animations managed in an animation pane, inserted text boxes and images, and an AI sidebar with preview-before-apply and undo — AI only rewrites existing content without inventing numbers); a compute ledger (GPU power sampling, trapezoidal kWh integration kept through daily compaction, optional emission factor for carbon); and run guardrails (opt-in time / cost / latest-finish limits that stop runaway runs through the existing stop paths, with audit, notifications and bounded retries).
- **Presentation editor polish**: shared undo / redo across text edits, bullet add / delete, element move / resize and AI apply; paired previous / next paging and a slide directory; reset moved into "More" with a confirmation dialog offering "reset this slide only" or "reset the whole deck template"; format controls are disabled with an inline hint until text is selected, AI suggestion chips fill the input box instead of sending immediately, and an "ⓘ" panel explains which content is sent to the model; clearer save status and primary-action hierarchy in the bottom bar, plus live announcements, keyboard tab switching and visible focus styles.
- **Interface and usability polish (v21)**: home experiment cards show the latest formal run and its primary metric; experiment creation tucks baseline, run target, directories and download source into a collapsible "Advanced settings" section with inline validation; global search jumps to pages and actions and adds hosts, datasets, ideas and literature as entity types; the code editor autosaves with leave protection; and the experiment page offers a "Compact / Full" view. Contrast, native form controls, minimum font sizes, narrow-screen and long-text overflow, notification / ⌘K keyboard focus, reduced-motion fallbacks and English coverage were fixed (English mode is marked EN (beta)), and the project tab bar scrolls the active tab into view on narrow screens.
- **Teams and Kaka**: project roles and isolation, a project task list (experiment / owner / expected and actual finish), peer review and DMs, project groups in the friends page, admin dashboard and audit page, the three-stage Kaka agent, project chat, GPU queue.
- **Delivery and reminders**: publish an experiment report to Feishu / Tencent Docs / WeCom / DingTalk cloud docs in one click; schedule daily, weekly or one-off email digests of running, recently finished and failed experiments.
- **Terminal and productivity**: real PTY multi-session terminal plus file mode (directory search, type-aware preview, in-place edit, upload / download, draggable splitter, Kaka file assistant), the `rekit` CLI, backup and restore, `⌘K` global search, Chinese / English toggle.

Full feature list and step-by-step instructions live in the docs (Chinese):

- [Project overview](docs/项目介绍.html): positioning, design and feature map
- [User guide](docs/使用指南.html): from installation to your first finished experiment, plus FAQ and CLI reference

Once the service is running, the workbench home page has a "User guide" button that opens the same document.

Want a quick look without SSH or an LLM:

```bash
python3 tools/demo_running.py --reset    # a "running" experiment to try the monitor panel and Kaka watch
python3 tools/demo_finished.py --reset   # a "finished, not yet summarized" experiment
```
