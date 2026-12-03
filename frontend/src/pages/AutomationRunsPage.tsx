import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { FormEvent, RefObject } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { HealthService, RunsService } from "../api/generated";
import type { Attempt, AutomationRun, AutomationRunItem, AutomationRunPage, ExternalEffect, ReconcileRequest } from "../api/generated";
import { readReviewInvoice } from "../api/review";
import { effectIdPattern, synchronizeInvoice, synchronizationFence, synchronizationRevision, synchronizationScope } from "../api/synchronization";
import { useSession } from "../auth/SessionProvider";
import {
  abortableOperation, hasRemoteRisk, isActiveEffect, isActiveRun, operationDiagnostics, operationLabel,
  OperationTime, RunTimeline, useOperationCommand, useOperationResource,
} from "../components/RunTimeline";
import { EmptyState, ErrorState, LoadingState, StateAxes } from "../components/states";

type RunKind = AutomationRunItem["kind"];
type Selection = { kind: RunKind; itemId: string; invoiceId: string };
type Filter = { kind: RunKind | ""; state: string; invoiceId: string };
type Recovery = { kind: "retry_processing" | "retry_effect" | ReconcileRequest["intent"]; label: string; message: string };
type RunCommandResult = { action: Recovery["kind"] };
const processingStates = ["pending", "claimed", "retry_wait", "succeeded", "failed_permanent", "stale", "cancelled"];
const effectStates = ["intended", "claimed", "retry_wait", "succeeded", "failed_permanent", "ambiguous", "reconciling", "conflict", "cancelled"];
const uuidPattern = /^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$/;
const sheetsConfigFailures = ["AUTHENTICATION", "PERMISSION", "MAPPING"];
const providerFailureGuidance = new Map([
  ["AUTHENTICATION", "Ask the deployment operator to check the extraction provider credentials and access."],
  ["INVALID_SCHEMA", "Ask the deployment operator to check the extraction provider response schema."],
  ["DEMO_SAMPLE_REQUIRED", "This demo only processes the three sample PDFs on the Upload invoice form. Download a sample and upload it unchanged."],
  ["CONTENT_REJECTED", "Open the affected invoice to review the rejected document and determine whether a corrected source is needed."],
  ["UNKNOWN_PROVIDER_OUTCOME", "The extraction outcome is unknown. Ask the deployment operator to investigate before deciding whether to start a new run."],
]);
const recoveryNotices: Record<Recovery["kind"], string> = {
  retry_processing: "Processing retry request accepted.",
  retry_effect: "A retry was requested.",
  ambiguous_reconcile: "Read-only recovery was requested.",
  conflict_recheck: "Read-only recovery was requested.",
};
const listIsActive = (page: AutomationRunPage) => page.items.some((item) =>
  ["intended", "pending", "claimed", "retry_wait", "reconciling"].includes(item.state));
const readHealth = (signal: AbortSignal) => abortableOperation(HealthService.getHealth(), signal);

function RunHealth() {
  const { value, refresh, error } = useOperationResource(readHealth);
  const code = operationDiagnostics(error).code;
  if ((value && value.database !== "ready") || code === "DATABASE_UNAVAILABLE") {
    return <ErrorState title="Database unavailable" message="Current run state could not be confirmed." actionLabel="Refresh system health" onAction={refresh} />;
  }
  if (value && (value.worker !== "ready" || value.dispatcher !== "ready")) {
    return <p className="state-card state-warning" role="status">Processing workers are degraded. Accepted work can remain queued while the service recovers.</p>;
  }
  return null;
}

