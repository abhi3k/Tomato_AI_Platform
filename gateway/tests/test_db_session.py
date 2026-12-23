import pytest

from gateway.db.session import create_database_engine


@pytest.mark.parametrize(
    ("database_url", "expected_driver"),
    [
        (
            "postgresql://user:pass@db.example/test?"
            "sslmode=require&channel_binding=require",
            "postgresql+asyncpg",
        ),
        ("postgresql+asyncpg://user:pass@db.example/test?ssl=require", "postgresql+asyncpg"),
    ],
)
def test_database_engine_uses_asyncpg_tls_and_small_pool(
    database_url: str,
    expected_driver: str,
) -> None:
    engine = create_database_engine(database_url)
    try:
        assert engine.url.drivername == expected_driver
        assert engine.url.query["ssl"] == "require"
        assert engine.sync_engine.pool.size() == 5
        assert engine.sync_engine.pool._max_overflow == 5
        assert engine.sync_engine.pool._pre_ping is True
    finally:
        engine.sync_engine.dispose()
