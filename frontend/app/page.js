"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

const API_URL = (
  process.env.NEXT_PUBLIC_GATEWAY_URL || "http://localhost:8000"
).replace(/\/$/, "");

function metricValue(value, suffix = "") {
  if (value === undefined || value === null || Number.isNaN(Number(value))) {
    return "—";
  }
  return `${Number(value).toLocaleString(undefined, {
    maximumFractionDigits: 2,
  })}${suffix}`;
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
                <span>₹{metricValue(result.cost_inr)}</span>
              </div>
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
  const [traces, setTraces] = useState([]);
  const [runs, setRuns] = useState([]);
  const [selectedRunId, setSelectedRunId] = useState("");
  const [error, setError] = useState("");
  const [promptSlug, setPromptSlug] = useState("");
  const [promptContent, setPromptContent] = useState("");
  const [promptMessage, setPromptMessage] = useState("");
  const [evalSlug, setEvalSlug] = useState("");
  const [v1, setV1] = useState("1");
  const [v2, setV2] = useState("2");
  const [dataset, setDataset] = useState(
    '[\n  {"input": "What is 2 + 2?", "expected_output": "4"}\n]',
  );
  const [submitting, setSubmitting] = useState(false);

  const refresh = useCallback(async () => {
    if (!apiKey) return;
    const headers = { Authorization: `Bearer ${apiKey}` };
    try {
      const responses = await Promise.all([
        fetch(`${API_URL}/api/metrics/summary`, { headers }),
        fetch(`${API_URL}/api/traces?limit=20`, { headers }),
        fetch(`${API_URL}/api/evals?limit=10`, { headers }),
      ]);
      const failed = responses.find((response) => !response.ok);
      if (failed) {
        const detail = await failed.json().catch(() => ({}));
        throw new Error(detail.detail || `Dashboard request failed (${failed.status})`);
      }
      const [nextMetrics, nextTraces, nextRuns] = await Promise.all(
        responses.map((response) => response.json()),
      );
      setMetrics(nextMetrics);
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

  useEffect(() => {
    const savedKey = window.localStorage.getItem("tomato-api-key") || "";
    setApiKeyDraft(savedKey);
    setApiKey(savedKey);
  }, []);

  useEffect(() => {
    if (!apiKey) return undefined;
    refresh();
    const timer = window.setInterval(refresh, 15000);
    return () => window.clearInterval(timer);
  }, [apiKey, refresh]);

  const selectedRun = runs.find((run) => run.id === selectedRunId);
  const recentSpend = metrics?.spend_by_team?.reduce(
    (total, team) => total + Number(team.spend_inr || 0),
    0,
  );

  function saveApiKey(event) {
    event.preventDefault();
    const nextKey = apiKeyDraft.trim();
    window.localStorage.setItem("tomato-api-key", nextKey);
    setApiKey(nextKey);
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

      <section className="intro">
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
          <strong>₹{metricValue(recentSpend ?? metrics?.total_spend_inr)}</strong>
          <span className="metric-foot">₹{metrics?.total_spend_inr || "0"} total for this team</span>
        </article>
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
            <span className="pill">Last 24h</span>
          </div>
          {(metrics?.spend_by_team || []).length ? (
            <div className="spend-list">
              {metrics.spend_by_team.map((team) => {
                const amount = Number(team.spend_inr || 0);
                const share = recentSpend ? (amount / recentSpend) * 100 : 0;
                return (
                  <div className="spend-item" key={team.team_id}>
                    <div className="spend-item-label">
                      <span title={team.team_id}>Team {team.team_id.slice(0, 8)}</span>
                      <b>₹{metricValue(amount)}</b>
                    </div>
                    <div className="score-track spend-track"><i style={{ width: `${share}%` }} /></div>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="chart-empty">Spend breakdown will appear after requests.</div>
          )}
          <div className="spend-total">
            <span>Total spend</span>
            <strong>₹{metricValue(metrics?.total_spend_inr)}</strong>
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
              onChange={(event) => setPromptSlug(event.target.value)}
              placeholder="support-assistant"
              required
              pattern="[a-z0-9]+(?:-[a-z0-9]+)*"
            />
            <label htmlFor="prompt-content">System prompt</label>
            <textarea
              id="prompt-content"
              value={promptContent}
              onChange={(event) => setPromptContent(event.target.value)}
              placeholder="You are a concise, helpful assistant…"
              required
              rows={5}
            />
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
                  Groq and Ollama · JSON validity, exact match, latency, and cost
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

      <section className="panel trace-panel">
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
                <th>Tokens</th>
                <th>Cost</th>
                <th>Status</th>
                <th>Prompt preview</th>
              </tr>
            </thead>
            <tbody>
              {traces.map((trace) => (
                <tr key={trace.request_id}>
                  <td className="mono">{trace.request_id.slice(0, 8)}</td>
                  <td>
                    <strong>{trace.provider || "—"}</strong>
                    <small>{trace.model || "—"}</small>
                  </td>
                  <td>{metricValue(trace.latency_ms, " ms")}</td>
                  <td>{metricValue(trace.tokens)}</td>
                  <td>₹{metricValue(trace.cost_inr)}</td>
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
