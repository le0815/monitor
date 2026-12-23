#!/usr/bin/env python3
"""One-shot Codex login helper for monitor.novaai.art.

Runs as root from monitor-codex-login.service when app.py writes a request id
to LOGIN_TRIGGER. It runs `codex login` with a throw-away CODEX_HOME, publishes
the sign-in link in LOGIN_STATE and replaces CODEX_AUTH only after the login
succeeded; the old login stays active until then. After sign-in OpenAI redirects
the browser to 127.0.0.1:1455, where codex listens, so the user forwards that
port to this server. State writes are atomic (0640, group sysmon); neither the
link nor any secret is ever printed to the journal.
"""
import codecs
import fcntl
import grp
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from quota import jwt_email  # noqa: E402


def env(name, default):
    return os.environ.get(name, default)


TRIGGER = Path(env("LOGIN_TRIGGER", "/run/monitor/codex-login"))
CANCEL = Path(env("LOGIN_CANCEL", env("CANCEL", "/run/monitor/codex-login-cancel")))
STATE = Path(env("LOGIN_STATE", "/var/lib/monitor/codex-login.json"))
WORK = Path(env("WORK", "/var/lib/monitor-codex-login/home"))
CODEX_BIN = env("CODEX_BIN", "/root/n/bin/codex")
CODEX_AUTH = Path(env("CODEX_AUTH", "/root/.codex/auth.json"))

PORT = int(env("LOGIN_PORT", "1455"))  # codex's callback port; the one the user forwards
LOGIN_TIMEOUT = float(env("LOGIN_TIMEOUT", "900"))
PROMPT_TIMEOUT = float(env("CODEX_LOGIN_PROMPT_TIMEOUT", "30"))
LOCK_TIMEOUT = 10
CHECK_SLEEP = 0.2
MAX_OUTPUT = 512 * 1024
ID_RE = re.compile(r"^[0-9a-f]{16}$")
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
LONG_RE = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
KV_RE = re.compile(r"(?i)\b(token|secret|access_token|refresh_token|id_token)=([^\s&,;]+)")

STOP = False


class InstallError(Exception):
    pass


class CancelledLogin(Exception):
    pass


def _on_term(signum, frame):
    global STOP
    STOP = True


def strip_ansi(s):
    return ANSI_RE.sub("", s)


