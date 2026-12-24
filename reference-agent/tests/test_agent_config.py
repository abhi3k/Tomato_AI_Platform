from agent import SupportAgent, _gateway_root


def test_gateway_root_removes_chat_api_version_path() -> None:
    assert _gateway_root("https://tomato.example.vercel.app/v1") == (
        "https://tomato.example.vercel.app"
    )


def test_support_agent_uses_gateway_url_from_environment(monkeypatch) -> None:
    gateway_url = "https://tomato.example.vercel.app/v1"
    monkeypatch.setenv("GATEWAY_BASE_URL", gateway_url)
    agent = SupportAgent(api_key="test-key")
    assert agent.base_url == gateway_url
