#!/usr/bin/env bash
# =============================================================================
# Zero-downtime deploy script. Lives on the VPS at /opt/starter/deploy.sh
#
# Usage (on the VPS, as the deploy user):
#   ./deploy.sh deploy <40-char-git-sha>   pull that image, back up DB, migrate, roll out
#   ./deploy.sh rollback                   switch back to the previously deployed image
#   ./deploy.sh status                     show what is running
#   ./deploy.sh backup                     dump the database now (nightly cron uses this)
#
# Usage from GitHub Actions:
#   The CI SSH key is locked in ~/.ssh/authorized_keys with
#   command="/opt/starter/deploy.sh ci". Whatever CI asks to run arrives in
#   $SSH_ORIGINAL_COMMAND and is validated here, so even a leaked CI key can
#   only ever run "deploy <sha>". It can't get a shell.
#   CI sends a short-lived GitHub token on stdin; it's used once to pull the
#   private image and is never written to disk.
#
# Safety:
#   - Only one deploy at a time (flock).
#   - Database backup (pg_dump) before every migration.
#   - Containers are replaced one at a time; each must report healthy before
#     the next is touched. Nginx sends traffic to whichever one is up.
#   - If a new container never becomes healthy, both are put back on the
#     previous image and the script exits non-zero, so CI shows a failed deploy.
# =============================================================================

# -e: stop on any error   -u: error on unset variables   -o pipefail: a failing
# command inside a pipe fails the whole pipe (e.g. pg_dump | gzip).
set -euo pipefail

# Files created by this script are private to the deploy user (backups!).
umask 077

# ---- Settings ---------------------------------------------------------------
APP_DIR="${APP_DIR:-/opt/starter}"           # where compose file, env files and backups live
COMPOSE=(docker compose --project-directory "$APP_DIR" -f "$APP_DIR/docker-compose.yml" --env-file "$APP_DIR/release.env")
RELEASE_FILE="$APP_DIR/release.env"          # remembers IMAGE / TAG / PREVIOUS_TAG
APP_ENV_FILE="$APP_DIR/app.env"              # app secrets (DATABASE_URL etc.)
BACKUP_DIR="$APP_DIR/backups"                # pre-migration database dumps
BACKUPS_TO_KEEP=30                           # delete older dumps beyond this many
IMAGES_TO_KEEP=5                             # keep this many old images for fast rollback
HEALTH_TIMEOUT=120                           # seconds to wait for a container to become healthy
PG_CLIENT_IMAGE="postgres:18-alpine"         # pg_dump must be >= your Neon Postgres version
SERVICES=(app-1 app-2)                       # rolled one at a time, in this order
PROJECT="starter"                            # compose project / container name prefix
LOG_FILE="$APP_DIR/deploy.log"

# ---- Helpers ----------------------------------------------------------------
# Print a timestamped line to the terminal/CI log AND append it to deploy.log.
log() { printf '%s  %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*" | tee -a "$LOG_FILE" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Read one KEY=value from an env file (handles optional surrounding quotes).
read_env() {
  local key="$1" file="$2" line
  line="$(grep -E "^${key}=" "$file" | tail -n1 || true)"
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

# Write release.env atomically (write a temp file, then rename over the old one).
write_release() {
  local image="$1" tag="$2" previous="$3"
  printf 'IMAGE=%s\nTAG=%s\nPREVIOUS_TAG=%s\n' "$image" "$tag" "$previous" > "$RELEASE_FILE.tmp"
  mv "$RELEASE_FILE.tmp" "$RELEASE_FILE"
}

# Wait until Docker's healthcheck reports "healthy" for a service.
wait_healthy() {
  local service="$1" container status waited=0
  container="${PROJECT}-${service}"
  while (( waited < HEALTH_TIMEOUT )); do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container" 2>/dev/null || echo missing)"
    case "$status" in
      healthy) log "  $container is healthy"; return 0 ;;
      unhealthy|exited|dead|missing) log "  $container is $status"; return 1 ;;
    esac
    sleep 3; waited=$(( waited + 3 ))
  done
  log "  $container did not become healthy within ${HEALTH_TIMEOUT}s"
  return 1
}

# Recreate one service with the given tag, then wait for it to be healthy.
roll_service() {
  local service="$1" tag="$2"
  log "Starting $service on ${tag:0:12}"
  # TAG on the command line overrides release.env for this one call.
  # --no-deps: don't touch other services.  --force-recreate: always replace.
  TAG="$tag" "${COMPOSE[@]}" up -d --no-deps --force-recreate "$service"
  wait_healthy "$service"
}

