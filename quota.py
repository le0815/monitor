#!/usr/bin/env python3
"""Collect Claude and Codex plan quota for the monitor.

Runs as root from monitor-quota.timer because the OAuth tokens live in /root.
It only reads the tokens (never refreshes or rewrites them, so the CLIs stay in
charge of their own login; codex_login.py is the only writer of auth.json on an
account switch) and writes percentages and reset times, no secrets, to OUT
(default /var/lib/monitor/quota.json), which app.py reads.
"""
import base64
import hashlib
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


MIN_AGE = 60          # never ask a provider twice within this many seconds (manual refresh spam)
BACKOFF = 300         # wait this long after a 429 when the server sends no Retry-After
BACKOFF_MAX = 3600


class RateLimited(RuntimeError):
    def __init__(self, retry_after):
        super().__init__("rate limited")
        self.retry_after = retry_after


def get_json(url, headers):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                retry = int(e.headers.get("Retry-After", ""))
            except ValueError:
                retry = 0
            raise RateLimited(retry) from None
        hint = " (token expired or revoked: open the CLI once to log in again)" if e.code in (401, 403) else ""
        raise RuntimeError(f"HTTP {e.code}{hint}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error: {e.reason}") from None


def iso_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None


def jwt_claims(token):
    """Payload of a JWT without checking the signature; {} if unreadable."""
    try:
        part = str(token).split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def jwt_email(token):
    email = jwt_claims(token).get("email")
    return email if isinstance(email, str) and email else None


def account_key(account_id, email):
    return hashlib.sha256(f"{account_id or ''}:{email or ''}".encode()).hexdigest()[:16]


def codex_account():
    """(account_key, email) for the Codex login on disk, or (None, None)."""
    try:
        a = json.loads(CODEX_AUTH.read_text())
        t = a.get("tokens") if isinstance(a, dict) else None
    except (OSError, ValueError):
        return None, None
    if not isinstance(t, dict):
        return None, None
    email = jwt_email(t.get("id_token"))
    return account_key(t.get("account_id"), email), email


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


def previous():
    try:
        return {p["name"]: p for p in json.loads(OUT.read_text())["providers"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def collect(name, fn, old):
    """One provider. On failure keep the last good numbers and add the error to them."""
    now = time.time()
    if old.get("retry_at", 0) > now:
        return old  # still backing off after a 429
    if old.get("ok") and now - old.get("fetched_at", 0) < MIN_AGE:
        return old  # fresh enough
    keep = {k: v for k, v in old.items() if k in ("plan", "windows", "limit_reached", "extra", "fetched_at")} \
        if old.get("windows") else {}
    try:
        return {**fn(), "ok": True, "fetched_at": now}
    except RateLimited as e:
        wait = e.retry_after or min(old.get("backoff", BACKOFF // 2) * 2, BACKOFF_MAX)
        return {**keep, "name": name, "ok": False, "rate_limited": True, "backoff": wait, "retry_at": now + wait,
                "error": f"rate limited by the provider, next try at {time.strftime('%H:%M', time.localtime(now + wait))}"}
    except FileNotFoundError:
        return {"name": name, "ok": False, "error": "not installed / not logged in on this server"}
    except Exception as e:  # report, never crash: the page shows the error
        return {**keep, "name": name, "ok": False, "error": str(e) or repr(e)}


def main():
    old = previous()
    claude_entry = collect("Claude", claude, old.get("Claude", {}))
    codex_old = old.get("Codex", {})
    current_key, email = codex_account()
    if codex_old.get("account_key") is not None and codex_old.get("account_key") != current_key:
        codex_old = {}  # account switched: nothing from the old login may survive
    codex_entry = collect("Codex", codex, codex_old)
    codex_entry["account_key"] = current_key
    if email:  # also when the usage request failed
        codex_entry["account"] = email
    providers = [claude_entry, codex_entry]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": time.time(), "providers": providers}))
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    main()
