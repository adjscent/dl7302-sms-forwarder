#!/usr/bin/env python3
"""
DL-7302E SMS -> Discord forwarder.

Polls a Prolink DL-7302 / DL-7302E LTE router (ZTE-style "4G Hostless Modem"
web UI, GoAhead "Demo-Webs" server) for received SMS and posts new ones to a
Discord webhook. Designed to be run every few minutes by a systemd timer.

Python 3.7+ standard library only (runs on a stock Raspberry Pi OS install).

Router API (reverse-engineered from the router's own js/service.js):
  GET  /reqproc/proc_get   ?isTest=false&cmd=<fields>[&multi_data=1]
  POST /reqproc/proc_post  isTest=false&goformId=<ACTION>&...
  LOGIN         username=b64(user) password=b64(pass)  -> result "0"/"4" = ok
  sms_data_total page, data_per_page, mem_store=1, tags=10, order_by
  SET_MSG_READ  msg_id="1;2;" tag=0
  DELETE_SMS    msg_id="1;2;"
Sessions are tied to the client IP; there is no cookie or CSRF token.
SMS content is hex-encoded UTF-16BE.
"""

import argparse
import base64
import hashlib
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"
log = logging.getLogger("dl7302-sms")

# SMS "tag" values used by the router firmware
TAG_READ = "0"
TAG_UNREAD = "1"
TAG_SENT = "2"
TAG_SEND_FAILED = "3"
TAG_DRAFT = "4"
RECEIVED_TAGS = (TAG_READ, TAG_UNREAD)


class RouterError(Exception):
    pass


class LoginRefused(RouterError):
    """Login must not be retried automatically (bad password / lockout risk)."""


class NotTheRouter(LoginRefused):
    """Device at ROUTER_URL is not the expected Prolink router; never send it the password."""


# --------------------------------------------------------------------------
# Config / state
# --------------------------------------------------------------------------

def env_bool(name, default):
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def load_env_file(path):
    """Minimal KEY=VALUE loader (used when running by hand, outside systemd)."""
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            os.environ.setdefault(k, v)


class Config:
    def __init__(self):
        self.router_url = os.environ.get("ROUTER_URL", "http://192.168.1.1").rstrip("/")
        self.username = os.environ.get("ROUTER_USERNAME", "admin")
        self.password = os.environ.get("ROUTER_PASSWORD", "")
        self.webhook = os.environ.get("DISCORD_WEBHOOK_URL", "")
        self.mark_read = env_bool("MARK_READ", True)
        self.delete_after = env_bool("DELETE_AFTER_FORWARD", False)
        self.forward_existing = env_bool("FORWARD_EXISTING_ON_FIRST_RUN", False)
        self.mention = os.environ.get("DISCORD_MENTION", "").strip()
        self.state_dir = os.environ.get("STATE_DIRECTORY") or os.environ.get(
            "STATE_DIR", "/var/lib/dl7302-sms")
        self.min_login_tries = int(os.environ.get("MIN_LOGIN_TRIES_LEFT", "2"))
        self.concat_wait = int(os.environ.get("CONCAT_WAIT_SECONDS", "900"))
        self.timeout = int(os.environ.get("HTTP_TIMEOUT", "15"))
        self.alert_after_failures = int(os.environ.get("ALERT_AFTER_FAILURES", "30"))
        self.logout_after = env_bool("LOGOUT_AFTER_RUN", True)
        # Identity check done before any login (password is never sent otherwise)
        self.expected_models = [m.strip().upper() for m in os.environ.get(
            "EXPECTED_MODELS", "DL-7203E,DL-7302").split(",") if m.strip()]
        self.expected_imei = os.environ.get("EXPECTED_IMEI", "").strip()

    def validate(self, need_webhook=True):
        errs = []
        if not self.password:
            errs.append("ROUTER_PASSWORD is not set")
        if need_webhook and not (self.webhook.startswith("https://") or (
                os.environ.get("DL7302_ALLOW_HTTP_WEBHOOK") == "1"
                and self.webhook.startswith("http://"))):
            errs.append("DISCORD_WEBHOOK_URL is not set (must start with https://)")
        return errs

    def password_fingerprint(self):
        return hashlib.sha256(("dl7302:" + self.password).encode()).hexdigest()[:16]


