"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

const API_URL = (process.env.NEXT_PUBLIC_API_URL || "").replace(/\/$/, "");

function metricValue(value, suffix = "") {
  if (value === undefined || value === null || Number.isNaN(Number(value))) {
    return "—";
  }
  return `${Number(value).toLocaleString(undefined, {
    maximumFractionDigits: 2,
  })}${suffix}`;
}

function traceCost(value) {
  if (value === undefined || value === null || Number.isNaN(Number(value))) {
    return "—";
  }
  return `₹${Number(value).toFixed(6)}`;
}

function spendValue(value) {
  if (value === undefined || value === null || Number.isNaN(Number(value))) {
    return "—";
  }
  return `₹${Number(value).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 4,
  })}`;
}

function exactSpendValue(value) {
  const amount = Number(value);
  return `₹${(Number.isFinite(amount) ? amount : 0).toFixed(4)}`;
}

function allocatedBudgetValue(value) {
  const amount = Number(value);
  return `₹${(Number.isFinite(amount) ? amount : 0).toLocaleString("en-IN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function promptPreview(request) {
  const messages = request?.messages;
  const lastMessage = Array.isArray(messages) ? messages[messages.length - 1] : null;
  const content = lastMessage?.content;
  return typeof content === "string" ? content : "—";
}

function LatencyChart({ traces }) {
  const points = useMemo(() => traces.slice(0, 20).reverse(), [traces]);
  const maxLatency = Math.max(...points.map((trace) => trace.latency_ms || 0), 1);
  const coordinates = points.map((trace, index) => {
    const x = points.length < 2 ? 300 : (index / (points.length - 1)) * 600;
    const y = 138 - ((trace.latency_ms || 0) / maxLatency) * 120;
    return `${x},${y}`;
  });

  if (!points.length) {
    return <div className="chart-empty">Request latency will appear here.</div>;
  }

  return (
    <div className="chart-wrap">
      <div className="chart-axis">
        <span>{metricValue(maxLatency, " ms")}</span>
        <span>0 ms</span>
      </div>
      <svg
        className="latency-chart"
        viewBox="0 0 600 150"
        role="img"
        aria-label="Recent request latency"
      >
        <line x1="0" y1="138" x2="600" y2="138" className="chart-grid" />
        <line x1="0" y1="78" x2="600" y2="78" className="chart-grid" />
        <polyline points={coordinates.join(" ")} className="chart-line" />
        {points.map((trace, index) => {
          const x = points.length < 2 ? 300 : (index / (points.length - 1)) * 600;
          const y = 138 - ((trace.latency_ms || 0) / maxLatency) * 120;
          return <circle key={trace.request_id} cx={x} cy={y} r="3" className="chart-dot" />;
        })}
      </svg>
    </div>
  );
}

function ComparisonResults({ run }) {
  const comparisons = run?.results?.comparisons;
  if (!comparisons) {
    return (
      <div className="chart-empty">
        {run?.status === "failed"
          ? run.results?.error || "Evaluation failed."
          : "Completed prompt comparisons will appear here."}
      </div>
    );
  }

  const entries = Object.values(comparisons);
  return (
    <div className="comparison-grid">
      {entries.map((comparison) => (
        <article className="version-card" key={comparison.version}>
          <div className="version-heading">
            <span>Prompt v{comparison.version}</span>
            <span className="muted">{run.results.dataset_size} samples</span>
          </div>
          {Object.entries(comparison.providers).map(([provider, result]) => (
            <div className="provider-result" key={provider}>
              <div className="provider-heading">
                <strong>{provider}</strong>
                <span>{result.model}</span>
              </div>
              <div className="score-row">
                <span>Exact match</span>
                <div className="score-track">
                  <i style={{ width: `${result.exact_match_accuracy * 100}%` }} />
                </div>
                <b>{metricValue(result.exact_match_accuracy * 100, "%")}</b>
              </div>
              <div className="score-row">
                <span>Valid JSON</span>
                <div className="score-track">
                  <i style={{ width: `${result.json_validity * 100}%` }} />
                </div>
                <b>{metricValue(result.json_validity * 100, "%")}</b>
              </div>
              <div className="result-stats">
                <span>p50 {metricValue(result.p50_latency_ms, " ms")}</span>
                <span>p95 {metricValue(result.p95_latency_ms, " ms")}</span>
                <span>{spendValue(result.cost_inr)}</span>
              </div>
              {Array.isArray(result.sample_results) && result.sample_results.length > 0 && (
                <details className="sample-results">
                  <summary>Sample outputs · {result.sample_results.length} cases</summary>
                  <ol>
                    {result.sample_results.map((sample, sampleIndex) => (
                      <li key={`${sample.trace_id || "sample"}-${sampleIndex}`}>
                        <div className="provider-heading">
                          <span className={`trace-status ${sample.exact_match ? "ok" : "bad"}`}>
                            {sample.exact_match ? "Match" : "Mismatch"}
                          </span>
                          <span>{metricValue(sample.latency_ms, " ms")}</span>
                          {sample.trace_id && (
                            <a href={`#trace-${sample.trace_id}`}>View trace</a>
                          )}
                        </div>
                        <div className="sample-output-block">
                          <strong>Input</strong>
                          <pre>{sample.input}</pre>
                        </div>
                        <div className="sample-output-block">
                          <strong>Expected</strong>
                          <pre>{sample.expected_output}</pre>
                        </div>
                        <div className="sample-output-block">
                          <strong>Actual</strong>
                          <pre>{sample.actual_output}</pre>
                        </div>
                      </li>
                    ))}
                  </ol>
                </details>
              )}
              {result.errors > 0 && (
                <p className="error-note">{result.errors} provider errors</p>
              )}
            </div>
          ))}
        </article>
      ))}
    </div>
  );
}

