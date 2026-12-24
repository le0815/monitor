#!/usr/bin/env python3
"""Tests for codex_login.py, the app login endpoints and quota account switching."""
import base64
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import codex_login  # noqa: E402
import quota  # noqa: E402

REQ_ID = "0123456789abcdef"

FAKE_CODEX = r'''#!{python}
import base64, json, os, sys, time

def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

def id_token(email):
    return b64({{"alg": "none"}}) + "." + b64({{"email": email}}) + ".sig"

def pidfile():
    p = os.environ.get("FAKE_PID_FILE")
    if p:
        with open(p, "w") as f:
            f.write(str(os.getpid()))

def prompt(host="auth.openai.com", port=os.environ["LOGIN_PORT"]):
    # same text as codex-cli 0.180, written in two parts to split the link
    out = ("Starting local login server on http://localhost:" + port + ".\n"
           "If your browser did not open, navigate to this URL to authenticate:\n\n"
           "\x1b[94mhttps://" + host + "/oauth/authorize?response_type=code&redirect_uri=http%3A%2F%2F127.0.0.1%3A"
           + port + "%2Fauth%2Fcallback&state=SECRETSTATE&originator=codex_cli_rs\x1b[0m\n\n"
           "On a remote or headless machine? Use `codex login --device-auth` instead.\n")
    sys.stdout.write(out[:-150])
    sys.stdout.flush()
    time.sleep(0.3)
    sys.stdout.write(out[-150:])
    sys.stdout.flush()

mode = os.environ.get("FAKE_MODE", "success")
home = os.environ.get("CODEX_HOME")

if mode == "success":
    prompt()
    pidfile()
    time.sleep(0.1)
    with open(os.path.join(home, "auth.json"), "w") as f:
        json.dump({{"tokens": {{"access_token": "new-access", "refresh_token": "new-refresh",
                               "id_token": id_token("new@example.com"), "account_id": "acct-new"}}}}, f)
    sys.exit(0)
if mode == "fail":
    sys.stdout.write("\x1b[31mError logging in: sign-in was denied\x1b[0m\n")
    sys.exit(2)
if mode == "fail_link":
    prompt()
    sys.stdout.write("\x1b[31merror: https://auth.openai.com/x?state=SECRETSTATE was rejected\x1b[0m\n")
    sys.exit(3)
if mode == "badurl":
    prompt(host="auth.openai.com.evil.example")
    pidfile()
    time.sleep(30)
    sys.exit(0)
if mode == "wait":
    prompt()
    pidfile()
    time.sleep(30)
    sys.exit(0)
if mode == "otherport":
    prompt(port="1")
    pidfile()
    time.sleep(30)
    sys.exit(0)
if mode == "badtokens":
    prompt()
    pidfile()
    time.sleep(0.1)
    with open(os.path.join(home, "auth.json"), "w") as f:
        json.dump({{"tokens": {{"access_token": "only-access"}}}}, f)
    sys.exit(0)
sys.exit(4)
'''

