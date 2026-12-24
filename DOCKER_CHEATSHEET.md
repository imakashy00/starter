# Docker cheatsheet: running the starter locally

Everything runs in Docker: Postgres and the FastAPI app with auto-reload.
You only need **Docker Desktop** (or Docker Engine + Compose v2) and `make`.

## Files

| File | What it is |
|---|---|
| `compose.yaml` | **Local** stack: `db` (Postgres 18), `app` (auto-reload), `migrate` (one-off). |
| `Dockerfile.dev` | Dev image: dependencies only. Your code is bind-mounted, so edits apply instantly. |
| `Dockerfile` | **Production** image: multi-stage, non-root, read-only friendly, health-checked. |
| `deploy/docker-compose.prod.yml` | **Production** stack on the VPS: blue-green, one live container (see `VPS_GUIDE.md`). |
| `.dockerignore` | Keeps `.env`, `.git`, tests and docs out of images. |
| `Makefile` | Short commands for everything below. Run `make` to list them. |

---

## First run (about 5 minutes)

```bash
cp .env.example .env          # 1. create your config
make secrets                  # 2. paste the two values into .env
#    3. add GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET to .env
#       (Google Console redirect URI: http://localhost:8000/auth/callback)
make up                       # 4. build + start db and app
make migrate                  # 5. create the tables
open http://localhost:8000    # 6. sign in with Google
```

Paddle and Resend keys are optional locally. Without them, checkout shows
"not configured" and emails are printed to the logs instead of being sent.

---

## Daily use

| Do this | Command |
|---|---|
| Start | `make up` |
| Stop (keeps data) | `make down` |
| Follow app logs | `make logs` |
| Container status | `make ps` |
| Restart the app | `make restart` |
| Shell inside the app container | `make shell` |
| Run tests | `make test` · one test: `make test a="-k checkout"` |
| Open psql | `make psql` |
| Apply migrations | `make migrate` |
| New migration | `make revision m="add posts"` (see `ALEMBIC_CHEATSHEET.md`) |
| Add a Python package | `make add pkg=httpx` · dev only: `make add pkg="--dev ruff"` |
| Rebuild after dependency changes | `make build` |
| Back up the local database | `make db-backup` → `backups/dev-<date>.dump` |
| Restore a backup | `make db-restore f=backups/<file>.dump` (asks first) |
| Wipe the local database | `make db-reset` (asks first) |

Code changes need no restart: uvicorn reloads automatically.
**Dependency** changes (`pyproject.toml` / `uv.lock`) need `make build`.

---

## Keeping your data

A container is disposable: what it writes to its own filesystem is deleted when the
container is removed. Data survives only in a **volume**, a **bind mount** (a folder on
your machine), or an outside service.

| Data | Local | VPS |
|---|---|---|
| Database | `pgdata` volume | Neon, plus dumps in `/opt/starter/backups/` |
| Log file | `./logs/app.log` | `starter-logs-blue` / `starter-logs-green` volumes (errors only) |
| Settings and secrets | `.env` | `/opt/starter/app.env` |
| Files the app writes under `/app` | your repo folder | blocked (read-only) unless you mount a volume |
| `/tmp`, in-memory variables, rate-limit counters | lost on restart | lost on restart |

**What deletes the local database?**

| Command | Database |
|---|---|
| `make down`, `docker compose stop`, reboot, `make build` | kept |
| `make db-reset`, `docker compose down -v` | **deleted** |
| `docker volume prune -a` while the stack is down | **deleted** |
| Docker Desktop → *Clean / Purge data* or *Reset to factory defaults* | **deleted** |
| Changing `name: starter-dev` or `pgdata` in `compose.yaml` | looks empty; the data is in the old volume |

Run `make db-backup` before anything in bold. To restore after a wipe:
`make up`, then `make db-restore f=backups/<file>.dump`.