function RecoveryDialog({ recovery, trigger, fallbackFocus, close, confirm }: {
  recovery: Recovery;
  trigger: RefObject<HTMLButtonElement | null>;
  fallbackFocus: RefObject<HTMLHeadingElement | null>;
  close: () => void;
  confirm: (reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const headingId = useId();
  const descriptionId = useId();
  const input = useRef<HTMLTextAreaElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const previous = trigger.current;
    const node = dialog.current;
    node?.showModal?.();
    input.current?.focus();
    return () => {
      node?.close?.();
      if (previous?.isConnected && !previous.disabled) {
        previous.focus();
        if (document.activeElement === previous) return;
      }
      fallbackFocus.current?.focus();
    };
  }, [fallbackFocus, trigger]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (reason.trim()) confirm(reason.trim());
  }
  return (
    <dialog ref={dialog} aria-modal="true" aria-labelledby={headingId} aria-describedby={descriptionId}
      className="panel m-auto w-[min(32rem,calc(100%-2rem))] backdrop:bg-black/40" role="dialog"
      open={typeof HTMLDialogElement.prototype.showModal !== "function" ? true : undefined}
      onCancel={(event) => { event.preventDefault(); close(); }}>
      <form className="grid gap-3" onSubmit={submit}>
        <h2 id={headingId} className="font-semibold">{recovery.label}</h2>
        <p id={descriptionId}>{recovery.message}</p>
        <label className="grid gap-1">Reason
          <textarea ref={input} required maxLength={1000} value={reason} onChange={(event) => setReason(event.target.value)}
            className="rounded-md border border-slate-400 p-2" />
        </label>
        <div className="button-row">
          <button type="button" onClick={close}>Cancel</button>
          <button type="submit" disabled={!reason.trim()}>Confirm recovery</button>
        </div>
      </form>
    </dialog>
  );
}

function recoveryForEffect(effect: ExternalEffect): Recovery | null {
  if (effect.state === "ambiguous" && effect.reconcile_eligible.allowed) {
    return { kind: "ambiguous_reconcile", label: "Reconcile read-only", message: "Review the unknown Sheets outcome with a read-only lookup. Recovery can confirm a match, find a conflict, or leave the outcome unknown." };
  }
  if (effect.state === "conflict" && effect.conflict_recheck_eligible.allowed) {
    return { kind: "conflict_recheck", label: "Recheck / Resolve Conflict", message: "Confirm that you corrected the remote row. This schedules exactly one read-only lookup. No Sheet write will occur." };
  }
  if (effect.retry_eligible.allowed && (effect.state === "retry_wait" || effect.state === "failed_permanent")) {
    return { kind: "retry_effect", label: "Retry Sheets effect", message: "Schedule another Sheets attempt for this definite retryable failure." };
  }
  return null;
}

function processingProgress(run: AutomationRun | null, attempt?: Attempt): string {
  if (run?.state === "pending") return "Processing is queued.";
  if (run?.state === "retry_wait" && attempt?.state === "retry_wait" && attempt.retry_disposition === "retry_after") {
    return run.retry_eligible.allowed
      ? "Automatic retry is scheduled. You can request the next processing attempt now."
      : "Automatic retry is scheduled. The next processing attempt is waiting to start.";
  }
  if (run?.state === "claimed" && attempt?.state === "claimed" && attempt.attempt_no > 1) {
    return `Retrying processing. Attempt ${attempt.attempt_no} is in progress.`;
  }
  return "";
}