# Put every app container back on a known-good tag (used when a deploy fails).
restore_all() {
  local tag="$1" service
  [[ -n "$tag" ]] || { log "No previous release to restore. Containers left as-is."; return 0; }
  log "Restoring all containers to ${tag:0:12}"
  for service in "${SERVICES[@]}"; do
    roll_service "$service" "$tag" || log "  WARNING: $service still unhealthy on ${tag:0:12}"
  done
}

# pg_dump the Neon database into $BACKUP_DIR before migrations run.
backup_database() {
  local label="$1" db_url file
  db_url="$(read_env DATABASE_URL "$APP_ENV_FILE")"
  [[ -n "$db_url" ]] || die "DATABASE_URL missing from $APP_ENV_FILE"
  # pg_dump speaks plain libpq URLs: strip SQLAlchemy driver suffixes (+asyncpg, +psycopg).
  db_url="$(printf '%s' "$db_url" | sed -E 's#^postgres(ql)?\+[a-z0-9]+://#postgresql://#')"
  mkdir -p "$BACKUP_DIR"
  file="$BACKUP_DIR/${PROJECT}-$(date -u +%Y%m%dT%H%M%SZ)-${label}.dump"
  log "Backing up database to $file"
  # The URL (contains the DB password) goes in via an environment variable, not
  # a command-line argument, so it never shows up in `ps` output.
  # -Fc = compressed custom format; restore with pg_restore.
  if ! PGURL="$db_url" docker run --rm -e PGURL "$PG_CLIENT_IMAGE" \
        sh -c 'pg_dump --format=custom --no-owner --no-privileges "$PGURL"' > "$file"; then
    rm -f "$file"
    die "Database backup failed. Deploy aborted (nothing was changed)."
  fi
  log "  backup size: $(du -h "$file" | cut -f1)"
  # Keep only the newest $BACKUPS_TO_KEEP dumps.
  ls -1t "$BACKUP_DIR"/"${PROJECT}"-*.dump 2>/dev/null | tail -n +$(( BACKUPS_TO_KEEP + 1 )) | xargs -r rm -f
}

# Delete old images of our app, keeping the current, previous and newest few.
prune_images() {
  local image="$1" keep_a="$2" keep_b="$3"
  # Newest first; skip the two tags in use; remove everything past the newest few.
  # "|| true": pruning is housekeeping and must never fail a good deploy.
  { docker image ls "$image" --format '{{.Tag}}' \
      | grep -vxF -e "$keep_a" -e "${keep_b:-__none__}" -e latest -e '<none>' \
      | tail -n +$(( IMAGES_TO_KEEP + 1 )) \
      | while read -r old; do docker image rm "$image:$old" >/dev/null 2>&1 || true; done; } || true
  docker image prune -f >/dev/null || true   # dangling layers only
}