Data gone? Check that the volume exists (`docker volume ls | grep pgdata` should show
`starter-dev_pgdata`) and that you started the stack with `make up`, not a plain
`docker run postgres`, which has no named volume.

**Changing a value in `.env`:** run `make up`. `make restart` keeps the old values,
because Docker reads `.env` only when it creates the container.

### Saving a new directory (e.g. user uploads in `/app/data`)

The app stores no files today. If you add uploads:

**Local:** no Docker change. Write to `/app/data`; it appears as `./data` in the repo
(ignored by git and by image builds).

**VPS:**

1. `Dockerfile`: create the directory and give it to the app user.
   ```dockerfile
   RUN mkdir -p /app/logs /app/data && chown app:app /app/logs /app/data
   ```
2. `deploy/docker-compose.prod.yml`: mount one shared volume in **both** `app-blue` and
   `app-green`, so uploads are still there after a deploy switches colour.
   ```yaml
   services:
     app-blue:
       volumes:
         - logs-blue:/app/logs
         - appdata:/app/data
     app-green:
       volumes:
         - logs-green:/app/logs
         - appdata:/app/data
   volumes:
     appdata:
       name: starter-appdata
   ```
3. Copy the compose file to the VPS (`VPS_GUIDE.md` §13.1), then push to deploy.
4. Back the volume up yourself: `deploy.sh backup` covers only the database.

For real user uploads, object storage (Cloudflare R2, S3) is the better choice: it
survives losing the VPS.

---

## Useful raw Docker commands

```bash
docker compose ps                         # what's running
docker compose logs -f db                 # database logs
docker compose exec app bash              # shell in the RUNNING app container
docker compose run --rm app python -c "print('hi')"   # one-off command
docker compose down -v                    # stop and DELETE volumes (data!)
docker system df                          # disk used by Docker
docker system prune                       # remove stopped containers and dangling images
docker builder prune                      # clear the build cache
```

Connect a GUI client (TablePlus, DBeaver, pgAdmin) to the dev database:
`host=127.0.0.1 port=5433 user=postgres password=postgres db=starter`

---

## Build and run the production image locally

Do this before deploying, to catch problems that only appear in the production image:

```bash
docker build -t starter:local .
docker run --rm -p 127.0.0.1:8080:8000 \
  --read-only --tmpfs /tmp -v starter-local-logs:/app/logs \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --env-file .env \
  -e DATABASE_URL=postgresql+asyncpg://postgres:postgres@host.docker.internal:5433/starter \
  -e BASE_URL=http://localhost:8080 \
  starter:local
curl -i http://localhost:8080/health      # → 200 OK
```

`--rm` deletes the container when it stops. The data survives: the database is the dev
one (`make up` must be running) and the logs are in the `starter-local-logs` volume.

---

## Running without Docker

You need Python 3.13, [uv](https://docs.astral.sh/uv/), and a Postgres (local or Neon).

```bash
uv sync                                   # create .venv with all dependencies
# set DATABASE_URL in .env (e.g. the Docker db on port 5433, or Neon)
uv run alembic upgrade head
uv run uvicorn main:app --reload          # http://localhost:8000
uv run pytest -q
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `port is already allocated` (8000/5433) | Something else uses the port: `lsof -i :8000`. Stop it or change the port in `compose.yaml`. |
| App can't reach the database | Inside Docker, the host is `db`, not `localhost`. `compose.yaml` already sets this; don't override `DATABASE_URL` for containers. |
| `relation "users" does not exist` | You forgot `make migrate`. |
| Google error `redirect_uri_mismatch` | Add exactly `http://localhost:8000/auth/callback` to the OAuth client in Google Cloud. |
| Signed in but immediately signed out | `BASE_URL` starts with `https://` while you use `http://localhost`, so cookies are `Secure` and the browser drops them. Use `BASE_URL=http://localhost:8000` locally. |
| New package not found | `make build` after `make add` / editing `pyproject.toml`. |
| Weird stale state | `make down && make up`. Last resort: `make db-reset`. |