function RunDetails({ selection, invoiceId, onEffect }: {
  selection: Selection | null; invoiceId: string; onEffect: (effect: ExternalEffect) => void;
}) {
  const [recovery, setRecovery] = useState<Recovery | null>(null);
  const [notice, setNotice] = useState("");
  const operationHeading = useRef<HTMLHeadingElement>(null);
  const recoveryTrigger = useRef<HTMLButtonElement>(null);
  const readInvoice = useCallback((signal: AbortSignal) => readReviewInvoice(invoiceId, signal), [invoiceId]);
  const readSelection = useCallback(async (signal: AbortSignal) => {
    if (!selection) return null;
    if (selection.kind === "processing") {
      const run = await abortableOperation(RunsService.getAutomationRun({ runId: selection.itemId }), signal);
      if (run.run_id !== selection.itemId || run.invoice_id !== invoiceId) throw new Error("Run identity did not match.");
      return { kind: selection.kind, run } as const;
    }
    const effect = await abortableOperation(RunsService.getExternalEffect({ invoiceId, effectId: selection.itemId }), signal);
    if (effect.effect_id !== selection.itemId || effect.invoice_id !== invoiceId) throw new Error("Effect identity did not match.");
    return { kind: selection.kind, effect } as const;
  }, [invoiceId, selection]);
  const invoice = useOperationResource(readInvoice);
  const selected = useOperationResource(readSelection, activeDetail);
  const snapshot = invoice.value;
  const run = selected.value?.kind === "processing" ? selected.value.run : null;
  const effect = selected.value?.kind === "external_effect" ? selected.value.effect : null;
  const approvedId = synchronizationRevision(snapshot?.detail);
  const command = useOperationCommand<RunCommandResult>(`runs:${invoiceId}`, (result) => {
    setNotice(recoveryNotices[result.action]);
    refresh();
  }, refresh);
  const sync = useOperationCommand<ExternalEffect>(synchronizationScope(invoiceId), (effect) => {
    refresh();
    onEffect(effect);
  }, refresh, { shareSuccess: true });
  const detailBusy = command.busy || sync.busy || invoice.loading || selected.loading;
  const blocked = detailBusy || command.unknown || sync.unknown || Boolean(invoice.error || selected.error);
  const latestAttempt = run?.attempts.reduce<Attempt | undefined>(
    (latest, attempt) => !latest || attempt.attempt_no > latest.attempt_no ? attempt : latest, undefined,
  );
  const progress = processingProgress(run, latestAttempt);
  const availableRecovery: Recovery | null = effect ? recoveryForEffect(effect) : run?.retry_eligible.allowed && run.state !== "stale" && run.state !== "cancelled"
    ? { kind: "retry_processing", label: "Retry processing", message: "Request the next scheduled processing attempt." } : null;

  function refresh() { invoice.refresh(); selected.refresh(); }
  function startRecovery(action: Recovery, reason: string) {
    if (blocked || !snapshot || recovery?.kind !== action.kind || availableRecovery?.kind !== action.kind) return;
    setRecovery(null);
    setNotice("");
    command.execute(`${action.label} · ${selection?.itemId ?? invoiceId}`, async (key, csrfToken) => {
      const headers = { invoiceId, ifMatch: snapshot.etag, xCsrfToken: csrfToken, xIdempotencyKey: key };
      if (action.kind === "retry_processing" && run) {
        const result = await RunsService.retryProcessing({ ...headers, runId: run.run_id, requestBody: { reason } });
        if (result?.run_id !== run.run_id || result.invoice_id !== invoiceId) throw new Error("No matching processing receipt.");
      } else if (effect && action.kind !== "retry_processing") {
        const result = action.kind === "retry_effect"
          ? await RunsService.retryExternalEffect({ ...headers, effectId: effect.effect_id, requestBody: { reason } })
          : await RunsService.reconcileExternalEffect({ ...headers, effectId: effect.effect_id, requestBody: { reason, intent: action.kind } });
        if (result?.effect_id !== effect.effect_id || result.invoice_id !== invoiceId) throw new Error("No matching recovery receipt.");
      }
      return { action: action.kind };
    });
  }
  function startSynchronization() {
    if (blocked || !approvedId || !snapshot) return;
    setNotice("");
    sync.execute(`Synchronize invoice ${invoiceId}`,
      (key, csrfToken) => synchronizeInvoice(invoiceId, approvedId, snapshot.etag, key, csrfToken));
  }

  const obsolete = effect?.retry_eligible.reason_code === "same_row_remote_risk";
  const requiresSheetsIntegration = effect?.last_failure_category && sheetsConfigFailures.includes(effect.last_failure_category);
  const providerCorrection = run?.state === "failed_permanent" && latestAttempt?.failure_category
    ? providerFailureGuidance.get(latestAttempt.failure_category) : undefined;
  const retryBudgetExhausted = run?.state === "failed_permanent" && run.retry_eligible.reason_code === "RETRY_BUDGET_EXHAUSTED";
  const selectedState = run ?? effect;
  return (
    <section className="panel min-w-0 space-y-4 wrap-anywhere" aria-label="Selected operation">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h2 ref={operationHeading} tabIndex={-1}
          className="text-lg font-semibold focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-[#1f4d8f]">
          Selected operation
        </h2>
        <button type="button" onClick={refresh} disabled={detailBusy}>Refresh detail</button>
      </header>
      <p><Link className="underline" to={`/invoices/${encodeURIComponent(invoiceId)}`}>Open affected invoice</Link></p>
      {invoice.loading && !snapshot && <LoadingState label="Loading current invoice context" />}
      {Boolean(invoice.error) && <ErrorState title="Invoice context unavailable" message="Run history may still be available. Recovery requires the current invoice." {...operationDiagnostics(invoice.error)} />}
      {snapshot && <StateAxes axes={snapshot.detail.state_axes} synchronizeEligible={Boolean(approvedId)} />}
      {approvedId && !sync.unknown && (
        <div>
          {snapshot && hasRemoteRisk(snapshot.detail.state_axes.external_effect_state) &&
            <p>{synchronizationFence}</p>}
          <button type="button" disabled={blocked} onClick={startSynchronization}>Synchronize</button>
        </div>
      )}
      {selected.loading && selection && !selected.value && <LoadingState label="Loading attempt detail" />}
      {Boolean(selected.error) && <ErrorState title="Attempt detail unavailable" message="The list and invoice context can still be inspected. Refresh to load the attempt." {...operationDiagnostics(selected.error)} />}
      {selected.value && <RunTimeline resource={selected.value} />}
      <p className={progress ? undefined : "sr-only"} aria-live="polite">
        {progress || (selectedState ? `Selected ${run ? "processing run" : "Sheets effect"}: ${operationLabel(selectedState.state)}.` : "")}
      </p>
      {obsolete && <p className="state-card state-warning">Retry is blocked while another effect for this Sheets row has unresolved remote risk.</p>}
      {requiresSheetsIntegration && <p><Link className="underline" to="/integrations">Review Sheets integration settings</Link></p>}
      {(providerCorrection || retryBudgetExhausted) && <div className="state-card state-warning space-y-2">
        {providerCorrection && <p>{providerCorrection}</p>}
        {retryBudgetExhausted && <p>The processing retry budget is exhausted. Open the affected invoice to review available actions.</p>}
      </div>}
      {availableRecovery && !invoice.error && !selected.error && snapshot &&
        <button ref={recoveryTrigger} type="button" disabled={blocked}
          onClick={() => { command.clearError(); setRecovery(availableRecovery); }}>{availableRecovery.label}</button>}
      {recovery && <RecoveryDialog recovery={recovery} trigger={recoveryTrigger} fallbackFocus={operationHeading}
        close={() => setRecovery(null)} confirm={(reason) => startRecovery(recovery, reason)} />}
      {[command, sync].map((action, index) => action.error ? <div key={index}>
        <ErrorState title={action.unknown ? "Operation outcome unknown" : "Operation could not be requested"}
          message={action.unknown
            ? `Pending request: ${action.pendingLabel}. Review the current state before explicitly retrying it.`
            : "Review the refreshed state and eligibility before choosing a new action."} {...operationDiagnostics(action.error)} />
        {action.unknown && <button type="button" disabled={detailBusy || Boolean(invoice.error || selected.error)} onClick={action.replay}>Retry original request</button>}
      </div> : null)}
      <p role="status">{command.busy || sync.busy ? "Sending operation request…" : notice}</p>
    </section>
  );
}

