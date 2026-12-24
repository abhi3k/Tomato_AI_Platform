from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from gateway.limits import RECORD_USAGE_SCRIPT, record_usage


class CapturingRedis:
    def __init__(self) -> None:
        self.script: str | None = None
        self.args: tuple[Any, ...] = ()

    async def eval(self, script: str, key_count: int, *args: Any) -> str:
        self.script = script
        self.args = args
        return "0.125"


class CapturingSession:
    def __init__(self) -> None:
        self.statement: Any = None
        self.committed = False

    async def execute(self, statement: Any) -> None:
        self.statement = statement

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        raise AssertionError("rollback should not be called")


@pytest.mark.asyncio
async def test_usage_updates_redis_and_persistent_team_counters() -> None:
    redis = CapturingRedis()
    session = CapturingSession()

    await record_usage(
        redis,
        session,  # type: ignore[arg-type]
        team_id="team-id",
        input_tokens=10,
        output_tokens=5,
        cost_inr=Decimal("0.125"),
        spent_inr=Decimal("1.25"),
        spent_tokens=100,
    )

    assert redis.args[-2:] == ("1.25", 100)
    assert (
        "HINCRBYFLOAT', KEYS[1], 'spent_inr', ARGV[3]"
        in RECORD_USAGE_SCRIPT
    )
    assert "HINCRBY', KEYS[1], 'spent_tokens'" in RECORD_USAGE_SCRIPT
    sql = str(session.statement.compile(dialect=postgresql.dialect()))
    assert "UPDATE teams SET" in sql
    assert "teams.spent_inr +" in sql
    assert "teams.spent_tokens +" in sql
    assert session.committed
