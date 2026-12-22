import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

RPM_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], 60)
end
local ttl = redis.call('TTL', KEYS[1])
if count > tonumber(ARGV[1]) then
    return {0, ttl}
end
return {1, ttl}
"""

BUDGET_SCRIPT = """
local spent = tonumber(redis.call('HGET', KEYS[1], 'spent_inr') or '0')
local budget = tonumber(ARGV[1])
if budget and spent >= budget then
    return {0, tostring(spent)}
end
return {1, tostring(spent)}
"""

RECORD_USAGE_SCRIPT = """
local input_tokens = tonumber(ARGV[1])
local output_tokens = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
redis.call('HINCRBY', KEYS[1], 'input_tokens', input_tokens)
redis.call('HINCRBY', KEYS[1], 'output_tokens', output_tokens)
redis.call('HINCRBY', KEYS[1], 'total_tokens', input_tokens + output_tokens)
local spent = redis.call('HINCRBYFLOAT', KEYS[1], 'cost_inr', cost)
redis.call('HSET', KEYS[1], 'spent_inr', spent)
return spent
"""


@dataclass(frozen=True)
class AuthenticatedTeam:
    team: Any
    api_key: Any


class LimitExceeded(Exception):
    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


async def enforce_request_limits(
    redis: Any, authenticated: AuthenticatedTeam
) -> None:
    api_key = authenticated.api_key
    team = authenticated.team
    rpm = api_key.rpm if api_key.rpm is not None else team.rpm
    if rpm is not None:
        try:
            allowed, ttl = await redis.eval(
                RPM_SCRIPT, 1, f"tomato:rpm:{api_key.id}", rpm
            )
        except RedisError as error:
            logger.exception("Could not check API key rate limit")
            raise RuntimeError("Rate limiting is unavailable") from error
        if int(allowed) != 1:
            raise LimitExceeded(
                "Rate limit exceeded for this API key",
                retry_after=max(int(ttl), 1),
            )

    if team.budget_inr is not None:
        try:
            allowed, _spent = await redis.eval(
                BUDGET_SCRIPT,
                1,
                f"tomato:usage:{team.id}",
                str(Decimal(team.budget_inr)),
            )
        except RedisError as error:
            logger.exception("Could not check team spending budget")
            raise RuntimeError("Budget enforcement is unavailable") from error
        if int(allowed) != 1:
            raise LimitExceeded("Team spending budget has been exhausted")


async def record_usage(
    redis: Any,
    *,
    team_id: Any,
    input_tokens: int,
    output_tokens: int,
    cost_inr: Decimal,
) -> None:
    try:
        await redis.eval(
            RECORD_USAGE_SCRIPT,
            1,
            f"tomato:usage:{team_id}",
            input_tokens,
            output_tokens,
            str(cost_inr),
        )
    except RedisError as error:
        logger.exception("Could not record team token usage")
        raise RuntimeError("Token usage accounting is unavailable") from error
