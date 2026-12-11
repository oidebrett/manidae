#!/usr/bin/env bash
# Prints the compose services (arg "services") or top-level volumes (arg "volumes")
# for one open-source app, from OSS_APP_* variables set by manidae-cloud.
#
# One generic component serves every catalogued app: the per-app facts are data
# (image, port, data paths, optional Postgres), never per-app code. The app's own
# environment is written to secrets/oss-app/app.env by config-setup.sh (outside the
# backed-up config/), so values never pass through the orchestrator's envsubst.
set -euo pipefail

part="${1:-services}"
image="${OSS_APP_IMAGE:?OSS_APP_IMAGE is required}"
port="${OSS_APP_PORT:?OSS_APP_PORT is required}"
volumes_csv="${OSS_APP_VOLUMES:-}"
pg_image="${OSS_APP_POSTGRES_IMAGE:-}"
gate="${OSS_APP_GATE:-1}"
setup=0; [[ -n "${OSS_APP_SETUP_B64:-}" ]] && setup=1

# Only safe characters reach the YAML: these come from our catalogue, but a bad
# value must fail the build rather than inject keys.
safe() { [[ "$1" =~ ^[A-Za-z0-9._/:@-]*$ ]] || { echo "[oss-app] unsafe value: $1" >&2; exit 1; }; }
safe "$image"; safe "$port"; safe "$pg_image"
[[ "$port" =~ ^[0-9]+$ ]] || { echo "[oss-app] OSS_APP_PORT must be a number" >&2; exit 1; }

IFS=',' read -r -a paths <<< "$volumes_csv"
for p in "${paths[@]:-}"; do [[ -z "$p" ]] || safe "$p"; done

pg_data_path() {
  # Postgres 18+ images keep data under /var/lib/postgresql (they refuse the old path)
  local tag="${pg_image##*:}" major
  major="${tag%%[.-]*}"
  if [[ "$major" =~ ^[0-9]+$ && "$major" -ge 18 ]]; then echo /var/lib/postgresql; else echo /var/lib/postgresql/data; fi
}

if [[ "$part" == "services" ]]; then
  cat <<EOF
  traefik:
    image: traefik:v3.6
    restart: unless-stopped
    command:
      - --configFile=/etc/traefik/traefik_config.yml
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./config/traefik:/etc/traefik:ro
      - ./config/letsencrypt:/letsencrypt
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

  app:
    image: ${image}
    restart: unless-stopped
    env_file:
      - ./secrets/oss-app/app.env
EOF
  if [[ -n "$volumes_csv" ]]; then
    echo "    volumes:"
    i=0
    for p in "${paths[@]}"; do
      [[ -z "$p" ]] && continue
      echo "      - oss_app_data_${i}:${p}"
      i=$((i + 1))
    done
  fi
  if [[ -n "$pg_image" ]]; then
    cat <<EOF
    depends_on:
      postgres:
        condition: service_healthy
EOF
  fi
  cat <<EOF
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

EOF
  if [[ "$gate" == "1" ]]; then
    cat <<EOF
  gate:
    image: python:3.13-alpine
    restart: unless-stopped
    command: ["python", "/gate/gate.py"]
    env_file:
      - ./config/oss-app/gate.env
    volumes:
      - ./config/oss-app/gate.py:/gate/gate.py:ro
      - oss_app_gate:/state
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

EOF
  fi
  if [[ "$setup" == "1" ]]; then
    # One-off set-up steps (setup.py). Needs the Docker socket to run commands inside the
    # app container; nothing routes to it and it exits when done. A redeploy starts it
    # again, and it stops at once because /state/setup-done exists.
    cat <<EOF
  setup:
    image: python:3.13-alpine
    restart: on-failure
    command: ["python", "/setup/setup.py"]
    env_file:
      - ./config/oss-app/setup.env
    volumes:
      - ./config/oss-app/setup.py:/setup/setup.py:ro
      - ./secrets/oss-app/setup.json:/setup/steps.json:ro
      - ./secrets/oss-app/app.env:/setup/app.env:ro
      - /var/run/docker.sock:/var/run/docker.sock
      - oss_app_gate:/state
    depends_on:
      - app
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

EOF
  fi
  if [[ -n "$pg_image" ]]; then
    cat <<EOF
  postgres:
    image: ${pg_image}
    restart: unless-stopped
    env_file:
      - ./secrets/oss-app/postgres.env
    volumes:
      - oss_app_pg:$(pg_data_path)
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app -d app"]
      interval: 5s
      timeout: 5s
      retries: 30
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

EOF
  fi
elif [[ "$part" == "volumes" ]]; then
  i=0
  for p in "${paths[@]:-}"; do
    [[ -z "$p" ]] && continue
    echo "  oss_app_data_${i}:"
    i=$((i + 1))
  done
  [[ "$gate" == "1" || "$setup" == "1" ]] && echo "  oss_app_gate:"
  [[ -n "$pg_image" ]] && echo "  oss_app_pg:"
  true
else
  echo "usage: $0 services|volumes" >&2
  exit 2
fi
