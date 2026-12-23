from decimal import Decimal
from typing import Any

import pytest

from gateway.limits import RECORD_USAGE_SCRIPT, record_usage


class CapturingRedis:
    def __init__(self) -> None:
        self.script: str | None = None
        self.args: tuple[Any, ...] = ()

    async def eval(self, script: str, key_count: int, *args: Any) -> str:
        self.script = script
        self.args = args
        return "0.125"


@pytest.mark.asyncio
async def test_usage_script_passes_decimal_cost_to_redis_as_string() -> None:
    redis = CapturingRedis()

    await record_usage(
        redis,
        team_id="team-id",
        input_tokens=10,
        output_tokens=5,
        cost_inr=Decimal("0.125"),
    )

    assert redis.args[-1] == "0.125"
    assert (
        "redis.call('HINCRBYFLOAT', KEYS[1], 'cost_inr', ARGV[3])"
        in RECORD_USAGE_SCRIPT
    )
    assert "tonumber(ARGV[3])" not in RECORD_USAGE_SCRIPT
