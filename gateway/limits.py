import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid4

from redis.exceptions import RedisError
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import Team

logger = logging.getLogger(__name__)

RESERVE_INR = Decimal("0.01")
RESERVE_TOKENS = 1000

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
local postgres_spent = tonumber(ARGV[3]) or 0
local postgres_spent_tokens = tonumber(ARGV[4]) or 0
local reserve_inr = tonumber(ARGV[5]) or 0
local reserve_tokens = tonumber(ARGV[6]) or 0
local reservation_id = ARGV[7]
local redis_spent = tonumber(redis.call('HGET', KEYS[1], 'spent_inr') or '0')
local redis_spent_tokens = tonumber(redis.call('HGET', KEYS[1], 'spent_tokens') or '0')
local reserved_inr = tonumber(redis.call('HGET', KEYS[1], 'reserved_inr') or '0')
local reserved_tokens = tonumber(redis.call('HGET', KEYS[1], 'reserved_tokens') or '0')
local effective_spent_inr = math.max(redis_spent, postgres_spent) + reserved_inr
local effective_spent_tokens = math.max(redis_spent_tokens, postgres_spent_tokens) + reserved_tokens
local budget_inr = tonumber(ARGV[1])
local token_budget = tonumber(ARGV[2])
if redis.call('HEXISTS', KEYS[1], 'reservation:' .. reservation_id .. ':inr') == 1 then
    return {1, '', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
end
if budget_inr and effective_spent_inr >= budget_inr then
    return {0, 'inr', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
end
if budget_inr and effective_spent_inr + reserve_inr > budget_inr then
    return {0, 'inr', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
end
if token_budget and effective_spent_tokens >= token_budget then
    return {0, 'tokens', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
end
if token_budget and effective_spent_tokens + reserve_tokens > token_budget then
    return {0, 'tokens', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
end
redis.call('HINCRBYFLOAT', KEYS[1], 'reserved_inr', reserve_inr)
redis.call('HINCRBY', KEYS[1], 'reserved_tokens', reserve_tokens)
redis.call('HSET', KEYS[1], 'reservation:' .. reservation_id .. ':inr', tostring(reserve_inr))
redis.call('HSET', KEYS[1], 'reservation:' .. reservation_id .. ':tokens', tostring(reserve_tokens))
redis.call('HSET', KEYS[1], 'spent_inr', tostring(math.max(redis_spent, postgres_spent)))
redis.call('HSET', KEYS[1], 'spent_tokens', tostring(math.max(redis_spent_tokens, postgres_spent_tokens)))
return {1, '', tostring(effective_spent_inr), tostring(effective_spent_tokens)}
"""

RECORD_USAGE_SCRIPT = """
local input_tokens = tonumber(ARGV[1])
local output_tokens = tonumber(ARGV[2])
local reserve_inr = tonumber(ARGV[6]) or 0
local reserve_tokens = tonumber(ARGV[7]) or 0
local reservation_id = ARGV[8]
local reservation_inr_field = 'reservation:' .. reservation_id .. ':inr'
local reservation_tokens_field = 'reservation:' .. reservation_id .. ':tokens'
if reservation_id ~= '' then
    reserve_inr = tonumber(redis.call('HGET', KEYS[1], reservation_inr_field) or '0')
    reserve_tokens = tonumber(redis.call('HGET', KEYS[1], reservation_tokens_field) or '0')
end
redis.call('HSETNX', KEYS[1], 'spent_inr', ARGV[4])
redis.call('HSETNX', KEYS[1], 'spent_tokens', ARGV[5])
local current_reserved_inr = tonumber(redis.call('HGET', KEYS[1], 'reserved_inr') or '0')
local current_reserved_tokens = tonumber(redis.call('HGET', KEYS[1], 'reserved_tokens') or '0')
redis.call('HSET', KEYS[1], 'reserved_inr', tostring(math.max(0, current_reserved_inr - reserve_inr)))
redis.call('HSET', KEYS[1], 'reserved_tokens', tostring(math.max(0, current_reserved_tokens - reserve_tokens)))
if reservation_id ~= '' then
    redis.call('HDEL', KEYS[1], reservation_inr_field, reservation_tokens_field)
end
redis.call('HINCRBY', KEYS[1], 'input_tokens', input_tokens)
redis.call('HINCRBY', KEYS[1], 'output_tokens', output_tokens)
redis.call('HINCRBY', KEYS[1], 'total_tokens', input_tokens + output_tokens)
local spent = redis.call('HINCRBYFLOAT', KEYS[1], 'spent_inr', ARGV[3])
redis.call('HSET', KEYS[1], 'cost_inr', spent)
local spent_tokens = redis.call('HINCRBY', KEYS[1], 'spent_tokens', input_tokens + output_tokens)
return {spent, spent_tokens}
"""

RELEASE_RESERVATION_SCRIPT = """
local reserve_inr = tonumber(ARGV[1]) or 0
local reserve_tokens = tonumber(ARGV[2]) or 0
local reservation_id = ARGV[3]
if reservation_id ~= '' then
    local reservation_inr_field = 'reservation:' .. reservation_id .. ':inr'
    local reservation_tokens_field = 'reservation:' .. reservation_id .. ':tokens'
    if redis.call('HEXISTS', KEYS[1], reservation_inr_field) == 0 then
        return {0, 0}
    end
    reserve_inr = tonumber(redis.call('HGET', KEYS[1], reservation_inr_field) or '0')
    reserve_tokens = tonumber(redis.call('HGET', KEYS[1], reservation_tokens_field) or '0')
    redis.call('HDEL', KEYS[1], reservation_inr_field, reservation_tokens_field)
end
local current_reserved_inr = tonumber(redis.call('HGET', KEYS[1], 'reserved_inr') or '0')
local current_reserved_tokens = tonumber(redis.call('HGET', KEYS[1], 'reserved_tokens') or '0')
local remaining_inr = math.max(0, current_reserved_inr - reserve_inr)
local remaining_tokens = math.max(0, current_reserved_tokens - reserve_tokens)
redis.call('HSET', KEYS[1], 'reserved_inr', tostring(remaining_inr))
redis.call('HSET', KEYS[1], 'reserved_tokens', tostring(remaining_tokens))
return {remaining_inr, remaining_tokens}
"""


@dataclass(frozen=True)
class AuthenticatedTeam:
    team: Any
    api_key: Any


@dataclass(frozen=True)
class BudgetReservation:
    reservation_id: str
    reserve_inr: Decimal
    reserve_tokens: int


class LimitExceeded(Exception):
    def __init__(
        self,
        message: str,
        retry_after: int | None = None,
        *,
        error_type: str = "rate_limit_error",
        code: str = "rate_limit_exceeded",
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.error_type = error_type
        self.code = code


async def enforce_request_limits(
    redis: Any,
    authenticated: AuthenticatedTeam,
    *,
    reservation_id: str | None = None,
) -> BudgetReservation:
    api_key = authenticated.api_key
    team = authenticated.team
    reservation_id = reservation_id or str(uuid4())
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

    try:
        allowed, exhausted, _spent, _spent_tokens = await redis.eval(
            BUDGET_SCRIPT,
            1,
            f"tomato:usage:{team.id}",
            str(Decimal(team.budget_inr)) if team.budget_inr is not None else "",
            (
                str(team.token_budget)
                if getattr(team, "token_budget", None) is not None
                else ""
            ),
            str(Decimal(getattr(team, "spent_inr", 0) or 0)),
            str(int(getattr(team, "spent_tokens", 0) or 0)),
            str(RESERVE_INR),
            RESERVE_TOKENS,
            reservation_id,
        )
    except RedisError as error:
        try:
            await release_reservation(
                redis,
                team.id,
                RESERVE_INR,
                RESERVE_TOKENS,
                reservation_id=reservation_id,
            )
        except RuntimeError:
            logger.exception("Could not release uncertain budget reservation")
        logger.exception("Could not check team usage budgets")
        raise RuntimeError("Budget enforcement is unavailable") from error
    if int(allowed) != 1:
        if exhausted == "tokens":
            raise LimitExceeded(
                "Team token budget exceeded",
                error_type="insufficient_quota",
                code="budget_exceeded",
            )
        raise LimitExceeded(
            "Team INR budget exceeded",
            error_type="insufficient_quota",
            code="budget_exceeded",
        )
    return BudgetReservation(
        reservation_id=reservation_id,
        reserve_inr=RESERVE_INR,
        reserve_tokens=RESERVE_TOKENS,
    )


async def release_reservation(
    redis: Any,
    team_id: Any,
    reserve_inr: Decimal = RESERVE_INR,
    reserve_tokens: int = RESERVE_TOKENS,
    *,
    reservation_id: str | None = None,
) -> None:
    try:
        await redis.eval(
            RELEASE_RESERVATION_SCRIPT,
            1,
            f"tomato:usage:{team_id}",
            str(reserve_inr),
            reserve_tokens,
            reservation_id or "",
        )
    except RedisError as error:
        logger.exception("Could not release team budget reservation")
        raise RuntimeError("Budget reservation release is unavailable") from error


async def record_usage(
    redis: Any,
    session: AsyncSession,
    *,
    team_id: Any,
    input_tokens: int,
    output_tokens: int,
    cost_inr: Decimal,
    spent_inr: Decimal = Decimal("0"),
    spent_tokens: int = 0,
    reserve_inr: Decimal = Decimal("0"),
    reserve_tokens: int = 0,
    reservation_id: str | None = None,
) -> None:
    try:
        await redis.eval(
            RECORD_USAGE_SCRIPT,
            1,
            f"tomato:usage:{team_id}",
            input_tokens,
            output_tokens,
            str(cost_inr),
            str(spent_inr),
            spent_tokens,
            str(reserve_inr),
            reserve_tokens,
            reservation_id or "",
        )
    except RedisError as error:
        logger.exception("Could not record team token usage")
        raise RuntimeError("Token usage accounting is unavailable") from error
    try:
        await session.execute(
            update(Team)
            .where(Team.id == team_id)
            .values(
                spent_inr=Team.spent_inr + cost_inr,
                spent_tokens=Team.spent_tokens + input_tokens + output_tokens,
            )
        )
        await session.commit()
    except SQLAlchemyError as error:
        await session.rollback()
        logger.exception("Could not persist team token usage")
        raise RuntimeError("Persistent usage accounting is unavailable") from error
