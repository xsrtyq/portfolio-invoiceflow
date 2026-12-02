import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { ApiError, DashboardService } from "../api/generated";
import type { DashboardCounts, DashboardSummary, VerificationState as SheetsEvidence } from "../api/generated";
import { auditLabel, runsHref } from "../api/operations";
import { useSession } from "../auth/SessionProvider";
import { EmptyState, ErrorState, LoadingState, VerificationState } from "../components/states";
import "./DashboardPage.css";

const metrics: { key: keyof DashboardCounts; label: string; to: string; action: string }[] = [
  { key: "review_required", label: "Invoices needing review", to: "/review", action: "Open review queue" },
  { key: "processing_or_recoverable", label: "Processing or recoverable", to: "/runs", action: "Open Automation Runs" },
  { key: "external_action_required", label: "External action required", to: "/runs?kind=external_effect", action: "Inspect Sheets effects" },
  { key: "approved", label: "Approved invoices", to: "/invoices", action: "Browse invoices" },
];

const sheetsLabels: Record<SheetsEvidence, "not_configured" | "disabled" | "mock" | "pending" | "verified" | "failed"> = {
  not_configured: "not_configured", not_applicable: "disabled", mock_demo: "mock",
  live_verification_pending: "pending", verified: "verified", failed: "failed",
};

const extractionLabels: Record<DashboardSummary["extraction_evidence_state"], string> = {
  deterministic_demo: "Deterministic demo",
  credentialed_pending: "Credentialed verification pending",
  credentialed_verified: "Credentialed verification complete",
  failed: "Failed",
};

type SafeFailure = { code?: string; requestId?: string };
function safeFailure(error: unknown): SafeFailure {
  if (!(error instanceof ApiError) || !error.body || typeof error.body !== "object") return {};
  const safe = (value: unknown) => typeof value === "string" && /^[A-Za-z0-9_-]{1,100}$/.test(value) ? value : undefined;
  return { code: safe(error.body.code), requestId: safe(error.body.request_id) };
}

