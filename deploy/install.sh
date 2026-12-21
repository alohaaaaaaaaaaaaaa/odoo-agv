#!/bin/sh
# One checkout per environment. The script never starts RCS-Web.
#   ./deploy/install.sh                      new site or restart existing site
#   ./deploy/install.sh --demo               demo with local sample data
#   ./deploy/install.sh --upgrade            upgrade the site module with a backup
#   ./deploy/install.sh --demo --upgrade     upgrade the demo without resetting it
#   ./deploy/reset-demo.sh                   replace only a verified demo
#   ./deploy/install.sh --legacy-help        moving from the old shared project
#
# First install defaults to port 8070 on the server IP. Restrict ingress before
# installation. For a local TLS proxy use ODOO_BIND=127.0.0.1 ODOO_PORT=8070.
# Use AGV_PULL_POLICY=never on offline hosts. Set ODOO_IMAGE or POSTGRES_IMAGE
# in deploy/.env to pin approved image digests. Keep PostgreSQL on major 16.
# Demo only: set DEMO_RCS_URL to the address of an isolated simulator to enable
# dispatch. Configure DEMO_ODOO_URL as seen by the RCS host for notifications.
set -eu
umask 077
cd "$(dirname "$0")"

fail() { echo "[deploy] $*" >&2; exit 1; }

MODE=site
ACTION=start
for arg in "$@"; do
  case "$arg" in
    --demo) MODE=demo ;;
    --upgrade|--reset-demo)
      [ "$ACTION" = start ] || fail "Choose one operation"
      ACTION=${arg#--} ;;
    --legacy-help)
      cat <<'EOF'
The old Compose project odoo-agv may hold both agv and agv_demo.
The old installer used agv_demo even for live sites. Check its contents first.
Keep its checkout, .env and volumes. Disable reset timers, pause new work,
reconcile active orders with RCS and stop Odoo. Save a pg_dump -Fc of the
business database and the matching filestore, configuration and module version.
Test the restore on a separate host or project with no access to vehicles.
For a site, provision a fresh isolated checkout with ./deploy/install.sh,
stop the new Odoo service and restore only the business database into agv_site
and its files into filestore/agv_site. Keep the original backups offline.
Before starting the service, run the module upgrade in maintenance mode,
rotate the restored Odoo admin password, verify the RCS connection and cursor,
and set odoo_agv.installation to site/<new AGV_INSTALLATION_ID> in the new DB.
Check permissions, disabled automations and pending transfers before cutover.
For a new demo, use a separate fresh checkout with ./deploy/install.sh --demo.
EOF
      exit 0 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) fail "Unknown argument $arg. Use --help" ;;
  esac
done
[ "$ACTION" != reset-demo ] || [ "$MODE" = demo ] || fail "Only a demo can be reset"
project=odoo-agv-$MODE
ODOO_DB=agv_$MODE
export ODOO_DB
export AGV_MODE="$MODE"