class State:
    MAX_IDS = 2000

    def __init__(self, path):
        self.path = path
        self.data = {"initialized": False, "forwarded": [], "pending": {},
                     "bad_password_fp": None, "failures": 0, "alerted": False}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    self.data.update(json.load(fh))
            except (OSError, ValueError) as e:
                log.warning("state file unreadable (%s), starting fresh", e)

    @property
    def forwarded(self):
        return set(self.data["forwarded"])

    def add_forwarded(self, sms_id):
        ids = self.data["forwarded"]
        if sms_id not in ids:
            ids.append(sms_id)
        self.data["forwarded"] = ids[-self.MAX_IDS:]
        self.data["pending"].pop(sms_id, None)

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            raise RouterError("cannot write state file %s: %s" % (self.path, e))


# --------------------------------------------------------------------------
# Router client
# --------------------------------------------------------------------------

def b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def decode_sms_content(hexstr):
    """Router stores text as hex UTF-16BE (4 hex chars per code unit)."""
    if not hexstr:
        return ""
    h = "".join(c for c in hexstr if c in "0123456789abcdefABCDEF")
    if len(h) % 4 == 0:
        try:
            units = [h[i:i + 4] for i in range(0, len(h), 4)]
            # web UI drops NUL and TAB code units
            units = [u for u in units if u.upper() not in ("0000", "0009")]
            return bytes.fromhex("".join(units)).decode("utf-16-be", errors="replace")
        except ValueError:
            pass
    return hexstr  # not hex - return as-is


