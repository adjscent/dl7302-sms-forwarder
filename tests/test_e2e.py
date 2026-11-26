"""End-to-end test: mock DL-7302 router + mock Discord webhook."""
import json, os, shutil, subprocess, sys, tempfile, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "dl7302_sms_forwarder.py")

def hexu(s):
    return s.encode("utf-16-be").hex().upper()

ROUTER = {"logged_in": False, "posts": [], "fail_left": "5",
          "cr_version": "DL-7203E_V2.0.0B17_230424", "imei": "356938035643809",
          "msgs": [
    {"id": "1", "number": "+6591234567", "content": hexu("old read msg"), "tag": "0",
     "date": "26,11,20,10,00,00,+32", "received_all_concat_sms": "1"},
    {"id": "2", "number": "DBS", "content": hexu("OTP 123456 😀 中文"), "tag": "1",
     "date": "26,11,27,01,15,07,+32", "received_all_concat_sms": "1"},
    {"id": "3", "number": "+6590000000", "content": hexu("part 1 of 2"), "tag": "1",
     "date": "26,11,27,01,16,00,+32", "received_all_concat_sms": "0"},
    {"id": "4", "number": "+6591111111", "content": hexu("my outgoing"), "tag": "2",
     "date": "26,11,27,01,17,00,+32", "received_all_concat_sms": "1"},
]}
DISCORD = []

class R(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = dict(urllib.parse.parse_qsl(u.query))
        assert u.path == "/reqproc/proc_get", u.path
        cmd = q["cmd"]
        if cmd == "sms_data_total":
            if not ROUTER["logged_in"]: return self._send({"sms_data_total": ""})
            assert q["mem_store"] == "1" and q["tags"] == "10"
            return self._send({"messages": ROUTER["msgs"]})
        out = {}
        for c in cmd.split(","):
            out[c] = {"loginfo": "ok" if ROUTER["logged_in"] else "",
                      "modem_main_state": "modem_init_complete",
                      "psw_fail_num_str": ROUTER["fail_left"], "login_lock_time": "-1",
                      "cr_version": ROUTER["cr_version"], "imei": ROUTER["imei"]}.get(c, "")
        self._send(out)
    def do_POST(self):
        n = int(self.headers["Content-Length"]); f = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        if self.path.startswith("/api/webhooks"):
            assert "DiscordBot" in self.headers["User-Agent"]
            DISCORD.append(json.loads(json.dumps(f) if False else "{}"))
            return
        ROUTER["posts"].append(f)
        g = f["goformId"]
        if g == "LOGIN":
            import base64
            ok = base64.b64decode(f["password"]).decode() == "p@ss=w\"rd"
            ROUTER["logged_in"] = ok
            if not ok: ROUTER["fail_left"] = str(int(ROUTER["fail_left"]) - 1)
            return self._send({"result": "0" if ok else "3"})
        if g == "LOGOUT":
            ROUTER["logged_in"] = False; return self._send({"result": "success"})
        if g == "SET_MSG_READ":
            for i in f["msg_id"].strip(";").split(";"):
                for m in ROUTER["msgs"]:
                    if m["id"] == i: m["tag"] = "0"
            return self._send({"result": "success"})
        if g == "DELETE_SMS":
            ids = f["msg_id"].strip(";").split(";")
            ROUTER["msgs"] = [m for m in ROUTER["msgs"] if m["id"] not in ids]
            return self._send({"result": "success"})
        self._send({"result": "failure"})

class D(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers["Content-Length"]); body = json.loads(self.rfile.read(n))
        assert "DiscordBot" in self.headers.get("User-Agent", "")
        DISCORD.append(body); self.send_response(204); self.end_headers()

def serve(h):
    s = ThreadingHTTPServer(("127.0.0.1", 0), h); threading.Thread(target=s.serve_forever, daemon=True).start(); return s

rs, ds = serve(R), serve(D)
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "c.env")
with open(conf, "w") as fh:
    fh.write("ROUTER_URL=http://127.0.0.1:%d\nROUTER_PASSWORD='p@ss=w\"rd'\n"
             "DISCORD_WEBHOOK_URL=https://x\nSTATE_DIR=%s\nCONCAT_WAIT_SECONDS=0\n" % (rs.server_port, tmp))

def run(*args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROUTER_", "DISCORD_"))}
    env.update({"DL7302_ALLOW_HTTP_WEBHOOK": "1"})
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, SCRIPT, "--config", conf] + list(args),
                       capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr

# discord URL must be https in validate; point at plain-http mock via env override + patch
import re
hook = "http://127.0.0.1:%d/api/webhooks/1/abc" % ds.server_port

def check(c, msg):
    print(("PASS " if c else "FAIL ") + msg)
    if not c: sys.exit(1)

# 1. --check
rc, out = run("--check", env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 0 and "login OK, 4 messages" in out, "--check logs in and lists 4 msgs: " + out)

