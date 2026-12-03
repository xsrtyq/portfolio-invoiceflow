import { createContext, useCallback, useContext, useEffect, useId, useRef, useState } from "react";
import type { PropsWithChildren } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiFailure } from "../api/client";
import { createReviewAttempt, isReviewConflict, readReviewInvoice, reviewError } from "../api/review";
import type { ReviewAttempt, ReviewCommand, ReviewSnapshot } from "../api/review";
import type { FieldError, InvoiceFields } from "../api/generated";
import { useSession } from "../auth/SessionProvider";
import { FindingList, ReviewEvidence } from "../components/FindingList";
import { InvoiceFieldForm, invoiceFieldKeys, invoiceFieldNames, toInvoiceDraft } from "../components/InvoiceFieldForm";
import type { InvoiceDraft, InvoiceField } from "../components/InvoiceFieldForm";
import { ReviewActions } from "../components/ReviewActions";
import { SourcePreview } from "../components/SourcePreview";
import { ErrorState, LoadingState, StateAxes } from "../components/states";
import "./ReviewWorkspacePage.css";

type SavedEdits = { baseETag: string; values: Partial<InvoiceDraft> };
type Recovery = { edits?: SavedEdits; attempt?: ReviewAttempt };
type ReviewMemory = Map<string, Recovery>;
const RecoveryContext = createContext<ReviewMemory | null>(null);
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const activeProcessing = new Set(["pending", "claimed", "retry_wait"]);

export function ReviewRecoveryProvider({ children }: PropsWithChildren) {
  const memory = useRef<ReviewMemory>(new Map());
  const previousOperator = useRef<string | undefined>(undefined);
  const operator = useSession().session?.operator.operator_id;
  useEffect(() => {
    if (!operator) return;
    if (previousOperator.current && previousOperator.current !== operator) {
      for (const key of memory.current.keys()) if (!key.startsWith(operator + ":")) memory.current.delete(key);
    }
    previousOperator.current = operator;
  }, [operator]);
  return <RecoveryContext.Provider value={memory.current}>{children}</RecoveryContext.Provider>;
}

export function ReviewWorkspacePage() {
  const { invoiceId = "" } = useParams();
  const canonicalId = invoiceId.toLowerCase();
  const { status, session, currentAuthenticationGeneration } = useSession();
  const memory = useContext(RecoveryContext);
  const generation = currentAuthenticationGeneration();
  if (!UUID.test(canonicalId)) return <ErrorState title="Invoice unavailable" message="The invoice could not be found." />;
  if (status !== "authenticated" || !session || !memory) return <LoadingState label="Loading review workspace" />;
  const ownerKey = session.operator.operator_id + ":" + canonicalId;
  return <Workspace key={ownerKey + ":" + generation} invoiceId={canonicalId} ownerKey={ownerKey}
    generation={generation} csrfToken={session.csrf_token} memory={memory} />;
}

