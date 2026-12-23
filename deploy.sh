#!/bin/sh
# Copy the source in /root/monitor to /opt/monitor, install the unit and nginx site, restart.
# Login: /etc/nginx/monitor.htpasswd (change with: htpasswd /etc/nginx/monitor.htpasswd admin)
set -e
cd "$(dirname "$0")"
id sysmon >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin sysmon
install -d /opt/monitor/static
install -m 644 app.py quota.py sessions.py codex_login.py /opt/monitor/
install -m 644 static/index.html /opt/monitor/static/
install -m 644 monitor.service monitor-quota.service monitor-quota.timer monitor-quota.path monitor-sessions.service monitor-codex-login.service monitor-codex-login.path /etc/systemd/system/
install -m 644 nginx-monitor.novaai.art.conf /etc/nginx/sites-available/monitor.novaai.art
ln -sf /etc/nginx/sites-available/monitor.novaai.art /etc/nginx/sites-enabled/monitor.novaai.art
systemctl daemon-reload
systemctl enable --now monitor
systemctl restart monitor
systemctl enable --now monitor-quota.timer monitor-quota.path monitor-sessions monitor-codex-login.path
systemctl restart monitor-sessions
systemctl start monitor-quota.service
nginx -t && systemctl reload nginx
echo deployed