# Read exact keys as data, never execute commands from an old .env.
setting() {
  awk -v key="$1" 'index($0, key "=") == 1 { if (found++) exit 1; print substr($0, length(key)+2) }' .env
}
compose() {
  docker compose --env-file .env --project-name "$project" -f compose.yaml "$@"
}
query() {
  compose exec -T db psql -XAt -v ON_ERROR_STOP=1 -U odoo -d "$1" -c "$2"
}
check_database() {
  marker=$(query "$ODOO_DB" "SELECT value FROM ir_config_parameter WHERE key='odoo_agv.installation'")
  [ "$marker" = "$MODE/$AGV_INSTALLATION_ID" ] || fail "Database identity mismatch. See --legacy-help"
}
check_idle() {
  active=$(query "$ODOO_DB" "SELECT count(*) FROM agv_task
    WHERE state NOT IN ('posted','cancelled','compensated')
    AND (coalesce(rcs_order,'') <> '' OR state IN ('dispatched','transporting','confirmed','posting'))")
  [ "$active" = 0 ] || fail "Reconcile pending transport orders before upgrading"
}

mkdir .deploy.lock 2>/dev/null || fail "Another deployment is in progress. Check deploy/.deploy.lock"
trap 'rmdir .deploy.lock' EXIT
trap 'exit 1' HUP INT TERM

if [ -f .env ]; then
  saved_mode=$(setting AGV_MODE)
  [ -n "$saved_mode" ] || fail "Unmarked installation. Keep old volumes and run ./deploy/install.sh --legacy-help"
  [ "$saved_mode" = "$MODE" ] || fail "This checkout belongs to $saved_mode. Use a separate checkout for $MODE"
  [ "$(setting ODOO_DB)" = "$ODOO_DB" ] || fail "Database name does not match deployment mode"
elif [ "$ACTION" != start ]; then
  fail "A verified deployment is required"
fi

docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 with --wait is required"
docker info >/dev/null 2>&1 || fail "Docker is not available"
# Never attach a fresh .env to an existing deployment after a lost checkout.
volumes=$(docker volume ls --format '{{.Name}}' --filter "name=^${project}_(db-data|odoo-data)$")
if [ ! -f .env ]; then
  [ -z "$volumes" ] || fail "Existing $project data. Restore the original deploy/.env"
  command -v openssl >/dev/null 2>&1 || fail "openssl is required"
  identity=$(openssl rand -hex 16)
  postgres_password=$(openssl rand -hex 24)
  admin_password=$(openssl rand -hex 20)
  cat >.env <<EOF
AGV_MODE=$MODE
AGV_INSTALLATION_ID=$identity
ODOO_DB=$ODOO_DB
POSTGRES_PASSWORD=$postgres_password
ODOO_BIND=${ODOO_BIND:-0.0.0.0}
ODOO_PORT=${ODOO_PORT:-8070}
EOF
  if [ "$MODE" = site ]; then
    printf 'ODOO_INITIAL_PASSWORD=%s\n' "$admin_password" >>.env
  else
    echo '# Set DEMO_RCS_URL to an isolated simulator before seeding to enable dispatch.' >>.env
  fi
fi
chmod 600 .env
AGV_INSTALLATION_ID=$(setting AGV_INSTALLATION_ID)
ODOO_BIND=$(setting ODOO_BIND)
ODOO_PORT=$(setting ODOO_PORT)
POSTGRES_PASSWORD=$(setting POSTGRES_PASSWORD)
export AGV_INSTALLATION_ID ODOO_BIND ODOO_PORT POSTGRES_PASSWORD
case "$AGV_INSTALLATION_ID" in ''|*[!a-f0-9]*) fail "Invalid installation identifier" ;; esac
[ "${#AGV_INSTALLATION_ID}" = 32 ] && [ -n "$POSTGRES_PASSWORD" ] || fail "Incomplete deploy/.env"
case "$ODOO_BIND" in ''|*[!0-9.]*) fail "Set ODOO_BIND to an IPv4 address" ;; esac
case "$ODOO_PORT" in ''|*[!0-9]*) fail "Invalid ODOO_PORT" ;; esac
[ "$ODOO_PORT" -ge 1 ] && [ "$ODOO_PORT" -le 65535 ] || fail "Invalid ODOO_PORT"

provisioned=$(setting AGV_PROVISIONED)
for name in db-data odoo-data; do
  volume=${project}_$name
  if printf '%s\n' "$volumes" | grep -Fxq "$volume"; then
    owner=$(docker volume inspect --format '{{index .Labels "org.odoo-agv.installation"}}' "$volume")
    [ "$owner" = "$AGV_INSTALLATION_ID" ] || fail "$volume belongs to another installation"
  elif [ "$ACTION" != start ] || [ "$provisioned" = 1 ] || [ -n "$volumes" ]; then
    fail "Missing $volume. Restore the original volumes"
  fi
done

compose config --quiet
echo "[deploy] checking $project database"
compose up -d --wait --wait-timeout 180 db
exists=$(query postgres "SELECT count(*) FROM pg_database WHERE datname='$ODOO_DB'")
if [ "$exists" = 1 ]; then
  check_database
elif [ "$exists" != 0 ] || [ "$ACTION" != start ] || [ "$provisioned" = 1 ]; then
  fail "Expected $ODOO_DB is missing"
