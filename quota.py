#!/usr/bin/env python3
"""Collect Claude and Codex plan quota for the monitor.

Runs as root from monitor-quota.timer because the OAuth tokens live in /root.
It only reads the tokens (never refreshes them, so the CLIs stay in charge of
their own login) and writes percentages and reset times, no secrets, to
OUT (default /var/lib/monitor/quota.json), which app.py reads.
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

OUT = Path(os.environ.get("QUOTA_OUT", "/var/lib/monitor/quota.json"))
CLAUDE_CREDS = Path(os.environ.get("CLAUDE_CREDS", "/root/.claude/.credentials.json"))
CODEX_AUTH = Path(os.environ.get("CODEX_AUTH", "/root/.codex/auth.json"))


def get_json(url, headers):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        hint = " (token expired or revoked: open the CLI once to log in again)" if e.code in (401, 403) else ""
        raise RuntimeError(f"HTTP {e.code}{hint}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error: {e.reason}") from None


def iso_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None


def claude():
    c = json.loads(CLAUDE_CREDS.read_text())["claudeAiOauth"]
    res = {"name": "Claude", "plan": c.get("subscriptionType"), "windows": []}
    if c.get("expiresAt", 0) / 1000 < time.time():
        raise RuntimeError("access token expired: run claude once to refresh it")
    d = get_json("https://api.anthropic.com/api/oauth/usage",
                 {"Authorization": "Bearer " + c["accessToken"], "anthropic-beta": "oauth-2025-04-20",
                  "User-Agent": "monitor-quota"})
    for key, label, secs in (("five_hour", "5-hour", 5 * 3600), ("seven_day", "Weekly", 7 * 86400),
                             ("seven_day_opus", "Weekly · Opus", 7 * 86400),
                             ("seven_day_sonnet", "Weekly · Sonnet", 7 * 86400)):
        w = d.get(key)
        if w:
            used = w.get("utilization_precise", w.get("utilization"))
            res["windows"].append({"label": label, "used": used, "resets_at": iso_ts(w.get("resets_at")),
                                   "window": secs})
    ex = d.get("extra_usage") or {}
    if ex.get("is_enabled"):
        res["extra"] = {"used": ex.get("used_credits"), "limit": ex.get("monthly_limit"),
                        "currency": ex.get("currency")}
    res["limit_reached"] = any((w["used"] or 0) >= 100 for w in res["windows"])
    return res


def codex():
    a = json.loads(CODEX_AUTH.read_text())
    t = a.get("tokens") or {}
    if not t.get("access_token"):
        raise RuntimeError("not logged in with ChatGPT (API-key mode has no plan quota)")
    d = get_json("https://chatgpt.com/backend-api/wham/usage",
                 {"Authorization": "Bearer " + t["access_token"], "ChatGPT-Account-Id": t.get("account_id", ""),
                  "User-Agent": "codex_cli_rs", "originator": "codex_cli_rs"})
    rl = d.get("rate_limit") or {}
    res = {"name": "Codex", "plan": d.get("plan_type"), "windows": [],
           "limit_reached": bool(rl.get("limit_reached"))}
    for key, fallback in (("primary_window", "5-hour"), ("secondary_window", "Weekly")):
        w = rl.get(key)
        if w:
            secs = w.get("limit_window_seconds") or 0
            label = "5-hour" if secs == 18000 else "Weekly" if secs == 604800 else fallback
            res["windows"].append({"label": label, "used": w.get("used_percent"), "resets_at": w.get("reset_at"),
                                   "window": secs})
    cr = d.get("credits") or {}
    if cr.get("has_credits") or cr.get("unlimited"):
        res["extra"] = {"credits": "unlimited" if cr.get("unlimited") else cr.get("balance")}
    return res


def main():
    providers = []
    for name, fn in (("Claude", claude), ("Codex", codex)):
        try:
            providers.append({**fn(), "ok": True})
        except FileNotFoundError:
            providers.append({"name": name, "ok": False, "error": "not installed / not logged in on this server"})
        except Exception as e:  # report, never crash: the page shows the error
            providers.append({"name": name, "ok": False, "error": str(e) or repr(e)})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": time.time(), "providers": providers}))
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    main()
