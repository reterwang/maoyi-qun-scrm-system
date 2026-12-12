#!/usr/bin/env bash
set -euo pipefail

# ============================== USER_CONFIG ==============================
USER_CONFIG_SERVICE_DIR="/opt/services/scrm-admin"
USER_CONFIG_CANDIDATE_DIR="/opt/services/.scrm-admin-candidate"
USER_CONFIG_EXPECTED_HOST="tjtx168-24-70.zhuanos.com"
USER_CONFIG_EXPECTED_SHA256=""
USER_CONFIG_EXPECTED_VERSION="0.2.0"
# ========================================================================

SERVICE_DIR="$USER_CONFIG_SERVICE_DIR"
CANDIDATE_DIR="$USER_CONFIG_CANDIDATE_DIR"
EXPECTED_HOST="$USER_CONFIG_EXPECTED_HOST"
EXPECTED_SHA256="$USER_CONFIG_EXPECTED_SHA256"
EXPECTED_VERSION="$USER_CONFIG_EXPECTED_VERSION"
ARCHIVE=""

usage() {
  cat <<'EOF'
Usage: deploy_scrm_admin.sh --archive PATH --sha256 SHA256 [options]
  --archive PATH       outer deployment bundle tar.gz
  --sha256 SHA256      checksum of the outer deployment bundle
  --service-dir DIR    defaults to /opt/services/scrm-admin
  --candidate-dir DIR  defaults to /opt/services/.scrm-admin-candidate
  --expected-host HOST exact hostname guard
  --expected-version V application version required from /health
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --archive) ARCHIVE="$2"; shift 2 ;;
    --sha256) EXPECTED_SHA256="$2"; shift 2 ;;
    --service-dir) SERVICE_DIR="$2"; shift 2 ;;
    --candidate-dir) CANDIDATE_DIR="$2"; shift 2 ;;
    --expected-host) EXPECTED_HOST="$2"; shift 2 ;;
    --expected-version) EXPECTED_VERSION="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ -f "$ARCHIVE" ]] || { echo "ARCHIVE_NOT_FOUND: $ARCHIVE" >&2; exit 2; }
[[ "$EXPECTED_SHA256" =~ ^[0-9a-fA-F]{64}$ ]] || { echo "INVALID_SHA256" >&2; exit 2; }
actual_sha256=$(sha256sum -- "$ARCHIVE" | awk '{print tolower($1)}')
[[ "$actual_sha256" == "${EXPECTED_SHA256,,}" ]] || { echo "TARGET_SHA256_MISMATCH" >&2; exit 3; }
actual_host=$(hostname -f 2>/dev/null || hostname)
[[ "$actual_host" == "$EXPECTED_HOST" ]] || { echo "TARGET_HOST_MISMATCH: $actual_host" >&2; exit 4; }

command -v docker >/dev/null 2>&1 || { echo "DOCKER_MISSING" >&2; exit 5; }
docker compose version >/dev/null 2>&1 || { echo "COMPOSE_MISSING" >&2; exit 5; }

mkdir -p "$SERVICE_DIR/backups" "$CANDIDATE_DIR"
rm -rf -- "$CANDIDATE_DIR"
mkdir -p "$CANDIDATE_DIR"
tar -tzf "$ARCHIVE" >/dev/null
tar -xzf "$ARCHIVE" -C "$CANDIDATE_DIR"
[[ -d "$CANDIDATE_DIR/scrm_admin" ]] || { echo "BUNDLE_LAYOUT_INVALID" >&2; exit 6; }
[[ -f "$CANDIDATE_DIR/safe-compose-deploy.sh" ]] || { echo "DEPLOY_HELPER_MISSING" >&2; exit 6; }
chmod 0755 "$CANDIDATE_DIR/safe-compose-deploy.sh"

if [[ ! -f "$SERVICE_DIR/.env" ]]; then
  umask 077
  cat > "$CANDIDATE_DIR/scrm_admin/.env" <<'EOF'
SCRM_ADMIN_BIND_HOST=192.168.24.70
SCRM_ADMIN_PORT=18880
SCRM_ADMIN_BOOTSTRAP_USERNAME=admin
SCRM_ADMIN_LEASE_HOURS=72
SCRM_ADMIN_RENEW_AFTER_HOURS=24
PYTHON_BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
EOF
  chmod 0600 "$CANDIDATE_DIR/scrm_admin/.env"
fi

install -d -o 10001 -g 10001 -m 0700 "$SERVICE_DIR/data"
timestamp=$(date +%Y%m%d-%H%M%S)
source_backup="$SERVICE_DIR/backups/$timestamp-source.tar.gz"
persistent_backup="$SERVICE_DIR/backups/$timestamp-persistent"
had_source=false
had_env=false
deployment_attempted=false
if [[ -f "$SERVICE_DIR/app.py" ]]; then
  tar -czf "$source_backup" -C "$SERVICE_DIR" app.py Dockerfile requirements.txt compose.yaml static
  chmod 0600 "$source_backup"
  had_source=true
fi
[[ -f "$SERVICE_DIR/.env" ]] && had_env=true

