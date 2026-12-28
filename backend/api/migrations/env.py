from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import EMBEDDING_DIM, MIGRATION_DATABASE_URL, required_env

config = context.config

config.set_main_option(
    "sqlalchemy.url", required_env("DATABASE_URL", MIGRATION_DATABASE_URL)
)
config.set_main_option("embedding_dim", str(EMBEDDING_DIM))

target_metadata = None


def run_migrations_offline() -> None:
    context.configure(
        url=MIGRATION_DATABASE_URL,
        literal_binds=True,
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
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