def parse_sms_date(raw):
    """'26,11,27,01,15,07,+32' -> '2026-11-27 01:15:07 (+08:00)'"""
    if not raw:
        return ""
    parts = raw.replace(";", ",").split(",")
    if len(parts) < 6:
        return raw
    try:
        yy, mo, dd, hh, mi, ss = (int(p) for p in parts[:6])
    except ValueError:
        return raw
    out = "20%02d-%02d-%02d %02d:%02d:%02d" % (yy, mo, dd, hh, mi, ss)
    if len(parts) > 6 and parts[6].strip():
        tz = parts[6].strip()
        try:
            q = int(tz)  # usually quarter-hours, e.g. +32 = +08:00
            if abs(q) > 14:  # quarters
                mins = q * 15
            else:            # hours
                mins = q * 60
            sign = "+" if mins >= 0 else "-"
            out += " (UTC%s%02d:%02d)" % (sign, abs(mins) // 60, abs(mins) % 60)
        except ValueError:
            pass
    return out


class Router:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg.router_url
        self.headers = {
            "Referer": self.base + "/index.html",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "User-Agent": "dl7302-sms-forwarder/" + VERSION,
        }

    def _req(self, path, params=None, post=False):
        params = dict(params or {})
        params.setdefault("isTest", "false")
        if post:
            data = urllib.parse.urlencode(params).encode()
            req = urllib.request.Request(self.base + path, data=data, headers=dict(
                self.headers, **{"Content-Type":
                                 "application/x-www-form-urlencoded; charset=UTF-8"}))
        else:
            params["_"] = str(int(time.time() * 1000))
            req = urllib.request.Request(
                self.base + path + "?" + urllib.parse.urlencode(params),
                headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError) as e:
            raise RouterError("router request %s failed: %s" % (path, e))
        try:
            return json.loads(body)
        except ValueError:
            raise RouterError("router returned non-JSON for %s: %r" % (path, body[:200]))

    def get(self, cmd, multi=False, **extra):
        p = {"cmd": cmd}
        if multi:
            p["multi_data"] = "1"
        p.update(extra)
        return self._req("/reqproc/proc_get", p)

    def post(self, goform_id, **fields):
        fields["goformId"] = goform_id
        return self._req("/reqproc/proc_post", fields, post=True)

    # -- identity -------------------------------------------------------------
    def identify(self):
        """Unauthenticated: firmware string (starts with the model) + IMEI."""
        r = self.get("cr_version,imei,modem_main_state", multi=True)
        if not isinstance(r, dict) or "cr_version" not in r:
            raise NotTheRouter("device at %s does not speak the Prolink/ZTE web API"
                               % self.base)
        return {"firmware": (r.get("cr_version") or "").strip(),
                "imei": (r.get("imei") or "").strip(),
                "modem_state": r.get("modem_main_state", "")}

    def verify_identity(self):
        ident = self.identify()
        fw = ident["firmware"].upper()
        models = self.cfg.expected_models
        if not fw or not any(fw.startswith(m) for m in models):
            raise NotTheRouter(
                "device at %s reports firmware %r, expected a Prolink %s; refusing "
                "to send the router password" % (self.base, ident["firmware"] or "(none)",
                                                  "/".join(models)))
        if self.cfg.expected_imei and ident["imei"] != self.cfg.expected_imei:
            raise NotTheRouter(
                "device at %s has IMEI %r, expected %r; refusing to send the router "
                "password" % (self.base, ident["imei"] or "(none)", self.cfg.expected_imei))
        log.debug("router identity ok: %s imei=%s", ident["firmware"], ident["imei"])
        return ident

    # -- auth ---------------------------------------------------------------
    def logged_in(self):
        return self.get("loginfo", multi=True).get("loginfo") == "ok"

    def login_status(self):
        return self.get("modem_main_state,psw_fail_num_str,login_lock_time,loginfo",
                        multi=True)

    def login(self):
        self.verify_identity()  # must pass before the password leaves this host
        st = self.login_status()
        if st.get("loginfo") == "ok":
            return
        tries = st.get("psw_fail_num_str") or "5"
        lock = st.get("login_lock_time") or "-1"
        try:
            tries_left = int(tries)
        except ValueError:
            tries_left = 5
        if lock not in ("", "-1", "0"):
            raise LoginRefused("router login is locked for %ss" % lock)
        if tries_left <= self.cfg.min_login_tries:
            raise LoginRefused(
                "only %d router login attempts left; refusing to try (fix the "
                "password, then log in once via the web UI to reset the counter)"
                % tries_left)
        res = self.post("LOGIN", username=b64(self.cfg.username),
                        password=b64(self.cfg.password))
        code = str(res.get("result"))
        if code in ("0", "4"):
            log.info("logged in to router")
            return
        if code == "3":
            raise LoginRefused("router rejected the password (bad password)")
        if code == "2":
            raise RouterError("router reports another user is logged in (duplicateUser)")
        raise RouterError("router login failed, result=%r" % code)

    # -- sms ----------------------------------------------------------------
    def list_sms(self, per_page=500):
        res = self.get("sms_data_total", page="0", data_per_page=str(per_page),
                       mem_store="1", tags="10", order_by="order by id desc")
        msgs = res.get("messages")
        if msgs is None:
            if res.get("sms_data_total", None) == "":
                raise RouterError("empty sms_data_total (session not authenticated?)")
            return []
        return msgs

    def set_read(self, ids):
        if not ids:
            return True
        r = self.post("SET_MSG_READ", msg_id=";".join(ids) + ";", tag="0")
        return r.get("result") == "success"

    def delete(self, ids):
        if not ids:
            return True
        r = self.post("DELETE_SMS", msg_id=";".join(ids) + ";", notCallback="true")
        return r.get("result") == "success"

    def logout(self):
        try:
            self.post("LOGOUT")
        except RouterError as e:
            log.debug("logout failed: %s", e)


# --------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------

def discord_post(webhook, payload, timeout=15, attempts=4):
    data = json.dumps(payload).encode("utf-8")
    for i in range(attempts):
        req = urllib.request.Request(webhook, data=data, headers={
            "Content-Type": "application/json",
            # Discord/Cloudflare rejects the default Python-urllib UA
            "User-Agent": "DiscordBot (dl7302-sms-forwarder, %s)" % VERSION,
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
                return True
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                try:
                    wait = float(json.loads(body).get("retry_after", 2))
                except ValueError:
                    wait = 2.0
                log.warning("discord rate limited, waiting %.1fs", wait)
                time.sleep(min(wait, 30) + 0.25)
                continue
            if 500 <= e.code < 600 and i < attempts - 1:
                time.sleep(2 * (i + 1))
                continue
            log.error("discord webhook HTTP %s: %s", e.code, body[:300])
            return False
        except (urllib.error.URLError, OSError) as e:
            log.warning("discord webhook error: %s", e)
            if i < attempts - 1:
                time.sleep(2 * (i + 1))
                continue
            return False
    return False


def sms_payload(msg, cfg):
    body = msg["text"] or "(empty message)"
    if len(body) > 4000:
        body = body[:4000] + "\n…(truncated)"
    embed = {
        "title": "SMS from %s" % (msg["number"] or "unknown"),
        "description": body,
        "color": 0x2B90D9,
        "fields": [{"name": "Received", "value": msg["date"] or "unknown", "inline": True},
                   {"name": "Router ID", "value": str(msg["id"]), "inline": True}],
        "footer": {"text": "DL-7302E SMS forwarder"},
    }
    if not msg.get("complete", True):
        embed["fields"].append({"name": "Note",
                                "value": "Multi-part SMS may be incomplete", "inline": False})
    payload = {"username": "DL-7302E SMS", "embeds": [embed],
               "allowed_mentions": {"parse": []}}
    if cfg.mention:
        payload["content"] = cfg.mention
        payload["allowed_mentions"] = {"parse": ["users", "roles", "everyone"]}
    return payload


def alert(cfg, text):
    if cfg.webhook:
        discord_post(cfg.webhook, {"username": "DL-7302E SMS",
                                   "content": ":warning: " + text[:1900],
                                   "allowed_mentions": {"parse": []}}, cfg.timeout)


# --------------------------------------------------------------------------
# Main logic
# --------------------------------------------------------------------------

def normalise(raw):
    return {
        "id": str(raw.get("id", "")),
        "number": raw.get("number", ""),
        "text": decode_sms_content(raw.get("content", "")),
        "date": parse_sms_date(raw.get("date", "")),
        "tag": str(raw.get("tag", "")),
        "complete": str(raw.get("received_all_concat_sms", "1")) != "0",
    }


def run_once(cfg, state, dry_run=False):
    router = Router(cfg)
    try:
        return _run_once(router, cfg, state, dry_run)
    finally:
        if cfg.logout_after:
            router.logout()


def _run_once(router, cfg, state, dry_run):
    fp = cfg.password_fingerprint()
    if state.data.get("bad_password_fp") == fp:
        raise LoginRefused("password was previously rejected by the router; update "
                           "ROUTER_PASSWORD in the config to retry")
    try:
        router.login()
    except LoginRefused as e:
        if "bad password" in str(e):
            state.data["bad_password_fp"] = fp
        raise
    state.data["bad_password_fp"] = None

    msgs = [normalise(m) for m in router.list_sms()]
    received = [m for m in msgs if m["tag"] in RECEIVED_TAGS and m["id"]]
    received.sort(key=lambda m: int(m["id"]) if m["id"].isdigit() else 0)
    log.info("router has %d messages (%d received)", len(msgs), len(received))

    seen = state.forwarded
    if not state.data.get("initialized"):
        # First run: don't flood Discord with old history unless asked.
        if not cfg.forward_existing:
            for m in received:
                if m["tag"] == TAG_READ:
                    state.add_forwarded(m["id"])
            seen = state.forwarded
            log.info("first run: skipped %d already-read messages", len(seen))
        state.data["initialized"] = True

    now = time.time()
    to_forward = []
    for m in received:
        if m["id"] in seen:
            continue
        if not m["complete"]:
            first = state.data["pending"].setdefault(m["id"], now)
            if now - first < cfg.concat_wait:
                log.info("sms %s is an incomplete multi-part message; waiting", m["id"])
                continue
        to_forward.append(m)

    done = []
    for m in to_forward:
        if dry_run:
            print(json.dumps(m, ensure_ascii=False))
            continue
        if discord_post(cfg.webhook, sms_payload(m, cfg), cfg.timeout):
            log.info("forwarded sms %s from %s", m["id"], m["number"])
            state.add_forwarded(m["id"])
            done.append(m["id"])
            state.save()  # persist after each so a crash can't cause dupes
            time.sleep(0.5)
        else:
            log.error("failed to forward sms %s; will retry next run", m["id"])
            break

    if done and not dry_run:
        if cfg.delete_after:
            if not router.delete(done):
                log.warning("router DELETE_SMS failed for %s", done)
        elif cfg.mark_read:
            unread = [m["id"] for m in to_forward if m["id"] in done and m["tag"] == TAG_UNREAD]
            if unread and not router.set_read(unread):
                log.warning("router SET_MSG_READ failed for %s", unread)
    return len(done) if not dry_run else len(to_forward)


def cmd_check(cfg):
    ok = True
    router = Router(cfg)
    try:
        st = router.login_status()
        print("router reachable: %s (modem_state=%s, login tries left=%s)" % (
            cfg.router_url, st.get("modem_main_state"), st.get("psw_fail_num_str")))
    except RouterError as e:
        print("router NOT reachable: %s" % e)
        return 1
    try:
        ident = router.verify_identity()
        print("router identity OK: firmware=%s imei=%s%s" % (
            ident["firmware"], ident["imei"],
            " (pinned)" if cfg.expected_imei else " (not pinned)"))
    except RouterError as e:
        print("router identity check FAILED: %s" % e)
        return 1
    if cfg.password:
        try:
            router.login()
            msgs = router.list_sms()
            print("login OK, %d messages on router" % len(msgs))
        except RouterError as e:
            print("login/list FAILED: %s" % e)
            ok = False
    else:
        print("ROUTER_PASSWORD not set; skipping login test")
        ok = False
    if cfg.webhook:
        print("discord webhook configured")
    else:
        print("DISCORD_WEBHOOK_URL not set")
        ok = False
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Forward DL-7302E router SMS to Discord")
    ap.add_argument("--config", default=os.environ.get("DL7302_CONFIG", "/etc/dl7302-sms.env"),
                    help="env file to load (systemd passes it via EnvironmentFile)")
    ap.add_argument("--check", action="store_true", help="test router login and config")
    ap.add_argument("--test-webhook", action="store_true", help="send a test Discord message")
    ap.add_argument("--dry-run", action="store_true",
                    help="print new messages instead of forwarding; no state changes")
    ap.add_argument("--loop", type=int, metavar="SECONDS",
                    help="run forever, polling every SECONDS (alternative to the timer)")
    ap.add_argument("--identify", action="store_true",
                    help="print the router's model/firmware and IMEI (no login) and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s")
    load_env_file(args.config)
    cfg = Config()

    if args.identify:
        try:
            print(json.dumps(Router(cfg).identify()))
            return 0
        except RouterError as e:
            print("identify failed: %s" % e)
            return 1
    if args.check:
        return cmd_check(cfg)
    if args.test_webhook:
        if not cfg.webhook:
            print("DISCORD_WEBHOOK_URL not set")
            return 1
        ok = discord_post(cfg.webhook, {
            "username": "DL-7302E SMS",
            "content": ":white_check_mark: DL-7302E SMS forwarder test message",
            "allowed_mentions": {"parse": []}}, cfg.timeout)
        print("sent" if ok else "FAILED")
        return 0 if ok else 1

    errs = cfg.validate(need_webhook=not args.dry_run)
    if errs:
        for e in errs:
            log.error(e)
        return 2

    state = State(os.path.join(cfg.state_dir, "state.json"))

    def one():
        try:
            n = run_once(cfg, state, dry_run=args.dry_run)
            if not args.dry_run:
                if state.data.get("alerted"):
                    alert(cfg, "DL-7302E SMS forwarder recovered.")
                state.data["failures"] = 0
                state.data["alerted"] = False
                state.save()
            log.info("done, %d message(s) %s", n, "found" if args.dry_run else "forwarded")
            return 0
        except LoginRefused as e:
            log.error("%s", e)
            rc, err = 3, str(e)
        except RouterError as e:
            log.error("%s", e)
            rc, err = 1, str(e)
        if not args.dry_run:
            state.data["failures"] = state.data.get("failures", 0) + 1
            if (state.data["failures"] >= cfg.alert_after_failures
                    and not state.data.get("alerted")):
                alert(cfg, "DL-7302E SMS forwarder has failed %d times in a row. "
                           "Last error: %s" % (state.data["failures"], err))
                state.data["alerted"] = True
            state.save()
        return rc

    if args.loop:
        while True:
            one()
            time.sleep(max(30, args.loop))
    return one()


if __name__ == "__main__":
    sys.exit(main())
