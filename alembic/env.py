"""Alembic environment.

- The database URL comes from app settings (DATABASE_URL), never alembic.ini.
- Migrations run with the sync psycopg driver (the app itself uses asyncpg).
- Every model must be imported below so `alembic revision --autogenerate`
  can see it. Add new model modules to the import list.
"""

from logging.config import fileConfig

from sqlalchemy import engine_from_config, make_url, pool

from alembic import context
from app.core.db import Base
from app.core.settings import settings

# Import every model module so its tables register on Base.metadata.
import app.models.user  # noqa: F401, E402

# Usage-based billing (optional). Uncomment when you enable it; see
# app/services/usage.py for the full steps.
# import app.services.usage  # noqa: F401, E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

url = make_url(str(settings.DATABASE_URL)).set(drivername="postgresql+psycopg")
config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of running it: `alembic upgrade head --sql`."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
