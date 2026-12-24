# monitor

A small live system monitor for a Linux server, served at monitor.novaai.art.

![stack](https://img.shields.io/badge/python-stdlib%20only-blue)

- **Backend:** `app.py` is a single Python 3 file with no dependencies. A background thread reads `/proc` every 2 s and keeps 15 minutes of history in memory.
- **Frontend:** `static/index.html` is plain HTML/CSS/JS with hand-drawn canvas charts and no CDN.

## What it shows

CPU (total and per core), memory and swap, load average, uptime, disk usage per filesystem, disk I/O, network traffic per interface, top processes by CPU or memory, systemd services (failed ones first) and listening ports.

It also shows the plan quota of **Claude** (Claude Code login) and **Codex** (ChatGPT login): 5-hour and weekly usage with reset times, and the signed-in Codex account email. `quota.py` runs as root every 2 minutes from `monitor-quota.timer`, reads the OAuth tokens in `/root/.claude/.credentials.json` and `/root/.codex/auth.json` (it never refreshes or modifies them), asks the providers' usage endpoints and writes only percentages, reset times and the Codex account email to `/var/lib/monitor/quota.json`. The app (user `sysmon`) reads that file, so it never sees the tokens. The card is hidden when the file does not exist.

In the Codex part of the card, **Switch account** signs the server's Codex CLI in with another ChatGPT account:

1. Forward the callback port from the computer whose browser you use: `ssh -N -L 1455:127.0.0.1:1455 root@<server>` (the panel shows the full command; set `SSH_TARGET=user@host` in `monitor.service` if the detected address is wrong).
2. Open the link from the panel and sign in. OpenAI then redirects the browser to `127.0.0.1:1455`, which the forward carries to the server.

The app writes a request id to `/run/monitor/codex-login`; `monitor-codex-login.path` then runs `codex_login.py` as root. It runs `codex login` in a throw-away `CODEX_HOME` and publishes the link in `/var/lib/monitor/codex-login.json`. Only after a successful login it replaces `/root/.codex/auth.json` and keeps the previous file as `auth.json.prev` (both mode 0600). A failed, cancelled or expired (15 min) login leaves the old account untouched. Codex sessions that are already running may keep the old account until they are restarted. Anyone who can log in to the dashboard can switch the account.

Under each provider it also shows the model in use: the model of the newest reply in the local session logs (`~/.claude/projects/*/*.jsonl`, `~/.codex/sessions/**/*.jsonl`), with Codex reasoning effort, how long ago it was used, other models used in the last 24 h and the configured default when it differs. This part reads local files only and is refreshed on every run. A **Running sessions** table lists every live Claude Code and Codex process: model (and Codex effort), busy/idle, project directory, what it is working on (Claude Code's session title, or the Codex thread name / first request; the last prompt is in the tooltip), last activity and PID. `sessions.py --loop` collects this and the per-tool model line every 5 s as root (`monitor-sessions.service`, local files and `/proc` only, no network) into `/var/lib/monitor/sessions.json`. Its refresh button calls `POST /api/quota/refresh` (at most once per 15 s), which touches `/run/monitor/quota-refresh`; `monitor-quota.path` then runs the collector at once. Both endpoints are the ones the official CLIs use and are not documented, so they may change.

## API

| Path | Returns |
| --- | --- |
| `/api/stats` | latest snapshot (JSON) |
| `/api/history` | time series: t, cpu, mem, rx, tx, read, write, load1 |
| `GET /api/codex/login` | Codex login state: id, status, url, expires_at, account, error, updated, ssh_target |
| `POST /api/codex/login` | start a Codex login: 202 `{"message","id"}`, 409 if one is in progress, 503 if the trigger cannot be written |
| `POST /api/codex/login/cancel` | cancel the active login: 202 `{"message"}`, 409 if none is in progress |

`/api/stats` includes `quota` (the contents of `quota.json`, or `null`); each Codex provider entry may include `account` (the signed-in email). Both login POST endpoints require `X-Requested-With: monitor`, like `/api/quota/refresh`, otherwise they return 403. `url` is only present while the state is `waiting`; the account is replaced only after a successful login.

## Run locally

```sh
HOST=127.0.0.1 PORT=8093 python3 app.py
```

Optional env: `INTERVAL` (seconds, default 2), `HISTORY` (samples kept, default 450).

## Deploy (as root)

```sh
# one-time: certificate and login
certbot certonly --webroot -w /var/www/html -d monitor.example.com
htpasswd -c /etc/nginx/monitor.htpasswd admin
# install / update
./deploy.sh
```

`deploy.sh` creates the `sysmon` system user, copies the app (including `codex_login.py`) to `/opt/monitor`, installs `monitor.service`, the quota/session units and the codex-login path/service, and the nginx site, then restarts them. The app listens only on 127.0.0.1. nginx adds TLS and basic auth, so keep auth on because the page shows process command lines and can switch the Codex account.
