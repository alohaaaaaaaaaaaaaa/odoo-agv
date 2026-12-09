#!/bin/sh
# Rebuild the Odoo demo database from the seed. RCS-Web is not touched.
set -eu
cd "$(dirname "$0")"

[ -f .env ] || { echo "deploy/.env is missing; run ./install.sh first" >&2; exit 1; }
set -a
. ./.env
set +a

PORT="${ODOO_PORT:-8070}"
COMPOSE="docker compose --env-file .env -f compose.yaml"
DB_USER="${POSTGRES_USER:-odoo}"
RCS_URL="${DEMO_RCS_URL:-http://host.docker.internal}"
RCS_USER="${DEMO_RCS_USER:-admin}"
RCS_PASSWORD="${DEMO_RCS_PASSWORD:-admin123}"
RCS_SITE="${DEMO_RCS_SITE:-site-001}"
LANG_CODE="${DEMO_LANG:-en_US}"
ODOO_URL="${DEMO_ODOO_URL:-http://host.docker.internal:$PORT}"
LOCK="${TMPDIR:-/tmp}/odoo-agv-reset.lock"

if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[reset] another reset is running" >&2
  exit 1
fi
cleanup() {
  code=$?
  rmdir "$LOCK" 2>/dev/null || true
  if [ "$code" -ne 0 ]; then
    echo "[reset] failed; attempting to restart Odoo" >&2
    $COMPOSE up -d odoo >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

echo "[reset] stopping Odoo"
$COMPOSE stop odoo

echo "[reset] dropping demo database"
$COMPOSE exec -T db psql -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS agv_demo WITH (FORCE);" >/dev/null

echo "[reset] clearing demo filestore"
$COMPOSE run --rm -T --entrypoint sh odoo \
  -c 'rm -rf /var/lib/odoo/filestore/agv_demo'

echo "[reset] initializing Odoo"
$COMPOSE run --rm -T odoo odoo \
  -d agv_demo -i odoo_agv --without-demo=all --stop-after-init

echo "[reset] disabling first-login tours"
$COMPOSE run --rm -T odoo odoo shell -d agv_demo --stop-after-init \
  < ../scripts/disable_tour.py

echo "[reset] loading demo data"
$COMPOSE run --rm -T \
  -e "DEMO_LANG=$LANG_CODE" \
  -e "DEMO_RCS_URL=$RCS_URL" \
  -e "DEMO_RCS_USER=$RCS_USER" \
  -e "DEMO_RCS_PASSWORD=$RCS_PASSWORD" \
  -e "DEMO_RCS_SITE=$RCS_SITE" \
  -e "DEMO_ODOO_URL=$ODOO_URL" \
  odoo odoo shell -d agv_demo --stop-after-init < ../scripts/seed_demo.py

echo "[reset] starting Odoo"
$COMPOSE up -d odoo

echo "[reset] waiting for Odoo"
ok=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/web/login" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
[ "$ok" -eq 1 ] || { echo "[reset] Odoo did not become ready" >&2; exit 1; }

echo "[reset] done: http://<server-ip>:$PORT"
