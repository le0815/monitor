# monitor

A small live system monitor for a Linux server, served at monitor.novaai.art.

![stack](https://img.shields.io/badge/python-stdlib%20only-blue)

- **Backend:** `app.py` is a single Python 3 file with no dependencies. A background thread reads `/proc` every 2 s and keeps 15 minutes of history in memory.
- **Frontend:** `static/index.html` is plain HTML/CSS/JS with hand-drawn canvas charts and no CDN.

## What it shows

CPU (total and per core), memory and swap, load average, uptime, disk usage per filesystem, disk I/O, network traffic per interface, top processes by CPU or memory, systemd services (failed ones first) and listening ports.

## API

| Path | Returns |
| --- | --- |
| `/api/stats` | latest snapshot (JSON) |
| `/api/history` | time series: t, cpu, mem, rx, tx, read, write, load1 |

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

`deploy.sh` creates the `sysmon` system user, copies the app to `/opt/monitor`, installs `monitor.service` and the nginx site, then restarts both. The app listens only on 127.0.0.1. nginx adds TLS and basic auth, so keep auth on because the page shows process command lines.
