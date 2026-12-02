import { useEffect, useId, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { ApiFailure } from "../api/client";
import type { ExternalEffect } from "../api/generated";
import { runsHref } from "../api/operations";
import { synchronizeInvoice, synchronizationFence, synchronizationRevision, synchronizationScope } from "../api/synchronization";
import { clearAttempt, fetchInvoice, readAttempt, replayDeletion, saveAttempt } from "../api/deletion";
import { InvoiceDeletion } from "../components/InvoiceDeletion";
import { useSession } from "../auth/SessionProvider";
import { InvoiceDetailPanel } from "../components/InvoiceDetailPanel";
import type { InvoiceDetailPanelState } from "../components/InvoiceDetailPanel";
import { InvoiceTimeline } from "../components/InvoiceTimeline";
import { hasRemoteRisk, operationDiagnostics, operationLabel, useOperationCommand } from "../components/RunTimeline";
import { ErrorState } from "../components/states/ErrorState";
import { SourcePreview } from "../components/SourcePreview";
import "../components/SourcePreview.css";

function canonicalInvoiceId(value: string): string {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)
    ? value.toLowerCase() : value;
}

type LoadedDetail = { invoiceId: string; generation: number; state: InvoiceDetailPanelState; etag?: string };

export function InvoiceDetailPage() {
  const { invoiceId: routeInvoiceId = "" } = useParams();
  const invoiceId = canonicalInvoiceId(routeInvoiceId);
  const { currentAuthenticationGeneration } = useSession();
  return <InvoiceDetailWorkspace key={`${invoiceId}:${currentAuthenticationGeneration()}`} invoiceId={invoiceId} />;
}

