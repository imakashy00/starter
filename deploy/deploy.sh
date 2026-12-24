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
#   - Blue-green: one container serves; a deploy starts the other colour next to
#     it, waits until it is healthy, switches Nginx, then removes the old one.
#   - If the new container never becomes healthy, it is removed and the script
#     exits non-zero, so CI shows a failed deploy. The live one was never touched.
#   - This user can't edit Nginx config. The switch is done by the root-owned
#     /usr/local/sbin/starter-switch, which sudo allows with fixed arguments only.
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
DRAIN_SECONDS=15                             # both colours run this long after a switch
SWITCH=/usr/local/sbin/starter-switch        # root helper that points Nginx at a colour
PROBE_URL=http://127.0.0.1:8099/             # loopback-only Nginx server (site.conf)
PG_CLIENT_IMAGE="postgres:18-alpine"         # pg_dump must be >= your Neon Postgres version
PROJECT="starter"                            # compose project / container name prefix
LOG_FILE="$APP_DIR/deploy.log"

# ---- Helpers ----------------------------------------------------------------
# Print a timestamped line to the terminal/CI log AND append it to deploy.log.
log() { printf '%s  %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*" | tee -a "$LOG_FILE" >&2 || true; }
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

# Ask the running Nginx which container gets the traffic: prints blue or green.
# This is the source of truth; nothing about the live colour is stored here.
live_color() {
  local upstream
  upstream="$(curl -q -s -o /dev/null --noproxy '*' --max-time 5 \
    -w '%header{x-starter-upstream}' "$PROBE_URL" || true)"
  case "${upstream##*, }" in
    127.0.0.1:8001) echo blue ;;
    127.0.0.1:8002) echo green ;;
    *) return 1 ;;
  esac
}

