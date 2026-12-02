import { useCallback, useId, useState } from "react";
import { Link } from "react-router-dom";

import { InvoicesService } from "../api/generated";
import type { AutomationRun } from "../api/generated";
import { auditLabel, runsHref } from "../api/operations";
import { abortableOperation, operationDiagnostics, OperationTime, useOperationResource } from "./RunTimeline";
import { ErrorState, LoadingState } from "./states";

export function InvoiceProcessingRuns({ invoiceId, runs }: { invoiceId: string; runs: AutomationRun[] }) {
  const id = useId();
  return <section aria-labelledby={id}>
    <h3 id={id}>Processing runs</h3>
    {runs.length ? <ul className="invoice-history-items">
      {runs.map((run) => {
        const latest = run.attempts.reduce<AutomationRun["attempts"][number] | undefined>(
          (current, attempt) => !current || current.attempt_no < attempt.attempt_no ? attempt : current,
          undefined,
        );
        return <li key={run.run_id}>
          <p><strong>{auditLabel(run.state)}</strong> · <OperationTime value={run.created_at} /></p>
          {latest?.failure_category && <p>Latest failure: {auditLabel(latest.failure_category.toLowerCase())}</p>}
          <Link to={runsHref(invoiceId, { run: run.run_id })} aria-describedby={`${id}-${run.run_id}`}>Inspect processing run</Link>
          <span className="sr-only" id={`${id}-${run.run_id}`}>{run.run_id}</span>
        </li>;
      })}
    </ul> : <p>No processing runs recorded.</p>}
  </section>;
}

export function InvoiceTimeline({ invoiceId }: { invoiceId: string }) {
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const id = useId();
  const cursor = cursors.at(-1);
  return <section aria-labelledby={id}>
    <h3 id={id}>Invoice history</h3>
    <p>Past processing and review events for this invoice.</p>
    <HistoryPage key={cursor ?? ""} invoiceId={invoiceId} cursor={cursor}
      onNext={(next) => setCursors((current) => [...current, next])}
      onPrevious={cursors.length > 1 ? () => setCursors((current) => current.slice(0, -1)) : undefined} />
  </section>;
}

function HistoryPage({ invoiceId, cursor, onNext, onPrevious }: {
  invoiceId: string; cursor?: string; onNext: (next: string) => void; onPrevious?: () => void;
}) {
  const read = useCallback((signal: AbortSignal) =>
    abortableOperation(InvoicesService.listInvoiceHistory({ invoiceId, cursor }), signal), [invoiceId, cursor]);
  const { value, error, loading, refresh } = useOperationResource(read);
  const next = value?.page.next_cursor;
  return <>
    {loading && <LoadingState label="Loading invoice history" variant="status" />}
    {Boolean(error) && <ErrorState title="Invoice history unavailable" message="The history could not be loaded."
      {...operationDiagnostics(error)} actionLabel="Retry history" onAction={refresh} />}
    {value?.items.length === 0 && !error && <p>No history recorded for this invoice.</p>}
    {value?.items.length ? <ol className="invoice-history-items">
      {value.items.map((event) => <li key={event.event_id}>
        <p><strong>{auditLabel(event.action)}</strong> · {auditLabel(event.result)}</p>
        <p>{event.actor_origin === "operator" ? "Operator" : "System"} · <OperationTime value={event.occurred_at} /></p>
        {event.reason && <p>{event.reason}</p>}
        {event.run_id && <p><Link to={runsHref(invoiceId, { run: event.run_id })}>Inspect historical processing run</Link></p>}
        {event.effect_id && <p><Link to={runsHref(invoiceId, { effect: event.effect_id })}>Inspect historical Sheets effect</Link></p>}
      </li>)}
    </ol> : null}
    {(next || onPrevious) && <nav aria-label="Invoice history pages" className="button-row">
      <button type="button" onClick={onPrevious} disabled={!onPrevious}>Previous history page</button>
      <button type="button" disabled={!next || loading || Boolean(error)} onClick={() => { if (next) onNext(next); }}>Next history page</button>
    </nav>}
  </>;
}
