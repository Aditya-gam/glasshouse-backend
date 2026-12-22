"""Unit: the process-wide database engines."""

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.session import app_engine, engine


@pytest.mark.parametrize("db_engine", [engine, app_engine], ids=["owner", "app-role"])
def test_database_errors_do_not_carry_bound_parameters(db_engine: AsyncEngine) -> None:
    # The master key and object keys are bound parameters; an uncaught error is logged in full.
    error = DBAPIError.instance(
        "SELECT encrypt_field(:owner, :key, :mk)",
        {"key": "the-object-key", "mk": "the-master-key"},
        Exception("no data key"),
        Exception,
        hide_parameters=db_engine.sync_engine.hide_parameters,
    )

    assert "the-master-key" not in str(error)
    assert "the-object-key" not in str(error)
