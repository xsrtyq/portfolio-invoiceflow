import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, ReviewService } from "../api/generated";
import type { FindingSeverity, ReviewQueuePage as QueuePage } from "../api/generated";
import { useSession } from "../auth/SessionProvider";
import { FindingList } from "../components/FindingList";
import { EmptyState, ErrorState, LoadingState, StateAxes } from "../components/states";
import "./ReviewWorkspacePage.css";

type Filters = { findingType: string; severity: FindingSeverity | "" };
const unfiltered: Filters = { findingType: "", severity: "" };
type QueueResult = { generation: number; value: QueuePage };
type QueueFailure = { code?: string; requestId?: string };

function age(seconds: number) {
  if (seconds < 60) return "Less than a minute";
  if (seconds < 3600) return Math.floor(seconds / 60) + " min";
  if (seconds < 86400) return Math.floor(seconds / 3600) + " hr";
  return Math.floor(seconds / 86400) + " days";
}

export function ReviewQueuePage() {
  const { status, session, currentAuthenticationGeneration, requireAuthentication } = useSession();
  const generation = currentAuthenticationGeneration();
  const [draft, setDraft] = useState(unfiltered);
  const [filters, setFilters] = useState(unfiltered);
  const [cursor, setCursor] = useState<string>();
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<QueueResult | null>(null);
  const [failure, setFailure] = useState<QueueFailure | null>(null);

  useEffect(() => {
    if (status !== "authenticated" || !session) return;
    let active = true;
    setResult(null);
    setFailure(null);
    const request = ReviewService.listReviewQueue({ cursor, findingType: filters.findingType || undefined, severity: filters.severity || undefined });
    request.then(value => {
      if (active && currentAuthenticationGeneration() === generation) setResult({ generation, value });
    }, (error: unknown) => {
      if (!active || currentAuthenticationGeneration() !== generation) return;
      if (error instanceof ApiError && error.status === 401) { requireAuthentication(generation); return; }
      const body = error instanceof ApiError ? error.body : null;
      setFailure({
        code: typeof body?.code === "string" ? body.code : undefined,
        requestId: typeof body?.request_id === "string" ? body.request_id : undefined,
      });
    });
    return () => { active = false; request.cancel(); };
  }, [status, session, generation, currentAuthenticationGeneration, requireAuthentication, cursor, filters, retry]);

  function apply(event: FormEvent) {
    event.preventDefault();
    setResult(null);
    setCursor(undefined);
    setFilters({ findingType: draft.findingType.trim(), severity: draft.severity });
  }
  function requestPage(next?: string) {
    setResult(null);
    setFailure(null);
    setCursor(next);
    setRetry(value => value + 1);
  }
  const page = status === "authenticated" && result?.generation === generation ? result.value : null;

  return <section className="review-queue" aria-labelledby="review-queue-title">
    <h1 id="review-queue-title">Review Queue</h1>
    <form className="panel review-queue-filters" onSubmit={apply}>
      <label>Finding type<input maxLength={64} value={draft.findingType} onChange={event => setDraft({ ...draft, findingType: event.target.value })} /></label>
      <label>Severity<select value={draft.severity} onChange={event => setDraft({ ...draft, severity: event.target.value as Filters["severity"] })}>
        <option value="">All severities</option><option value="error">Error</option><option value="warning">Warning</option><option value="info">Info</option>
      </select></label>
      <button type="submit">Apply filters</button>
    </form>
    {!page && !failure ? <LoadingState label="Loading review queue" /> : null}
    {failure ? <ErrorState title="Review queue unavailable" message="The server could not load the review queue."
      code={failure.code} requestId={failure.requestId} actionLabel={failure.code === "INVALID_CURSOR" ? "Retry from first page" : "Retry"}
      onAction={() => requestPage(failure.code === "INVALID_CURSOR" ? undefined : cursor)} /> : null}
    {page && !page.items.length ? <EmptyState title="No invoices to review" message={filters.findingType || filters.severity ? "No invoices match these filters on this page." : "No invoices currently require review."} /> : null}
    {page?.items.map(invoice => <article className="panel review-row" key={invoice.invoice_id}>
      <h2><Link to={"/review/" + encodeURIComponent(invoice.invoice_id)}>{invoice.display_identity}</Link></h2>
      <StateAxes axes={invoice.state_axes} />
      <dl className="review-meta">
        <div><dt>Current revision</dt><dd>{invoice.current_revision_id ?? "None"}</dd></div>
        <div><dt>Time in review</dt><dd>{age(invoice.review_age_seconds)}</dd></div>
        <div><dt>Duplicate status</dt><dd>{invoice.duplicate_state.replaceAll("_", " ")}</dd></div>
      </dl>
      <FindingList heading="Blocking reasons" findings={invoice.blocking_findings} />
    </article>)}
    {page && (cursor || page.page.next_cursor) ? <nav aria-label="Review queue pages" className="button-row">
      <button type="button" disabled={!cursor} onClick={() => requestPage()}>First page</button>
      <button type="button" disabled={!page.page.next_cursor} onClick={() => requestPage(page.page.next_cursor ?? undefined)}>Next page</button>
    </nav> : null}
  </section>;
}
