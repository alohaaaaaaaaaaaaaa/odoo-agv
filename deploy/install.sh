#!/bin/sh
# Odoo + odoo-agv deployment for an existing RCS-Web host.
#
#   ./deploy/install.sh                     clean install, no demo data
#   ./deploy/install.sh --demo              demo database + seed
#   DEMO_LANG=en_US ./deploy/install.sh --demo
#
# The Odoo UI is exposed on port 8070. RCS-Web is an external dependency and
# is never started or modified by this script.
set -eu
cd "$(dirname "$0")"

DEMO=0
for arg in "$@"; do
  case "$arg" in
    --demo) DEMO=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 1 ;;
  esac
done

command -v docker >/dev/null 2>&1 || { echo "Docker is required" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "Docker Compose v2 is required" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "openssl is required" >&2; exit 1; }

if [ ! -f .env ]; then
  umask 077
  cat > .env <<EOF
POSTGRES_DB=postgres
POSTGRES_USER=odoo
POSTGRES_PASSWORD=$(openssl rand -hex 24)
ODOO_PORT=8070
EOF
  echo "[deploy] wrote deploy/.env"
fi

# The compose file and this script share the generated port/credentials.
set -a
. ./.env
set +a
PORT="${ODOO_PORT:-8070}"
COMPOSE="docker compose --env-file .env -f compose.yaml"

RCS_URL="${DEMO_RCS_URL:-http://host.docker.internal}"
RCS_USER="${DEMO_RCS_USER:-admin}"
RCS_PASSWORD="${DEMO_RCS_PASSWORD:-admin123}"
RCS_SITE="${DEMO_RCS_SITE:-site-001}"
LANG_CODE="${DEMO_LANG:-en_US}"
ODOO_URL="${DEMO_ODOO_URL:-http://host.docker.internal:$PORT}"

echo "[deploy] pulling images"
$COMPOSE pull

echo "[deploy] starting PostgreSQL"
$COMPOSE up -d db

echo "[deploy] initializing Odoo database"
$COMPOSE run --rm -T odoo odoo \
  -d agv_demo -i odoo_agv --without-demo=all --stop-after-init

echo "[deploy] disabling first-login tours"
$COMPOSE run --rm -T odoo odoo shell -d agv_demo --stop-after-init \
  < ../scripts/disable_tour.py

if [ "$DEMO" -eq 1 ]; then
  echo "[deploy] loading demo data"
  $COMPOSE run --rm -T \
    -e "DEMO_LANG=$LANG_CODE" \
    -e "DEMO_RCS_URL=$RCS_URL" \
    -e "DEMO_RCS_USER=$RCS_USER" \
    -e "DEMO_RCS_PASSWORD=$RCS_PASSWORD" \
    -e "DEMO_RCS_SITE=$RCS_SITE" \
    -e "DEMO_ODOO_URL=$ODOO_URL" \
    odoo odoo shell -d agv_demo --stop-after-init < ../scripts/seed_demo.py
else
  echo "[deploy] clean install: no demo data"
fi

echo "[deploy] starting Odoo"
$COMPOSE up -d odoo

echo "[deploy] waiting for Odoo"
ok=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/web/login" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
[ "$ok" -eq 1 ] || { echo "[deploy] Odoo did not become ready" >&2; exit 1; }

echo "[deploy] ready: http://<server-ip>:$PORT"
if [ "$DEMO" -eq 1 ]; then
  echo "[deploy] demo login: admin / admin"
  echo "[deploy] RCS-Web: $RCS_URL"
else
  echo "[deploy] login: admin / admin (change the password after first login)"
fi
echo "[deploy] RCS-Web is an external service; configure its URL and location mapping in Odoo."