export default function Home() {
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [metrics, setMetrics] = useState(null);
  const [abMetrics, setAbMetrics] = useState(null);
  const [traces, setTraces] = useState([]);
  const [runs, setRuns] = useState([]);
  const [selectedRunId, setSelectedRunId] = useState("");
  const [error, setError] = useState("");
  const [promptSlug, setPromptSlug] = useState("");
  const [promptContent, setPromptContent] = useState("");
  const [promptVariables, setPromptVariables] = useState([]);
  const [promptMessage, setPromptMessage] = useState("");
  const [evalSlug, setEvalSlug] = useState("");
  const [v1, setV1] = useState("1");
  const [v2, setV2] = useState("2");
  const [dataset, setDataset] = useState(
    '[\n  {"input": "What is 2 + 2?", "expected_output": "4"}\n]',
  );
  const [orders, setOrders] = useState([]);
  const [agentMessage, setAgentMessage] = useState("");
  const [agentConversation, setAgentConversation] = useState([]);
  const [agentError, setAgentError] = useState("");
  const [agentBusy, setAgentBusy] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const refresh = useCallback(async () => {
    if (!apiKey) return;
    const headers = { Authorization: `Bearer ${apiKey}` };
    try {
      const responses = await Promise.all([
        fetch(`${API_URL}/api/metrics/summary`, { headers }),
        fetch(`${API_URL}/api/metrics/ab`, { headers }),
        fetch(`${API_URL}/api/traces?limit=20`, { headers }),
        fetch(`${API_URL}/api/evals?limit=10`, { headers }),
      ]);
      const failed = responses.find((response) => !response.ok);
      if (failed) {
        const detail = await failed.json().catch(() => ({}));
        throw new Error(detail.detail || `Dashboard request failed (${failed.status})`);
      }
      const [nextMetrics, nextAbMetrics, nextTraces, nextRuns] = await Promise.all(
        responses.map((response) => response.json()),
      );
      setMetrics(nextMetrics);
      setAbMetrics(nextAbMetrics);
      setTraces(nextTraces.traces || []);
      setRuns(nextRuns.runs || []);
      setSelectedRunId((selected) => {
        if (selected && (nextRuns.runs || []).some((run) => run.id === selected)) {
          return selected;
        }
        return nextRuns.runs?.[0]?.id || "";
      });
      setError("");
    } catch (requestError) {
      setError(requestError.message || "Could not load dashboard data.");
    }
  }, [apiKey]);

  const loadAgentOrders = useCallback(async () => {
    if (!apiKey) return;
    try {
      const response = await fetch(`${API_URL}/api/agent/orders`, {
        headers: { Authorization: `Bearer ${apiKey}` },
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Could not load demo orders.");
      setOrders(result.orders || []);
      setAgentError("");
    } catch (requestError) {
      setAgentError(requestError.message || "Could not load demo orders.");
    }
  }, [apiKey]);

  useEffect(() => {
    const savedKey = window.localStorage.getItem("tomato-api-key") || "";
    setApiKeyDraft(savedKey);
    setApiKey(savedKey);
  }, []);

  useEffect(() => {
    if (!apiKey) return undefined;
    refresh();
    loadAgentOrders();
    const timer = window.setInterval(refresh, 15000);
    return () => window.clearInterval(timer);
  }, [apiKey, loadAgentOrders, refresh]);

  const selectedRun = runs.find((run) => run.id === selectedRunId);
  function saveApiKey(event) {
    event.preventDefault();
    const nextKey = apiKeyDraft.trim();
    window.localStorage.setItem("tomato-api-key", nextKey);
    if (nextKey !== apiKey) setAgentConversation([]);
    setApiKey(nextKey);
  }

  async function resetDemoOrders() {
    if (!apiKey) return;
    setAgentBusy(true);
    setAgentError("");
    try {
      const response = await fetch(`${API_URL}/api/agent/reset`, {
        method: "POST",
        headers: { Authorization: `Bearer ${apiKey}` },
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Could not reset demo orders.");
      setOrders(result.orders || []);
    } catch (requestError) {
      setAgentError(requestError.message || "Could not reset demo orders.");
    } finally {
      setAgentBusy(false);
    }
  }

  async function runRefundAgent(event) {
    event.preventDefault();
    if (!apiKey || !agentMessage.trim()) return;
    const submittedMessage = agentMessage.trim();
    setAgentBusy(true);
    setAgentError("");
    try {
      const response = await fetch(`${API_URL}/api/agent/chat`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ message: submittedMessage, api_key: apiKey }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "The refund agent failed.");
      setAgentConversation([
        {
          ...result,
          id: result.trace_ids?.[0] || `turn-${Date.now()}`,
        },
      ]);
      setAgentMessage("");
      await Promise.all([loadAgentOrders(), refresh()]);
    } catch (requestError) {
      setAgentError(requestError.message || "The refund agent failed.");
    } finally {
      setAgentBusy(false);
    }
  }

  async function submitPrompt(event) {
    event.preventDefault();
    setSubmitting(true);
    setPromptMessage("");
    try {
      const response = await fetch(`${API_URL}/api/prompts`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ slug: promptSlug, content: promptContent }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Could not save prompt.");
      setPromptMessage(`Saved ${result.slug} v${result.version}${result.active ? " as active" : ""}.`);
      setPromptVariables(result.variables || []);
      setPromptContent("");
      await refresh();
    } catch (requestError) {
      setPromptMessage(requestError.message || "Could not save prompt.");
    } finally {
      setSubmitting(false);
    }
  }

  async function promotePrompt(event) {
    event.preventDefault();
    setSubmitting(true);
    setPromptMessage("");
    try {
      const response = await fetch(
        `${API_URL}/api/prompts/${encodeURIComponent(promptSlug)}/promote/${Number(v2)}`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${apiKey}` },
        },
      );
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Could not promote prompt.");
      setPromptMessage(`Promoted ${result.slug} v${result.version}.`);
      setPromptVariables(result.variables || []);
    } catch (requestError) {
      setPromptMessage(requestError.message || "Could not promote prompt.");
    } finally {
      setSubmitting(false);
    }
  }

  async function startEvaluation(event) {
    event.preventDefault();
    setSubmitting(true);
    try {
      const response = await fetch(`${API_URL}/api/evals/run`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          slug: evalSlug,
          v1: Number(v1),
          v2: Number(v2),
          dataset: JSON.parse(dataset),
        }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Could not start evaluation.");
      setSelectedRunId(result.id);
      await refresh();
    } catch (requestError) {
      setError(requestError.message || "Could not start evaluation.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="dashboard-shell">
      <header className="topbar">
        <a className="brand" href="#" aria-label="Tomato AI home">
          <span className="brand-mark">T</span>
          <span>tomato<span className="brand-muted">/control</span></span>
        </a>
        <div className="topbar-status">
          <span className={`status-dot ${apiKey && !error ? "is-live" : ""}`} />
          {apiKey && !error ? "Gateway connected" : "Connect an API key"}
        </div>
      </header>
      <nav className="section-nav" aria-label="Dashboard sections">
        <a href="#overview">Overview</a>
        <a href="#refund-agent">Refund Agent</a>
        <a href="#traces">Gateway Traces</a>
      </nav>

      <section className="intro" id="overview">
        <div>
          <p className="eyebrow">OPERATIONS OVERVIEW</p>
          <h1>Your AI, at a glance.</h1>
          <p className="intro-copy">
            Track performance, spend, and prompt quality across your model routes.
          </p>
        </div>
        <form className="key-form" onSubmit={saveApiKey}>
          <label htmlFor="api-key">Team API key</label>
          <div className="key-input-row">
            <input
              id="api-key"
              type="password"
              value={apiKeyDraft}
              onChange={(event) => setApiKeyDraft(event.target.value)}
              placeholder="tomato_…"
              autoComplete="off"
            />
            <button type="submit">Connect</button>
          </div>
        </form>
      </section>

      {error && <div className="alert" role="alert">{error}</div>}

      <section className="panel agent-panel" id="refund-agent">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">REFERENCE AGENT</p>
            <h2>Refund Agent Playground</h2>
          </div>
          <button type="button" className="button-secondary" onClick={loadAgentOrders} disabled={!apiKey || agentBusy}>
            Refresh orders
          </button>
        </div>
        <p className="form-hint">
          Tool calls run against the shared Postgres demo orders and every model turn goes through this gateway.
        </p>
        <p className="form-hint agent-key-hint">
          The playground uses the team key entered above. API keys are provisioned separately.
        </p>
        {agentError && <div className="alert" role="alert">{agentError}</div>}
        <div className="agent-layout">
          <div className="agent-orders">
            <div className="agent-subheading">
              <h3>Mock orders</h3>
              <button type="button" className="button-secondary" onClick={resetDemoOrders} disabled={!apiKey || agentBusy}>
                Reset Orders
              </button>
            </div>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr><th>Order</th><th>Product</th><th>Status</th><th>Delivered</th><th>Amount</th></tr>
                </thead>
                <tbody>
                  {orders.map((order) => (
                    <tr key={order.order_id}>
                      <td className="mono">{order.order_id}</td>
                      <td>{order.product}</td>
                      <td>{order.status}</td>
                      <td>{order.delivery_date || "—"}</td>
                      <td>₹{metricValue(order.amount_inr)}</td>
                    </tr>
                  ))}
                  {!orders.length && (
                    <tr><td className="empty-row" colSpan="5">{apiKey ? "Loading demo orders…" : "Connect a team API key to view orders."}</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
          <div className="agent-chat">
            <form className="form-card" onSubmit={runRefundAgent}>
              <h3>Try a refund request</h3>
              <div className="sample-prompts">
                <button type="button" className="button-secondary" onClick={() => setAgentMessage("Please check and issue a refund for order ORD-1001. I received it five days ago.")} disabled={agentBusy}>
                  Eligible refund
                </button>
                <button type="button" className="button-secondary" onClick={() => setAgentMessage("Please refund order ORD-1002. It was delivered about six weeks ago.")} disabled={agentBusy}>
                  Ineligible refund
                </button>
                <button type="button" className="button-secondary" onClick={() => setAgentMessage("Please check order ORD-1001 and help with a refund. My phone is 9876543210 and my PAN is ABCDE1234F.")} disabled={agentBusy}>
                  PII redaction
                </button>
              </div>
              <label htmlFor="agent-message">Customer message</label>
              <textarea
                id="agent-message"
                value={agentMessage}
                onChange={(event) => setAgentMessage(event.target.value)}
                disabled={agentBusy}
                placeholder="Ask about order ORD-1001…"
                required
                rows={4}
              />
              <button type="submit" disabled={!apiKey || !agentMessage.trim() || agentBusy}>
                {agentBusy ? "Running agent…" : "Run refund agent"}
              </button>
            </form>
          </div>
        </div>
        {agentConversation.length > 0 && (
          <div className="agent-result">
            <div className="agent-subheading">
              <h3>Conversation</h3>
              <a href="#traces">View requests in Gateway Traces ↓</a>
            </div>
            <div className="agent-transcript" aria-live="polite">
              {agentConversation.map((turn) => (
                <article className="agent-turn" key={turn.id}>
                  <div className="agent-chat-message agent-user-message">
                    <strong>Request</strong>
                    <p>{turn.redacted_request || "Redacted request unavailable."}</p>
                  </div>
                  <div className="agent-chat-message agent-assistant-message">
                    <strong>Response</strong>
                    <p>{turn.assistant_response || turn.message}</p>
                  </div>
                  <details className="agent-execution-details">
                    <summary>
                      Execution details · {(turn.execution_log || []).length} steps
                    </summary>
                    <ol className="execution-log">
                      {(turn.execution_log || []).map((step, stepIndex) => (
                        <li key={`${step.step}-${stepIndex}`}>
                          {step.type === "gateway_response" ? (
                            <>
                              <strong>Gateway request</strong>
                              {step.request_id && (
                                <> · <a href={`#trace-${step.request_id}`} className="mono">{step.request_id}</a></>
                              )}
                              {step.tool_calls?.length > 0 && <span> · requested {step.tool_calls.join(", ")}</span>}
                            </>
                          ) : (
                            <>
                              <strong>{step.name}</strong>
                              <span> · {step.result?.issued ? "refund issued" : step.result?.reason || step.result?.status || "completed"}</span>
                            </>
                          )}
                        </li>
                      ))}
                    </ol>
                    {(turn.trace_ids || []).length > 0 && (
                      <p className="form-hint">
                        {turn.trace_ids.length} gateway request(s) · <a href="#traces">Open trace table</a>
                      </p>
                    )}
                  </details>
                </article>
              ))}
            </div>
          </div>
        )}
      </section>

      <section className="metric-grid" aria-label="Gateway metrics">
        <article className="metric-card">
          <span className="metric-label">Requests · 24h</span>
          <strong>{metricValue(metrics?.total_requests)}</strong>
          <span className="metric-foot">Authenticated team traffic</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">p50 latency</span>
          <strong>{metricValue(metrics?.p50_latency_ms, " ms")}</strong>
          <span className="metric-foot">Median response time</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">p95 latency</span>
          <strong>{metricValue(metrics?.p95_latency_ms, " ms")}</strong>
          <span className="metric-foot">Tail response time</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">Error rate</span>
          <strong>{metricValue((metrics?.error_rate || 0) * 100, "%")}</strong>
          <span className="metric-foot">Failed requests</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">Cache hit rate</span>
          <strong>{metricValue((metrics?.cache_hit_rate || 0) * 100, "%")}</strong>
          <span className="metric-foot">Semantic cache savings</span>
        </article>
        <article className="metric-card metric-card-accent">
          <span className="metric-label">Spend · 24h</span>
          <strong>{spendValue(metrics?.total_spend_inr)}</strong>
          <span className="metric-foot">Current 24-hour window</span>
        </article>
      </section>

      <section className="panel ab-panel" aria-label="Online A/B routing metrics">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">ONLINE EXPERIMENTS</p>
            <h2>Online A/B Routing Metrics</h2>
          </div>
          <span className="pill">Live · 24h</span>
        </div>
        <div className="ab-comparison-grid">
          {[
            { key: "A", provider: "groq" },
            { key: "B", provider: "gemini" },
          ].map(({ key, provider }) => {
            const variant = abMetrics?.variants?.[key];
            return (
              <article className={`ab-variant ab-variant-${key.toLowerCase()}`} key={key}>
                <div className="ab-variant-heading">
                  <h3>Variant {key}</h3>
                  <span>{provider}</span>
                </div>
                <dl>
                  <div><dt>Requests</dt><dd>{metricValue(variant?.requests)}</dd></div>
                  <div><dt>Latency p50 / p95</dt><dd>{metricValue(variant?.p50_latency_ms)} / {metricValue(variant?.p95_latency_ms, " ms")}</dd></div>
                  <div><dt>Error rate</dt><dd>{metricValue((variant?.error_rate || 0) * 100, "%")}</dd></div>
                  <div><dt>Avg / total cost</dt><dd>{variant ? `${traceCost(variant.avg_cost_inr)} / ${traceCost(variant.total_cost_inr)}` : "—"}</dd></div>
                </dl>
              </article>
            );
          })}
        </div>
      </section>

      <section className="visual-grid">
        <article className="panel">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">TRAFFIC</p>
              <h2>Latency trend</h2>
            </div>
            <span className="pill">Recent 20</span>
          </div>
          <LatencyChart traces={traces} />
        </article>
        <article className="panel spend-panel">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">BILLING</p>
              <h2>Spend by team</h2>
            </div>
            <span className="pill">Lifetime budget usage</span>
          </div>
          {(metrics?.spend_by_team || []).length ? (
            <div className="spend-list">
              {metrics.spend_by_team.map((team) => {
                const amount = Number(team.spent_inr || 0);
                const budget = team.budget_inr == null ? null : Number(team.budget_inr);
                const utilization = team.utilization_pct == null
                  ? null
                  : Number(team.utilization_pct);
                const zeroBudget = budget === 0;
                const tone = budget === null
                  ? ""
                  : zeroBudget || utilization >= 100
                    ? "spend-danger"
                    : utilization > 80
                      ? "spend-warning"
                      : "";
                const fillWidth = budget === null
                  ? 0
                  : zeroBudget
                    ? 100
                    : Math.min(Math.max(utilization || 0, 0), 100);
                return (
                  <div className="spend-item" key={team.team_id}>
                    <div className="spend-item-label">
                      <span title={team.team_id}>{team.team_name || `Team ${team.team_id.slice(0, 8)}`}</span>
                      <b>
                        {budget === null
                          ? `${exactSpendValue(amount)} (No limit)`
                          : `${exactSpendValue(amount)} / ${allocatedBudgetValue(budget)} (${utilization === null ? "—" : `${utilization.toLocaleString("en-IN", { maximumFractionDigits: 2 })}%`})`}
                      </b>
                    </div>
                    {budget !== null && (
                      <div
                        className="score-track spend-track"
                        role="progressbar"
                        aria-label={`${team.team_name || "Team"} budget utilization`}
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-valuenow={zeroBudget ? 100 : Math.min(Math.max(utilization || 0, 0), 100)}
                      >
                        <i className={tone} style={{ width: `${fillWidth}%` }} />
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="chart-empty">Spend breakdown will appear after requests.</div>
          )}
          <div className="spend-total">
            <span>Spend in selected window</span>
            <strong>{spendValue(metrics?.total_spend_inr)}</strong>
          </div>
        </article>
      </section>

      <section className="panel prompt-panel">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">PROMPT REGISTRY</p>
            <h2>Ship prompt versions with confidence.</h2>
          </div>
        </div>
        <div className="prompt-tools">
          <form className="form-card" onSubmit={submitPrompt}>
            <h3>Create a version</h3>
            <label htmlFor="prompt-slug">Prompt slug</label>
            <input
              id="prompt-slug"
              value={promptSlug}
              onChange={(event) => {
                setPromptSlug(event.target.value);
                setPromptVariables([]);
              }}
              placeholder="support-assistant"
              required
              pattern="[a-z0-9]+(?:-[a-z0-9]+)*"
            />
            <label htmlFor="prompt-content">System prompt</label>
            <textarea
              id="prompt-content"
              value={promptContent}
              onChange={(event) => {
                setPromptContent(event.target.value);
                setPromptVariables([]);
              }}
              placeholder="You are a concise, helpful assistant…"
              required
              rows={5}
            />
            <p className="form-hint">
              Templates support {'{{variable}}'} placeholders. Invoke an active prompt with{" "}
              <code>prompt_slug</code> on <code>/v1/chat/completions</code>, or evaluate it in the Evaluation Lab.
            </p>
            {promptVariables.length > 0 && (
              <p className="form-hint">
                Detected variables:{" "}
                {promptVariables.map((variable) => `{{${variable}}}`).join(", ")}
              </p>
            )}
            <button type="submit" disabled={!apiKey || submitting}>Save new version</button>
          </form>
          <form className="form-card" onSubmit={promotePrompt}>
            <h3>Promote a version</h3>
            <p className="form-hint">Uses the slug above and the v2 field below.</p>
            <label htmlFor="promote-version">Version number</label>
            <input
              id="promote-version"
              type="number"
              min="1"
              value={v2}
              onChange={(event) => setV2(event.target.value)}
            />
            <button type="submit" disabled={!apiKey || !promptSlug || submitting}>
              Set active version
            </button>
            {promptMessage && <p className="form-message">{promptMessage}</p>}
          </form>
        </div>
      </section>

      <section className="panel eval-panel">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">EVALUATION LAB</p>
            <h2>Compare prompt quality across providers.</h2>
          </div>
        </div>
        <div className="eval-layout">
          <form className="form-card eval-form" onSubmit={startEvaluation}>
            <label htmlFor="eval-slug">Prompt slug</label>
            <input
              id="eval-slug"
              value={evalSlug}
              onChange={(event) => setEvalSlug(event.target.value)}
              placeholder="support-assistant"
              required
            />
            <div className="version-inputs">
              <div>
                <label htmlFor="eval-v1">Version A</label>
                <input id="eval-v1" type="number" min="1" value={v1} onChange={(event) => setV1(event.target.value)} />
              </div>
              <div>
                <label htmlFor="eval-v2">Version B</label>
                <input id="eval-v2" type="number" min="1" value={v2} onChange={(event) => setV2(event.target.value)} />
              </div>
            </div>
            <label htmlFor="test-dataset">Test dataset (JSON)</label>
            <textarea
              id="test-dataset"
              className="dataset-input"
              value={dataset}
              onChange={(event) => setDataset(event.target.value)}
              rows={7}
              spellCheck="false"
            />
            <button type="submit" disabled={!apiKey || submitting}>
              {submitting ? "Working…" : "Run comparison"}
            </button>
          </form>
          <div className="comparison-area">
            <div className="comparison-toolbar">
              <div>
                <h3>Version comparison</h3>
                <p className="form-hint">
                  Groq and Gemini · JSON validity, exact match, latency, and cost
                </p>
              </div>
              {runs.length > 0 && (
                <select
                  aria-label="Select evaluation run"
                  value={selectedRunId}
                  onChange={(event) => setSelectedRunId(event.target.value)}
                >
                  {runs.map((run) => (
                    <option key={run.id} value={run.id}>
                      {run.name} · {run.status}
                    </option>
                  ))}
                </select>
              )}
            </div>
            <ComparisonResults run={selectedRun} />
          </div>
        </div>
      </section>

      <section className="panel trace-panel" id="traces">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">OBSERVABILITY</p>
            <h2>Recent request traces</h2>
          </div>
          <span className="pill">{traces.length} requests</span>
        </div>
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Request</th>
                <th>Provider / model</th>
                <th>Latency</th>
                <th>Prompt / completion / total tokens</th>
                <th>Cost</th>
                <th>Status</th>
                <th>Prompt preview</th>
              </tr>
            </thead>
            <tbody>
              {traces.map((trace) => (
                <tr key={trace.request_id} id={`trace-${trace.request_id}`}>
                  <td className="mono">{trace.request_id.slice(0, 8)}</td>
                  <td>
                    <strong>{trace.provider || "—"}</strong>
                    <small>{trace.model || "—"}</small>
                  </td>
                  <td>{metricValue(trace.latency_ms, " ms")}</td>
                  <td>
                    {metricValue(trace.prompt_tokens)} /{" "}
                    {metricValue(trace.completion_tokens)} /{" "}
                    {metricValue(trace.total_tokens ?? trace.tokens)}
                  </td>
                  <td>{traceCost(trace.cost_inr)}</td>
                  <td><span className={`trace-status ${trace.status === "completed" ? "ok" : "bad"}`}>{trace.status}</span></td>
                  <td className="preview-cell" title={promptPreview(trace.request)}>{promptPreview(trace.request)}</td>
                </tr>
              ))}
              {!traces.length && (
                <tr><td className="empty-row" colSpan="7">No traces yet. Requests will show up here.</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <footer className="footer">
        <span>Tomato AI Platform</span>
        <span>Metrics refresh every 15 seconds</span>
      </footer>
    </main>
  );
}
