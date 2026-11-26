#!/usr/bin/env bash
# Install the DL-7302E SMS -> Discord forwarder on a Raspberry Pi (Raspberry Pi OS / Debian).
#
#   sudo ./install.sh              interactive install / upgrade
#   sudo ./install.sh --uninstall  remove service, timer, code (keeps config unless --purge)
#
# Non-interactive: pre-set ROUTER_PASSWORD and DISCORD_WEBHOOK_URL (and optionally
# ROUTER_URL / ROUTER_USERNAME) in the environment:  sudo -E ./install.sh
set -euo pipefail

APP=dl7302-sms
SVC_USER=dl7302sms
INSTALL_DIR=/opt/$APP
CONF=/etc/$APP.env
STATE_DIR=/var/lib/$APP
UNIT_DIR=/etc/systemd/system
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0 $*"

if [ "${1:-}" = "--uninstall" ]; then
  say "Stopping and removing $APP"
  systemctl disable --now $APP.timer 2>/dev/null || true
  systemctl stop $APP.service 2>/dev/null || true
  rm -f "$UNIT_DIR/$APP.service" "$UNIT_DIR/$APP.timer"
  systemctl daemon-reload
  rm -rf "$INSTALL_DIR"
  if [ "${2:-}" = "--purge" ]; then
    rm -f "$CONF"; rm -rf "$STATE_DIR"
    id "$SVC_USER" >/dev/null 2>&1 && userdel "$SVC_USER" || true
    say "Purged config, state and user"
  else
    say "Kept $CONF and $STATE_DIR (use --uninstall --purge to remove)"
  fi
  exit 0
fi

for f in dl7302_sms_forwarder.py systemd/$APP.service systemd/$APP.timer config.env.example; do
  [ -f "$SRC_DIR/$f" ] || die "missing $SRC_DIR/$f - upload the whole folder"
done

