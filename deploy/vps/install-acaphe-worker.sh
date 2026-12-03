#!/usr/bin/env bash
# Install or update the Acaphe Quote Engine V2 on a VPS (idempotent).
#
#   sudo REF=main bash deploy/vps/install-acaphe-worker.sh
#
# Prerequisite: the base hardening from 619coffee infra/vps/bootstrap-base.sh
# (creates the `acaphe` system user, /srv/acaphe, /etc/coffee-vps). This
# script never writes secrets: it creates /etc/coffee-vps/acaphe.env from the
# template only if it does not exist, and starts the service only once the
# required variables are filled in.
#
# REF: git branch, tag or commit of loic619/620coffee to run (default main).
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }

REF="${REF:-main}"
REPO_URL="${REPO_URL:-https://github.com/loic619/620coffee.git}"
HOME_DIR=/srv/acaphe
SRC="$HOME_DIR/620coffee"
VENV="$HOME_DIR/venv"
ENV_FILE=/etc/coffee-vps/acaphe.env
HERE="$(cd "$(dirname "$0")" && pwd)"
export DEBIAN_FRONTEND=noninteractive
log() { printf '\n== %s\n' "$*"; }
as_acaphe() { sudo -u acaphe -H env HOME="$HOME_DIR" PLAYWRIGHT_BROWSERS_PATH="$HOME_DIR/ms-playwright" "$@"; }

id acaphe >/dev/null 2>&1 || { echo "user 'acaphe' missing: run 619coffee infra/vps/bootstrap-base.sh first"; exit 1; }

log "Chromium runtime libraries (Ubuntu 24.04+ t64 names)"
apt-get update -qq
apt-get -y -qq install --no-install-recommends git python3 python3-venv \
  libnss3 libnspr4 libdbus-1-3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 \
  libatspi2.0-0t64 libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxrandr2 \
  libgbm1 libdrm2 libxcb1 libxkbcommon0 libpango-1.0-0 libcairo2 libasound2t64 fonts-liberation

log "Source at $REF"
install -d -o acaphe -g acaphe -m 0750 "$HOME_DIR"
install -d -o acaphe -g acaphe -m 0700 "$HOME_DIR/state" "$HOME_DIR/state/home"
if [ ! -d "$SRC/.git" ]; then
  as_acaphe git clone -q "$REPO_URL" "$SRC"
fi
as_acaphe git -C "$SRC" fetch -q origin "+refs/heads/*:refs/remotes/origin/*" --tags
if as_acaphe git -C "$SRC" rev-parse -q --verify "origin/$REF" >/dev/null; then
  as_acaphe git -C "$SRC" checkout -q --detach "origin/$REF"
else
  as_acaphe git -C "$SRC" checkout -q --detach "$REF"
fi
echo "running commit: $(as_acaphe git -C "$SRC" log -1 --format='%h %s')"

log "Python venv + Playwright Chromium"
[ -x "$VENV/bin/python" ] || as_acaphe python3 -m venv "$VENV"
as_acaphe "$VENV/bin/pip" install -q --upgrade pip
as_acaphe "$VENV/bin/pip" install -q "requests>=2.31,<3" "playwright>=1.48,<2"
as_acaphe "$VENV/bin/python" -m playwright install chromium >/dev/null
as_acaphe "$VENV/bin/python" -c "from playwright.sync_api import sync_playwright as s; p=s().start(); b=p.chromium.launch(); b.close(); p.stop(); print('chromium launch OK')"
as_acaphe "$VENV/bin/python" -c "import sys; sys.path.insert(0, '$SRC/fetch'); import scraper.acaphe_worker as w; print('worker import OK', w.ENGINE)"

log "Environment file"
if [ ! -f "$ENV_FILE" ]; then
  install -m 0600 -o root -g root "$HERE/acaphe.env.example" "$ENV_FILE"
  echo "created $ENV_FILE from the template: fill in the secrets, then re-run this script"
fi
chmod 0600 "$ENV_FILE"; chown root:root "$ENV_FILE"

log "systemd unit"
install -m 0644 "$HERE/acaphe-worker.service" /etc/systemd/system/acaphe-worker.service
systemctl daemon-reload
systemctl enable acaphe-worker.service >/dev/null

missing=""
for v in ACAPHE_USER ACAPHE_PASS UPSTASH_REDIS_REST_URL UPSTASH_REDIS_REST_TOKEN; do
  grep -qE "^${v}=.+" "$ENV_FILE" || missing="$missing $v"
done
if [ -n "$missing" ]; then
  echo "NOT started: missing in $ENV_FILE:$missing"
  exit 0
fi
systemctl restart acaphe-worker.service
sleep 5
systemctl --no-pager --lines=0 status acaphe-worker.service | head -4
echo "mode: $(grep -E '^ACAPHE_KEY_PREFIX=' "$ENV_FILE" | cut -d= -f2- | sed 's/^$/(production)/')"
