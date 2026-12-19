#!/usr/bin/env python3
"""Which Claude Code and Codex sessions run on this server, with model and task.

Runs as root (monitor-sessions.service, `--loop`) because the session files
live in /root. Reads local files and /proc only, no network. Every INTERVAL
seconds it writes OUT (default /var/lib/monitor/sessions.json):
  models:   per tool, the model of the newest reply, when, other models used
            in the last 24 h and the configured default
  sessions: running sessions: tool, pid, model, effort, project dir, task
            title, last prompt, busy/idle, last activity
app.py merges it into the quota card.
"""
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

OUT = Path(os.environ.get("SESSIONS_OUT", "/var/lib/monitor/sessions.json"))
CLAUDE_HOME = Path(os.environ.get("CLAUDE_HOME", "/root/.claude"))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", "/root/.codex"))
INTERVAL = float(os.environ.get("SESSIONS_INTERVAL", "5"))
RECENT = 24 * 3600
CLK_TCK = os.sysconf("SC_CLK_TCK")
TEXT_MAX = 300

_cache = {}  # (kind, path) -> ((mtime, size), value)


def cached(kind, path, fn):
    """fn(path), recomputed only when the file's mtime or size changed."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key, sig = (kind, str(path)), (st.st_mtime, st.st_size)
    hit = _cache.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        val = fn(path)
    except (OSError, ValueError):
        val = None
    _cache[key] = (sig, val)
    return val


def iso_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None
    except ValueError:
        return None


def parse_lines(raw, skip_first):
    lines = raw.decode("utf-8", "replace").splitlines()
    out = []
    for line in lines[1:] if skip_first and len(lines) > 1 else lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def tail_lines(path, size=1 << 20):
    with open(path, "rb") as f:
        f.seek(0, 2)
        end = f.tell()
        f.seek(max(0, end - size))
        return parse_lines(f.read(), end > size)


def head_lines(path, size=1 << 18):
    with open(path, "rb") as f:
        raw = f.read(size)
    if len(raw) == size:
        raw = raw[:raw.rfind(b"\n") + 1]
    return parse_lines(raw, False)


def short(s, n=TEXT_MAX):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def proc_start(pid):
    """Start time of a process in clock ticks since boot (field 22 of /proc/pid/stat), or None."""
    try:
        stat = open(f"/proc/{pid}/stat").read()
        return int(stat[stat.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def boot_time():
    for line in open("/proc/stat"):
        if line.startswith("btime"):
            return int(line.split()[1])
    return 0


def recent_files(pattern, n=10):
    files = []
    for p in Path("/").glob(pattern.lstrip("/")):
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            pass
    return sorted(files, reverse=True)[:n]


# ---------- Claude Code ----------

def claude_transcript_info(path):
    """Newest model, last prompt and last activity from a Claude Code transcript."""
    model = prompt = when = None
    for d in reversed(tail_lines(path)):
        if model is None and d.get("type") == "assistant":
            m = (d.get("message") or {}).get("model")
            if m and not m.startswith("<"):  # skip "<synthetic>" placeholders
                model, when = m, iso_ts(d.get("timestamp"))
        if prompt is None and d.get("type") == "last-prompt":
            prompt = d.get("lastPrompt")
        if model and prompt:
            break
    return {"model": model, "model_at": when, "prompt": prompt}


def claude_transcript(session_id):
    hits = list((CLAUDE_HOME / "projects").glob(f"*/{session_id}.jsonl"))
    return hits[0] if hits else None


def claude_sessions():
    out = []
    for f in (CLAUDE_HOME / "sessions").glob("*.json"):
        try:
            s = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        pid = s.get("pid")
        start = proc_start(pid)
        if start is None or (s.get("procStart") and str(start) != str(s["procStart"])):
            continue  # process gone (or pid reused): stale file
        tr = claude_transcript(s.get("sessionId", ""))
        info = cached("claude", tr, claude_transcript_info) if tr else None
        info = info or {}
        mtime = tr.stat().st_mtime if tr else None
        out.append({
            "tool": "Claude", "pid": pid, "model": info.get("model"), "effort": None,
            "cwd": s.get("cwd"), "title": short(s.get("name"), 120), "prompt": short(info.get("prompt")),
            "status": s.get("status") or "unknown", "kind": s.get("kind"),
            "started": (s.get("startedAt") or 0) / 1000 or None,
            "last_activity": max(filter(None, [mtime, (s.get("updatedAt") or 0) / 1000])) if (mtime or s.get("updatedAt")) else None,
        })
    return out


def claude_models():
    seen = []
    for mtime, path in recent_files(str(CLAUDE_HOME / "projects" / "*" / "*.jsonl")):
        info = cached("claude", path, claude_transcript_info)
        if info and info.get("model"):
            seen.append((mtime, info["model"], None))  # last write = last activity
    try:
        default = json.loads((CLAUDE_HOME / "settings.json").read_text()).get("model")
    except (OSError, ValueError):
        default = None
    return model_summary(sorted(seen, reverse=True), default)


# ---------- Codex ----------

def codex_config():
    try:
        import tomllib
        cfg = tomllib.loads((CODEX_HOME / "config.toml").read_text())
        return cfg.get("model"), cfg.get("model_reasoning_effort")
    except (OSError, ValueError, ImportError):
        return None, None


def codex_titles():
    """Thread names Codex keeps in session_index.jsonl, by session id."""
    names = {}
    try:
        for d in tail_lines(CODEX_HOME / "session_index.jsonl", 1 << 19):
            if d.get("id") and d.get("thread_name"):
                names[d["id"]] = d["thread_name"]
    except OSError:
        pass
    return names


def codex_head_info(path):
    """Session id, cwd, source and the first real user request (static, read once)."""
    meta, first = {}, None
    for d in head_lines(path):
        p = d.get("payload") or {}
        if d.get("type") == "session_meta" and not meta:
            meta = p
        if first is None and p.get("type") == "message" and p.get("role") == "user":
            for c in p.get("content") or []:
                t = (c.get("text") or "").strip()
                if t and not t.startswith(("# AGENTS.md", "<")):  # skip injected instructions/context
                    first = t
                    break
        if meta and first:
            break
    return {"id": meta.get("id") or meta.get("session_id"), "cwd": meta.get("cwd"),
            "source": meta.get("source") or meta.get("originator"), "first": first}


def codex_tail_info(path):
    model = effort = when = None
    busy = None
    for d in reversed(tail_lines(path)):
        p = d.get("payload") or {}
        if model is None and d.get("type") == "turn_context" and p.get("model"):
            model, effort, when = p["model"], p.get("effort"), iso_ts(d.get("timestamp"))
        if busy is None and d.get("type") == "event_msg" and p.get("type"):
            # the newest event decides: a finished/aborted turn means idle, anything else means mid-turn
            busy = p["type"] not in ("task_complete", "turn_aborted", "shutdown_complete")
        if model and busy is not None:
            break
    return {"model": model, "effort": effort, "model_at": when, "busy": bool(busy)}


def codex_processes():
    """Running codex CLI processes (not the app-server daemon or helpers): [(pid, cwd, start_wall, open session files)]."""
    bt, out = boot_time(), []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if open(f"/proc/{pid}/comm").read().strip() != "codex":
                continue
            cmd = open(f"/proc/{pid}/cmdline").read().split("\0")
            if not cmd[0] or any(x in ("app-server", "daemon") for x in cmd[1:3]):
                continue
            cwd = os.readlink(f"/proc/{pid}/cwd")
            files = []
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    t = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if t.startswith(str(CODEX_HOME / "sessions")) and t.endswith(".jsonl"):
                    files.append(Path(t))
            out.append((int(pid), cwd, bt + (proc_start(pid) or 0) / CLK_TCK, files))
        except OSError:
            continue
    return out


def codex_sessions():
    procs = codex_processes()
    if not procs:
        return []
    candidates = recent_files(str(CODEX_HOME / "sessions" / "**" / "*.jsonl"), 30)
    titles = codex_titles()
    default_model, default_effort = codex_config()
    out, used = [], set()
    for pid, cwd, started, files in sorted(procs, key=lambda p: -p[2]):
        path = files[0] if files else None
        if path is None:  # not holding its log open right now: newest log in the same dir since it started
            for mtime, p in candidates:
                if p in used or mtime < started - 5:
                    continue
                h = cached("codex-head", p, codex_head_info)
                if h and h.get("cwd") == cwd:
                    path = p
                    break
        if path in used and path is not None:
            continue  # e.g. a wrapper and its child on the same session
        used.add(path)
        head = (cached("codex-head", path, codex_head_info) if path else None) or {}
        tail = (cached("codex-tail", path, codex_tail_info) if path else None) or {}
        title = titles.get(head.get("id")) or (head.get("first") or "").split("\n")[0].lstrip("# ")
        try:
            mtime = path.stat().st_mtime if path else None
        except OSError:
            mtime = None
        out.append({
            "tool": "Codex", "pid": pid, "model": tail.get("model") or default_model,
            "effort": tail.get("effort") or default_effort, "cwd": cwd,
            "title": short(title, 120) or ("no task yet" if not path else None),
            "prompt": short(head.get("first")), "status": "busy" if tail.get("busy") else "idle",
            "kind": head.get("source"), "started": started, "last_activity": mtime,
        })
    return out


def codex_models():
    seen = []
    for mtime, path in recent_files(str(CODEX_HOME / "sessions" / "**" / "*.jsonl")):
        info = cached("codex-tail", path, codex_tail_info)
        if info and info.get("model"):
            seen.append((mtime, info["model"], info.get("effort")))
    default, effort = codex_config()
    return model_summary(sorted(seen, reverse=True), default, effort)


def model_summary(seen, default, effort=None):
    """seen: [(time, model, effort)] newest first."""
    if not seen:
        return {"current": None, "default": default, "effort": effort}
    t, model, eff = seen[0]
    others = sorted({m for ts, m, _ in seen[1:] if m != model and t - ts < RECENT})
    return {"current": model, "effort": eff or effort, "last_used": t, "default": default, "others": others}


def safe(fn, fallback):
    try:
        return fn()
    except Exception as e:  # one broken source must not hide the others
        print(f"{fn.__name__}: {e!r}", file=sys.stderr, flush=True)
        return fallback(e)


def snapshot():
    sessions = safe(claude_sessions, lambda e: []) + safe(codex_sessions, lambda e: [])
    sessions.sort(key=lambda s: (s["status"] != "busy", -(s["last_activity"] or 0)))
    return {"updated": time.time(),
            "models": {"Claude": safe(claude_models, lambda e: {"error": str(e)}),
                       "Codex": safe(codex_models, lambda e: {"error": str(e)})},
            "sessions": sessions}


def write(data):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    if "--loop" in sys.argv:
        while True:
            write(snapshot())
            time.sleep(INTERVAL)
    elif "--print" in sys.argv:
        print(json.dumps(snapshot(), indent=1))
    else:
        write(snapshot())
