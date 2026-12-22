from orders import OrderStore, initialize_database


def test_seeded_orders_cover_refund_eligibility_states(tmp_path) -> None:
    db_path = initialize_database(tmp_path / "orders.db", reset=True)
    store = OrderStore(db_path)

    eligible = store.check_refund_policy("ORD-1001")
    expired = store.check_refund_policy("ORD-1002")
    undelivered = store.check_refund_policy("ORD-1003")
    refunded = store.check_refund_policy("ORD-1004")

    assert eligible["eligible"] is True
    assert expired["eligible"] is False
    assert "window expired" in expired["reason"]
    assert undelivered["eligible"] is False
    assert refunded["already_refunded"] is True
    assert store.lookup_order("ORD-1001")["aadhaar"] == "123456789012"


def test_issue_refund_enforces_policy_and_is_idempotent(tmp_path) -> None:
    store = OrderStore(initialize_database(tmp_path / "orders.db", reset=True))

    rejected = store.issue_refund("ORD-1002", "No longer needed")
    issued = store.issue_refund("ORD-1001", "Customer requested a refund")
    duplicate = store.issue_refund("ORD-1001", "Duplicate request")

    assert rejected["issued"] is False
    assert issued["issued"] is True
    assert issued["amount_inr"] == 2499
    assert duplicate["issued"] is False
    assert duplicate["already_refunded"] is True
    assert store.lookup_order("ORD-1001")["status"] == "refunded"
