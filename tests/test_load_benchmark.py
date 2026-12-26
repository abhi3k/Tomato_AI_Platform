import pytest

from scripts.load_test import run_load_benchmark


@pytest.mark.asyncio
async def test_load_benchmark_runs_50_concurrent_sse_streams_under_50ms() -> None:
    summary = await run_load_benchmark(
        concurrency=50,
        requests=50,
        in_process=True,
    )

    assert summary["concurrency"] == 50
    assert summary["observed_concurrency"] == 50
    assert summary["total_requests"] == 50
    assert summary["success_rate"] == 1.0
    assert summary["gateway_overhead_p95_ms"] < 50
