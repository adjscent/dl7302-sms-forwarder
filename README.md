# DL-7302E SMS → Discord forwarder (Raspberry Pi)

Checks the Prolink router's SMS inbox every minute and posts new messages to a Discord webhook.
It uses only the Python 3 standard library and runs as a systemd timer that starts on boot.

> Your router at `192.168.1.1` reports firmware `DL-7203E_V2.0.0B17_230424`, so its
> internal model is DL-7203E. Both DL-7203E and DL-7302 are allowed by default (`EXPECTED_MODELS`).

## Install

```bash
# from your Mac
sftp pi@<pi-ip>
sftp> put -r dl7302-sms-forwarder
sftp> bye

ssh pi@<pi-ip>
cd dl7302-sms-forwarder
sudo ./install.sh
```

The installer asks for the router admin password and the Discord webhook URL, then:

1. Checks the router's identity (firmware model and IMEI) **without logging in**, and pins this router's IMEI.
2. Tests the login and the webhook.
3. Enables `dl7302-sms.timer`, which runs 90 s after boot and then every minute.

Run `sudo ./install.sh` again to upgrade; your config is kept.
To remove it: `sudo ./install.sh --uninstall` (add `--purge` to also delete the config and state).

## Safety

- **Identity check before login.** Every run reads `cr_version` and `imei` from the router
  (no auth needed). If the model isn't in `EXPECTED_MODELS`, or the IMEI doesn't match
  `EXPECTED_IMEI`, the password is never sent.
- **Lockout guard.** The router locks the admin account after 5 bad logins. The script won't
  log in when 2 or fewer tries remain, and it won't retry a password the router has already rejected.
- **No duplicates.** Forwarded IDs are stored in `/var/lib/dl7302-sms/state.json`. A message only
  counts as done after Discord accepts it, so if Discord or Wi-Fi is down it's retried on the next run.
- **First run** forwards only unread SMS, so you don't get your whole inbox history.
  Set `FORWARD_EXISTING_ON_FIRST_RUN=true` to forward everything.
- **Failure alert.** After 30 failed runs in a row (about 30 min), it posts one warning to Discord,
  then a "recovered" message when it works again.

## Config: `/etc/dl7302-sms.env`

| key | default | |
|---|---|---|
| `ROUTER_URL` | `http://192.168.1.1` | |
| `ROUTER_USERNAME` / `ROUTER_PASSWORD` | `admin` / – | |
| `DISCORD_WEBHOOK_URL` | – | |
| `DISCORD_MENTION` | – | e.g. `<@userid>` |
| `MARK_READ` | `true` | mark forwarded SMS read on the router |
| `DELETE_AFTER_FORWARD` | `false` | delete forwarded SMS (the inbox fills up eventually) |
| `EXPECTED_MODELS` | `DL-7203E,DL-7302` | firmware prefix allow-list |
| `EXPECTED_IMEI` | set by installer | |
| `LOGOUT_AFTER_RUN` | `true` | frees the web UI for your browser |
| `CONCAT_WAIT_SECONDS` | `900` | wait time for missing parts of a multi-part SMS |

## Useful commands

```bash
journalctl -u dl7302-sms -f                 # logs
systemctl list-timers dl7302-sms.timer      # next run
sudo systemctl start dl7302-sms.service     # run now
sudo -u dl7302sms python3 /opt/dl7302-sms/dl7302_sms_forwarder.py --config /etc/dl7302-sms.env --check
sudo -u dl7302sms python3 /opt/dl7302-sms/dl7302_sms_forwarder.py --config /etc/dl7302-sms.env --identify
```

To poll more or less often, edit `OnUnitActiveSec=` in `/etc/systemd/system/dl7302-sms.timer`,
then run `systemctl daemon-reload`.

## Router API notes

Reverse-engineered from the router's own `js/service.js`. The session is tied to the client IP
(no cookie or CSRF token), and the password is sent base64-encoded over plain HTTP on your LAN.

- `GET /reqproc/proc_get?cmd=cr_version,imei&multi_data=1`: identity, no auth
- `POST /reqproc/proc_post goformId=LOGIN username=b64 password=b64`: result `0`/`4` means OK, `3` means bad password
- `GET /reqproc/proc_get?cmd=sms_data_total&page=0&data_per_page=500&mem_store=1&tags=10&order_by=order by id desc`
- `POST goformId=SET_MSG_READ msg_id=1;2; tag=0` / `goformId=DELETE_SMS msg_id=1;2;`
- SMS content is hex UTF-16BE. Tags: 0 read, 1 unread, 2 sent, 3 failed, 4 draft.

## Tests

`python3 tests/test_e2e.py` runs everything against a mock router and a mock Discord.
