from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
import uuid

import pytest
from fastapi.testclient import TestClient

from gateway.api_dependencies import get_team
from gateway.db.models import ApiKey, EvalRun, Prompt, Team, Trace
from gateway.db.session import get_db_session
from gateway.limits import AuthenticatedTeam
from gateway.main import app
from gateway.prompt_registry import extract_prompt_variables, render_prompt_template


class FakeResult:
    def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
        self.value = value
        self.rows = rows or []

    def one(self) -> Any:
        return self.value

    def __iter__(self):
        return iter(self.rows)


class FakeScalarResult:
    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def all(self) -> list[Any]:
        return self.values

    def __iter__(self):
        return iter(self.values)


class FakeSession:
    def __init__(self) -> None:
        self.scalar_values: list[Any] = []
        self.scalars_values: list[list[Any]] = []
        self.execute_values: list[FakeResult] = []
        self.entities: list[Any] = []
        self.commits = 0

    async def scalar(self, statement: Any) -> Any:
        return self.scalar_values.pop(0)

    async def scalars(self, statement: Any) -> FakeScalarResult:
        return FakeScalarResult(self.scalars_values.pop(0))

    async def execute(self, statement: Any) -> FakeResult:
        if self.execute_values:
            return self.execute_values.pop(0)
        return FakeResult()

    def add(self, entity: Any) -> None:
        self.entities.append(entity)

    async def flush(self) -> None:
        for entity in self.entities:
            if isinstance(entity, EvalRun) and entity.id is None:
                entity.id = uuid.uuid4()
                entity.created_at = datetime.now(timezone.utc)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


class FakeRedis:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, str]] = []

    async def lpush(self, queue: str, payload: str) -> int:
        self.jobs.append((queue, payload))
        return len(self.jobs)


@pytest.fixture
def api_client(monkeypatch: Any):
    @asynccontextmanager
    async def no_lifespan(application: Any):
        yield

    monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
    session = FakeSession()
    redis = FakeRedis()
    team = Team(id=uuid.uuid4(), name="dashboard-test")
    key = ApiKey(
        id=uuid.uuid4(),
        team_id=team.id,
        name="test",
        key_hash="0" * 64,
    )
    app.state.redis = redis
    app.state.session_factory = lambda: session
    app.dependency_overrides[get_team] = lambda: AuthenticatedTeam(team, key)
    app.dependency_overrides[get_db_session] = lambda: session
    with TestClient(app) as client:
        yield client, session, redis, team
    app.dependency_overrides.clear()


def test_prompt_registry_versions_and_promotion(api_client: Any) -> None:
    client, session, _redis, _team = api_client
    session.scalar_values = [None, None, 1, uuid.uuid4()]

    first = client.post(
        "/api/prompts",
        json={
            "slug": "support-assistant",
            "content": "Prompt for {{ customer }}",
        },
    )
    second = client.post(
        "/api/prompts", json={"slug": "support-assistant", "content": "Prompt v2"}
    )
    prompt_v2 = Prompt(
        id=uuid.uuid4(),
        team_id=uuid.uuid4(),
        name="support-assistant",
        content="Prompt v2",
        version=2,
        active=False,
    )
    session.scalar_values = [prompt_v2]
    promoted = client.post("/api/prompts/support-assistant/promote/2")

    assert first.status_code == 201
    assert first.json()["version"] == 1
    assert first.json()["active"] is True
    assert first.json()["variables"] == ["customer"]
    assert second.status_code == 201
    assert second.json()["version"] == 2
    assert second.json()["active"] is False
    assert promoted.status_code == 200
    assert promoted.json()["active"] is True
    assert session.commits == 3


def test_prompt_template_variable_extraction_and_rendering() -> None:
    content = "Hello {{ name }}, order {{order_id}}; welcome back {{name}}."

    assert extract_prompt_variables(content) == ["name", "order_id"]
    assert render_prompt_template(
        content, {"name": "Asha", "order_id": 42}
    ) == "Hello Asha, order 42; welcome back Asha."
    assert render_prompt_template("No variables here.", None) == "No variables here."

    with pytest.raises(ValueError, match="name, order_id"):
        render_prompt_template(content, {})


def test_prompt_render_endpoint_uses_active_prompt_and_rejects_missing_variables(
    api_client: Any,
) -> None:
    client, session, _redis, team = api_client
    prompt = Prompt(
        team_id=team.id,
        name="support-assistant",
        content="Answer {{ question }} for {{ customer }}.",
        version=2,
        active=True,
    )
    session.scalar_values = [prompt, prompt, None]

    rendered = client.post(
        "/api/prompts/support-assistant/render",
        json={"variables": {"question": "What is 2+2?", "customer": "Asha"}},
    )
    missing = client.post(
        "/api/prompts/support-assistant/render",
        json={"version": 2, "variables": {"question": "What is 2+2?"}},
    )
    not_found = client.post(
        "/api/prompts/not-found/render",
        json={"variables": {}},
    )

    assert rendered.status_code == 200
    assert rendered.json() == {
        "slug": "support-assistant",
        "version": 2,
        "rendered_content": "Answer What is 2+2? for Asha.",
    }
    assert missing.status_code == 400
    assert "customer" in missing.json()["detail"]
    assert not_found.status_code == 404