OLD_AUTH = b'{"tokens":{"access_token":"old-access","refresh_token":"old-refresh","account_id":"acct-old"}}'


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_jwt(payload):
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'none'})}.{enc(payload)}.sig"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def wait_for(predicate, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class CodexLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex-login-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.port = free_port()
        self.trigger = self.tmp / "codex-login"
        self.cancel = self.tmp / "codex-login-cancel"
        self.state = self.tmp / "var" / "codex-login.json"
        self.state.parent.mkdir()
        self.work = self.tmp / "work" / "home"
        self.work.parent.mkdir()
        self.auth_dir = self.tmp / "codex"
        self.auth_dir.mkdir()
        self.auth = self.auth_dir / "auth.json"
        self.auth.write_bytes(OLD_AUTH)
        os.chmod(self.auth, 0o600)
        self.fake = self.tmp / "fake-codex"
        self.fake.write_text(FAKE_CODEX.format(python=sys.executable))
        os.chmod(self.fake, 0o755)

    def env(self, fake_mode, **extra):
        e = os.environ.copy()
        e.update({
            "LOGIN_TRIGGER": str(self.trigger),
            "LOGIN_CANCEL": str(self.cancel),
            "LOGIN_STATE": str(self.state),
            "WORK": str(self.work),
            "CODEX_BIN": str(self.fake),
            "CODEX_AUTH": str(self.auth),
            "FAKE_MODE": fake_mode,
            "LOGIN_PORT": str(self.port),
        })
        e.update(extra)
        return e

    def run_helper(self, fake_mode, timeout=10, **extra):
        return subprocess.run(
            [sys.executable, str(ROOT / "codex_login.py")], env=self.env(fake_mode, **extra),
            cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)

    def start_helper(self, fake_mode, **extra):
        return subprocess.Popen(
            [sys.executable, str(ROOT / "codex_login.py")], env=self.env(fake_mode, **extra),
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def read_state(self):
        return json.loads(self.state.read_text())

    def write_trigger(self, value=REQ_ID):
        self.trigger.write_text(value)

    def test_success_replaces_auth_and_keeps_prev(self):
        self.write_trigger()
        r = self.run_helper("success")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("SECRETSTATE", r.stdout + r.stderr)
        self.assertNotIn("new-access", r.stdout + r.stderr)

        st = self.read_state()
        self.assertEqual(st["id"], REQ_ID)
        self.assertEqual(st["status"], "success")
        self.assertEqual(st["account"], "new@example.com")
        self.assertIsNone(st["url"])
        self.assertIsNone(st["error"])
        self.assertIsInstance(st["updated"], (int, float))
        self.assertEqual(mode(self.state), 0o640)

        new_auth = self.auth.read_bytes()
        self.assertEqual(json.loads(new_auth)["tokens"]["access_token"], "new-access")
        self.assertEqual(json.loads(new_auth)["tokens"]["refresh_token"], "new-refresh")
        prev = self.auth_dir / "auth.json.prev"
        self.assertEqual(prev.read_bytes(), OLD_AUTH)
        self.assertEqual(mode(self.auth), 0o600)
        self.assertEqual(mode(prev), 0o600)
        self.assertFalse(self.work.exists())
        self.assertTrue((self.auth_dir / "auth.json.lock").exists())

    def test_duplicate_request_id_exits_quietly(self):
        self.write_trigger()
        self.state.write_text(json.dumps({"id": REQ_ID, "status": "success", "account": "x@example.com",
                                          "updated": time.time()}))
        before = self.state.read_bytes()
        r = self.run_helper("success")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_failure_reports_error_and_redacts_link(self):
        self.write_trigger("abcdef0123456789")
        r = self.run_helper("fail")
        self.assertEqual(r.returncode, 0)
        st = self.read_state()
        self.assertEqual(st["id"], "abcdef0123456789")
        self.assertEqual(st["status"], "error")
        self.assertEqual(st["error"], "Error logging in: sign-in was denied")
        self.assertIsNone(st["url"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse((self.auth_dir / "auth.json.prev").exists())
        self.assertFalse(self.work.exists())

        self.trigger.write_text("1111222233334444")
        r = self.run_helper("fail_link")
        self.assertEqual(r.returncode, 0)
        st = self.read_state()
        self.assertEqual(st["status"], "error")
        self.assertNotIn("SECRETSTATE", st["error"])
        self.assertIn("[link]", st["error"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_missing_tokens_is_error(self):
        self.write_trigger("2222333344445555")
        r = self.run_helper("badtokens")
        self.assertEqual(r.returncode, 0)
        st = self.read_state()
        self.assertEqual(st["status"], "error")
        self.assertIn("tokens", st["error"])
        self.assertIsNone(st["account"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse((self.auth_dir / "auth.json.prev").exists())
        self.assertFalse(self.work.exists())

    def test_cancel_kills_child_and_writes_cancelled(self):
        pid_file = self.tmp / "child.pid"
        self.write_trigger()
        p = self.start_helper("wait", FAKE_PID_FILE=str(pid_file))
        try:
            self.assertTrue(wait_for(lambda: self.state.exists() and self.read_state().get("status") == "waiting"))
            st = self.read_state()
            self.assertTrue(st["url"].startswith("https://auth.openai.com/oauth/authorize?"))
            self.assertTrue(st["url"].endswith("&originator=codex_cli_rs"))  # complete, although it came in two parts
            self.assertGreater(st["expires_at"], time.time() + 60)
            self.assertTrue(wait_for(pid_file.exists))
            child_pid = int(pid_file.read_text())
            self.cancel.write_text(REQ_ID)
            out, err = p.communicate(timeout=5)
            self.assertEqual(p.returncode, 0)
            self.assertNotIn("SECRETSTATE", out + err)
            self.assertTrue(wait_for(lambda: not Path(f"/proc/{child_pid}").exists()))
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        st = self.read_state()
        self.assertEqual(st["status"], "cancelled")
        self.assertIsNone(st["url"])
        self.assertIsNone(st["account"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_expiry_kills_child(self):
        pid_file = self.tmp / "child.pid"
        self.write_trigger("3333444455556666")
        r = self.run_helper("wait", LOGIN_TIMEOUT="0.5", FAKE_PID_FILE=str(pid_file))
        self.assertEqual(r.returncode, 0)
        st = self.read_state()
        self.assertEqual(st["id"], "3333444455556666")
        self.assertEqual(st["status"], "expired")
        self.assertIsNotNone(st["expires_at"])
        self.assertIsNone(st["url"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())
        if pid_file.exists():
            child_pid = int(pid_file.read_text())
            self.assertTrue(wait_for(lambda: not Path(f"/proc/{child_pid}").exists()))

    def test_bad_url_host_is_rejected(self):
        self.write_trigger("4444555566667777")
        r = self.run_helper("badurl", CODEX_LOGIN_PROMPT_TIMEOUT="1")
        self.assertEqual(r.returncode, 0)
        st = self.read_state()
        self.assertEqual(st["status"], "error")
        self.assertIsNone(st["url"])
        self.assertIn("sign-in link", st["error"])
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_sigterm_cleans_up_and_writes_cancelled(self):
        pid_file = self.tmp / "child.pid"
        self.write_trigger("5555666677778888")
        p = self.start_helper("wait", FAKE_PID_FILE=str(pid_file))
        try:
            self.assertTrue(wait_for(lambda: self.state.exists() and self.read_state().get("status") == "waiting"))
            self.assertTrue(wait_for(pid_file.exists))
            child_pid = int(pid_file.read_text())
            p.terminate()
            p.wait(timeout=5)
            self.assertEqual(p.returncode, 0)
            self.assertTrue(wait_for(lambda: not Path(f"/proc/{child_pid}").exists()))
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            if p.stdout:
                p.stdout.close()
            if p.stderr:
                p.stderr.close()
        st = self.read_state()
        self.assertEqual(st["status"], "cancelled")
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_invalid_trigger_id_exits_quietly(self):
        before_state = {"id": "ffffffffffffffff", "status": "success", "account": "old@example.com",
                        "updated": time.time()}
        self.state.write_text(json.dumps(before_state))
        self.write_trigger("not-a-valid-id")
        r = self.run_helper("success")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertEqual(r.stderr, "")
        self.assertEqual(self.read_state()["id"], "ffffffffffffffff")
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_symlink_trigger_is_rejected(self):
        self.state.write_text(json.dumps({"id": "eeeeeeeeeeeeeeee", "status": "idle"}))
        real = self.tmp / "real-trigger"
        real.write_text(REQ_ID)
        os.symlink(real, self.trigger)
        r = self.run_helper("success")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.read_state()["id"], "eeeeeeeeeeeeeeee")
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)
        self.assertFalse(self.work.exists())

    def test_other_callback_port_is_rejected(self):
        self.write_trigger()
        self.run_helper("otherport")
        st = self.read_state()
        self.assertEqual(st["status"], "error")
        self.assertIn("callback port", st["error"])
        self.assertIsNone(st["url"])

    def test_busy_port_is_error_and_codex_not_started(self):
        pid_file = self.tmp / "child.pid"
        self.write_trigger()
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.port))
            s.listen()
            self.run_helper("success", FAKE_PID_FILE=str(pid_file))
        st = self.read_state()
        self.assertEqual(st["status"], "error")
        self.assertIn("already in use", st["error"])
        self.assertFalse(pid_file.exists())
        self.assertEqual(self.auth.read_bytes(), OLD_AUTH)

    def test_check_url(self):
        ok = "?redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fauth%2Fcallback"
        path = "/oauth/authorize"
        with mock.patch.object(codex_login, "PORT", 1455):
            self.assertEqual(codex_login.check_url("https://auth.openai.com" + path + ok), (True, True))
            self.assertEqual(codex_login.check_url("https://auth.openai.com" + path + ok.replace("1455", "1457")),
                             (True, False))
            for bad in ("http://auth.openai.com", "https://auth.openai.com.evil.example",
                        "https://auth.openai.com@evil.example"):
                self.assertEqual(codex_login.check_url(bad + path + ok), (False, False))


class AppLoginEndpointsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex-app-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.saved = {
            "LOGIN_TRIGGER": app.LOGIN_TRIGGER,
            "LOGIN_CANCEL": app.LOGIN_CANCEL,
            "LOGIN_STATE": app.LOGIN_STATE,
            "_login_pending": app._login_pending,
        }
        app.LOGIN_TRIGGER = self.tmp / "codex-login"
        app.LOGIN_CANCEL = self.tmp / "codex-login-cancel"
        app.LOGIN_STATE = self.tmp / "codex-login.json"
        app._login_pending = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for key, value in self.saved.items():
            setattr(app, key, value)

    def request(self, method, path, header=False):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        if header:
            req.add_header("X-Requested-With", "monitor")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read()
                return r.status, json.loads(body) if body.startswith(b"{") else body
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                body = json.loads(body)
            except ValueError:
                pass
            return e.code, body

    def write_state(self, **fields):
        state = {"id": REQ_ID, "status": "waiting", "url": None, "expires_at": None,
                 "account": None, "error": None, "updated": time.time()}
        state.update(fields)
        app.LOGIN_STATE.write_text(json.dumps(state))

    def test_post_requires_header(self):
        code, _ = self.request("POST", "/api/codex/login")
        self.assertEqual(code, 403)
        self.assertFalse(app.LOGIN_TRIGGER.exists())
        code, _ = self.request("POST", "/api/codex/login/cancel")
        self.assertEqual(code, 403)
        self.assertFalse(app.LOGIN_CANCEL.exists())
        code, _ = self.request("POST", "/api/quota/refresh")
        self.assertEqual(code, 403)

    def test_idle_start_conflict_cancel_and_waiting(self):
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "idle")
        self.assertIsNone(body["id"])

        code, body = self.request("POST", "/api/codex/login/cancel", header=True)
        self.assertEqual(code, 409)

        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 202)
        req_id = body["id"]
        self.assertRegex(req_id, r"^[0-9a-f]{16}$")
        self.assertEqual(app.LOGIN_TRIGGER.read_text(), req_id)

        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["id"], req_id)
        self.assertEqual(body["status"], "starting")
        self.assertIsNone(body["url"])

        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 409)

        code, body = self.request("POST", "/api/codex/login/cancel", header=True)
        self.assertEqual(code, 202)
        self.assertEqual(app.LOGIN_CANCEL.read_text(), req_id)

        self.write_state(id=req_id, status="waiting", url="https://auth.openai.com/codex/device",
                         expires_at=time.time() + 300, updated=time.time())
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "waiting")
        self.assertEqual(body["url"], "https://auth.openai.com/codex/device")
        code, _ = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 409)

        self.write_state(id=req_id, status="success", account="new@example.com",
                         url="https://auth.openai.com/stale", code="STALE-CODE", updated=time.time())
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["account"], "new@example.com")
        self.assertIsNone(body["url"])
        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 202)
        self.assertNotEqual(body["id"], req_id)

    def test_stale_states_and_pending_timeout(self):
        self.write_state(status="waiting", url="https://auth.openai.com/codex/device",
                         expires_at=time.time() - 11, updated=time.time())
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "expired")
        self.assertIsNone(body["url"])
        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 202)

        # state file: starting older than 60 s is an error and allows a new start
        app._login_pending = None
        self.write_state(id="aaaaaaaaaaaaaaaa", status="starting",
                         url="https://auth.openai.com/ignored", updated=time.time() - 61)
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "error")
        self.assertIsNone(body["url"])
        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 202)
        pending_id = body["id"]

        # pending id not picked up by the helper within 20 s -> error
        app._login_pending["started"] -= 25
        code, body = self.request("GET", "/api/codex/login")
        self.assertEqual(code, 200)
        self.assertEqual(body["id"], pending_id)
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["error"], "login helper did not start")
        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 202)

    def test_trigger_write_failure_is_503(self):
        app.LOGIN_TRIGGER = self.tmp / "missing" / "codex-login"
        code, body = self.request("POST", "/api/codex/login", header=True)
        self.assertEqual(code, 503)
        self.assertIn("message", body)
        self.assertIsNone(app._login_pending)

    def test_refresh_endpoint_still_works(self):
        app._last_refresh[0] = 0.0
        old_trigger = app.QUOTA_TRIGGER
        app.QUOTA_TRIGGER = self.tmp / "quota-refresh"
        try:
            code, body = self.request("POST", "/api/quota/refresh", header=True)
            self.assertEqual(code, 202)
            self.assertEqual(body, {"message": "refresh requested"})
            code, body = self.request("POST", "/api/quota/refresh", header=True)
            self.assertEqual(code, 429)
            self.assertIn("wait", body["message"])
        finally:
            app.QUOTA_TRIGGER = old_trigger


class QuotaAccountSwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="quota-account-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = self.tmp / "quota.json"
        self.auth = self.tmp / "auth.json"

    def write_auth(self, account_id, email):
        tokens = {"access_token": "access", "refresh_token": "refresh", "account_id": account_id}
        if email is not None:
            tokens["id_token"] = make_jwt({"email": email})
        self.auth.write_text(json.dumps({"tokens": tokens}))

    def current_key(self):
        with mock.patch.object(quota, "CODEX_AUTH", self.auth):
            return quota.codex_account()

    def write_quota(self, codex_entry):
        self.out.write_text(json.dumps({"updated": time.time(), "providers": [
            {"name": "Claude", "ok": True, "plan": "max", "windows": [], "fetched_at": time.time()},
            codex_entry]}))

    def run_main(self, fake_codex):
        claude = lambda: {"name": "Claude", "plan": "max", "windows": [], "limit_reached": False}  # noqa: E731
        with mock.patch.object(quota, "OUT", self.out), \
                mock.patch.object(quota, "CODEX_AUTH", self.auth), \
                mock.patch.object(quota, "claude", claude), \
                mock.patch.object(quota, "codex", fake_codex):
            quota.main()
        return json.loads(self.out.read_text())

    def test_jwt_email_and_account_key(self):
        self.write_auth("acct-a", "a@example.com")
        key_a, email_a = self.current_key()
        self.assertEqual(email_a, "a@example.com")
        self.assertEqual(len(key_a), 16)
        self.write_auth("acct-b", "b@example.com")
        key_b, email_b = self.current_key()
        self.assertEqual(email_b, "b@example.com")
        self.assertNotEqual(key_a, key_b)
        self.assertIsNone(quota.jwt_email("not-a-jwt"))

    def test_account_only_when_available(self):
        def fake_codex():
            return {"name": "Codex", "plan": "plus", "windows": []}
        self.write_auth("acct-a", None)
        self.write_quota({"name": "Codex"})
        self.assertNotIn("account", self.run_main(fake_codex)["providers"][1])

    def test_account_switch_invalidates_cache_and_backoff(self):
        self.write_auth("acct-a", "a@example.com")
        key_a, _ = self.current_key()
        self.write_auth("acct-b", "b@example.com")
        key_b, _ = self.current_key()
        old = {"name": "Codex", "ok": True, "plan": "pro", "windows": [{"label": "5-hour", "used": 90}],
               "limit_reached": False, "account": "a@example.com", "account_key": key_a,
               "fetched_at": time.time(), "retry_at": time.time() + 1000}
        self.write_quota(old)
        calls = []

        def fake_codex():
            calls.append(1)
            return {"name": "Codex", "plan": "plus", "windows": [{"label": "5-hour", "used": 10}],
                    "limit_reached": False, "account": "b@example.com"}

        data = self.run_main(fake_codex)
        self.assertEqual(len(calls), 1)
        providers = {p["name"]: p for p in data["providers"]}
        codex_entry = providers["Codex"]
        self.assertTrue(codex_entry["ok"])
        self.assertEqual(codex_entry["plan"], "plus")
        self.assertEqual(codex_entry["account"], "b@example.com")
        self.assertEqual(codex_entry["windows"], [{"label": "5-hour", "used": 10}])
        self.assertEqual(codex_entry["account_key"], key_b)
        self.assertNotIn("account_key", providers["Claude"])

    def test_account_switch_failure_drops_old_windows(self):
        self.write_auth("acct-a", "a@example.com")
        key_a, _ = self.current_key()
        self.write_auth("acct-b", "b@example.com")
        key_b, _ = self.current_key()
        old = {"name": "Codex", "ok": True, "plan": "pro", "windows": [{"label": "5-hour", "used": 90}],
               "limit_reached": False, "account": "a@example.com", "account_key": key_a,
               "fetched_at": time.time(), "retry_at": time.time() + 1000}
        self.write_quota(old)

        def failing_codex():
            raise RuntimeError("boom")

        data = self.run_main(failing_codex)
        codex_entry = {p["name"]: p for p in data["providers"]}["Codex"]
        self.assertFalse(codex_entry["ok"])
        self.assertEqual(codex_entry["error"], "boom")
        self.assertNotIn("windows", codex_entry)
        self.assertEqual(codex_entry["account"], "b@example.com")
        self.assertEqual(codex_entry["account_key"], key_b)

    def test_same_account_failure_keeps_windows_and_account(self):
        self.write_auth("acct-a", "a@example.com")
        key_a, _ = self.current_key()
        old = {"name": "Codex", "ok": True, "plan": "pro", "windows": [{"label": "5-hour", "used": 90}],
               "limit_reached": False, "account": "a@example.com", "account_key": key_a,
               "fetched_at": time.time() - 120}
        self.write_quota(old)

        def failing_codex():
            raise RuntimeError("temporary")

        data = self.run_main(failing_codex)
        codex_entry = {p["name"]: p for p in data["providers"]}["Codex"]
        self.assertFalse(codex_entry["ok"])
        self.assertEqual(codex_entry["error"], "temporary")
        self.assertEqual(codex_entry["windows"], [{"label": "5-hour", "used": 90}])
        self.assertEqual(codex_entry["account"], "a@example.com")
        self.assertEqual(codex_entry["account_key"], key_a)

    def test_old_entry_without_account_key_is_same_account(self):
        self.write_auth("acct-b", "b@example.com")
        key_b, _ = self.current_key()
        old = {"name": "Codex", "ok": True, "plan": "pro", "windows": [{"label": "5-hour", "used": 42}],
               "limit_reached": False, "account": "old@example.com", "fetched_at": time.time()}
        self.write_quota(old)
        calls = []

        def fake_codex():
            calls.append(1)
            return {"name": "Codex", "plan": "plus", "windows": [], "limit_reached": False}

        data = self.run_main(fake_codex)
        self.assertEqual(calls, [])
        codex_entry = {p["name"]: p for p in data["providers"]}["Codex"]
        self.assertTrue(codex_entry["ok"])
        self.assertEqual(codex_entry["windows"], [{"label": "5-hour", "used": 42}])
        self.assertEqual(codex_entry["account"], "b@example.com")
        self.assertEqual(codex_entry["account_key"], key_b)


if __name__ == "__main__":
    unittest.main()
