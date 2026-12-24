import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from gateway import main as gateway_main
from gateway.db.models import Order
from gateway.orders import ensure_orders_schema, refund_policy, sample_orders


def test_orders_schema_uses_idempotent_postgres_ddl() -> None:
    class FakeConnection:
        def __init__(self) -> None:
            self.statements: list[str] = []

        async def execute(self, statement: object) -> None:
            self.statements.append(
                str(statement.compile(dialect=postgresql.dialect()))
            )

    class FakeEngine:
        def __init__(self) -> None:
            self.connection = FakeConnection()

        def begin(self) -> "FakeTransaction":
            return FakeTransaction(self.connection)

    class FakeTransaction:
        def __init__(self, connection: FakeConnection) -> None:
            self.connection = connection

        async def __aenter__(self) -> FakeConnection:
            return self.connection

        async def __aexit__(self, *_args: object) -> None:
            return None

    engine = FakeEngine()
    asyncio.run(ensure_orders_schema(engine))  # type: ignore[arg-type]

    assert engine.connection.statements[0].lstrip().startswith(
        "CREATE TABLE IF NOT EXISTS orders"
    )
    assert any(
        statement.startswith("CREATE INDEX IF NOT EXISTS ix_orders_status")
        for statement in engine.connection.statements[1:]
    )


def test_gateway_startup_creates_orders_schema_before_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeResource:
        async def aclose(self) -> None:
            return None

    class FakeEngine(FakeResource):
        async def dispose(self) -> None:
            return None

    class FakeRouter(FakeResource):
        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        gateway_main, "create_database_engine", lambda: FakeEngine()
    )
    monkeypatch.setattr(
        gateway_main.Redis, "from_url", lambda *_args, **_kwargs: FakeResource()
    )
    monkeypatch.setattr(
        gateway_main, "ProviderRouter", lambda _redis: FakeRouter()
    )
    monkeypatch.setattr(
        gateway_main, "GeminiEmbedder", lambda: FakeResource()
    )
    monkeypatch.setattr(
        gateway_main,
        "async_sessionmaker",
        lambda _engine, **_kwargs: SimpleNamespace(),
    )

    async def create_schema(_engine: FakeEngine) -> None:
        events.append("schema")

    async def create_team_constraint_schema(_engine: FakeEngine) -> None:
        events.append("team_schema")

    async def seed(_session_factory: object) -> None:
        events.append("seed")

    monkeypatch.setattr(
        gateway_main, "ensure_team_constraint_schema", create_team_constraint_schema
    )
    monkeypatch.setattr(
        gateway_main, "ensure_orders_schema", create_schema
    )
    monkeypatch.setattr(gateway_main, "seed_orders", seed)

    async def run_lifespan() -> None:
        async with gateway_main.lifespan(gateway_main.app):
            assert gateway_main.app.state.session_factory is not None

    asyncio.run(run_lifespan())

    assert events == ["team_schema", "schema", "seed"]


def test_seeded_demo_orders_cover_refund_states() -> None:
    today = date(2026, 12, 24)
    orders = sample_orders(today)

    assert len(orders) == 4
    assert {order["status"] for order in orders} == {
        "delivered",
        "shipped",
        "refunded",
    }
    assert len({frozenset(order) for order in orders}) == 1
    assert orders[0]["delivery_date"] == today - timedelta(days=5)


def test_refund_policy_distinguishes_eligible_expired_unshipped_and_refunded() -> None:
    today = date(2026, 12, 24)

    def order(status: str, delivered_days_ago: int | None) -> Order:
        return Order(
            order_id="ORD-TEST",
            customer_name="Demo Customer",
            phone="9876543210",
            aadhaar="123456789012",
            product="Demo",
            amount_inr=100,
            status=status,
            order_date=today - timedelta(days=50),
            delivery_date=(
                today - timedelta(days=delivered_days_ago)
                if delivered_days_ago is not None
                else None
            ),
            refund_id="refund-id" if status == "refunded" else None,
        )

    assert refund_policy(order("delivered", 5), today=today)["eligible"] is True
    assert refund_policy(order("delivered", 45), today=today)["eligible"] is False
    assert refund_policy(order("shipped", None), today=today)["eligible"] is False
    refunded = refund_policy(order("refunded", 2), today=today)
    assert refunded["already_refunded"] is True
    assert refunded["eligible"] is False
