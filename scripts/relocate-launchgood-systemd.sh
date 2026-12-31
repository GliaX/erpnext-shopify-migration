#!/usr/bin/env bash
# Relocate the LaunchGood sync out of orangey's encrypted home into a
# system-scope service (WP #1579). Run with sudo (or a root shell) on courage.
#
# Why: /home/orangey is ecryptfs and is only mounted at login, so systemd --user
# starts before it exists and never loads the LaunchGood user timers (the
# 2026-12-15 stall). After this, the code/venv/config/secrets live on the
# unencrypted root fs and the units are real system units: they work after a
# reboot with no login and no re-arm hack.
#
# Usage:  sudo bash scripts/relocate-launchgood-systemd.sh
# Rollback: disable --now the 4 glia-launchgood-*.{service,timer} units in
#           /etc/systemd/system and re-enable the old user timers.
set -euo pipefail

# 1. Code + venv outside the encrypted home
sudo mkdir -p /opt/glia-shopify-sync
sudo git clone https://github.com/GliaX/erpnext-shopify-migration.git /opt/glia-shopify-sync
sudo uv venv --python 3.12 /opt/glia-shopify-sync/.venv
sudo uv pip install --python /opt/glia-shopify-sync/.venv/bin/python -e /opt/glia-shopify-sync

# config.yaml is gitignored: copy it from the existing checkout
sudo cp /home/orangey/workspace/glia-shopify-erpnext/config.yaml /opt/glia-shopify-sync/config.yaml

# 2. Secrets in /etc, root-only
sudo mkdir -p /etc/glia-sync
sudo install -m 600 -o root -g root \
  /home/orangey/.config/glia-sync/launchgood.env /etc/glia-sync/launchgood.env
sudo sed -i 's|^GLIA_SYNC_CONFIG=.*|GLIA_SYNC_CONFIG=/opt/glia-shopify-sync/config.yaml|' \
  /etc/glia-sync/launchgood.env

# 3. Health push wrapper (hourly -> Uptime Kuma monitor #13)
sudo tee /opt/glia-shopify-sync/launchgood-health-push.sh >/dev/null <<'WRAP'
#!/usr/bin/env bash
set -u
cd /opt/glia-shopify-sync || exit 2
set -a; . /etc/glia-sync/launchgood.env; set +a
export GLIA_SYNC_CONFIG=/opt/glia-shopify-sync/config.yaml
out=$(./.venv/bin/glia-sync-launchgood-health --json 2>/dev/null); rc=$?
status=up; [ "$rc" -ne 0 ] && status=down
msg="LaunchGood import fresh"
short=$(printf %s "$out" | python3 -c 'import sys,json
try:
    d=json.load(sys.stdin); print((d.get("message") or "")[:180].replace("\n"," "))
except Exception:
    print("")' 2>/dev/null)
[ -n "$short" ] && msg="$short"
curl -sS --max-time 15 -o /dev/null \
  "http://192.168.1.2:3002/api/push/${KUMA_PUSH_TOKEN:-f1496b4ef6ad46dbd222d8273ee06397}?status=${status}&msg=$(printf %s "$msg" | python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.stdin.read()))')&ping=$(date +%s)" \
  || true
exit 0
WRAP
sudo chmod 755 /opt/glia-shopify-sync/launchgood-health-push.sh

# 4. System units
sudo tee /etc/systemd/system/glia-launchgood-sync.service >/dev/null <<'UNIT'
[Unit]
Description=LaunchGood -> ERPNext donation sync (system scope, WP #1579)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/glia-shopify-sync
EnvironmentFile=/etc/glia-sync/launchgood.env
ExecStart=/opt/glia-shopify-sync/.venv/bin/glia-sync-launchgood sync --since-days 14
TimeoutStartSec=1800
UNIT

sudo tee /etc/systemd/system/glia-launchgood-sync.timer >/dev/null <<'UNIT'
[Unit]
Description=Daily LaunchGood donation sync

[Timer]
OnCalendar=*-*-* 07:15:00 UTC
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
UNIT

sudo tee /etc/systemd/system/glia-launchgood-health.service >/dev/null <<'UNIT'
[Unit]
Description=LaunchGood import staleness check -> Uptime Kuma push (WP #1579)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/glia-shopify-sync
EnvironmentFile=/etc/glia-sync/launchgood.env
ExecStart=/opt/glia-shopify-sync/launchgood-health-push.sh
TimeoutStartSec=120
UNIT

sudo tee /etc/systemd/system/glia-launchgood-health.timer >/dev/null <<'UNIT'
[Unit]
Description=Hourly LaunchGood import staleness check

[Timer]
OnCalendar=*-*-* *:25:00
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now glia-launchgood-sync.timer glia-launchgood-health.timer

# 5. Retire the old user-scope timers and the re-arm hack
systemctl --user disable --now glia-launchgood-sync.timer glia-launchgood-health.timer
sudo systemctl disable --now glia-launchgood-rearm.timer
sudo systemctl disable glia-launchgood-rearm.service
sudo rm -rf /var/tmp/glia-system-units
sudo systemctl daemon-reload

# 6. Verify
sudo systemctl list-timers | grep -i glia
sudo systemctl list-unit-files | grep -i glia
systemctl --user is-active glia-launchgood-sync.timer glia-launchgood-health.timer || true