def read_safe(path, max_bytes=64):
    """Read a small regular file without following symlinks; None if unusable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, max_bytes + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        return None
    try:
        return data.decode("ascii").strip()
    except UnicodeDecodeError:
        return None


def read_trigger():
    value = read_safe(TRIGGER, 64)
    return value if value is not None and ID_RE.fullmatch(value) else None


def read_state_file():
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _chgrp_sysmon(fd):
    if os.geteuid() != 0:
        return
    try:
        gid = grp.getgrnam("sysmon").gr_gid
    except KeyError:
        return
    try:
        os.fchown(fd, -1, gid)
    except OSError:
        pass


def write_state(req_id, status, url=None, expires_at=None, account=None, error=None):
    """Atomically replace STATE (0640, group sysmon if possible)."""
    state = {
        "id": req_id,
        "status": status,
        "url": url if status == "waiting" else None,
        "expires_at": expires_at,
        "account": account if status == "success" else None,
        "error": error,
        "updated": time.time(),
    }
    raw = json.dumps(state).encode()
    STATE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".codex-login-", dir=str(STATE.parent))
    try:
        os.fchmod(fd, 0o640)
        _chgrp_sysmon(fd)
        pos = 0
        while pos < len(raw):
            pos += os.write(fd, raw[pos:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, STATE)
        tmp = None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def cleanup_work():
    try:
        if WORK.is_symlink() or (WORK.exists() and not WORK.is_dir()):
            WORK.unlink()
        elif WORK.exists():
            shutil.rmtree(WORK)
    except OSError:
        pass


def wipe_work():
    cleanup_work()
    WORK.parent.mkdir(parents=True, exist_ok=True)
    os.mkdir(WORK, 0o700)
    os.chmod(WORK, 0o700)


def child_env():
    env_ = {k: v for k, v in os.environ.items()
            if k not in ("OPENAI_API_KEY", "DISPLAY", "WAYLAND_DISPLAY") and not k.startswith("CODEX_")}
    env_["CODEX_HOME"] = str(WORK)
    return env_


def port_busy():
    """True if something already listens on the callback port (codex would then stop it or pick another port)."""
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", PORT))
        except OSError:
            return True
    return False


def start_child():
    return subprocess.Popen(
        [CODEX_BIN, "login"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=child_env(), cwd=str(WORK), start_new_session=True, close_fds=True,
    )


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        pass


def stop_child(proc):
    if proc is None:
        return
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + 2
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    _signal_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.stdout.close()
    except (AttributeError, OSError):
        pass


def check_url(candidate):
    """(is the OpenAI sign-in link, its callback goes to PORT on this machine)"""
    try:
        p = urllib.parse.urlsplit(candidate)
        if p.scheme != "https" or p.netloc != "auth.openai.com" or p.path != "/oauth/authorize":
            return False, False
        cb = urllib.parse.urlsplit(urllib.parse.parse_qs(p.query).get("redirect_uri", [""])[0])
        return True, cb.hostname in ("127.0.0.1", "localhost") and cb.port == PORT
    except ValueError:
        return False, False


def scan_prompt(text):
    """(sign-in link or None, error or None) from the codex output so far."""
    for m in URL_RE.finditer(strip_ansi(text)):
        if m.end() == len(m.string):
            break  # may still be incomplete
        is_link, port_ok = check_url(m.group(0))
        if is_link:
            return (m.group(0), None) if port_ok else (None, f"codex did not use callback port {PORT}")
    return None, None


def sanitize_line(s):
    s = strip_ansi(str(s))
    s = URL_RE.sub("[link]", s)
    s = JWT_RE.sub("[token]", s)
    s = KEY_RE.sub("[token]", s)
    s = KV_RE.sub(r"\1=[redacted]", s)
    s = LONG_RE.sub("[token]", s)
    return s.strip()


def short_error(s):
    return (sanitize_line(s) or "login helper failed")[:200]


def failure_message(raw):
    """Last meaningful line codex printed, without links or tokens."""
    for line in reversed(raw.splitlines()):
        s = sanitize_line(line)
        if s and s not in ("[link]", "[token]") and "--device-auth" not in s:
            return s[:200]
    return "codex login failed"


def drive(req_id, proc):
    """Watch the child output and cancel/expiry checks until it exits or must stop."""
    raw = ""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    expires_at = None  # set once the link is published
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    prompt_deadline = time.monotonic() + PROMPT_TIMEOUT

    def result(status, **kw):
        return {"status": status, "output": raw, **kw}

    while True:
        if STOP or read_safe(CANCEL, 64) == req_id:
            return result("cancelled")
        if expires_at is not None:
            if time.time() >= expires_at:
                return result("expired", expires_at=expires_at)
        elif time.monotonic() >= prompt_deadline:
            return result("error", error="codex did not show a sign-in link")

        rc = proc.poll()  # before the read, so output written just before the exit is not lost
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            chunk = b""
        if chunk:
            raw = (raw + decoder.decode(chunk))[-MAX_OUTPUT:]
            if expires_at is None:
                url, error = scan_prompt(raw)
                if error:
                    return result("error", error=error)
                if url:
                    expires_at = time.time() + LOGIN_TIMEOUT
                    write_state(req_id, "waiting", url=url, expires_at=expires_at)
            continue
        if rc is not None:
            return result("exited", returncode=rc)
        time.sleep(CHECK_SLEEP)


def write_temp(directory, data, prefix):
    fd, tmp = tempfile.mkstemp(prefix=prefix, dir=str(directory))
    try:
        os.fchmod(fd, 0o600)
        pos = 0
        while pos < len(data):
            pos += os.write(fd, data[pos:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        return tmp
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write(dest, data):
    tmp = write_temp(dest.parent, data, "." + dest.name + ".")
    try:
        os.replace(tmp, dest)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    fsync_dir(dest.parent)


def check_stop():
    if STOP:
        raise CancelledLogin()


def install_auth():
    """Install WORK/auth.json into CODEX_AUTH and return the account email."""
    work_auth = WORK / "auth.json"
    try:
        raw = work_auth.read_bytes()
    except OSError:
        raise InstallError("codex login did not create auth.json") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise InstallError("codex login returned invalid auth.json") from None
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) \
            or not tokens.get("access_token") or not isinstance(tokens.get("refresh_token"), str) \
            or not tokens.get("refresh_token"):
        raise InstallError("codex login did not return ChatGPT tokens")
    email = jwt_email(tokens.get("id_token"))

    auth_dir = CODEX_AUTH.parent
    if not auth_dir.is_dir():
        raise InstallError("codex auth directory does not exist")
    lock_fd = None
    try:
        try:
            lock_fd = os.open(auth_dir / (CODEX_AUTH.name + ".lock"),
                              os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except OSError:
            lock_fd = None
        if lock_fd is not None:
            deadline = time.monotonic() + LOCK_TIMEOUT
            while True:
                check_stop()
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break  # best effort: go on without the lock
                    time.sleep(0.1)
                except OSError:
                    break
        check_stop()
        try:
            existing = CODEX_AUTH.read_bytes()
        except FileNotFoundError:
            existing = None
        except OSError:
            raise InstallError("could not read the current auth.json") from None
        if existing is not None:
            atomic_write(CODEX_AUTH.with_name(CODEX_AUTH.name + ".prev"), existing)
        check_stop()
        tmp = write_temp(auth_dir, raw, ".codex-auth-")
        try:
            check_stop()
            os.replace(tmp, CODEX_AUTH)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        fsync_dir(auth_dir)
        return email
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


def main():
    global STOP
    req_id = read_trigger()
    if req_id is None:
        return 0
    current = read_state_file()
    if current is not None and current.get("id") == req_id:
        return 0

    STOP = False
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    os.umask(0o077)

    try:
        write_state(req_id, "starting")
    except OSError:
        return 1

    proc = None
    try:
        if STOP:
            write_state(req_id, "cancelled")
            return 0
        if port_busy():
            write_state(req_id, "error", error=f"port {PORT} is already in use on the server, maybe by another codex login")
            return 0
        try:
            wipe_work()
        except OSError as e:
            write_state(req_id, "error", error=short_error(
                f"could not prepare login directory: {e.strerror or e}"))
            return 0
        try:
            proc = start_child()
        except OSError as e:
            write_state(req_id, "error", error=short_error(
                f"could not start codex: {e.strerror or e}"))
            return 0

        res = drive(req_id, proc)
        stop_child(proc)
        proc = None
        status = res["status"]
        if status == "cancelled":
            write_state(req_id, "cancelled")
        elif status == "expired":
            write_state(req_id, "expired", expires_at=res.get("expires_at"))
        elif status == "error":
            write_state(req_id, "error", error=short_error(res.get("error", "codex login failed")))
        elif status == "exited":
            if res["returncode"] != 0:
                write_state(req_id, "error", error=failure_message(res["output"]))
            else:
                try:
                    email = install_auth()
                except CancelledLogin:
                    write_state(req_id, "cancelled")
                except InstallError as e:
                    write_state(req_id, "error", error=short_error(str(e)))
                else:
                    write_state(req_id, "success", account=email)
        return 0
    except CancelledLogin:
        write_state(req_id, "cancelled")
        return 0
    except Exception as e:  # never crash with a half-written state
        try:
            write_state(req_id, "error", error=short_error(f"login helper failed: {e}"))
        except OSError:
            pass
        return 0
    finally:
        if proc is not None:
            stop_child(proc)
        cleanup_work()


if __name__ == "__main__":
    sys.exit(main())
