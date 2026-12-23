#!/usr/bin/env python3
"""monitor.novaai.art: live system monitor for this VPS.

A background thread samples /proc every INTERVAL seconds and keeps the last
HISTORY samples in memory. Endpoints:
  /             -> dashboard (static HTML + JS, polls the API)
  /api/stats    -> latest snapshot (JSON)
  /api/history  -> time series for the charts (JSON)
  /api/codex/login -> state of the Codex account switch (codex_login.py does the login)
Standard library only. Access control is done by nginx (basic auth).
"""
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8093"))
INTERVAL = float(os.environ.get("INTERVAL", "2"))
HISTORY = int(os.environ.get("HISTORY", "450"))  # 450 * 2s = 15 minutes
QUOTA_FILE = Path(os.environ.get("QUOTA_FILE", "/var/lib/monitor/quota.json"))  # written by quota.py
# touching this file makes monitor-quota.path run quota.py now (the "refresh" button)
QUOTA_TRIGGER = Path(os.environ.get("QUOTA_TRIGGER", "/run/monitor/quota-refresh"))
QUOTA_COOLDOWN = 15  # seconds between manual refreshes
LOGIN_TRIGGER = Path(os.environ.get("LOGIN_TRIGGER", "/run/monitor/codex-login"))
LOGIN_CANCEL = Path(os.environ.get("LOGIN_CANCEL", "/run/monitor/codex-login-cancel"))
LOGIN_STATE = Path(os.environ.get("LOGIN_STATE", "/var/lib/monitor/codex-login.json"))
LOGIN_START_TIMEOUT = 20       # helper did not pick up the trigger within this many seconds
LOGIN_STARTING_STALE = 60      # helper left state "starting" this long -> consider it dead
LOGIN_WAITING_GRACE = 10       # extra seconds after expires_at before a silent helper is "expired"
SESSIONS_FILE = Path(os.environ.get("SESSIONS_FILE", "/var/lib/monitor/sessions.json"))  # written by sessions.py
CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
SKIP_FS = {"proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "pstore", "bpf",
           "securityfs", "debugfs", "tracefs", "configfs", "fusectl", "mqueue", "hugetlbfs",
           "autofs", "binfmt_misc", "squashfs", "overlay", "nsfs", "ramfs", "efivarfs", "fuse.lxcfs"}


def read(path):
    with open(path) as f:
        return f.read()


