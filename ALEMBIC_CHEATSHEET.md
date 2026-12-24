# Alembic cheatsheet

Alembic manages the database schema. Models live in `app/models/`, and
migrations live in `alembic/versions/`. The database URL always comes from
`DATABASE_URL` (via `app/core/settings.py`), never from `alembic.ini`.

> **Where to run commands**
> - With Docker (recommended): use the `make` targets, which run inside the app container.
> - Without Docker: prefix with `uv run`, e.g. `uv run alembic upgrade head`, with `DATABASE_URL` set in `.env`.

---

## Everyday commands

| Task | Make (Docker) | Plain alembic |
|---|---|---|
| Apply all pending migrations | `make migrate` | `alembic upgrade head` |
| Create a migration from model changes | `make revision m="add posts table"` | `alembic revision --autogenerate -m "add posts table"` |
| Undo the last migration | `make downgrade` | `alembic downgrade -1` |
| Show the current DB revision | `make db-check` | `alembic current` |
| Do models and DB match? | `make db-check` | `alembic check` |
| Show history | `make history` | `alembic history --verbose` |
| Show the newest revision(s) | | `alembic heads` |
| Empty migration (data fixes, raw SQL) | | `alembic revision -m "backfill x"` |
| Print the SQL instead of running it | | `alembic upgrade head --sql` |
| Go to a specific revision | | `alembic upgrade <rev>` / `alembic downgrade <rev>` |
| Undo everything (⚠️ drops all tables) | | `alembic downgrade base` |

---

## The workflow for every schema change

1. **Edit or add a model** in `app/models/`.
   New model *file*? Import it in `alembic/env.py`, or autogenerate won't see it.
2. **Generate:** `make revision m="short description"`
3. **Read the generated file** in `alembic/versions/`. Autogenerate is a first draft, not the truth:
   - Renamed column or table? It shows up as *drop + add*, which **loses data**. Change it to `op.alter_column(..., new_column_name=...)` / `op.rename_table(...)`.
   - Make sure `downgrade()` really reverses `upgrade()`.
4. **Apply locally:** `make migrate`, then check the app works.
5. **Test the way back:** `make downgrade && make migrate`.
6. **Commit** the model change and the migration file together.
7. **Production:** the deploy script backs up the database, then runs `alembic upgrade head` before starting the new container and switching traffic to it (blue-green).

---

## Recipes

### Add a NOT NULL column to a table that already has rows
Do it in one migration, in three steps:
```python
def upgrade():
    op.add_column("users", sa.Column("plan_seats", sa.Integer(), nullable=True))
    op.execute("UPDATE users SET plan_seats = 1")
    op.alter_column("users", "plan_seats", nullable=False)
```
Or give the column a `server_default=sa.text("1")` so Postgres fills existing rows.

### Rename a column (keeps the data)
```python
op.alter_column("users", "name", new_column_name="full_name")
```

### Add an index without locking the table (big tables, Postgres)
```python
def upgrade():
    with op.get_context().autocommit_block():
        op.create_index("ix_users_created_at", "users", ["created_at"], postgresql_concurrently=True)
```

### Data migration (no schema change)
```python
def upgrade():
    op.execute("UPDATE subscriptions SET status = 'canceled' WHERE status = 'cancelled'")

def downgrade():
    pass  # data fixes are usually one-way; say so explicitly
```

### Enable usage-based billing (`app/services/usage.py`)
1. Uncomment `import app.services.usage` in `alembic/env.py`.
2. `make revision m="add usage records"` → creates `usage_records`.
3. `make migrate`.

---

## Rules that keep production safe

- **Never edit a migration that has already run in production.** Write a new one instead.
- **Never delete a migration file** that exists in any environment's history.
- **Destructive changes take two deploys:** first deploy code that no longer uses the column, then a migration that drops it. With zero-downtime deploys, the old code keeps serving on the new schema until traffic switches, so every migration must keep the *currently running* code working.
- **Back up before migrating production.** `deploy/deploy.sh` does this automatically; for manual runs, take a Neon branch or snapshot first.
- **One person merges migrations at a time.** Two branches that each add a migration create two heads. Fix it with:
  ```bash
  alembic heads                          # shows both
  alembic merge -m "merge heads" <rev1> <rev2>
  ```

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Target database is not up to date` | Run `make migrate` first, then generate. |
| `Can't locate revision identified by 'xxxx'` | The DB has a revision your code doesn't: you're on an old branch, or a migration file was deleted. Check out the right code. Never hand-edit `alembic_version` in production. |
| Autogenerate creates an empty migration | The model file isn't imported in `alembic/env.py`. |
| Autogenerate wants to drop a table you need | That table has no model (e.g. created by raw SQL). Add a model, or filter it out with `include_object` in `env.py`. |
| `alembic check` fails in CI/production | Someone changed a model without a migration. Generate one. |
| Existing database created without Alembic | Make the schema match the models, then `alembic stamp head` (marks it as migrated without running anything). |
| Connection errors with Neon | Use the **direct** connection string (host without `-pooler`) and keep `?sslmode=require`. |

---

## Running against production (Neon) from your laptop

Avoid this if you can; deploys run migrations automatically. If you must:

```bash
# The leading space keeps the secret out of shell history (zsh: setopt HIST_IGNORE_SPACE)
 export DATABASE_URL='postgresql+asyncpg://USER:PASSWORD@ep-xxx.REGION.aws.neon.tech/neondb?sslmode=require'
uv run alembic current
uv run alembic upgrade head --sql    # review first
uv run alembic upgrade head
unset DATABASE_URL
```
