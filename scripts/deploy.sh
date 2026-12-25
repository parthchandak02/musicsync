#!/usr/bin/env bash
# The maintainer's own deploy (systemd on one VPS, app in /srv/musicsync, settings in /srv/musicsync/.env).
# Self-hosters: use Docker or deploy/systemd instead (README).
# Tests + UX check on demo data, then copy, sync the venv, restart, check live.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run -q pytest -q
TMP=$(mktemp -d /tmp/musicsync-deploy.XXXX)
PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
trap 'kill $SPID 2>/dev/null || true; rm -rf "$TMP"' EXIT
MUSICSYNC_DATA_DIR=$TMP uv run -q python scripts/seed_demo.py
MUSICSYNC_DATA_DIR=$TMP MUSICSYNC_AUTH=proxy MUSICSYNC_SCHEDULER=0 MUSICSYNC_BASE_URL=http://127.0.0.1:$PORT .venv/bin/musicsync serve --port "$PORT" >"$TMP/log" 2>&1 & SPID=$!
for _ in $(seq 1 30); do curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/health" && break; sleep 0.5; done
UX=~/.claude/skills/design-principles/scripts/ux-check.mjs
[ -f "$UX" ] && node "$UX" --config ux-check.json --base "http://127.0.0.1:$PORT"
if [ -d ux-out/changes ] && [ "${MS_REVIEWED:-}" != 1 ]; then echo "STOPPED: look at ux-out/changes, then rerun with MS_REVIEWED=1"; exit 1; fi
rm -rf ux-out/changes
# a sync started from the page runs inside the web service: a restart would cut it off
if curl -s http://127.0.0.1:8821/api/health | grep -q '"running":true' && [ "${MS_FORCE:-}" != 1 ]; then
  echo "STOPPED: a sync is running; deploy when it is done (or MS_FORCE=1)"; exit 1; fi
if sudo -u apps sqlite3 -readonly /srv/musicsync/data/musicsync.sqlite "SELECT 1 FROM sync_runs WHERE status='running' AND started > strftime('%s','now') - 10800" 2>/dev/null | grep -q 1 && [ "${MS_FORCE:-}" != 1 ]; then
  echo "STOPPED: a sync is running; deploy when it is done (or MS_FORCE=1)"; exit 1; fi
rsync -rlt --delete --exclude /data --exclude .venv --exclude ux-out --exclude .git --exclude .claude --exclude .env --exclude __pycache__ --exclude .pytest_cache ./ /srv/musicsync/
(cd /srv/musicsync && UV_PYTHON_INSTALL_DIR=/opt/uv/python uv sync -q --frozen --no-dev --python 3.13 --no-editable --reinstall-package musicsync)
find /srv/musicsync -path /srv/musicsync/data -prune -o -user "$(id -un)" ! -type l -exec chgrp apps {} + -exec chmod g+rX,g-w,o-rwx {} +
sudo systemctl restart musicsync-web
for _ in $(seq 1 20); do curl -sf -o /dev/null http://127.0.0.1:8821/api/health && break; sleep 0.5; done
for u in / /stats /library /library/check /settings; do
  code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:8821$u"); echo "live $u $code"; [ "$code" = 200 ] || exit 1
done
echo "deployed $(git rev-parse --short HEAD 2>/dev/null || echo uncommitted)"
