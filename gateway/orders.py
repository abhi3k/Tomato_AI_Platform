import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from .db.models import Order, SemanticCache

REFUND_WINDOW_DAYS = 30


async def ensure_orders_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.execute(CreateTable(Order.__table__, if_not_exists=True))
        for index in Order.__table__.indexes:
            await connection.execute(CreateIndex(index, if_not_exists=True))


def sample_orders(today: date | None = None) -> list[dict[str, Any]]:
    current_date = today or date.today()
    order_date = current_date - timedelta(days=14)
    return [
        {
            "order_id": "ORD-1001",
            "customer_name": "Aarav Sharma",
            "phone": "9876543210",
            "aadhaar": "123456789012",
            "product": "Wireless headphones",
            "amount_inr": 2499,
            "status": "delivered",
            "order_date": order_date,
            "delivery_date": current_date - timedelta(days=5),
            "refund_id": None,
            "refunded_at": None,
        },
        {
            "order_id": "ORD-1002",
            "customer_name": "Diya Patel",
            "phone": "9123456780",
            "aadhaar": "234567890123",
            "product": "Smart watch",
            "amount_inr": 5999,
            "status": "delivered",
            "order_date": current_date - timedelta(days=50),
            "delivery_date": current_date - timedelta(days=45),
            "refund_id": None,
            "refunded_at": None,
        },
        {
            "order_id": "ORD-1003",
            "customer_name": "Kabir Rao",
            "phone": "9988776655",
            "aadhaar": "345678901234",
            "product": "Travel backpack",
            "amount_inr": 3299,
            "status": "shipped",
            "order_date": current_date - timedelta(days=3),
            "delivery_date": None,
            "refund_id": None,
            "refunded_at": None,
        },
        {
            "order_id": "ORD-1004",
            "customer_name": "Mira Nair",
            "phone": "9090909090",
            "aadhaar": "456789012345",
            "product": "Desk lamp",
            "amount_inr": 1499,
            "status": "refunded",
            "order_date": current_date - timedelta(days=8),
            "delivery_date": current_date - timedelta(days=2),
            "refund_id": "11111111-1111-4111-8111-111111111111",
            "refunded_at": datetime.combine(
                current_date - timedelta(days=2),
                datetime.min.time(),
                tzinfo=timezone.utc,
            ),
        },
    ]


async def _insert_sample_orders(session: AsyncSession) -> None:
    statement = insert(Order).values(sample_orders()).on_conflict_do_nothing(
        index_elements=[Order.order_id]
    )
    await session.execute(statement)


async def seed_orders(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        async with session.begin():
            count = await session.scalar(select(func.count()).select_from(Order))
            if not count:
                await _insert_sample_orders(session)


async def reset_orders(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(delete(Order))
            await session.execute(
                delete(SemanticCache).where(SemanticCache.entity_ids != [])
            )
            await _insert_sample_orders(session)


def refund_policy(order: Order | None, *, today: date | None = None) -> dict[str, Any]:
    if order is None:
        return {"eligible": False, "reason": "Order not found"}
    if order.status == "refunded":
        return {
            "eligible": False,
            "already_refunded": True,
            "refund_id": order.refund_id,
            "reason": "This order has already been refunded",
        }
    if order.status != "delivered" or order.delivery_date is None:
        return {
            "eligible": False,
            "reason": "Refunds are available only after an order is delivered",
        }

    days_since_delivery = ((today or date.today()) - order.delivery_date).days
    if days_since_delivery < 0:
        return {
            "eligible": False,
            "reason": "The recorded delivery date is in the future",
        }
    if days_since_delivery > REFUND_WINDOW_DAYS:
        return {
            "eligible": False,
            "reason": (
                f"The {REFUND_WINDOW_DAYS}-day refund window expired "
                f"{days_since_delivery} days after delivery"
            ),
        }
    return {
        "eligible": True,
        "reason": f"Delivered {days_since_delivery} days ago, within the refund window",
    }


def _order_details(order: Order) -> dict[str, Any]:
    return {
        "found": True,
        "order_id": order.order_id,
        "product": order.product,
        "amount_inr": order.amount_inr,
        "status": order.status,
        "order_date": order.order_date.isoformat(),
        "delivery_date": (
            order.delivery_date.isoformat() if order.delivery_date else None
        ),
        "refund_id": order.refund_id,
    }


async def list_orders(session: AsyncSession) -> list[dict[str, Any]]:
    orders = await session.scalars(select(Order).order_by(Order.order_id))
    return [
        {
            "order_id": order.order_id,
            "product": order.product,
            "amount_inr": order.amount_inr,
            "status": order.status,
            "order_date": order.order_date.isoformat(),
            "delivery_date": (
                order.delivery_date.isoformat() if order.delivery_date else None
            ),
            "refund_id": order.refund_id,
        }
        for order in orders
    ]


async def execute_order_tool(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    order_id = str(arguments["order_id"]).strip().upper()
    async with session_factory() as session:
        if name == "issue_refund":
            async with session.begin():
                order = await session.scalar(
                    select(Order)
                    .where(Order.order_id == order_id)
                    .with_for_update()
                )
                policy = refund_policy(order)
                if order is None or not policy["eligible"]:
                    return {
                        "issued": False,
                        "order_id": order_id,
                        "reason": policy["reason"],
                        "already_refunded": policy.get("already_refunded", False),
                    }

                refund_id = str(uuid.uuid4())
                order.status = "refunded"
                order.refund_id = refund_id
                order.refunded_at = datetime.now(timezone.utc)
                await session.execute(
                    delete(SemanticCache).where(SemanticCache.entity_ids != [])
                )
                return {
                    "issued": True,
                    "order_id": order_id,
                    "refund_id": refund_id,
                    "amount_inr": order.amount_inr,
                    "reason": str(arguments["reason"]),
                    "status": order.status,
                }

        order = await session.scalar(
            select(Order).where(Order.order_id == order_id)
        )
        if name == "lookup_order":
            if order is None:
                return {"found": False, "order_id": order_id}
            return _order_details(order)
        if name == "check_refund_policy":
            if order is None:
                return {"eligible": False, "order_id": order_id, "reason": "Order not found"}
            return {
                "order_id": order.order_id,
                "status": order.status,
                "amount_inr": order.amount_inr,
                **refund_policy(order),
            }
    raise ValueError(f"Unknown tool: {name}")
