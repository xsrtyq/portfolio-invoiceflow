import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, InvoicesService } from "../api/generated";
import type { ExternalEffectProjectionState, InvoiceLifecycle, InvoicePage, ProcessingState, ReviewState } from "../api/generated";
import { useSession } from "../auth/SessionProvider";
import { EmptyState, ErrorState, LoadingState, StateAxes } from "../components/states";
import "./InvoicesPage.css";

type Filters = { q: string; lifecycle: string; processingState: string; reviewState: string; externalEffectState: string };
const initial: Filters = { q: "", lifecycle: "", processingState: "", reviewState: "", externalEffectState: "" };
const options = {
  lifecycle: ["active", "rejected", "deletion_pending", "deleted"],
  processingState: ["pending", "claimed", "retry_wait", "succeeded", "failed_permanent", "stale", "cancelled"],
  reviewState: ["not_ready", "review_required", "approved_auto", "approved_manual", "rejected", "duplicate_confirmed"],
  externalEffectState: ["not_required", "required_not_created", "intended", "claimed", "retry_wait", "succeeded", "failed_permanent", "ambiguous", "reconciling", "conflict", "cancelled"],
};
const safe = (value: unknown) => typeof value === "string" && /^[a-zA-Z0-9_-]{1,100}$/.test(value) ? value : undefined;

type InvoiceListOptions = {
  onSelectInvoice?: (invoiceId: string) => void;
  latestUploadId?: string;
};

export function InvoicesPage(options: InvoiceListOptions) {
  const { session, status, currentAuthenticationGeneration } = useSession();
  if (status !== "authenticated" || !session) return null;
  return <InvoiceList key={`${session.operator.operator_id}:${currentAuthenticationGeneration()}`} {...options} />;
}

function InvoiceList({ onSelectInvoice, latestUploadId }: InvoiceListOptions) {
  const { session, status, currentAuthenticationGeneration, requireAuthentication } = useSession();
  const [draft, setDraft] = useState(initial);
  const [filters, setFilters] = useState(initial);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [pageIndex, setPageIndex] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [snapshot, setSnapshot] = useState<{ page: InvoicePage; operatorId: string; generation: number } | null>(null);
  const [failure, setFailure] = useState<{ code?: string; requestId?: string } | null>(null);
  const [loading, setLoading] = useState(false);
  const operatorId = session?.operator.operator_id;
  const result = status === "authenticated" && snapshot && snapshot.operatorId === operatorId && snapshot.generation === currentAuthenticationGeneration() ? snapshot.page : null;

  useEffect(() => {
    if (status !== "authenticated" || !operatorId) return;
    let active = true;
    const generation = currentAuthenticationGeneration();
    setSnapshot(null); setFailure(null); setLoading(true);
    InvoicesService.listInvoices({
      cursor: cursors[pageIndex], q: filters.q || undefined,
      lifecycle: (filters.lifecycle || undefined) as InvoiceLifecycle | undefined,
      processingState: (filters.processingState || undefined) as ProcessingState | undefined,
      reviewState: (filters.reviewState || undefined) as ReviewState | undefined,
      externalEffectState: (filters.externalEffectState || undefined) as ExternalEffectProjectionState | undefined,
    }).then((value) => {
      if (active && generation === currentAuthenticationGeneration()) { setSnapshot({ page: value, operatorId, generation }); setLoading(false); }
    }, (error: unknown) => {
      if (!active || generation !== currentAuthenticationGeneration()) return;
      if (error instanceof ApiError && (error.status === 401 || error.body?.code === "SESSION_REQUIRED" || error.body?.code === "SESSION_EXPIRED")) { requireAuthentication(generation); return; }
      setFailure(error instanceof ApiError ? { code: safe(error.body?.code), requestId: safe(error.body?.request_id) } : {}); setLoading(false);
    });
    return () => { active = false; };
  }, [operatorId, status, filters, cursors, pageIndex, attempt, latestUploadId, currentAuthenticationGeneration, requireAuthentication]);

  function apply(event: FormEvent) { event.preventDefault(); setSnapshot(null); setCursors([undefined]); setPageIndex(0); setFilters({ ...draft, q: draft.q.trim() }); }
  function next() { if (!result?.page.next_cursor) return; setSnapshot(null); setCursors((old) => [...old.slice(0, pageIndex + 1), result.page.next_cursor!]); setPageIndex((old) => old + 1); }
  function retry() { if (failure?.code === "INVALID_CURSOR") { setCursors([undefined]); setPageIndex(0); } setAttempt((n) => n + 1); }
  const fields: { key: keyof typeof options; label: string }[] = [
    { key: "lifecycle", label: "Lifecycle" }, { key: "processingState", label: "Processing state" },
    { key: "reviewState", label: "Review state" }, { key: "externalEffectState", label: "External effect state" },
  ];
  return <section className="invoices-list" aria-labelledby="invoices-title">
    <header><h1 id="invoices-title">Invoices</h1>{onSelectInvoice ? <a href="#upload-page-title">Upload an invoice</a> : null}</header>
    <form className="panel invoices-filters" onSubmit={apply}>
      <label>Search invoices<input type="search" value={draft.q} onChange={(event) => setDraft({ ...draft, q: event.target.value })} /></label>
      {fields.map(({ key, label }) => <label key={key}>{label}<select value={draft[key]} onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}><option value="">All</option>{options[key].map((value) => <option key={value} value={value}>{value.replaceAll("_", " ")}</option>)}</select></label>)}
      <button type="submit">Apply filters</button>
    </form>
    {loading ? <LoadingState label="Loading invoices" /> : null}
    {failure ? <ErrorState title="Invoices unavailable" message={failure.code === "INVALID_CURSOR" ? "This page cursor is no longer valid. Restart from the first page." : "The invoice list could not be loaded."} code={failure.code} requestId={failure.requestId} actionLabel={failure.code === "INVALID_CURSOR" ? "Retry from first page" : "Retry"} onAction={retry} /> : null}
    {result ? <>
      {result.items.length === 0 ? <EmptyState title="No invoices found" message="No invoices match these filters on this page." /> : <div className="invoices-results">{result.items.map((item) => <article className="panel invoice-row" key={item.invoice_id}>
        <h2>{onSelectInvoice ? <button className="invoice-open" type="button" onClick={() => onSelectInvoice(item.invoice_id)}>{item.display_identity}</button> : item.display_identity}</h2>
        <dl className="invoice-identifiers"><div><dt>Invoice ID</dt><dd>{item.invoice_id}</dd></div><div><dt>Vendor</dt><dd>{item.vendor_name ?? "Not provided"}</dd></div><div><dt>Invoice number</dt><dd>{item.invoice_number ?? "Not provided"}</dd></div><div><dt>Current revision</dt><dd>{item.current_revision_id ?? "Not available"}</dd></div><div><dt>Approved revision</dt><dd>{item.approved_revision_id ?? "None"}</dd></div><div><dt>Lifecycle</dt><dd>{item.state_axes.lifecycle.replaceAll("_", " ")}</dd></div></dl>
        <StateAxes axes={item.state_axes} />
      </article>)}</div>}
      <nav className="invoices-pagination" aria-label="Invoice pages"><button type="button" disabled={pageIndex === 0} onClick={() => { setSnapshot(null); setPageIndex((index) => index - 1); }}>Previous page</button><span>Page {pageIndex + 1}</span><button type="button" disabled={!result.page.next_cursor} onClick={next}>Next page</button></nav>
    </> : null}
  </section>;
}