is_running() { [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" == "true" ]]; }

# True if the container answers on its published port (up to 3 tries).
answers() {
  local port=8001
  [[ "$1" == green ]] && port=8002
  for _ in 1 2 3; do
    curl -q -fsS -o /dev/null --noproxy '*' --max-time 5 "http://127.0.0.1:$port/health" && return 0
    sleep 1
  done
  return 1
}

# Stop gracefully (in-flight requests finish, see stop_grace_period), then remove.
remove_app() {
  local container="${PROJECT}-app-$1"
  docker inspect "$container" >/dev/null 2>&1 || return 0
  docker stop "$container" >/dev/null && docker rm "$container" >/dev/null
}

# The blue-green swap: start the idle colour on $1, move traffic, retire the old one.
# $2 and $3 are the TAG / PREVIOUS_TAG to record. Returns non-zero if the old
# container is still (or again) the one serving.
swap_to() {
  local tag="$1" old_tag="$2" old_previous="$3" new_previous live next had_old=0
  live="$(live_color)" || { log "Nginx did not say which container is live"; return 1; }
  if [[ "$live" == blue ]]; then next=green; else next=blue; fi
  is_running "${PROJECT}-app-$live" && had_old=1

  # Redeploying the same tag (e.g. after editing app.env) must not overwrite
  # PREVIOUS_TAG, or there would be nothing left to roll back to.
  new_previous="$old_tag"
  [[ "$tag" == "$old_tag" ]] && new_previous="$old_previous"

  # 1) Start the idle colour and let Compose wait for its healthcheck.
  #    TAG here overrides release.env. The live container is not touched.
  log "Starting $next on ${tag:0:12} (live: $live)"
  if ! TAG="$tag" "${COMPOSE[@]}" up -d --no-deps --force-recreate --pull never \
        --wait --wait-timeout "$HEALTH_TIMEOUT" "app-$next" >&2 || ! answers "$next"; then
    log "$next did not become healthy. Recent logs:"
    docker logs --tail 40 "${PROJECT}-app-$next" 2>&1 | tee -a "$LOG_FILE" >&2 || true
    remove_app "$next" || true
    return 1
  fi

  # 2) Move traffic. starter-switch checks the result and undoes a failed switch.
  #    Ctrl-C is ignored until the new release is recorded.
  trap '' INT TERM
  if ! sudo -n "$SWITCH" "$next" </dev/null >&2; then
    # Only remove the new container if Nginx is certainly not using it.
    if [[ "$(live_color || true)" == "$live" ]]; then remove_app "$next" || true; fi
    trap - INT TERM
    log "Traffic was not moved to $next"
    return 1
  fi
  write_release "$IMAGE" "$tag" "$new_previous" || log "WARNING: could not update $RELEASE_FILE"
  trap - INT TERM
  log "Traffic now goes to $next"

  # 3) Keep the old container while Nginx finishes requests it already sent there.
  (( had_old )) || { log "No old container to retire"; return 0; }
  sleep "$DRAIN_SECONDS"

  # 4) Last chance to go back instantly: is the new one still fine under traffic?
  if ! answers "$next"; then
    log "$next stopped answering after the switch. Moving traffic back to $live"
    docker logs --tail 40 "${PROJECT}-app-$next" 2>&1 | tee -a "$LOG_FILE" >&2 || true
    if sudo -n "$SWITCH" "$live" </dev/null >&2; then
      write_release "$IMAGE" "$old_tag" "$old_previous" || log "WARNING: could not update $RELEASE_FILE"
      sleep "$DRAIN_SECONDS"
      remove_app "$next" || true
    else
      log "WARNING: could not move traffic back; both containers left running"
    fi
    return 1
  fi

  log "Retiring $live"
  remove_app "$live" || log "WARNING: could not remove ${PROJECT}-app-$live; remove it by hand"
}

# Fail before touching anything if Nginx or the sudo rule isn't set up.
preflight() {
  [[ -f "$RELEASE_FILE" ]] || die "$RELEASE_FILE missing (see VPS guide, section 13)"
  [[ -f "$APP_ENV_FILE" ]] || die "$APP_ENV_FILE missing"
  IMAGE="$(read_env IMAGE "$RELEASE_FILE")"
  [[ -n "$IMAGE" ]] || die "IMAGE not set in $RELEASE_FILE"
  # </dev/null: stdin may hold the CI token, which cmd_deploy reads later.
  sudo -n "$SWITCH" check </dev/null >&2 || die "starter-switch is not ready (see VPS guide, section 11.5). Nothing was changed."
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
  local new_tag="$1" current_tag previous_tag

  # Only accept a full lowercase git SHA. Nothing else can reach docker/compose.
  [[ "$new_tag" =~ ^[0-9a-f]{40}$ ]] || die "Refusing to deploy: '$new_tag' is not a 40-char git SHA"
  preflight
  current_tag="$(read_env TAG "$RELEASE_FILE")"
  previous_tag="$(read_env PREVIOUS_TAG "$RELEASE_FILE")"

  log "=== Deploy ${new_tag:0:12} (currently ${current_tag:0:12}) ==="

  # 1) Pull the image. If CI piped a token on stdin, log in to ghcr.io with a
  #    throwaway Docker config directory, pull, then delete it. The token is
  #    never written to ~/.docker and expires when the CI job ends anyway.
  if [[ ! -t 0 ]] && IFS= read -r -t 5 token && [[ -n "$token" ]]; then
    PULL_CONFIG="$(mktemp -d)"   # deleted by the EXIT trap even if login/pull fails
    printf '%s' "$token" | DOCKER_CONFIG="$PULL_CONFIG" docker login ghcr.io -u ci --password-stdin >/dev/null
    unset token
    log "Pulling $IMAGE:${new_tag:0:12}"
    DOCKER_CONFIG="$PULL_CONFIG" docker pull --quiet "$IMAGE:$new_tag" >/dev/null
    rm -rf "$PULL_CONFIG"; PULL_CONFIG=""
  else
    # Manual deploy: use your own saved `docker login ghcr.io`, or a local image.
    log "Pulling $IMAGE:${new_tag:0:12} (no CI token; using saved credentials)"
    docker pull --quiet "$IMAGE:$new_tag" >/dev/null || docker image inspect "$IMAGE:$new_tag" >/dev/null \
      || die "Image $IMAGE:$new_tag not available"
  fi

  # 2) Back up the database, then 3) run migrations with the NEW image.
  #    If migrations fail, the old container is still serving: nothing breaks.
  #    (Postgres runs each Alembic migration in a transaction, so a failed
  #    migration rolls back cleanly.)
  if [[ "${SKIP_BACKUP:-0}" != "1" ]]; then
    backup_database "pre-${new_tag:0:12}"
  fi
  log "Running database migrations"
  TAG="$new_tag" "${COMPOSE[@]}" run --rm --no-deps migrate \
    || die "Migrations failed. Old version is still serving. Backup is in $BACKUP_DIR"

  # 4) Swap blue and green.
  swap_to "$new_tag" "$current_tag" "$previous_tag" \
    || die "Deploy of ${new_tag:0:12} failed. See above; check with: deploy.sh status"

  prune_images "$IMAGE" "$new_tag" "$(read_env PREVIOUS_TAG "$RELEASE_FILE")"
  log "=== Deploy ${new_tag:0:12} succeeded ==="
}

cmd_rollback() {
  local current previous
  preflight
  current="$(read_env TAG "$RELEASE_FILE")"
  previous="$(read_env PREVIOUS_TAG "$RELEASE_FILE")"
  [[ -n "$previous" ]] || die "No PREVIOUS_TAG recorded; nothing to roll back to"
  docker image inspect "$IMAGE:$previous" >/dev/null 2>&1 \
    || die "Image ${previous:0:12} is no longer on this server; use: deploy.sh deploy $previous"
  log "=== Rollback ${current:0:12} -> ${previous:0:12} ==="
  log "NOTE: database migrations are NOT reverted. Restore a dump from $BACKUP_DIR if needed."
  # Same swap as a deploy, so a rollback has no downtime either.
  swap_to "$previous" "$current" "$previous" \
    || die "Rollback to ${previous:0:12} failed. See above; check with: deploy.sh status"
  log "=== Rollback complete ==="
}

cmd_backup() {
  [[ -f "$APP_ENV_FILE" ]] || die "$APP_ENV_FILE missing"
  backup_database "nightly"
}

cmd_status() {
  cat "$RELEASE_FILE"
  echo "LIVE=$(live_color || echo 'unknown (is Nginx running?)')"
  docker ps -a --filter "name=^${PROJECT}-app-" --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'
}

# ---- Entry point ---------------------------------------------------------------
# Temporary Docker login directory (holds the CI token for a few seconds).
# Always removed on exit, even if the script dies halfway.
PULL_CONFIG=""
IMAGE=""       # set by preflight
trap 'if [[ -n "$PULL_CONFIG" ]]; then rm -rf "$PULL_CONFIG"; fi' EXIT

main() {
  cd "$APP_DIR"
  # Keep going if the SSH session drops: a swap must not stop halfway.
  trap '' HUP PIPE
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
