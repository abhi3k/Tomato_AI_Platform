import argparse
import os
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path(
    os.getenv(
        "ORDERS_DB_PATH",
        str(Path(__file__).resolve().parent / "orders.db"),
    )
)
REFUND_WINDOW_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    aadhaar TEXT NOT NULL,
    product TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'shipped', 'delivered', 'refunded', 'cancelled'
    )),
    order_date TEXT NOT NULL,
    delivery_date TEXT,
    refund_id TEXT,
    refunded_at TEXT
)
"""


def _sample_orders(today: date) -> list[tuple[Any, ...]]:
    order_date = today - timedelta(days=14)
    return [
        (
            "ORD-1001",
            "Aarav Sharma",
            "9876543210",
            "123456789012",
            "Wireless headphones",
            2499,
            "delivered",
            order_date.isoformat(),
            (today - timedelta(days=5)).isoformat(),
        ),
        (
            "ORD-1002",
            "Diya Patel",
            "9123456780",
            "234567890123",
            "Smart watch",
            5999,
            "delivered",
            (today - timedelta(days=50)).isoformat(),
            (today - timedelta(days=45)).isoformat(),
        ),
        (
            "ORD-1003",
            "Kabir Rao",
            "9988776655",
            "345678901234",
            "Travel backpack",
            3299,
            "shipped",
            (today - timedelta(days=3)).isoformat(),
            None,
        ),
        (
            "ORD-1004",
            "Mira Nair",
            "9090909090",
            "456789012345",
            "Desk lamp",
            1499,
            "refunded",
            (today - timedelta(days=8)).isoformat(),
            (today - timedelta(days=2)).isoformat(),
        ),
    ]


def initialize_database(
    db_path: str | Path = DEFAULT_DB_PATH, *, reset: bool = False
) -> Path:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        if reset:
            connection.execute("DROP TABLE IF EXISTS orders")
        connection.execute(SCHEMA)
        connection.executemany(
            """
            INSERT OR IGNORE INTO orders (
                order_id, customer_name, phone, aadhaar, product, amount_inr,
                status, order_date, delivery_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            _sample_orders(date.today()),
        )
    return path


class OrderStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = initialize_database(db_path)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _refund_policy(order: sqlite3.Row | None) -> dict[str, Any]:
        if order is None:
            return {"eligible": False, "reason": "Order not found"}
        if order["status"] == "refunded":
            return {
                "eligible": False,
                "already_refunded": True,
                "refund_id": order["refund_id"],
                "reason": "This order has already been refunded",
            }
        if order["status"] != "delivered" or not order["delivery_date"]:
            return {
                "eligible": False,
                "reason": "Refunds are available only after an order is delivered",
            }

        delivered = date.fromisoformat(order["delivery_date"])
        days_since_delivery = (date.today() - delivered).days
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

    def lookup_order(self, order_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id.upper(),)
            ).fetchone()
        if row is None:
            return {"found": False, "order_id": order_id}
        return {
            "found": True,
            "order_id": row["order_id"],
            "customer_name": row["customer_name"],
            "phone": row["phone"],
            "aadhaar": row["aadhaar"],
            "product": row["product"],
            "amount_inr": row["amount_inr"],
            "status": row["status"],
            "order_date": row["order_date"],
            "delivery_date": row["delivery_date"],
            "refund_id": row["refund_id"],
        }

    def check_refund_policy(self, order_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id.upper(),)
            ).fetchone()
        if row is None:
            return {"eligible": False, "order_id": order_id, "reason": "Order not found"}
        return {
            "order_id": row["order_id"],
            "status": row["status"],
            "amount_inr": row["amount_inr"],
            **self._refund_policy(row),
        }

    def issue_refund(self, order_id: str, reason: str) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id.upper(),)
            ).fetchone()
            policy = self._refund_policy(row)
            if row is None or not policy["eligible"]:
                connection.rollback()
                return {
                    "issued": False,
                    "order_id": order_id,
                    "reason": policy["reason"],
                    "already_refunded": policy.get("already_refunded", False),
                }

            refund_id = str(uuid.uuid4())
            refunded_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                UPDATE orders SET status = 'refunded', refund_id = ?, refunded_at = ?
                WHERE order_id = ? AND status = 'delivered'
                """,
                (refund_id, refunded_at, order_id.upper()),
            )
            connection.commit()
        return {
            "issued": True,
            "order_id": order_id.upper(),
            "refund_id": refund_id,
            "amount_inr": row["amount_inr"],
            "reason": reason,
            "status": "refunded",
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize the sample orders database")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Replace the sample orders with fresh seeded rows",
    )
    args = parser.parse_args()
    path = initialize_database(args.db, reset=args.reset)
    print(f"Orders database ready: {path}")


if __name__ == "__main__":
    main()