function activeDetail(detail: Parameters<typeof RunTimeline>[0]["resource"] | null) {
  return detail?.kind === "processing" ? isActiveRun(detail.run) : detail?.kind === "external_effect" && isActiveEffect(detail.effect);
}

function RunsList({ filter, cursor, onSelect, onNext, onPrevious }: {
  filter: Filter; cursor?: string; onSelect: (item: AutomationRunItem) => void;
  onNext: (cursor: string) => void; onPrevious?: () => void;
}) {
  const read = useCallback((signal: AbortSignal) => abortableOperation(RunsService.listAutomationRuns({
    cursor, kind: filter.kind || undefined, state: filter.state || undefined, invoiceId: filter.invoiceId || undefined,
  }), signal), [cursor, filter]);
  const result = useOperationResource(read, listIsActive);
  const next = result.value?.page.next_cursor;
  return (
    <section className="panel min-w-0 wrap-anywhere" aria-label="Run history">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-lg font-semibold">Run history</h2>
        <button type="button" disabled={result.loading} onClick={result.refresh}>Refresh runs</button>
      </div>
      {result.loading && !result.value && <LoadingState label="Loading automation runs" />}
      {Boolean(result.error) && <ErrorState title="Run history unavailable" message="The current list could not be confirmed." {...operationDiagnostics(result.error)} />}
      {result.value?.items.length === 0 && !result.error && (
        filter.kind || filter.state || filter.invoiceId
          ? <EmptyState title="No matching runs" message="Change the filters to see other attempts." />
          : <EmptyState title="No automation runs yet" message="Processing and Sheets operations will appear as they are recorded." />
      )}
      <ol className="space-y-3">
        {result.value?.items.map((item) => (
          <li className="state-card" key={`${item.kind}:${item.item_id}`}>
            <h3 className="font-semibold">{item.kind === "processing" ? "Processing run" : "Sheets effect"}</h3>
            <dl className="safe-diagnostics">
              <div><dt>Invoice ID</dt><dd>{item.invoice_id}</dd></div>
              <div><dt>Object ID</dt><dd>{item.item_id}</dd></div>
              <div><dt>Occurred</dt><dd><OperationTime value={item.occurred_at} /></dd></div>
              <div><dt>State</dt><dd>{operationLabel(item.state)}</dd></div>
              {item.phase && <div><dt>Phase</dt><dd>{operationLabel(item.phase)}</dd></div>}
              {item.attempt_no !== undefined && <div><dt>Attempt</dt><dd>{item.attempt_no}</dd></div>}
              {!["stale", "obsolete", "cancelled"].includes(item.state) && item.failure_category && <div><dt>Failure</dt><dd>{item.failure_category}</dd></div>}
              <div><dt>Disposition</dt><dd>{operationLabel(item.retry_disposition)}</dd></div>
            </dl>
            <button type="button" aria-describedby={`operation-${item.item_id}`} className="mt-3" onClick={() => onSelect(item)}>
              {item.kind === "processing" ? "Inspect processing run" : "Inspect Sheets effect"}
            </button>
            <span className="sr-only" id={`operation-${item.item_id}`}>{item.item_id}</span>
          </li>
        ))}
      </ol>
      {(next || onPrevious) && <nav aria-label="Run history pages" className="flex gap-2">
        <button type="button" disabled={!onPrevious} onClick={onPrevious}>Previous page</button>
        <button type="button" disabled={!next} onClick={() => { if (next) onNext(next); }}>Next page</button>
      </nav>}
    </section>
  );
}