fi

if [ "$ACTION" = upgrade ]; then
  check_idle
  compose stop odoo
  check_idle
  backup_root=${AGV_BACKUP_DIR:-$HOME/.local/share/odoo-agv/backups}
  mkdir -p "$backup_root"
  backup=$(mktemp -d "$backup_root/$project.XXXXXXXX")
  echo "[deploy] saving database and filestore to $backup"
  compose exec -T db pg_dump -U odoo -Fc --no-owner "$ODOO_DB" >"$backup/database.dump"
  compose exec -T db pg_restore -l <"$backup/database.dump" >/dev/null
  compose run --rm --no-deps -T --entrypoint tar odoo \
    -C /var/lib/odoo -czf - "filestore/$ODOO_DB" >"$backup/filestore.tar.gz"
  tar -tzf "$backup/filestore.tar.gz" >/dev/null
  cp .env "$backup/compose.env"
  compose run --rm --no-deps -T odoo odoo -d "$ODOO_DB" -u odoo_agv --stop-after-init
elif [ "$ACTION" = reset-demo ]; then
  compose stop odoo
  check_database
  query postgres 'DROP DATABASE agv_demo WITH (FORCE)'
  compose run --rm --no-deps -T --entrypoint python3 odoo -c \
    'import pathlib,shutil; p=pathlib.Path("/var/lib/odoo/filestore/agv_demo"); p.exists() and shutil.rmtree(p)'
  exists=0
fi

if [ "$exists" = 0 ]; then
  echo "[deploy] initializing $ODOO_DB"
  compose run --rm --no-deps -T odoo odoo -d "$ODOO_DB" -i odoo_agv --without-demo=all --stop-after-init
  if [ "$MODE" = demo ]; then
    # Only explicitly configured simulators receive demo traffic.
    for key in DEMO_LANG DEMO_RCS_URL DEMO_RCS_USER DEMO_RCS_PASSWORD DEMO_RCS_SITE DEMO_ODOO_URL; do
      value=$(setting "$key")
      if [ -n "$value" ]; then export "$key=$value"; fi
    done
    export DEMO_ODOO_URL=${DEMO_ODOO_URL:-http://host.docker.internal:$ODOO_PORT}
    compose run --rm --no-deps -T -e AGV_MODE \
      -e DEMO_LANG -e DEMO_RCS_URL -e DEMO_RCS_USER -e DEMO_RCS_PASSWORD -e DEMO_RCS_SITE -e DEMO_ODOO_URL \
      odoo odoo shell -d "$ODOO_DB" --stop-after-init < ../scripts/seed_demo.py
  fi
  ODOO_INITIAL_PASSWORD=$(setting ODOO_INITIAL_PASSWORD)
  export ODOO_INITIAL_PASSWORD
  compose run --rm --no-deps -T -e AGV_MODE -e AGV_INSTALLATION_ID -e ODOO_INITIAL_PASSWORD \
    odoo odoo shell -d "$ODOO_DB" --stop-after-init < ../scripts/initialize_odoo.py
fi
check_database
target=$(awk -F'"' '/"version":/ {print $4; exit}' ../odoo_agv/__manifest__.py)
installed=$(query "$ODOO_DB" "SELECT latest_version FROM ir_module_module WHERE name='odoo_agv' AND state='installed'")
[ -n "$target" ] && [ "$installed" = "$target" ] || fail "Module version mismatch. Review and run --upgrade before starting Odoo"
if [ "$provisioned" != 1 ]; then
  echo 'AGV_PROVISIONED=1' >>.env
fi
compose up -d --no-deps --wait --wait-timeout 180 odoo
host=$ODOO_BIND
if [ "$host" = 0.0.0.0 ]; then host='<server-ip>'; fi
echo "[deploy] ready at http://$host:$ODOO_PORT"
if [ "$MODE" = demo ]; then
  echo "[deploy] demo login admin / admin. Use only an isolated simulator."
else
  echo "[deploy] admin initial password in deploy/.env (ODOO_INITIAL_PASSWORD). Rotate at first login."
  echo "[deploy] restrict the port and configure HTTPS before sending business data."
fi