def cpu_times():
    """{'cpu': (busy, total), 'cpu0': ...} from /proc/stat."""
    out = {}
    for line in read("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            break
        name, *vals = line.split()
        vals = [int(v) for v in vals[:8]]
        idle = vals[3] + vals[4]  # idle + iowait
        out[name] = (sum(vals) - idle, sum(vals), vals[4])
    return out


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    total, avail = m["MemTotal"], m.get("MemAvailable", m["MemFree"])
    return {
        "total": total, "used": total - avail, "available": avail,
        "buffers": m.get("Buffers", 0), "cached": m.get("Cached", 0) + m.get("SReclaimable", 0),
        "swap_total": m.get("SwapTotal", 0), "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0),
    }


def net_counters():
    rx = tx = 0
    per = {}
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, data = line.split(":", 1)
        name = name.strip()
        f = data.split()
        if name == "lo":
            continue
        per[name] = (int(f[0]), int(f[8]))
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx, per


def disk_counters():
    """Bytes read/written on whole disks (sectors are 512 bytes in diskstats)."""
    r = w = 0
    for line in read("/proc/diskstats").splitlines():
        f = line.split()
        name = f[2]
        if name.startswith(("loop", "ram", "dm-", "sr", "zram")):
            continue
        if Path(f"/sys/block/{name}").exists():  # whole devices only, no partitions
            r += int(f[5]) * 512
            w += int(f[9]) * 512
    return r, w


def filesystems():
    seen, out = set(), []
    for line in read("/proc/mounts").splitlines():
        dev, mnt, fs = line.split()[:3]
        if fs in SKIP_FS or dev in seen or mnt.startswith(("/snap", "/run", "/sys", "/proc", "/dev")):
            continue
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        if total == 0:
            continue
        seen.add(dev)
        free = st.f_bavail * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        out.append({"mount": mnt, "device": dev, "fs": fs, "total": total, "used": used, "free": free})
    return out


def proc_list():
    """{pid: (name, user, ticks, rss, cmdline)}"""
    procs = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            stat = read(f"/proc/{pid}/stat")
            name = stat[stat.index("(") + 1:stat.rindex(")")]
            f = stat[stat.rindex(")") + 2:].split()
            ticks = int(f[11]) + int(f[12])
            rss = int(f[21]) * PAGE_SIZE
            uid = os.stat(f"/proc/{pid}").st_uid
            try:
                cmd = read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
            except OSError:
                cmd = ""
            procs[int(pid)] = (name, uid, ticks, rss, cmd[:200] or f"[{name}]")
        except (OSError, ValueError, IndexError):
            continue
    return procs


_users = {}


def username(uid):
    if uid not in _users:
        _users[uid] = str(uid)
        try:
            for line in read("/etc/passwd").splitlines():
                p = line.split(":")
                if len(p) > 2:
                    _users[int(p[2])] = p[0]
        except OSError:
            pass
    return _users.get(uid, str(uid))


def listening_ports():
    ports = set()
    for path, proto in (("/proc/net/tcp", "tcp"), ("/proc/net/tcp6", "tcp"), ("/proc/net/udp", "udp"), ("/proc/net/udp6", "udp")):
        try:
            lines = read(path).splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            state = f[3]
            if (proto == "tcp" and state != "0A") or (proto == "udp" and state != "07"):
                continue
            addr, port = f[1].rsplit(":", 1)
            if addr.strip("0") == "":
                scope = "public"  # 0.0.0.0 or ::
            elif addr.startswith("7F") or addr.endswith("7F") or addr == "00000000000000000000000001000000":
                scope = "localhost"  # 127.x.x.x (little-endian hex) or ::1
            else:
                scope = "interface"
            ports.add((proto, int(port, 16), scope))
    return sorted(ports, key=lambda p: (p[0], p[1]))


def services():
    try:
        out = subprocess.run(
            ["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain", "--no-pager"],
            capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    res = []
    for line in out.splitlines():
        p = line.split(None, 4)
        if len(p) < 4 or p[2] == "inactive":
            continue  # only show units that are running, exited or failed
        res.append({"unit": p[0].removesuffix(".service"), "active": p[2], "sub": p[3],
                    "desc": p[4] if len(p) > 4 else ""})
    return res


def temperatures():
    out = []
    for z in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        try:
            out.append({"name": read(z / "type").strip(), "c": int(read(z / "temp")) / 1000})
        except (OSError, ValueError):
            pass
    return out


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def quota():
    """Plan usage from quota.py merged with models and running sessions from sessions.py; None if neither runs."""
    q, s = read_json(QUOTA_FILE), read_json(SESSIONS_FILE)
    if q is None and s is None:
        return None
    q = q or {"updated": None, "providers": [{"name": "Claude", "ok": False, "error": "no quota data yet"},
                                             {"name": "Codex", "ok": False, "error": "no quota data yet"}]}
    if s:
        for p in q["providers"]:
            p["model"] = s.get("models", {}).get(p["name"])
        q["sessions"], q["sessions_updated"] = s.get("sessions", []), s.get("updated")
    return q


def os_name():
    try:
        for line in read("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    return "Linux"


def cpu_model():
    for line in read("/proc/cpuinfo").splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return ""


class Sampler(threading.Thread):
    daemon = True

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.history = deque(maxlen=HISTORY)
        self.latest = {}
        self.slow = {"services": [], "ports": [], "filesystems": []}
        self.static = {"hostname": socket.gethostname(), "os": os_name(), "kernel": os.uname().release,
                       "cpu_model": cpu_model(), "cores": os.cpu_count(), "interval": INTERVAL}

    def run(self):
        prev_cpu, prev_net, prev_disk = cpu_times(), net_counters(), disk_counters()
        prev_procs, prev_t = proc_list(), time.monotonic()
        tick = 0
        while True:
            time.sleep(INTERVAL)
            try:
                if tick % 5 == 0:  # every ~10s: slower, less volatile data
                    self.slow = {"services": services(), "ports": listening_ports(), "filesystems": filesystems()}  # noqa
                tick += 1
                now = time.monotonic()
                dt = now - prev_t
                cpu, net, disk, procs = cpu_times(), net_counters(), disk_counters(), proc_list()

                def pct(name):
                    b0, t0, w0 = prev_cpu.get(name, (0, 0, 0))
                    b1, t1, w1 = cpu[name]
                    return round(100 * (b1 - b0) / (t1 - t0), 1) if t1 > t0 else 0.0

                b0, t0, w0 = prev_cpu["cpu"]
                b1, t1, w1 = cpu["cpu"]
                iowait = round(100 * (w1 - w0) / (t1 - t0), 1) if t1 > t0 else 0.0
                cores = [pct(k) for k in cpu if k != "cpu"]
                rx, tx = (net[0] - prev_net[0]) / dt, (net[1] - prev_net[1]) / dt
                ifaces = {n: {"rx": (v[0] - prev_net[2].get(n, v)[0]) / dt, "tx": (v[1] - prev_net[2].get(n, v)[1]) / dt,
                              "rx_total": v[0], "tx_total": v[1]} for n, v in net[2].items()}
                dr, dw = (disk[0] - prev_disk[0]) / dt, (disk[1] - prev_disk[1]) / dt
                mem = meminfo()
                total_ticks = dt * CLK_TCK
                plist = []
                for pid, (name, uid, ticks, rss, cmd) in procs.items():
                    old = prev_procs.get(pid)
                    used = ticks - old[2] if old and old[0] == name else 0
                    plist.append({"pid": pid, "name": name, "user": username(uid),
                                  "cpu": round(100 * used / total_ticks, 1), "rss": rss, "cmd": cmd})
                top_cpu = sorted(plist, key=lambda p: (p["cpu"], p["rss"]), reverse=True)[:12]
                top_mem = sorted(plist, key=lambda p: p["rss"], reverse=True)[:12]
                load = os.getloadavg()
                uptime = float(read("/proc/uptime").split()[0])
                cpu_pct = pct("cpu")
                ts = time.time()
                snap = {
                    **self.static, **self.slow, "time": ts, "uptime": uptime, "load": load,
                    "cpu": cpu_pct, "iowait": iowait, "cores_pct": cores, "mem": mem,
                    "net": {"rx": rx, "tx": tx, "ifaces": ifaces}, "disk_io": {"read": dr, "write": dw},
                    "procs": {"count": len(procs), "top_cpu": top_cpu, "top_mem": top_mem},
                    "temps": temperatures(),
                }
                point = [round(ts, 1), cpu_pct, round(100 * mem["used"] / mem["total"], 1),
                         round(rx), round(tx), round(dr), round(dw), round(load[0], 2)]
                with self.lock:
                    self.latest = snap
                    self.history.append(point)
                prev_cpu, prev_net, prev_disk, prev_procs, prev_t = cpu, net, disk, procs, now
            except Exception as e:  # keep sampling even if one read fails
                print("sample error:", repr(e), flush=True)


SAMPLER = Sampler()
_last_refresh = [0.0]
_refresh_lock = threading.Lock()


def request_quota_refresh():
    """Ask the root collector for fresh numbers. Returns (http code, message)."""
    with _refresh_lock:
        wait = _last_refresh[0] + QUOTA_COOLDOWN - time.monotonic()
        if wait > 0:
            return 429, f"wait {int(wait) + 1}s"
        try:
            QUOTA_TRIGGER.write_text(str(time.time()))
        except OSError as e:
            return 503, f"refresh not available: {e.strerror}"
        _last_refresh[0] = time.monotonic()
        return 202, "refresh requested"


_login_lock = threading.Lock()
_login_pending = None  # {"id", "started" (monotonic), "started_at" (epoch)}
LOGIN_VALID_STATES = {"idle", "starting", "waiting", "success", "error", "cancelled", "expired"}


def empty_login_state():
    return {"id": None, "status": "idle", "url": None, "expires_at": None,
            "account": None, "error": None, "updated": None}


def read_login_state():
    try:
        data = json.loads(LOGIN_STATE.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def normalize_login_state(data, now=None):
    now = time.time() if now is None else now
    st = empty_login_state()
    if isinstance(data, dict):
        if isinstance(data.get("id"), str):
            st["id"] = data["id"]
        if data.get("status") in LOGIN_VALID_STATES:
            st["status"] = data["status"]
        for key in ("url", "account", "error"):
            if isinstance(data.get(key), str):
                st[key] = data[key]
        for key in ("expires_at", "updated"):
            v = data.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                st[key] = v
    if st["status"] == "starting" and (st["updated"] is None or now - st["updated"] > LOGIN_STARTING_STALE):
        st["status"] = "error"
        st["error"] = st["error"] or "login helper stopped responding"
    if st["status"] == "waiting" and st["expires_at"] is not None \
            and now > st["expires_at"] + LOGIN_WAITING_GRACE:
        st["status"] = "expired"
    if st["status"] != "success":
        st["account"] = None
    if st["status"] != "waiting":
        st["url"] = None
    return st


def _codex_login_state_locked():
    global _login_pending
    now = time.time()
    raw = read_login_state()
    file_state = normalize_login_state(raw, now)
    pending = _login_pending
    if pending is not None:
        if raw is not None and raw.get("id") == pending["id"]:
            _login_pending = None
            return file_state
        st = empty_login_state()
        st["id"] = pending["id"]
        st["updated"] = pending.get("started_at")
        if time.monotonic() - pending["started"] <= LOGIN_START_TIMEOUT:
            st["status"] = "starting"
        else:
            st["status"] = "error"
            st["error"] = "login helper did not start"
        return st
    return file_state


def ssh_target():
    """user@host for the port-forward command. The site name may point to a CDN, so use this server's own address."""
    if os.environ.get("SSH_TARGET"):
        return os.environ["SSH_TARGET"]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # UDP connect sends nothing, it only picks the outgoing address
            return "root@" + s.getsockname()[0]
    except OSError:
        return "root@" + socket.gethostname()


def codex_login_state():
    with _login_lock:
        return {**_codex_login_state_locked(), "ssh_target": ssh_target()}


def start_codex_login():
    global _login_pending
    with _login_lock:
        st = _codex_login_state_locked()
        if st["status"] in ("starting", "waiting"):
            return 409, {"message": "a login is already in progress"}
        req_id = secrets.token_hex(8)
        try:
            LOGIN_TRIGGER.write_text(req_id)
        except OSError as e:
            return 503, {"message": f"login not available: {e.strerror or e}"}
        _login_pending = {"id": req_id, "started": time.monotonic(), "started_at": time.time()}
        return 202, {"message": "login started", "id": req_id}


def cancel_codex_login():
    with _login_lock:
        st = _codex_login_state_locked()
        if st["status"] not in ("starting", "waiting") or not st["id"]:
            return 409, {"message": "no login in progress"}
        try:
            LOGIN_CANCEL.write_text(st["id"])
        except OSError as e:
            return 503, {"message": f"cancel not available: {e.strerror or e}"}
        return 202, {"message": "cancel requested"}


INDEX = (BASE / "static" / "index.html").read_bytes()


class Handler(BaseHTTPRequestHandler):
    server_version = "monitor"

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self.send(200, INDEX, "text/html; charset=utf-8")
        if path == "/api/stats":
            with SAMPLER.lock:
                body = json.dumps({**(SAMPLER.latest or {**SAMPLER.static, "warming_up": True}), "quota": quota()})
            return self.send(200, body.encode(), "application/json")
        if path == "/api/history":
            with SAMPLER.lock:
                body = json.dumps({"fields": ["t", "cpu", "mem", "rx", "tx", "read", "write", "load1"],
                                   "points": list(SAMPLER.history)})
            return self.send(200, body.encode(), "application/json")
        if path == "/api/quota":
            return self.send(200, json.dumps(quota()).encode(), "application/json")
        if path == "/api/codex/login":
            return self.send(200, json.dumps(codex_login_state()).encode(), "application/json")
        self.send(404, b"not found", "text/plain")

    do_HEAD = do_GET

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/api/quota/refresh", "/api/codex/login", "/api/codex/login/cancel"):
            return self.send(404, b"not found", "text/plain")
        # a custom header forces a CORS preflight, so other sites cannot trigger this with the user's login
        if self.headers.get("X-Requested-With") != "monitor":
            return self.send(403, b"forbidden", "text/plain")
        if path == "/api/quota/refresh":
            code, msg = request_quota_refresh()
            body = {"message": msg}
        elif path == "/api/codex/login":
            code, body = start_codex_login()
        else:
            code, body = cancel_codex_login()
        self.send(code, json.dumps(body).encode(), "application/json")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    SAMPLER.start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
