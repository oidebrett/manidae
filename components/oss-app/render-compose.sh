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
redis_image="${OSS_APP_REDIS_IMAGE:-}"
gate="${OSS_APP_GATE:-1}"
setup=0; [[ -n "${OSS_APP_SETUP_B64:-}" ]] && setup=1

# The app's start command and each worker's command: one JSON list per line, written by
# manidae-cloud (oss_apps.compose_command: plain strings, `$` already doubled for compose).
# JSON is valid YAML, so a line goes into the file as is; anything else fails the build.
command_line() {
  local line="$1" re='^\[".*"\]$'
  [[ "$line" != *$'\n'* && "$line" != *$'\r'* && "$line" =~ $re ]] \
    || { echo "[oss-app] a command must be one JSON list of strings on one line" >&2; exit 1; }
  printf '%s' "$line"
}
app_command=""
if [[ -n "${OSS_APP_COMMAND_B64:-}" ]]; then
  app_command="$(printf '%s' "$OSS_APP_COMMAND_B64" | base64 -d)"
  command_line "$app_command" >/dev/null
fi
workers=()
if [[ -n "${OSS_APP_WORKERS_B64:-}" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" ]] && continue
    command_line "$line" >/dev/null
    workers+=("$line")
  done < <(printf '%s' "$OSS_APP_WORKERS_B64" | base64 -d)
fi

# Only safe characters reach the YAML: these come from our catalogue, but a bad
# value must fail the build rather than inject keys.
safe() { [[ "$1" =~ ^[A-Za-z0-9._/:@-]*$ ]] || { echo "[oss-app] unsafe value: $1" >&2; exit 1; }; }
safe "$image"; safe "$port"; safe "$pg_image"; safe "$redis_image"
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

EOF
  # The app and its workers: the same image, settings and data, each with its own command.
  app_service() {   # name, command line (may be empty)
    cat <<EOF
  $1:
    image: ${image}
    restart: unless-stopped
    env_file:
      - ./secrets/oss-app/app.env
EOF
    if [[ -n "$2" ]]; then echo "    command: $2"; fi
    if [[ -n "$volumes_csv" ]]; then
      echo "    volumes:"
      local i=0 p
      for p in "${paths[@]}"; do
        [[ -z "$p" ]] && continue
        echo "      - oss_app_data_${i}:${p}"
        i=$((i + 1))
      done
    fi
    if [[ -n "$pg_image" || -n "$redis_image" ]]; then
      echo "    depends_on:"
      if [[ -n "$pg_image" ]]; then printf '      postgres:\n        condition: service_healthy\n'; fi
      if [[ -n "$redis_image" ]]; then printf '      redis:\n        condition: service_healthy\n'; fi
    fi
    cat <<EOF
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "3"}

EOF
  }
  app_service app "$app_command"
  n=1
  for w in "${workers[@]+"${workers[@]}"}"; do
    app_service "worker-${n}" "$w"
    n=$((n + 1))
  done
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
  if [[ -n "$redis_image" ]]; then
    # Cache and queue for the app: private network only, nothing published, no persistence
    # (apps that keep real data in Redis aren't catalogued).
    cat <<EOF
  redis:
    image: ${redis_image}
    restart: unless-stopped
    command: ["redis-server", "--save", "", "--appendonly", "no"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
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
