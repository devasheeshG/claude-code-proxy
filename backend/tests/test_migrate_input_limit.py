"""The input-limit column waits out a transaction that is holding the table."""

import threading

from sqlalchemy import inspect, text

from app.scripts.migrate import _sync_input_limit_columns
from app.utils.postgres.base import engine


def test_column_is_added_after_a_blocking_transaction_ends():
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE users DROP COLUMN max_input_tokens"))
    holder = engine.connect()
    holder.execute(text("SELECT id FROM users LIMIT 1"))
    release = threading.Timer(1.5, holder.rollback)
    release.start()
    try:
        _sync_input_limit_columns()
    finally:
        release.join()
        holder.close()
    assert "max_input_tokens" in {column["name"] for column in inspect(engine).get_columns("users")}
