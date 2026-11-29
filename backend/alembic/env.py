from alembic import context
from app.config import settings
from sqlalchemy import create_engine, pool

engine = create_engine(settings().database_url.get_secret_value(), poolclass=pool.NullPool)
with engine.connect() as conn:
    context.configure(connection=conn)
    with context.begin_transaction():
        context.run_migrations()