# ---- Commands -----------------------------------------------------------------
cmd_deploy() {
  local new_tag="$1" image current_tag

  # Only accept a full lowercase git SHA. Nothing else can reach docker/compose.
  [[ "$new_tag" =~ ^[0-9a-f]{40}$ ]] || die "Refusing to deploy: '$new_tag' is not a 40-char git SHA"
  [[ -f "$RELEASE_FILE" ]] || die "$RELEASE_FILE missing (see VPS guide, step 'first deploy')"
  [[ -f "$APP_ENV_FILE" ]] || die "$APP_ENV_FILE missing"

  image="$(read_env IMAGE "$RELEASE_FILE")"
  current_tag="$(read_env TAG "$RELEASE_FILE")"
  [[ -n "$image" ]] || die "IMAGE not set in $RELEASE_FILE"

  log "=== Deploy ${new_tag:0:12} (currently ${current_tag:0:12}) ==="

  # 1) Pull the image. If CI piped a token on stdin, log in to ghcr.io with a
  #    throwaway Docker config directory, pull, then delete it. The token is
  #    never written to ~/.docker and expires when the CI job ends anyway.
  if [[ ! -t 0 ]] && IFS= read -r -t 5 token && [[ -n "$token" ]]; then
    PULL_CONFIG="$(mktemp -d)"   # deleted by the EXIT trap even if login/pull fails
    printf '%s' "$token" | DOCKER_CONFIG="$PULL_CONFIG" docker login ghcr.io -u ci --password-stdin >/dev/null
    unset token
    log "Pulling $image:${new_tag:0:12}"
    DOCKER_CONFIG="$PULL_CONFIG" docker pull --quiet "$image:$new_tag" >/dev/null
    rm -rf "$PULL_CONFIG"; PULL_CONFIG=""
  else
    # Manual deploy: use your own saved `docker login ghcr.io`, or a local image.
    log "Pulling $image:${new_tag:0:12} (no CI token; using saved credentials)"
    docker pull --quiet "$image:$new_tag" >/dev/null || docker image inspect "$image:$new_tag" >/dev/null \
      || die "Image $image:$new_tag not available"
  fi

  # 2) Back up the database, then 3) run migrations with the NEW image.
  #    If migrations fail, the old containers are still serving: nothing breaks.
  #    (Postgres runs each Alembic migration in a transaction, so a failed
  #    migration rolls back cleanly.)
  if [[ "${SKIP_BACKUP:-0}" != "1" ]]; then
    backup_database "pre-${new_tag:0:12}"
  fi
  log "Running database migrations"
  TAG="$new_tag" "${COMPOSE[@]}" run --rm --no-deps migrate \
    || die "Migrations failed. Old version is still serving. Backup is in $BACKUP_DIR"


  # 4) Rolling restart: one container at a time.
  local service
  for service in "${SERVICES[@]}"; do
    if ! roll_service "$service" "$new_tag"; then
      log "Health check failed for $service. Recent logs:"
      docker logs --tail 40 "${PROJECT}-$service" 2>&1 | tee -a "$LOG_FILE" >&2 || true
      restore_all "$current_tag"
      die "Deploy of ${new_tag:0:12} failed and was rolled back to ${current_tag:0:12}"
    fi
  done

  # 5) Record the release (only after everything is healthy) and clean up.
  write_release "$image" "$new_tag" "$current_tag"
  prune_images "$image" "$new_tag" "$current_tag"
  log "=== Deploy ${new_tag:0:12} succeeded ==="
}

cmd_rollback() {
  local image current previous
  image="$(read_env IMAGE "$RELEASE_FILE")"
  current="$(read_env TAG "$RELEASE_FILE")"
  previous="$(read_env PREVIOUS_TAG "$RELEASE_FILE")"
  [[ -n "$previous" ]] || die "No PREVIOUS_TAG recorded; nothing to roll back to"
  log "=== Rollback ${current:0:12} -> ${previous:0:12} ==="
  log "NOTE: database migrations are NOT reverted. Restore a dump from $BACKUP_DIR if needed."
  local service
  for service in "${SERVICES[@]}"; do
    roll_service "$service" "$previous" || die "Rollback: $service unhealthy on ${previous:0:12}"
  done
  write_release "$image" "$previous" "$current"
  log "=== Rollback complete ==="
}

cmd_backup() {
  [[ -f "$APP_ENV_FILE" ]] || die "$APP_ENV_FILE missing"
  backup_database "nightly"
}

cmd_status() {
  cat "$RELEASE_FILE"
  "${COMPOSE[@]}" ps
}

# ---- Entry point ---------------------------------------------------------------
# Temporary Docker login directory (holds the CI token for a few seconds).
# Always removed on exit, even if the script dies halfway.
PULL_CONFIG=""
trap 'if [[ -n "$PULL_CONFIG" ]]; then rm -rf "$PULL_CONFIG"; fi' EXIT

main() {
  cd "$APP_DIR"
  touch "$LOG_FILE"

  local mode="${1:-}"
  # Forced-command mode: the real request is in $SSH_ORIGINAL_COMMAND.
  if [[ "$mode" == "ci" ]]; then
    # Split into exactly two words; anything else is rejected below.
    read -r -a req <<< "${SSH_ORIGINAL_COMMAND:-}"
    [[ "${#req[@]}" -eq 2 && "${req[0]}" == "deploy" ]] \
      || die "CI key may only run 'deploy <sha>' (got: '${SSH_ORIGINAL_COMMAND:-<empty>}')"
    set -- deploy "${req[1]}"
    mode="deploy"
  fi

  # Only one deploy/rollback at a time. A second one waits up to 10 minutes.
  exec 9>"$APP_DIR/.deploy.lock"
  flock -w 600 9 || die "Another deploy is still running"

  case "$mode" in
    deploy)   [[ $# -eq 2 ]] || die "usage: deploy.sh deploy <git-sha>"; cmd_deploy "$2" ;;
    rollback) cmd_rollback ;;
    status)   cmd_status ;;
    backup)   cmd_backup ;;
    *) echo "usage: $0 {deploy <sha>|rollback|status|backup}" >&2; exit 2 ;;
  esac
}

main "$@"