const inputStyle = "rounded-md border border-slate-400 bg-white p-2";
function RunsWorkspace() {
  const [params] = useSearchParams();
  const queryInvoice = params.get("invoice") ?? "";
  const queryRun = params.get("run");
  const queryEffect = params.get("effect");
  const initialInvoice = uuidPattern.test(queryInvoice) ? queryInvoice.toLowerCase() : "";
  const queryKind = params.get("kind");
  const initialKind = queryKind === "processing" || queryKind === "external_effect" ? queryKind : "";
  const [invoiceInput, setInvoiceInput] = useState(initialInvoice);
  const [filter, setFilter] = useState<Filter>({ kind: initialKind, state: "", invoiceId: initialInvoice });
  const [selection, setSelection] = useState<Selection | null>(() => {
    if (!initialInvoice) return null;
    if (queryRun && uuidPattern.test(queryRun)) return { kind: "processing", itemId: queryRun.toLowerCase(), invoiceId: initialInvoice };
    if (queryEffect && effectIdPattern.test(queryEffect)) return { kind: "external_effect", itemId: queryEffect, invoiceId: initialInvoice };
    return null;
  });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [listRefresh, setListRefresh] = useState(0);
  const invoiceId = selection?.invoiceId || filter.invoiceId;
  const cursor = cursors.at(-1);
  const states = filter.kind === "processing" ? processingStates : filter.kind === "external_effect" ? effectStates
    : [...new Set([...processingStates, ...effectStates])];

  function changeFilter(next: Filter) {
    setFilter(next);
    setSelection(null);
    setCursors([undefined]);
  }
  return (
    <section className="space-y-4" aria-labelledby="automation-runs-heading">
      <h1 id="automation-runs-heading" className="text-2xl font-bold">Automation Runs</h1>
      <RunHealth />
      <form className="panel flex flex-wrap items-end gap-3" onSubmit={(event) => {
        event.preventDefault();
        changeFilter({ ...filter, invoiceId: invoiceInput.trim().toLowerCase() });
      }}>
        <label className="grid gap-1">Kind
          <select className={inputStyle} value={filter.kind} onChange={(event) =>
            changeFilter({ ...filter, kind: event.target.value as Filter["kind"], state: "" })}>
            <option value="">All kinds</option><option value="processing">Processing</option><option value="external_effect">Sheets effects</option>
          </select>
        </label>
        <label className="grid gap-1">State
          <select className={inputStyle} value={filter.state} onChange={(event) => changeFilter({ ...filter, state: event.target.value })}>
            <option value="">All states</option>{states.map((state) => <option key={state} value={state}>{operationLabel(state)}</option>)}
          </select>
        </label>
        <label className="grid min-w-0 gap-1">Invoice ID
          <input className={inputStyle} pattern={uuidPattern.source} title="Enter an invoice UUID" value={invoiceInput}
            onChange={(event) => setInvoiceInput(event.target.value)} />
        </label>
        <button type="submit">Filter by invoice</button>
      </form>
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <RunsList key={`${JSON.stringify(filter)}:${cursor ?? ""}:${listRefresh}`} filter={filter} cursor={cursor}
          onSelect={(item) => setSelection({ kind: item.kind, itemId: item.item_id, invoiceId: item.invoice_id })}
          onNext={(next) => setCursors([...cursors, next])}
          onPrevious={cursors.length > 1 ? () => setCursors(cursors.slice(0, -1)) : undefined} />
        {invoiceId && <RunDetails key={`${invoiceId}:${selection?.kind ?? ""}:${selection?.itemId ?? ""}`} invoiceId={invoiceId} selection={selection}
          onEffect={(effect) => {
            setSelection({ kind: "external_effect", invoiceId, itemId: effect.effect_id });
            setListRefresh((current) => current + 1);
          }} />}
      </div>
    </section>
  );
}

export function AutomationRunsPage() {
  const [params] = useSearchParams();
  const { session, status, currentAuthenticationGeneration } = useSession();
  if (status !== "authenticated" || !session) return null;
  return <RunsWorkspace key={`${session.operator.operator_id}:${currentAuthenticationGeneration()}:${params.toString()}`} />;
}