# Strip CRLF in case files went through Windows/an SFTP client in text mode
for f in "$SRC_DIR"/dl7302_sms_forwarder.py "$SRC_DIR"/systemd/* "$SRC_DIR"/config.env.example; do
  sed -i 's/\r$//' "$f"
done

# --- python ---------------------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
  say "Installing python3"
  apt-get update -qq && apt-get install -y -qq python3
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,7) else 1)' \
  || die "python3 >= 3.7 required (have $(python3 -V 2>&1))"
command -v systemctl >/dev/null || die "systemd is required"

# --- user + files ------------------------------------------------------------
if ! id "$SVC_USER" >/dev/null 2>&1; then
  say "Creating system user $SVC_USER"
  useradd --system --no-create-home --home-dir "$STATE_DIR" --shell /usr/sbin/nologin "$SVC_USER"
fi

say "Installing code to $INSTALL_DIR"
install -d -m 0755 "$INSTALL_DIR"
install -m 0755 "$SRC_DIR/dl7302_sms_forwarder.py" "$INSTALL_DIR/dl7302_sms_forwarder.py"
install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$STATE_DIR"

# --- config ----------------------------------------------------------------------
get_conf() { grep -E "^$1=" "$CONF" 2>/dev/null | tail -n1 | cut -d= -f2- || true; }
set_conf() {  # set_conf KEY VALUE  (value written literally)
  local k="$1" v="$2" tmp
  tmp="$(mktemp)"
  K="$k" V="$v" awk 'BEGIN{k=ENVIRON["K"]; v=ENVIRON["V"]; d=0} index($0, k"=")==1 {print k"="v; d=1; next} {print} END{if(!d) print k"="v}' "$CONF" > "$tmp"
  cat "$tmp" > "$CONF"; rm -f "$tmp"
}

if [ ! -f "$CONF" ]; then
  say "Creating $CONF"
  install -m 0640 -o root -g "$SVC_USER" "$SRC_DIR/config.env.example" "$CONF"
else
  say "Keeping existing $CONF"
  chown root:"$SVC_USER" "$CONF"; chmod 0640 "$CONF"
fi

ask() {  # ask KEY "Prompt" secret(0/1) default
  local key="$1" prompt="$2" secret="$3" def="$4" cur val
  cur="$(get_conf "$key")"
  if [ -n "${!key:-}" ]; then set_conf "$key" "${!key}"; return; fi
  [ -n "$cur" ] && def="$cur"
  if [ ! -t 0 ]; then
    [ -n "$def" ] && set_conf "$key" "$def"
    return
  fi
  if [ "$secret" = 1 ]; then
    if [ -n "$cur" ]; then prompt="$prompt [keep current]"; fi
    read -r -s -p "$prompt: " val; echo
  else
    read -r -p "$prompt${def:+ [$def]}: " val
  fi
  [ -z "$val" ] && val="$def"
  set_conf "$key" "$val"
}

ask ROUTER_URL          "Router URL"                          0 "http://192.168.1.1"
ask ROUTER_USERNAME     "Router username"                     0 "admin"
ask ROUTER_PASSWORD     "Router admin password"               1 ""
ask DISCORD_WEBHOOK_URL "Discord webhook URL"                 1 ""

[ -n "$(get_conf ROUTER_PASSWORD)" ]     || die "ROUTER_PASSWORD is empty - edit $CONF and re-run"
case "$(get_conf DISCORD_WEBHOOK_URL)" in
  https://discord.com/api/webhooks/*|https://discordapp.com/api/webhooks/*|https://*) ;;
  *) die "DISCORD_WEBHOOK_URL looks wrong - edit $CONF and re-run" ;;
esac

# --- router identity (no login, no password sent) ---------------------------
say "Identifying router at $(get_conf ROUTER_URL)"
IDENT="$(runuser -u "$SVC_USER" -- python3 "$INSTALL_DIR/dl7302_sms_forwarder.py" --config "$CONF" --identify)" \
  || die "could not identify the router: $IDENT"
FW="$(printf '%s' "$IDENT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["firmware"])')"
IMEI="$(printf '%s' "$IDENT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["imei"])')"
say "Router firmware: ${FW:-unknown}  IMEI: ${IMEI:-unknown}"
MODELS="$(get_conf EXPECTED_MODELS)"; MODELS="${MODELS:-DL-7203E,DL-7302}"
MATCH=0
IFS=',' read -r -a _m <<< "$MODELS"
for m in "${_m[@]}"; do
  m="$(echo "$m" | tr -d ' ' | tr '[:lower:]' '[:upper:]')"
  case "$(echo "$FW" | tr '[:lower:]' '[:upper:]')" in "$m"*) MATCH=1 ;; esac
done
[ "$MATCH" = 1 ] || die "device at $(get_conf ROUTER_URL) is not a Prolink $MODELS (firmware '$FW'). Not sending it the password."
if [ -z "$(get_conf EXPECTED_IMEI)" ] && [ -n "$IMEI" ]; then
  say "Pinning router IMEI $IMEI in $CONF (EXPECTED_IMEI)"
  set_conf EXPECTED_IMEI "$IMEI"
elif [ -n "$(get_conf EXPECTED_IMEI)" ] && [ "$(get_conf EXPECTED_IMEI)" != "$IMEI" ]; then
  die "router IMEI $IMEI does not match pinned EXPECTED_IMEI=$(get_conf EXPECTED_IMEI) in $CONF. If you swapped routers, clear it and re-run."
fi

# --- systemd -----------------------------------------------------------------
say "Installing systemd units"
install -m 0644 "$SRC_DIR/systemd/$APP.service" "$UNIT_DIR/$APP.service"
install -m 0644 "$SRC_DIR/systemd/$APP.timer"   "$UNIT_DIR/$APP.timer"
systemctl daemon-reload

# --- self test -----------------------------------------------------------------
say "Testing router login and config"
if runuser -u "$SVC_USER" -- python3 "$INSTALL_DIR/dl7302_sms_forwarder.py" --config "$CONF" --check; then
  say "Router check OK"
else
  warn "Router check failed - the service is still installed. Fix $CONF, then:"
  warn "  sudo systemctl start $APP.service && journalctl -u $APP -n 50"
fi

if [ -t 0 ]; then
  read -r -p "Send a test message to Discord now? [Y/n]: " yn
  if [ "${yn:-Y}" != "n" ] && [ "${yn:-Y}" != "N" ]; then
    runuser -u "$SVC_USER" -- python3 "$INSTALL_DIR/dl7302_sms_forwarder.py" --config "$CONF" --test-webhook \
      || warn "webhook test failed"
  fi
fi

say "Enabling timer (runs 90s after boot, then every 5 minutes)"
systemctl enable --now $APP.timer
systemctl start $APP.service || warn "first run failed - see: journalctl -u $APP -n 50"

cat <<EOF

Installed.
  Config:   $CONF
  Logs:     journalctl -u $APP -f
  Next run: systemctl list-timers $APP.timer
  Run now:  sudo systemctl start $APP.service
  Remove:   sudo $SRC_DIR/install.sh --uninstall
EOF