function InvoiceDetailWorkspace({ invoiceId }: { invoiceId: string }) {
  const { status, session, currentAuthenticationGeneration, requireAuthentication } = useSession();
  const authentication = useRef({ currentAuthenticationGeneration, requireAuthentication });
  authentication.current = { currentAuthenticationGeneration, requireAuthentication };
  const generation = currentAuthenticationGeneration();
  const sessionIdentity = session?.csrf_token;
  const [loaded, setLoaded] = useState<LoadedDetail | null>(null);
  const [recovery, setRecovery] = useState<{ invoiceId: string; generation: number; message: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [synchronization, setSynchronization] = useState<ExternalEffect | null>(null);
  const [historyVersion, setHistoryVersion] = useState(0);

  function refreshDetail() {
    setRefreshing(true);
    setRefresh((version) => version + 1);
  }

  const sync = useOperationCommand<ExternalEffect>(synchronizationScope(invoiceId), (effect) => {
    setSynchronization(effect);
    setHistoryVersion((version) => version + 1);
    refreshDetail();
  }, refreshDetail, { shareSuccess: true });
  const inFlight = useRef(false);
  const identity = useRef({ invoiceId, generation });
  identity.current = { invoiceId, generation };
  const heading = useRef<HTMLHeadingElement>(null);
  const [view, setView] = useState<"details" | "source">("details");
  const detailsTab = useRef<HTMLButtonElement>(null);
  const sourceTab = useRef<HTMLButtonElement>(null);
  const id = useId();

  useEffect(() => {
    if (status !== "authenticated" || !sessionIdentity || !invoiceId) return;
    let active = true;
    const controller = new AbortController();
    const operator = session!.operator.operator_id;
    if (readAttempt(operator, invoiceId)) {
      setRefreshing(false);
      setLoaded({ invoiceId, generation, state: { status: "deletion-pending" } });
      setRecovery({ invoiceId, generation, message: "A deletion request may have been accepted. Check its status before continuing." });
      return () => { active = false; controller.abort(); };
    }
    setRecovery(null);
    setLoaded((current) => current?.state.status === "ready" ? current : { invoiceId, generation, state: { status: "loading" } });
    fetchInvoice(invoiceId, controller.signal).then(
      ({detail, etag}) => {
        if (!active || authentication.current.currentAuthenticationGeneration() !== generation) return;
        setRefreshing(false);
        setLoaded({ invoiceId, generation, etag, state: canonicalInvoiceId(detail.invoice_id) === invoiceId
          ? { status: "ready", detail }
          : { status: "error", message: "The server returned an unexpected invoice. Try again." } });
      },
      (error: unknown) => {
        if (!active || authentication.current.currentAuthenticationGeneration() !== generation) return;
        setRefreshing(false);
        if (error instanceof ApiFailure && error.status === 401) {
          authentication.current.requireAuthentication(generation);
          return;
        }
        if (error instanceof ApiFailure && error.status === 404) {
          setLoaded({ invoiceId, generation, state: { status: error.code === "INVOICE_DELETED" ? "deleted" : "not-found" } });
          return;
        }
        setLoaded({ invoiceId, generation, state: { status: "error", message: "Invoice details could not be loaded. Try again." } });
      },
    );
    return () => { active = false; controller.abort(); };
  }, [invoiceId, generation, status, sessionIdentity, refresh]);

  const state: InvoiceDetailPanelState = status === "authenticated" && loaded?.invoiceId === invoiceId && loaded.generation === generation
    ? loaded.state : { status: "loading" };
  const lifecycle = state.status === "ready" ? state.detail.state_axes.lifecycle : undefined;
  const showSource = state.status === "ready" && lifecycle !== "deleted" && lifecycle !== "deletion_pending";

  const approvedId = state.status === "ready" && !busy ? synchronizationRevision(state.detail) : null;
  const remoteRisk = state.status === "ready" && hasRemoteRisk(state.detail.state_axes.external_effect_state);

  function startSynchronization() {
    const etag = loaded?.etag;
    if (!approvedId || !etag || refreshing || sync.busy || sync.unknown || inFlight.current) return;
    setSynchronization(null);
    sync.execute(`Synchronize invoice ${invoiceId}`,
      (key, csrfToken) => synchronizeInvoice(invoiceId, approvedId, etag, key, csrfToken));
  }

  const syncActions = <>
    {approvedId && !sync.unknown && <div>
      {remoteRisk && <p>{synchronizationFence}</p>}
      <button type="button" disabled={!loaded?.etag || refreshing || sync.busy} onClick={startSynchronization}>Synchronize</button>
    </div>}
    {Boolean(sync.error) && <ErrorState
      title={sync.unknown ? "Synchronization outcome unknown" : "Synchronization could not be requested"}
      message={sync.unknown
        ? "The current invoice is being checked. Retry the original request to recover its outcome."
        : "Review the current invoice and its eligibility before starting another request."}
      {...operationDiagnostics(sync.error)} />}
    {sync.unknown && <button type="button" disabled={refreshing || sync.busy} onClick={sync.replay}>Retry original request</button>}
    <div role="status">
      {sync.busy && <p>Sending synchronization request…</p>}
      {synchronization && <p>
        {synchronization.state === "intended" ? "Sheets intent queued." : `Sheets effect status: ${operationLabel(synchronization.state)}.`}
        {" "}<Link to={runsHref(invoiceId, { effect: synchronization.effect_id })}>Inspect Sheets effect</Link>
      </p>}
      {synchronization?.state === "intended" && remoteRisk && <p>{synchronizationFence}</p>}
    </div>
  </>;

  const currentRecovery = recovery?.invoiceId === invoiceId && recovery.generation === generation ? recovery : null;
  async function submitDeletion(localOnly?: boolean) {
    if (!session || inFlight.current || sync.busy || sync.unknown || refreshing || (!loaded?.etag && localOnly !== undefined)) return;
    const operator = session.operator.operator_id;
    const retained = readAttempt(operator, invoiceId);
    const attempt = retained ?? (localOnly !== undefined && loaded?.etag
      ? saveAttempt(operator, invoiceId, loaded.etag, localOnly) : null);
    if (!attempt) return;
    const isNew = retained === null;
    inFlight.current = true;
    setBusy(true);
    setLoaded({ invoiceId, generation, state: { status: "deletion-pending" } });
    heading.current?.focus();
    try {
      const result = await replayDeletion(invoiceId, session.csrf_token, attempt);
      if (authentication.current.currentAuthenticationGeneration() !== generation || identity.current.invoiceId !== invoiceId) return;
      if (canonicalInvoiceId(result.invoice_id) !== invoiceId) throw new Error("Unexpected invoice");
      if (result.state === "deleted") {
        clearAttempt(operator, invoiceId);
        setLoaded({ invoiceId, generation, state: { status: "deleted" } });
        setRecovery({ invoiceId, generation, message: result.remote_state_unknown ? "Local deletion completed. Remote state remains unknown." : "Local deletion completed. External copies are not removed." });
      } else {
        setRecovery({ invoiceId, generation, message: result.state === "deletion_failed" ? "Local removal has not finished. The server will retry; check status again." : "Local deletion is pending. Check status again." });
      }
    } catch (error) {
      if (authentication.current.currentAuthenticationGeneration() !== generation || identity.current.invoiceId !== invoiceId) return;
      if (error instanceof ApiFailure && error.status === 401) {
        if (isNew && (error.code === "SESSION_REQUIRED" || error.code === "SESSION_EXPIRED")) {
          clearAttempt(operator, invoiceId);
        }
        authentication.current.requireAuthentication(generation);
        return;
      }
      if (isNew && error instanceof ApiFailure && [400, 403, 404, 409, 412].includes(error.status) && error.code !== "IDEMPOTENCY_CONFLICT") {
        clearAttempt(operator, invoiceId);
        setLoaded({ invoiceId, generation, state: { status: "error", message: error.status === 412 ? "Invoice changed. Reload the page and review the current state before deleting." : `Deletion was not accepted (${error.code ?? error.status}). Reload and review the current state.` } });
        setRecovery(null);
      } else setRecovery({ invoiceId, generation, message: "Deletion acknowledgement is unknown. Check status using the same request before continuing." });
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  function chooseTab(next: "details" | "source", focus = false) {
    setView(next);
    if (focus) (next === "details" ? detailsTab : sourceTab).current?.focus();
  }

  return <section className="invoice-detail-page" aria-labelledby={`${id}-heading`}>
    <h1 ref={heading} tabIndex={-1} id={`${id}-heading`}>Invoice details</h1>
    {currentRecovery ? <div role="status"><p>{currentRecovery.message}</p>{state.status !== "deleted" ? <button type="button" disabled={busy} onClick={() => void submitDeletion()}>Check deletion status</button> : null}</div> : null}
    {!currentRecovery && (lifecycle === "deletion_pending" || state.status === "error")
      ? <button type="button" onClick={refreshDetail} disabled={refreshing}>Refresh invoice status</button> : null}
    {state.status === "ready" && lifecycle !== "deleted" && lifecycle !== "deletion_pending" ? <InvoiceDeletion displayIdentity={state.detail.display_identity} eligibility={state.detail.action_eligibility.delete} busy={busy || refreshing || sync.busy || sync.unknown} onConfirm={localOnly => void submitDeletion(localOnly)} /> : null}
    {showSource ? <div className="invoice-detail-tabs" role="tablist" aria-label="Invoice sections" onKeyDown={event => {
      if (event.key === "ArrowRight" || event.key === "ArrowLeft") { event.preventDefault(); chooseTab(view === "details" ? "source" : "details", true); }
      if (event.key === "Home") { event.preventDefault(); chooseTab("details", true); }
      if (event.key === "End") { event.preventDefault(); chooseTab("source", true); }
    }}>
      <button ref={detailsTab} id={`${id}-details-tab`} type="button" role="tab" aria-selected={view === "details"} aria-controls={`${id}-details`} tabIndex={view === "details" ? 0 : -1} onClick={() => chooseTab("details")}>Details</button>
      <button ref={sourceTab} id={`${id}-source-tab`} type="button" role="tab" aria-selected={view === "source"} aria-controls={`${id}-source`} tabIndex={view === "source" ? 0 : -1} onClick={() => chooseTab("source")}>Source</button>
    </div> : null}
    <div className="invoice-detail-content" data-mobile-view={showSource ? view : "details"}>
      <div className="invoice-detail-structured" id={`${id}-details`} role={showSource ? "tabpanel" : undefined} aria-label={showSource ? "Invoice details" : undefined}><InvoiceDetailPanel state={state} actions={syncActions} history={showSource && <InvoiceTimeline key={historyVersion} invoiceId={invoiceId} />} /></div>
      {showSource ? <div className="invoice-detail-source" id={`${id}-source`} role="tabpanel" aria-label="Original document">
        <SourcePreview key={`${invoiceId}:${generation}`} invoiceId={invoiceId} generation={generation} />
      </div> : null}
    </div>
  </section>;
}
