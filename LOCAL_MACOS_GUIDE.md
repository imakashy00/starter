# Run the starter locally on macOS

There are two ways to run it. Pick one; both serve http://localhost:8000.

| | A. Native | B. Docker |
|---|---|---|
| Needs | Homebrew, `uv`, Postgres 18 | Docker Desktop |
| Database | Homebrew Postgres, port **5432** | Container, port **5433** |
| Start | `uv run uvicorn main:app --reload` | `make up` |
| `make` targets | only `make secrets` | all of them |

The two databases are separate: users created in one don't appear in the other.

Run every command from the repo root.

---

## 1. Configure `.env` (both routes)

If you don't have a `.env` yet:

```bash
cp .env.example .env
make secrets            # paste the two printed lines over the ones in .env
```

Keep these values for local work:

```ini
ENV=development
BASE_URL=http://localhost:8000
```

### Google sign-in

The landing page works without this, but the dashboard and account page need it.

1. Open [Google Cloud Console → Credentials](https://console.cloud.google.com/apis/credentials).
2. Create an OAuth client ID of type **Web application**. If asked, set up the consent
   screen first, and add yourself as a test user.
3. Add this authorized redirect URI exactly: `http://localhost:8000/auth/callback`
4. Put the ID and secret in `.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

Paddle and Resend are optional. Without a Resend key, emails are logged, not sent.

---

## 2A. Start natively

**First time only:**

```bash
brew install uv postgresql@18                 # skip what you already have
brew services start postgresql@18
"$(brew --prefix postgresql@18)/bin/createdb" starter
uv sync                                       # Python packages into .venv
```

In `.env`, replace the `DATABASE_URL` line (the example points at Docker's port 5433).
Homebrew Postgres uses your macOS username (`whoami`) and no password by default:

```ini
DATABASE_URL=postgresql+asyncpg://YOUR_MAC_USERNAME@localhost:5432/starter
```

Create the tables:

```bash
uv run alembic upgrade head
```

**Every time:**

```bash
brew services start postgresql@18             # does nothing if already running
uv run uvicorn main:app --reload
```

Stop the app with `Ctrl+C`.

## 2B. Start with Docker

**First time only:**

```bash
brew install --cask docker-desktop
open -a Docker                                # wait until it says it is running
make up                                       # build, then start the db and app
make migrate                                  # create the tables
```

`DATABASE_URL` in `.env` doesn't matter here; `compose.yaml` overrides it.

**Every time:** `make up` to start, `make logs` to follow, `make down` to stop (data is kept).

---

## 3. Check that it works

```bash
curl -i http://localhost:8000/health          # expect 200 OK
open http://localhost:8000
```

Use `localhost`, not `127.0.0.1`, or Google sign-in fails with `redirect_uri_mismatch`.

---

## 4. Things to try

1. **Sign in** with Google. You land on the dashboard with a 15-day trial, and the log
   shows `Email not configured; would send 'Welcome to ...'` if Resend has no key.
2. **Look around:** `/account` for the subscription page, `/docs` for the API
   (both redirect to `/` when you are signed out).
3. **Edit the page:** change some text in `app/templates/index.html` and refresh.
   Python changes reload the server automatically.
4. **Look in the database:** `psql starter` (native) or `make psql` (Docker).

   ```sql
   SELECT email, status, trial_end FROM users JOIN subscriptions ON user_id = users.id;
   ```

5. **Expire your trial**, then refresh `/account`:

   ```sql
   UPDATE subscriptions SET trial_end = now() - interval '1 day' WHERE status = 'trial';
   -- undo
   UPDATE subscriptions SET trial_end = now() + interval '15 days' WHERE status = 'trial';
   ```

### Test checkout (optional)

1. Fill in the `PADDLE_*` values from a [Paddle sandbox](https://sandbox-vendors.paddle.com)
   account, following "Paddle setup" in the [README](README.md#paddle-setup).
2. Paddle can't reach `localhost`, so open a temporary public tunnel in a second terminal:

   ```bash
   brew install cloudflared
   cloudflared tunnel --url http://localhost:8000
   ```

3. In Paddle's notification settings, set the destination to
   `https://<printed-name>.trycloudflare.com/webhook/paddle`. The name changes every time
   you restart the tunnel. Leave `BASE_URL` as localhost.
4. Restart the app (Docker: `make up`) to load the new `.env` values. Then buy a plan on
   `/account` with card `4242 4242 4242 4242`, any future expiry and any CVC.

While the tunnel is open, anyone with the URL can reach your local app. Close it with `Ctrl+C`.

---

## 5. Everyday commands

| Task | Native | Docker |
|---|---|---|
| Apply migrations | `uv run alembic upgrade head` | `make migrate` |
| New migration | `uv run alembic revision --autogenerate -m "add posts"` | `make revision m="add posts"` |
| Add a package | `uv add httpx` | `make add pkg=httpx` |
| Load `.env` changes | `Ctrl+C`, start again | `make up` (not `make restart`) |
| Stop the database | `brew services stop postgresql@18` | `make down` |
| **Delete all local data** | `dropdb starter && createdb starter`, then migrate | `make db-reset`, `make up`, `make migrate` |

`uv run pytest` and `make test` find nothing yet, because the repo has no `tests/` folder.

---

## 6. Troubleshooting

| Problem | Fix |
|---|---|
| `Database check failed` in the log | Postgres is stopped or `DATABASE_URL` is wrong. Native uses port 5432, Docker 5433. |
| `role "postgres" does not exist` | Use your macOS username in `DATABASE_URL`. |
| `database "starter" does not exist` | Run `createdb starter`. |
| `relation "users" does not exist` | Apply the migrations. |
| `address already in use` / `port is already allocated` | Find the process with `lsof -i :8000`. Often the other route is still running. |
| `redirect_uri_mismatch` | Register `http://localhost:8000/auth/callback` exactly, and browse via `localhost`. |
| Signed out right after signing in | `BASE_URL` must start with `http://` locally, not `https://`. |
| `docker: command not found` | Install Docker Desktop and open it once. |
| `Cannot connect to the Docker daemon` | Run `open -a Docker` and wait for it to start. |

More detail: [DOCKER_CHEATSHEET.md](DOCKER_CHEATSHEET.md) · [ALEMBIC_CHEATSHEET.md](ALEMBIC_CHEATSHEET.md) · [VPS_GUIDE.md](VPS_GUIDE.md) (production)