function Workspace({ invoiceId, ownerKey, generation, csrfToken, memory }: {
  invoiceId: string;
  ownerKey: string;
  generation: number;
  csrfToken: string;
  memory: ReviewMemory;
}) {
  const { currentAuthenticationGeneration, requireAuthentication } = useSession();
  const [snapshot, setSnapshot] = useState<ReviewSnapshot | null>(null);
  const [recovery, setRecovery] = useState<Recovery>(() => memory.get(ownerKey) ?? {});
  const [reading, setReading] = useState(true);
  const [readFailure, setReadFailure] = useState<unknown>(null);
  const [mutationFailure, setMutationFailure] = useState<unknown>(null);
  const [fieldErrors, setFieldErrors] = useState<FieldError[]>([]);
  const [saving, setSaving] = useState(false);
  const [conflict, setConflict] = useState<"edit" | "decision" | null>(null);
  const [selectedEdits, setSelectedEdits] = useState<InvoiceField[]>([]);
  const [reconciled, setReconciled] = useState(false);
  const [notice, setNotice] = useState("");
  const [view, setView] = useState<"fields" | "source">("fields");
  const fieldsTab = useRef<HTMLButtonElement>(null);
  const sourceTab = useRef<HTMLButtonElement>(null);
  const conflictTitle = useRef<HTMLHeadingElement>(null);
  const alive = useRef(false);
  const reader = useRef<AbortController | null>(null);
  const writer = useRef(false);
  const id = useId();

  const isCurrent = useCallback(() => alive.current && currentAuthenticationGeneration() === generation, [currentAuthenticationGeneration, generation]);
  const remember = useCallback((next: Recovery) => {
    if (next.edits || next.attempt) memory.set(ownerKey, next);
    else memory.delete(ownerKey);
    if (isCurrent()) setRecovery(next);
  }, [memory, ownerKey, isCurrent]);

  const reload = useCallback(async (mode: "initial" | "manual" | "poll" = "manual") => {
    reader.current?.abort();
    const controller = new AbortController();
    reader.current = controller;
    if (mode !== "poll") {
      setReading(true);
      setReadFailure(null);
      setReconciled(false);
    }
    try {
      const fresh = await readReviewInvoice(invoiceId, controller.signal);
      if (controller.signal.aborted || !isCurrent()) return;
      setSnapshot(fresh);
      const stored = memory.get(ownerKey);
      if (["deleted", "deletion_pending"].includes(fresh.detail.state_axes.lifecycle)) {
        remember({});
      } else if (stored?.edits && !stored.attempt && stored.edits.baseETag !== fresh.etag) {
        setConflict("edit");
      }
      if (mode === "manual" && stored?.attempt) setReconciled(true);
    } catch (error) {
      if (controller.signal.aborted || !isCurrent()) return;
      if (error instanceof ApiFailure && error.status === 401) requireAuthentication(generation);
      else {
        if (error instanceof ApiFailure && error.status === 404) {
          remember({});
          setSnapshot(null);
        }
        if (mode !== "poll") setReadFailure(error);
      }
    } finally {
      if (!controller.signal.aborted && isCurrent() && mode !== "poll") setReading(false);
    }
  }, [invoiceId, isCurrent, memory, ownerKey, remember, requireAuthentication, generation]);

  useEffect(() => {
    alive.current = true;
    void reload("initial");
    return () => { alive.current = false; reader.current?.abort(); };
  }, [reload]);

  const detail = snapshot?.detail;
  const processing = detail?.state_axes.processing_state;
  const canPoll = !!processing && activeProcessing.has(processing) && !recovery.attempt && !recovery.edits && !conflict && !reading;
  useEffect(() => {
    if (!canPoll) return;
    let timer: ReturnType<typeof setTimeout>;
    let active = true;
    let remaining = 8;
    let delay = 1500;
    function schedule() {
      if (!active || remaining <= 0 || document.hidden) return;
      timer = setTimeout(async () => {
        if (!document.hidden && isCurrent() && !writer.current) {
          remaining -= 1;
          await reload("poll");
          delay = Math.min(delay * 2, 10000);
        }
        if (isCurrent()) schedule();
      }, delay);
    }
    function visibility() { clearTimeout(timer); schedule(); }
    schedule();
    document.addEventListener("visibilitychange", visibility);
    return () => { active = false; clearTimeout(timer); document.removeEventListener("visibilitychange", visibility); };
  }, [canPoll, isCurrent, reload]);

  useEffect(() => {
    if (conflict && !reading && !readFailure) conflictTitle.current?.focus();
  }, [conflict, reading, readFailure]);

  async function execute(attempt: ReviewAttempt, replay = false) {
    if (writer.current || !isCurrent()) return;
    writer.current = true;
    reader.current?.abort();
    setSaving(true);
    setMutationFailure(null);
    setFieldErrors([]);
    setNotice("");
    setReconciled(false);
    remember({ ...memory.get(ownerKey), attempt });
    try {
      const result = await attempt.execute(csrfToken);
      if (memory.get(ownerKey)?.attempt === attempt) remember({});
      if (!isCurrent()) return;
      setConflict(null);
      if (result.kind === "invoice") {
        setSnapshot(result.snapshot);
        setNotice("Server confirmed the review request.");
      } else {
        setNotice("Processing request accepted. Run " + result.run.run_id + ".");
        await reload();
      }
    } catch (error) {
      const failure = error instanceof ApiFailure ? error : null;
      const unauthenticated = failure?.status === 401 || failure?.code === "CSRF_INVALID";
      const knownRejection = Boolean(failure && ((failure.envelope && failure.status < 500) || unauthenticated || failure.status === 404 || failure.status === 412));
      if (knownRejection && !(unauthenticated && replay) && memory.get(ownerKey)?.attempt === attempt) {
        remember({ edits: memory.get(ownerKey)?.edits });
      }
      if (!isCurrent()) return;
      if (unauthenticated) {
        requireAuthentication(generation);
        return;
      }
      if (isReviewConflict(error)) {
        setConflict(attempt.kind === "edit" ? "edit" : "decision");
        setSelectedEdits([]);
        await reload();
      } else if (knownRejection) {
        setMutationFailure(error);
        setFieldErrors(attempt.kind === "edit" ? failure?.envelope?.field_errors ?? [] : []);
        if (failure?.status === 404) await reload();
      }
    } finally {
      writer.current = false;
      if (isCurrent()) setSaving(false);
    }
  }

  const base = toInvoiceDraft(detail?.current_revision?.fields);
  const edits = recovery.edits;
  const oldEdits = edits && (conflict === "edit" || edits.baseETag !== snapshot?.etag);
  const draft = { ...base, ...(oldEdits ? undefined : edits?.values) };
  const editKeys = invoiceFieldKeys.filter(field => edits?.values[field] !== undefined && edits.values[field] !== base[field]);
  const dirty = Boolean(!oldEdits && editKeys.length);
  const blocked = reading || saving || !!recovery.attempt || Boolean(conflict) || Boolean(readFailure);
  const canEdit = !!detail?.current_revision && detail.action_eligibility.edit.allowed;
  const unavailable = detail && ["deleted", "deletion_pending"].includes(detail.state_axes.lifecycle);

  function change(next: InvoiceDraft) {
    if (!snapshot || blocked) return;
    const differences: Partial<InvoiceDraft> = {};
    for (const field of invoiceFieldKeys) if (next[field] !== base[field]) differences[field] = next[field];
    remember({ edits: Object.keys(differences).length ? { baseETag: snapshot.etag, values: differences } : undefined });
    setFieldErrors([]);
    setMutationFailure(null);
  }

  function applyEdits() {
    if (!snapshot || !edits || !canEdit || reading || readFailure) return;
    const values: Partial<InvoiceDraft> = {};
    for (const field of selectedEdits) if (edits.values[field] !== base[field]) values[field] = edits.values[field];
    remember({ edits: Object.keys(values).length ? { baseETag: snapshot.etag, values } : undefined });
    setConflict(null);
    setSelectedEdits([]);
    setNotice("Selected edits are in the form. Review and save them as a new revision.");
  }

  function start(command: ReviewCommand) {
    if (!snapshot || blocked || writer.current || memory.get(ownerKey)?.attempt || !snapshot.detail.action_eligibility[command.kind].allowed) return;
    void execute(createReviewAttempt(invoiceId, snapshot.etag, command));
  }
  function save(fields: InvoiceFields) {
    if (detail?.current_revision) start({ kind: "edit", body: { base_revision_id: detail.current_revision.revision_id, fields } });
  }

  function selectView(next: "fields" | "source", focus = false) {
    setView(next);
    if (focus) (next === "fields" ? fieldsTab : sourceTab).current?.focus();
  }
  const failure = readFailure instanceof ApiFailure ? readFailure : null;
  const approved = Boolean(detail?.current_revision_id && detail.approved_revision_id === detail.current_revision_id
    && (detail.state_axes.review_state === "approved_manual" || detail.state_axes.review_state === "approved_auto"));
  const unresolved = detail?.findings.filter((finding) => finding.blocking && finding.disposition === "unresolved").length ?? 0;

  return <section className="review-workspace" aria-labelledby={id + "-heading"}>
    <header className="review-heading">
      <Link to="/review">Back to Review Queue</Link>
      <h1 id={id + "-heading"}>Review invoice</h1>
    </header>
    {reading ? <LoadingState label="Loading current invoice" variant={detail ? "status" : "skeleton"} /> : null}
    {readFailure ? <ErrorState title={failure?.status === 404 ? "Invoice unavailable" : "Review workspace unavailable"}
      message={failure?.status === 404 ? "The invoice is absent or no longer available for review." : "The server did not return the current invoice and version."}
      {...reviewError(readFailure)} actionLabel={failure?.status === 404 ? undefined : "Retry loading invoice"} onAction={() => void reload()} /> : null}
    {unavailable ? <section className="state-card" role="status"><h2>{detail.state_axes.lifecycle === "deleted" ? "Invoice deleted" : "Deletion pending"}</h2></section> : null}
    {detail && !unavailable ? <>
      <section className="panel review-context" aria-label="Invoice status">
        <div className="review-context-header">
          <div>
            <h2>{detail.display_identity}</h2>
            {detail.completed ? <p className="review-completed">Completed</p> : null}
          </div>
          {!conflict && !recovery.attempt ? <button type="button" disabled={reading || saving} onClick={() => void reload()}>Refresh review</button> : null}
        </div>
        <StateAxes axes={detail.state_axes} synchronizeEligible={detail.action_eligibility.synchronize.allowed} />
        <details className="review-revision">
          <summary>Revision details</summary>
          <p>Current revision: <code>{detail.current_revision_id ?? "None"}</code></p>
        </details>
      </section>
      {notice ? <p className="state-card" role="status">{notice}</p> : null}
      {saving ? <LoadingState label="Sending review request" variant="status" /> : null}
      {mutationFailure ? <ErrorState title="Review request rejected" message="The server did not accept this request. Review the current fields and findings." {...reviewError(mutationFailure)} /> : null}
      {recovery.attempt && !saving ? <section className="state-card state-warning" aria-label="Unconfirmed review request">
        <h2>Review request outcome has not been confirmed</h2>
        <p>Reload and inspect the current invoice. If you need to recover the original response, retry the same request.</p>
        <div className="button-row">
          <button type="button" disabled={reading} onClick={() => void reload()}>Reload current</button>
          <button type="button" disabled={!reconciled || reading || !!readFailure} onClick={() => void execute(recovery.attempt!, true)}>Retry same request</button>
        </div>
      </section> : null}
      {conflict ? <section className="state-card state-warning review-conflict" aria-labelledby={id + "-conflict"}>
        <h2 ref={conflictTitle} tabIndex={-1} id={id + "-conflict"}>The invoice changed</h2>
        <p>{conflict === "edit" ? "Your draft is in memory. Compare it with the current invoice and choose which fields to reapply." : "Review the current findings before making a new decision."}</p>
        {conflict === "edit" && edits && !reading && !readFailure ? <ul className="review-compare">
          {editKeys.map(field => <li key={field}>
            <label><input type="checkbox" checked={selectedEdits.includes(field)}
              onChange={event => setSelectedEdits(keys => event.target.checked ? [...keys, field] : keys.filter(key => key !== field))} />
              Reapply {invoiceFieldNames[field]}
            </label>
            <dl><div><dt>Current value</dt><dd>{base[field] || "Missing"}</dd></div><div><dt>Your edit</dt><dd>{edits.values[field] || "Missing"}</dd></div></dl>
          </li>)}
          {!editKeys.length ? <li>Your edited values already match the current invoice.</li> : null}
        </ul> : null}
        <div className="button-row">
          <button type="button" disabled={reading} onClick={() => { setSelectedEdits([]); void reload(); }}>Reload current</button>
          {conflict === "edit" ? <>
            <button type="button" disabled={reading || !!readFailure || !canEdit || !selectedEdits.length} onClick={applyEdits}>Reapply my edits</button>
            <button type="button" disabled={reading || !!readFailure} onClick={() => { remember({}); setSelectedEdits([]); setConflict(null); }}>Discard draft</button>
          </> : <button type="button" disabled={reading || !!readFailure} onClick={() => setConflict(null)}>I reviewed the current findings</button>}
        </div>
      </section> : null}
      <div className="review-tabs" role="tablist" aria-label="Review workspace sections" onKeyDown={event => {
        if (event.key === "ArrowRight" || event.key === "ArrowLeft") { event.preventDefault(); selectView(view === "fields" ? "source" : "fields", true); }
        if (event.key === "Home") { event.preventDefault(); selectView("fields", true); }
        if (event.key === "End") { event.preventDefault(); selectView("source", true); }
      }}>
        <button ref={fieldsTab} type="button" id={id + "-fields-tab"} role="tab" aria-selected={view === "fields"} aria-controls={id + "-fields"} tabIndex={view === "fields" ? 0 : -1} onClick={() => selectView("fields")}>Fields and findings</button>
        <button ref={sourceTab} type="button" id={id + "-source-tab"} role="tab" aria-selected={view === "source"} aria-controls={id + "-source"} tabIndex={view === "source" ? 0 : -1} onClick={() => selectView("source")}>Source and evidence</button>
      </div>
      <div className="review-split" data-view={view}>
        <div className="review-source" id={id + "-source"} role="tabpanel" aria-label="Source and evidence">
          <SourcePreview invoiceId={invoiceId} generation={generation} scrollablePdf />
          <ReviewEvidence evidence={detail.evidence} />
        </div>
        <div className="review-fields-panel" id={id + "-fields"} role="tabpanel" aria-label="Fields and findings">
          {approved && <section className="panel review-approval-result" aria-label="Approval result">
            <div>
              <h2>Approval recorded</h2>
              {canEdit && <p>To correct this invoice, edit the fields below and save a new revision.</p>}
            </div>
            <Link to={"/invoices/" + invoiceId}>View invoice history</Link>
          </section>}
          <div className="panel">
            {!approved && !detail.action_eligibility.approve.allowed && unresolved > 0 && <p className="state-card state-warning">
              <strong>Approval is blocked.</strong> {unresolved === 1 ? "Address the finding below before approving." : "Address the findings below before approving."}
            </p>}
            <FindingList findings={detail.findings} evidence={detail.evidence} foldAdvisories={approved} />
          </div>
          <InvoiceFieldForm key={detail.current_revision_id ?? "no-revision"} draft={draft} canEdit={canEdit} dirty={dirty} disabled={blocked} fieldErrors={fieldErrors} onChange={change}
            onDiscard={() => { remember({}); setFieldErrors([]); setMutationFailure(null); }} onSave={save} />
          {dirty ? <p>Save or discard the draft before making a review decision.</p> : null}
          <ReviewActions key={snapshot?.etag} detail={detail} approved={approved} disabled={blocked || dirty} onCommand={start} />
        </div>
      </div>
    </> : null}
  </section>;
}