def test_eval_run_persists_config_and_schedules_background_job(
    api_client: Any, monkeypatch: Any
) -> None:
    client, session, redis, team = api_client
    scheduled: list[uuid.UUID] = []

    async def fake_process_eval_run(
        run_id: uuid.UUID,
        _session_factory: Any,
        *,
        app: Any,
        bearer_token: str | None,
    ) -> None:
        scheduled.append(run_id)
        assert app is not None
        assert bearer_token == "test-key"

    monkeypatch.setattr(
        "gateway.evaluations.process_eval_run", fake_process_eval_run
    )
    session.scalars_values = [
        [
            Prompt(
                team_id=team.id,
                name="support-assistant",
                content="Be concise",
                version=1,
                active=True,
            ),
            Prompt(
                team_id=team.id,
                name="support-assistant",
                content="Be accurate",
                version=2,
                active=False,
            ),
        ]
    ]

    response = client.post(
        "/api/evals/run",
        headers={"Authorization": "Bearer test-key"},
        json={
            "slug": "support-assistant",
            "v1": 1,
            "v2": 2,
            "dataset": [
                {
                    "input": "2+2?",
                    "expected_output": "4",
                    "variables": {
                        "order_status": "shipped",
                        "phone": "9876543210",
                    },
                }
            ],
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "pending"
    run = next(entity for entity in session.entities if isinstance(entity, EvalRun))
    assert run.config["versions"] == {"1": "Be concise", "2": "Be accurate"}
    assert run.config["dataset"][0]["variables"] == {
        "order_status": "shipped",
        "phone": "[REDACTED_PHONE]",
    }
    assert scheduled == [run.id]
    assert not redis.jobs


def test_analytics_summary_and_trace_listing_are_team_scoped(api_client: Any) -> None:
    client, session, _redis, team = api_client
    team.spent_inr = Decimal("12.450000")
    team.budget_inr = Decimal("1000.000000")
    session.execute_values = [FakeResult((2, 120.0, 300.0, 1, 1, Decimal("0.04")))]
    trace = Trace(
        request_id=uuid.uuid4(),
        team_id=team.id,
        request={"messages": [{"role": "user", "content": "hello"}]},
        response={"choices": []},
        status="completed",
        tokens=4,
        prompt_tokens=3,
        completion_tokens=1,
        total_tokens=4,
        latency_ms=120,
        cost_inr=Decimal("0.02"),
        cache_hit=False,
        fallback_used=False,
        created_at=datetime.now(timezone.utc),
    )
    session.scalars_values = [[trace]]

    summary = client.get("/api/metrics/summary")
    traces = client.get("/api/traces")

    assert summary.status_code == 200
    assert summary.json()["p50_latency_ms"] == 120
    assert summary.json()["p95_latency_ms"] == 300
    assert summary.json()["error_rate"] == 0.5
    assert summary.json()["cache_hit_rate"] == 0.5
    assert summary.json()["spend_by_team"][0]["team_id"] == str(team.id)
    assert summary.json()["spend_by_team"][0] == {
        "team_id": str(team.id),
        "team_name": team.name,
        "spent_inr": "12.450000",
        "budget_inr": "1000.000000",
        "remaining_inr": "987.550000",
        "utilization_pct": 1.25,
    }
    assert traces.status_code == 200
    assert traces.json()["traces"][0]["request_id"] == str(trace.request_id)
    assert traces.json()["traces"][0]["prompt_tokens"] == 3
    assert traces.json()["traces"][0]["completion_tokens"] == 1
    assert traces.json()["traces"][0]["total_tokens"] == 4

    team.budget_inr = Decimal("0")
    session.execute_values = [FakeResult((0, None, None, 0, 0, Decimal("0")))]
    zero_budget = client.get("/api/metrics/summary")
    assert zero_budget.json()["spend_by_team"][0]["remaining_inr"] == "0"
    assert zero_budget.json()["spend_by_team"][0]["utilization_pct"] is None

    team.budget_inr = None
    session.execute_values = [FakeResult((0, None, None, 0, 0, Decimal("0")))]
    unlimited_budget = client.get("/api/metrics/summary")
    assert unlimited_budget.json()["spend_by_team"][0]["budget_inr"] is None
    assert unlimited_budget.json()["spend_by_team"][0]["remaining_inr"] is None
    assert unlimited_budget.json()["spend_by_team"][0]["utilization_pct"] is None
