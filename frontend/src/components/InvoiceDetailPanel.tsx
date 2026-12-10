import { useId } from "react";
import type { ReactNode } from "react";
import { findingMessage } from "./FindingList";
import { InvoiceProcessingRuns } from "./InvoiceTimeline";
import type { CandidateInvoiceFields, InvoiceDetail } from "../api/generated";
import { ErrorState } from "./states/ErrorState";
import { LoadingState } from "./states/LoadingState";
import { StateAxes } from "./states/StateAxes";
import "./InvoiceDetailPanel.css";

export type InvoiceDetailPanelState =
  | { status: "loading" }
  | { status: "error"; message: string; code?: string; requestId?: string }
  | { status: "not-found" }
  | { status: "deleted" }
  | { status: "deletion-pending" }
  | { status: "ready"; detail: InvoiceDetail };

type FieldSpec = { key: keyof CandidateInvoiceFields; label: string; core: boolean };
const fields: FieldSpec[] = [
  { key: "vendor_name", label: "Vendor", core: true },
  { key: "invoice_number", label: "Invoice number", core: true },
  { key: "invoice_date", label: "Invoice date", core: true },
  { key: "due_date", label: "Due date", core: false },
  { key: "currency", label: "Currency", core: true },
  { key: "subtotal", label: "Subtotal", core: false },
  { key: "tax", label: "Tax", core: false },
  { key: "total", label: "Total", core: true },
];

function fieldValue(value: string | null | undefined, core: boolean): string {
  if (value == null) return core ? "Missing — needs review" : "Not provided";
  return value;
}

export function InvoiceDetailPanel({ state, actions, history }: { state: InvoiceDetailPanelState; actions?: ReactNode; history?: ReactNode }) {
  const id = useId();
  if (state.status === "loading") return <LoadingState label="Loading invoice details" />;
  if (state.status === "error") {
    return <ErrorState title="Invoice details unavailable" message={state.message} code={state.code} requestId={state.requestId} />;
  }
  if (state.status === "not-found") {
    return <section className="state-card" aria-labelledby={`${id}-unavailable`}><h2 id={`${id}-unavailable`}>Invoice not found</h2><p>This invoice is unavailable.</p></section>;
  }
  if (state.status === "deleted") {
    return <section className="state-card" aria-labelledby={`${id}-deleted`}><h2 id={`${id}-deleted`}>Invoice deleted</h2><p>Invoice business content has been cleared.</p></section>;
  }
  if (state.status === "deletion-pending") {
    return <section className="state-card" aria-labelledby={`${id}-deletion-pending`}><h2 id={`${id}-deletion-pending`}>Deletion pending</h2><p>Deletion is still in progress. Invoice details and actions are blocked until the server reports a final state.</p></section>;
  }

  const { detail } = state;
  // A stale ready projection must never reveal cached business data after deletion begins.
  if (detail.state_axes.lifecycle === "deleted") {
    return <section className="state-card" aria-labelledby={`${id}-deleted`}><h2 id={`${id}-deleted`}>Invoice deleted</h2><p>Invoice business content has been cleared.</p></section>;
  }
  if (detail.state_axes.lifecycle === "deletion_pending") {
    return <section className="state-card" aria-labelledby={`${id}-deletion-pending`}><h2 id={`${id}-deletion-pending`}>Deletion pending</h2><p>Deletion is still in progress. Invoice details and actions are blocked until the server reports a final state.</p></section>;
  }

  const revision = detail.current_revision;
  const isCurrent = revision !== null && detail.current_revision_id === revision.revision_id;
  const isApproved = revision !== null && detail.approved_revision_id === revision.revision_id;
  const currentFields = isCurrent ? revision : null;
  return (
    <article className="panel invoice-detail-panel" aria-labelledby={`${id}-title`}>
      <header>
        <h2 id={`${id}-title`}>{detail.display_identity}</h2>
        <p className="invoice-revision-markers">
          <span>{isCurrent ? "Current revision" : "Current revision unavailable"}</span>
          {isApproved ? <span>Approved revision</span> : <span>This revision is not the approved revision</span>}
        </p>
        {detail.completed ? <p className="invoice-completed" role="status">Completed</p> : null}
      </header>

      <section aria-labelledby={`${id}-state-title`}>
        <h3 id={`${id}-state-title`}>Status</h3>
        <StateAxes axes={detail.state_axes} synchronizeEligible={detail.action_eligibility.synchronize.allowed} />
        {actions}
      </section>

      <section aria-labelledby={`${id}-fields-title`}>
        <h3 id={`${id}-fields-title`}>Current values</h3>
        {currentFields ? (
          <dl className="invoice-detail-fields">
            {fields.map(({ key, label, core }) => (
              <div key={key}><dt>{label}</dt><dd>{fieldValue(currentFields.fields[key], core)}</dd></div>
            ))}
          </dl>
        ) : <p>Current revision values are unavailable.</p>}
      </section>

      <section aria-labelledby={`${id}-findings-title`}>
        <h3 id={`${id}-findings-title`}>Findings</h3>
        {detail.findings.length ? <ul className="invoice-findings">
          {detail.findings.map((finding) => (
            <li key={finding.finding_id}>
              <p>{findingMessage(finding)}</p>
              <dl>
                <div><dt>Severity</dt><dd>{finding.severity}</dd></div>
                <div><dt>Blocking</dt><dd>{finding.blocking ? "Yes" : "No"}</dd></div>
                <div><dt>Disposition</dt><dd>{finding.disposition.replaceAll("_", " ")}</dd></div>
              </dl>
            </li>
          ))}
        </ul> : <p>No findings.</p>}
      </section>

      <InvoiceProcessingRuns invoiceId={detail.invoice_id} runs={detail.runs} />
      {history}

      <section aria-labelledby={`${id}-effects-title`}>
        <h3 id={`${id}-effects-title`}>External effects</h3>
        {detail.external_effects.length ? <ul className="invoice-effects">
          {detail.external_effects.map((effect) => (
            <li key={effect.effect_id} className="invoice-effect">
              <p>Google Sheets · {effect.state.replaceAll("_", " ")}</p>
              <dl className="invoice-effect-details">
                <div><dt>Effect ID</dt><dd><code>{effect.effect_id}</code></dd></div>
                <div>
                  <dt>Bound revision</dt>
                  <dd>
                    <code>{effect.revision_id}</code>
                    {effect.revision_id === detail.current_revision_id ? <span> · Current revision</span> : null}
                    {effect.revision_id === detail.approved_revision_id ? <span> · Approved revision</span> : null}
                    {effect.revision_id !== detail.current_revision_id && effect.revision_id !== detail.approved_revision_id ? <span> · Historical revision</span> : null}
                  </dd>
                </div>
                <div><dt>Configuration</dt><dd><code>{effect.configuration_id}</code> · version {effect.configuration_version} · mapping version {effect.mapping_version} · {effect.configuration_status.replaceAll("_", " ")}</dd></div>
                {effect.last_failure_category ? <div><dt>Failure</dt><dd>{effect.last_failure_category.replaceAll("_", " ")}</dd></div> : null}
              </dl>
            </li>
          ))}
        </ul> : <p>No external effect records.</p>}
      </section>
    </article>
  );
}
