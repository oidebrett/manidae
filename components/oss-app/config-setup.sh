#!/bin/sh
set -e

# Open-source app config setup: Traefik config and routes, the app's environment
# file, the Postgres environment and the claim gate. Runs in the setup container.

log() { printf "%s\n" "$*"; }

HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG_DIR="${MANIDAE_ROOT:-/host-setup}/config"
TRAEFIK_DIR="${CONFIG_DIR}/traefik"
RULES_DIR="${TRAEFIK_DIR}/rules"
APP_DIR="${CONFIG_DIR}/oss-app"
# The app's secrets live outside config/, which the backup job copies to a git repository.
SECRETS_DIR="${MANIDAE_ROOT:-/host-setup}/secrets/oss-app"
HOST="${OSS_APP_SUBDOMAIN}.${OSS_APP_DOMAIN}"

mkdir -p "${RULES_DIR}" "${APP_DIR}" "${CONFIG_DIR}/letsencrypt"
umask 077
mkdir -p "${SECRETS_DIR}"

# --- The app's own environment (rendered by manidae-cloud, base64 so any value survives) ---
if [ -n "${OSS_APP_ENV_B64:-}" ]; then
  printf "%s" "${OSS_APP_ENV_B64}" | base64 -d > "${SECRETS_DIR}/app.env"
else
  : > "${SECRETS_DIR}/app.env"
fi

# --- Bundled Postgres (only for apps whose compose file ships one) ---
if [ -n "${OSS_APP_POSTGRES_IMAGE:-}" ]; then
  cat > "${SECRETS_DIR}/postgres.env" <<EOF
POSTGRES_USER=app
POSTGRES_DB=app
POSTGRES_PASSWORD=${OSS_APP_POSTGRES_PASSWORD}
EOF
fi

# --- One-off set-up steps (setup.py), e.g. change the shipped admin password ---
SETUP_REQUIRED=0
if [ -n "${OSS_APP_SETUP_B64:-}" ]; then
  printf "%s" "${OSS_APP_SETUP_B64}" | base64 -d > "${SECRETS_DIR}/setup.json"
  cp "${HERE}/setup.py" "${APP_DIR}/setup.py"
  chmod 644 "${APP_DIR}/setup.py"
  SETUP_REQUIRED=1
  cat > "${APP_DIR}/setup.env" <<EOF
UPSTREAM=http://app:${OSS_APP_PORT}
HEALTH_PATH=${OSS_APP_HEALTH_PATH:-/}
HEALTH_UPSTREAM=http://app:${OSS_APP_HEALTH_PORT:-${OSS_APP_PORT}}
HEALTH_BELOW=${OSS_APP_HEALTH_BELOW:-500}
PUBLIC_HOST=${HOST}
EOF
fi

# --- Claim gate ---
GATE_MIDDLEWARE=""
if [ "${OSS_APP_GATE:-1}" = "1" ]; then
  cp "${HERE}/gate.py" "${APP_DIR}/gate.py"
  chmod 644 "${APP_DIR}/gate.py"
  cat > "${APP_DIR}/gate.env" <<EOF
CLAIM_HASH=${OSS_APP_CLAIM_HASH}
UPSTREAM=http://app:${OSS_APP_PORT}
HEALTH_PATH=${OSS_APP_HEALTH_PATH:-/}
HEALTH_UPSTREAM=http://app:${OSS_APP_HEALTH_PORT:-${OSS_APP_PORT}}
HEALTH_BELOW=${OSS_APP_HEALTH_BELOW:-500}
APP_NAME=${OSS_APP_NAME:-your app}
PUBLIC_HOST=${HOST}
SETUP_REQUIRED=${SETUP_REQUIRED}
EOF
  GATE_MIDDLEWARE="
      middlewares:
        - claim-gate"
fi

# --- Traefik main config (no dashboard: nothing else listens on this server) ---
umask 022
cat > "${TRAEFIK_DIR}/traefik_config.yml" <<EOF
entryPoints:
  web:
    address: ":80"
    http:
      redirections:
        entryPoint:
          to: websecure
          scheme: https
  websecure:
    address: ":443"

providers:
  file:
    directory: /etc/traefik/rules
    watch: true

certificatesResolvers:
  letsencrypt:
    acme:
      email: "${EMAIL:-admin@${OSS_APP_DOMAIN}}"
      storage: /letsencrypt/acme.json
      httpChallenge:
        entryPoint: web
EOF

# --- Routes ---
{
  cat <<EOF
http:
  routers:
    oss-app:
      rule: "Host(\`${HOST}\`)"
      service: oss-app
      entryPoints:
        - websecure
      tls:
        certResolver: letsencrypt${GATE_MIDDLEWARE}
EOF
  if [ "${OSS_APP_GATE:-1}" = "1" ]; then
    cat <<EOF
    oss-gate:
      rule: "Host(\`${HOST}\`) && PathPrefix(\`/.hma\`)"
      priority: 1000
      service: oss-gate
      entryPoints:
        - websecure
      tls:
        certResolver: letsencrypt

  middlewares:
    claim-gate:
      forwardAuth:
        address: "http://gate:8099/auth"
EOF
  fi
  cat <<EOF

  services:
    oss-app:
      loadBalancer:
        servers:
          - url: "http://app:${OSS_APP_PORT}"
EOF
  if [ "${OSS_APP_GATE:-1}" = "1" ]; then
    cat <<EOF
    oss-gate:
      loadBalancer:
        servers:
          - url: "http://gate:8099"
EOF
  fi
} > "${RULES_DIR}/oss-app.yml"

log "✅ Open-source app ${OSS_APP_SLUG:-app} configured for https://${HOST} (gate: ${OSS_APP_GATE:-1})"