# 2. first run: forwards unread received (2, 3 with wait=0), skips read #1 and sent #4
ROUTER["logged_in"] = False
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 0, "first run rc=0  " + out.strip().splitlines()[-1])
descs = [e["embeds"][0]["description"] for e in DISCORD]
check(descs == ["OTP 123456 😀 中文", "part 1 of 2"], "forwarded unicode + emoji: %r" % descs)
check(DISCORD[0]["embeds"][0]["title"] == "SMS from DBS", "title has sender")
check("2026-11-27 01:15:07 (UTC+08:00)" == DISCORD[0]["embeds"][0]["fields"][0]["value"], "date parsed")
check(len(DISCORD[1]["embeds"][0]["fields"]) == 3, "incomplete multipart flagged")
check(all(m["tag"] == "0" for m in ROUTER["msgs"] if m["id"] in ("2", "3")), "marked read on router")
check(ROUTER["posts"][-1]["goformId"] == "LOGOUT" and not ROUTER["logged_in"], "logged out after run")

# 3. second run: nothing new -> no dupes
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 0 and len(DISCORD) == 2, "no duplicates on rerun")

# 4. new message arrives
ROUTER["msgs"].append({"id": "5", "number": "+6512345678", "content": hexu("hello\nworld"),
                       "tag": "1", "date": "26,11,27,02,00,00,+32", "received_all_concat_sms": "1"})
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "DELETE_AFTER_FORWARD": "true"})
check(len(DISCORD) == 3 and DISCORD[2]["embeds"][0]["description"] == "hello\nworld", "new SMS forwarded")
check(not any(m["id"] == "5" for m in ROUTER["msgs"]), "DELETE_AFTER_FORWARD deletes on router")

# 5. Discord down -> not marked as forwarded, retried next run
ROUTER["msgs"].append({"id": "6", "number": "x", "content": hexu("retry me"), "tag": "1",
                       "date": "26,11,27,02,05,00,+32", "received_all_concat_sms": "1"})
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": "http://127.0.0.1:1/api/webhooks/x"})
check(len(DISCORD) == 3 and next(m for m in ROUTER["msgs"] if m["id"] == "6")["tag"] == "1",
      "discord failure leaves msg unread")
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(len(DISCORD) == 4 and DISCORD[3]["embeds"][0]["description"] == "retry me", "retried after discord recovers")

# 6. wrong password: one attempt, then never again until password changes
st = json.load(open(os.path.join(tmp, "state.json")))
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "ROUTER_PASSWORD": "wrong"})
check(rc == 3 and ROUTER["fail_left"] == "4", "bad password -> rc 3, one failed attempt")
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "ROUTER_PASSWORD": "wrong"})
check(rc == 3 and ROUTER["fail_left"] == "4", "does NOT retry same bad password (no lockout)")
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 0, "recovers once password fixed")

# 7. low tries left -> refuses
ROUTER["fail_left"] = "2"; ROUTER["logged_in"] = False
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 3 and "refusing" in out, "refuses login when tries left <= 2")


# 8. identity checks - password must never be sent to the wrong device
ROUTER["fail_left"] = "5"; ROUTER["logged_in"] = False
def logins(): return sum(1 for p in ROUTER["posts"] if p.get("goformId") == "LOGIN")
n = logins()
ROUTER["cr_version"] = "ZTE_MF79U_V1.0"
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 3 and "refusing to send the router password" in out and logins() == n,
      "wrong model -> no LOGIN sent")
ROUTER["cr_version"] = ""
rc, out = run("--check", env_extra={"DISCORD_WEBHOOK_URL": hook})
check(rc == 1 and "identity check FAILED" in out and logins() == n, "empty firmware -> --check fails, no LOGIN")
ROUTER["cr_version"] = "DL-7203E_V2.0.0B17_230424"
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "EXPECTED_IMEI": "111111111111111"})
check(rc == 3 and "IMEI" in out and logins() == n, "IMEI mismatch -> no LOGIN sent")
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "EXPECTED_IMEI": "356938035643809"})
check(rc == 0 and logins() == n + 1, "correct model + IMEI -> login proceeds")
rc, out = run("--identify")
check(rc == 0 and json.loads(out.strip())["firmware"].startswith("DL-7203E"), "--identify works")

# 9. non-router device (e.g. a UniFi HTML page) at ROUTER_URL
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(b"<html>UniFi OS</html>")
    do_POST = do_GET
hs = serve(H)
rc, out = run(env_extra={"DISCORD_WEBHOOK_URL": hook, "ROUTER_URL": "http://127.0.0.1:%d" % hs.server_port})
check(rc != 0 and logins() == n + 1, "HTML device -> fails, no LOGIN sent")

print("ALL TESTS PASSED")
shutil.rmtree(tmp)