export function DashboardPage() {
  const session = useSession();
  const sessionRef = useRef(session);
  sessionRef.current = session;
  const operatorId = session.session?.operator.operator_id;
  const [snapshot, setSnapshot] = useState<{ operatorId: string | undefined; data: DashboardSummary } | null>(null);
  const summary = snapshot && snapshot.operatorId === operatorId ? snapshot.data : null;
  const [failure, setFailure] = useState<SafeFailure | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshCount, setRefreshCount] = useState(0);

  useEffect(() => {
    let active = true;
    const generation = sessionRef.current.currentAuthenticationGeneration();
    setLoading(true);
    setFailure(null);
    DashboardService.getDashboardSummary().then(
      (data) => {
        if (!active || generation !== sessionRef.current.currentAuthenticationGeneration()) return;
        setSnapshot({ operatorId, data });
        setLoading(false);
      },
      (error: unknown) => {
        if (!active || generation !== sessionRef.current.currentAuthenticationGeneration()) return;
        const details = safeFailure(error);
        if (details.code === "SESSION_REQUIRED" || details.code === "SESSION_EXPIRED") {
          setSnapshot(null);
          sessionRef.current.requireAuthentication(generation);
          return;
        }
        setFailure(details);
        setLoading(false);
      },
    );
    return () => { active = false; };
  }, [operatorId, refreshCount]);

  const refresh = () => setRefreshCount((count) => count + 1);
  const hasZeroCounts = summary && summary.unavailable_sections.length === 0 &&
    metrics.every(({ key }) => summary.counts[key] === 0);
  return (
    <section className="dashboard" aria-labelledby="dashboard-title">
      <header className="dashboard-heading">
        <h1 id="dashboard-title">Dashboard</h1>
        <button type="button" onClick={refresh} disabled={loading}>{loading && summary ? "Refreshing…" : "Refresh"}</button>
      </header>
      <p className="dashboard-upload"><Link to="/invoices">Upload an invoice</Link></p>
      {loading ? <LoadingState label={summary ? "Refreshing dashboard" : "Loading dashboard"} variant="status" /> : null}
      {failure ? <ErrorState title="Dashboard unavailable" message={summary ? "The latest refresh failed. The last successful summary remains below." : "The summary could not be loaded. Try again."} code={failure.code} requestId={failure.requestId} actionLabel="Retry" onAction={refresh} /> : null}
      {!summary && loading ? <div className="dashboard-metrics" aria-hidden="true">{metrics.map(({ key }) => <div key={key} className="dashboard-skeleton" />)}</div> : null}
      {summary ? <>
        <p className="dashboard-timestamp">{failure ? "Last successful summary" : "Summary generated"}: <time dateTime={summary.generated_at}>{summary.generated_at}</time></p>
        {summary.unavailable_sections.length ? <section className="state-card state-warning"><h2>Some sections are unavailable</h2><p>{summary.unavailable_sections.join(", ")}</p></section> : null}
        <div className="dashboard-metrics" aria-label="Workflow counts">
          {metrics.map(({ key, label, to, action }) => <article className="panel dashboard-metric" key={key}>
            <h2>{label}</h2>
            <p>{summary.counts[key] == null || summary.unavailable_sections.includes("counts") || summary.unavailable_sections.includes(key) ? "Unavailable" : summary.counts[key]}</p>
            <Link to={to}>{action}</Link>
          </article>)}
        </div>
        {hasZeroCounts ? <EmptyState title="No work in these categories" message="All four counts are zero." /> : null}
        {hasZeroCounts ? <p><Link to="/invoices">Upload a synthetic invoice</Link></p> : null}
        <div className="dashboard-columns">
          <section className="panel dashboard-activity" aria-labelledby="dashboard-activity-title">
            <h2 id="dashboard-activity-title">Recent activity</h2>
            {summary.unavailable_sections.includes("recent_activity") ? <p>Recent activity is unavailable.</p> : summary.recent_activity.length === 0 ? <p>No recent activity reported.</p> : <ol>{summary.recent_activity.map((item) => (
              <li key={item.event_id}>
                <p><strong>{auditLabel(item.action)}</strong> · {auditLabel(item.result)}</p>
                <p><time dateTime={item.occurred_at}>{new Date(item.occurred_at).toLocaleString()}</time> · {auditLabel(item.actor_origin)}</p>
                {item.invoice_id && <ul className="dashboard-activity-links">
                  <li><Link to={`/invoices/${encodeURIComponent(item.invoice_id)}`}>Open invoice</Link></li>
                  {item.run_id && <li><Link to={runsHref(item.invoice_id, { run: item.run_id })}>Inspect processing run</Link></li>}
                  {item.effect_id && <li><Link to={runsHref(item.invoice_id, { effect: item.effect_id })}>Inspect Sheets effect</Link></li>}
                </ul>}
                <details>
                  <summary>Event diagnostics</summary>
                  <p>Event: <code>{item.action}</code></p>
                  {item.invoice_id && <p>Invoice ID: <code>{item.invoice_id}</code></p>}
                  {item.run_id && <p>Run ID: <code>{item.run_id}</code></p>}
                  {item.effect_id && <p>Effect ID: <code>{item.effect_id}</code></p>}
                </details>
              </li>
            ))}</ol>}
          </section>
          <section className="panel dashboard-evidence" aria-labelledby="dashboard-evidence-title">
            <h2 id="dashboard-evidence-title">Integration evidence</h2>
            <p>Use synthetic invoices in demo environments. Evidence labels describe the configured adapters, not production usage.</p>
            <div className="state-card"><h3>Extraction</h3><p className="verification-label">{summary.unavailable_sections.includes("extraction_evidence_state") ? "Unavailable" : extractionLabels[summary.extraction_evidence_state]}</p></div>
            {summary.unavailable_sections.includes("sheets_evidence_state") ? <div className="state-card"><h3>Google Sheets</h3><p>Unavailable</p></div> : <VerificationState status={sheetsLabels[summary.sheets_evidence_state]} />}
          </section>
        </div>
      </> : null}
    </section>
  );
}
