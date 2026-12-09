"""A database that ran Printhok's B9 gets upstream's Notify! live-activity table."""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import _migrate_retire_printhok_b9_live_activities
from backend.app.models.notification_live_activity import NotificationLiveActivity

# The shape B9 created (backend/app/models/notification_live_activity.py before
# the 1.3.2 sync), trimmed to the columns that identify it.
B9_TABLE = """
CREATE TABLE notification_live_activities (
    id INTEGER PRIMARY KEY,
    provider_id INTEGER NOT NULL,
    printer_id INTEGER NOT NULL,
    activity_id VARCHAR(128) NOT NULL,
    subtask_id VARCHAR(128),
    state VARCHAR(50) NOT NULL
)
"""


@pytest.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        yield engine
    finally:
        await engine.dispose()


async def _columns(engine) -> set[str]:
    async with engine.connect() as conn:
        return await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("notification_live_activities")}
        )


async def test_b9_table_is_replaced_with_upstreams(engine):
    async with engine.begin() as conn:
        await conn.execute(text(B9_TABLE))
        await conn.execute(
            text(
                "INSERT INTO notification_live_activities (provider_id, printer_id, activity_id, state) "
                "VALUES (1, 1, 'abc', 'active')"
            )
        )

    async with engine.begin() as conn:
        await _migrate_retire_printhok_b9_live_activities(conn)

    columns = await _columns(engine)
    assert "print_key" in columns
    assert "subtask_id" not in columns
    assert columns == {c.name for c in NotificationLiveActivity.__table__.columns}
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM notification_live_activities"))).scalar() == 0


async def test_upstream_table_is_left_alone_and_rerun_is_a_no_op(engine):
    async with engine.begin() as conn:
        await conn.run_sync(NotificationLiveActivity.__table__.create)

    for _ in range(2):
        async with engine.begin() as conn:
            await _migrate_retire_printhok_b9_live_activities(conn)

    assert "print_key" in await _columns(engine)


async def test_missing_table_is_not_created_here(engine):
    """create_all() owns fresh installs; the migration only repairs the B9 shape."""
    async with engine.begin() as conn:
        await _migrate_retire_printhok_b9_live_activities(conn)

    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda c: inspect(c).has_table("notification_live_activities"))
