from agent import SupportAgent
from orders import OrderStore


def test_support_agent_uses_gateway_base_url_from_environment(
    monkeypatch, tmp_path
) -> None:
    gateway_url = "https://tomato.example.vercel.app/v1"
    monkeypatch.setenv("GATEWAY_BASE_URL", gateway_url)
    agent = SupportAgent(
        api_key="test-key",
        orders=OrderStore(tmp_path / "orders.db"),
    )
    try:
        assert str(agent.client.base_url).rstrip("/") == gateway_url
    finally:
        agent.close()