# Create a consistent online SQLite backup before changing the application.
# The private signing key and one-time bootstrap file are retained without
# printing their contents. A failed backup stops the deployment.
if [[ -f "$SERVICE_DIR/data/scrm_admin.db" ]]; then
  current_container=$(docker compose --project-directory "$SERVICE_DIR" -p scrm-admin -f "$SERVICE_DIR/compose.yaml" ps -q scrm-admin)
  [[ -n "$current_container" ]] || { echo "CURRENT_CONTAINER_NOT_FOUND" >&2; exit 7; }
  [[ "$(docker inspect --format '{{.State.Running}}' "$current_container")" == "true" ]] || {
    echo "CURRENT_CONTAINER_NOT_RUNNING" >&2
    exit 7
  }
  install -d -m 0700 "$persistent_backup"
  db_temp="/app/data/.scrm_admin-$timestamp.db"
  docker compose --project-directory "$SERVICE_DIR" -p scrm-admin -f "$SERVICE_DIR/compose.yaml" \
    exec -T scrm-admin python -c \
    'import sqlite3,sys; source=sqlite3.connect("file:/app/data/scrm_admin.db?mode=ro", uri=True); target=sqlite3.connect(sys.argv[1]); source.backup(target); target.close(); source.close()' \
    "$db_temp"
  mv -- "$SERVICE_DIR/data/.scrm_admin-$timestamp.db" "$persistent_backup/scrm_admin.db"
  chmod 0600 "$persistent_backup/scrm_admin.db"
  for retained_name in lease-signing-key.pem bootstrap-admin.txt; do
    if [[ -f "$SERVICE_DIR/data/$retained_name" ]]; then
      cp -a -- "$SERVICE_DIR/data/$retained_name" "$persistent_backup/$retained_name"
      chmod 0600 "$persistent_backup/$retained_name"
    fi
  done
fi

echo "COMPOSE_DRY_RUN"
"$CANDIDATE_DIR/safe-compose-deploy.sh" \
  --service-dir "$SERVICE_DIR" --candidate-dir "$CANDIDATE_DIR/scrm_admin" \
  --compose-files compose.yaml --project-name scrm-admin \
  --health-url http://192.168.24.70:18880/health

rollback_source() {
  if [[ "$had_source" == true && -f "$source_backup" ]]; then
    rm -f -- "$SERVICE_DIR/app.py" "$SERVICE_DIR/Dockerfile" "$SERVICE_DIR/requirements.txt" "$SERVICE_DIR/compose.yaml"
    rm -rf -- "$SERVICE_DIR/static"
    tar -xzf "$source_backup" -C "$SERVICE_DIR"
  elif [[ "$had_source" == false ]]; then
    rm -f -- "$SERVICE_DIR/app.py" "$SERVICE_DIR/Dockerfile" "$SERVICE_DIR/requirements.txt" "$SERVICE_DIR/compose.yaml"
    rm -rf -- "$SERVICE_DIR/static"
    [[ "$had_env" == true ]] || rm -f -- "$SERVICE_DIR/.env"
  fi
  if [[ "$deployment_attempted" == true && -f "$SERVICE_DIR/compose.yaml" ]]; then
    docker compose --project-directory "$SERVICE_DIR" -p scrm-admin -f "$SERVICE_DIR/compose.yaml" up -d || true
  fi
}
trap rollback_source ERR

# Copy application source into the approved service directory. The data
# directory and any existing .env stay outside this copy operation.
cp -a "$CANDIDATE_DIR/scrm_admin/." "$SERVICE_DIR/"
chmod 0644 "$SERVICE_DIR/app.py" "$SERVICE_DIR/Dockerfile" "$SERVICE_DIR/requirements.txt" "$SERVICE_DIR/compose.yaml"
find "$SERVICE_DIR/static" -type f -exec chmod 0644 {} +

echo "COMPOSE_APPLY"
export BUILDKIT_PROGRESS=plain
export COMPOSE_PROGRESS=plain
deployment_attempted=true
"$CANDIDATE_DIR/safe-compose-deploy.sh" \
  --service-dir "$SERVICE_DIR" --candidate-dir "$CANDIDATE_DIR/scrm_admin" \
  --compose-files compose.yaml --project-name scrm-admin \
  --health-url http://192.168.24.70:18880/health --apply

health_json=$(curl --fail --silent --show-error --connect-timeout 3 --max-time 8 http://192.168.24.70:18880/health)
[[ "$health_json" == *"\"version\":\"$EXPECTED_VERSION\""* ]] || {
  echo "EXPECTED_VERSION_MISMATCH expected=$EXPECTED_VERSION response=$health_json" >&2
  false
}

trap - ERR
echo "DEPLOYMENT_COMPLETE service=$SERVICE_DIR host=$actual_host sha256=$actual_sha256"
echo "APPLICATION_VERSION=$EXPECTED_VERSION"
[[ -d "$persistent_backup" ]] && echo "PERSISTENT_BACKUP=$persistent_backup"
echo "BOOTSTRAP_FILE=$SERVICE_DIR/data/bootstrap-admin.txt"
