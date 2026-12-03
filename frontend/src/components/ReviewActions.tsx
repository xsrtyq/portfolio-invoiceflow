import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { ReviewCommand } from "../api/review";
import type { Eligibility, InvoiceDetail } from "../api/generated";

const choices = {
  approve: { title: "Approve", consequence: "Approval records a decision for the current revision and may allow configured downstream processing.", reason: false },
  reject: { title: "Reject", consequence: "Rejection removes this invoice from normal review and approval until it is reopened.", reason: true },
  reopen: { title: "Reopen", consequence: "Reopening returns this rejected invoice for review and keeps the prior decision in its history.", reason: true },
  reprocess: { title: "Reprocess", consequence: "This queues a new processing run from the retained source. A new run can change the current review context.", reason: true },
  confirm_duplicate: { title: "Confirm duplicate", consequence: "This records a duplicate decision and prevents normal approval of this invoice.", reason: false },
  mark_distinct: { title: "Mark as different invoice", consequence: "This records your decision against the current duplicate evidence. Review any remaining findings before approval.", reason: true },
};
type Choice = keyof typeof choices;

function DecisionDialog({ choice, identity, onCancel, onConfirm }: {
  choice: Choice;
  identity: string;
  onCancel(): void;
  onConfirm(reason: string): void;
}) {
  const [reason, setReason] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const id = useId();
  const action = choices[choice];
  const trimmed = reason.trim();
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof element.showModal === "function") element.showModal();
    else element.open = true;
    cancel.current?.focus();
    return () => {
      if (typeof element.close === "function" && element.open) element.close();
      if (trigger?.isConnected && !(trigger instanceof HTMLButtonElement && trigger.disabled)) trigger.focus();
    };
  }, []);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!action.reason || (trimmed && Array.from(trimmed).length <= 1000)) onConfirm(trimmed);
  }

  return <dialog ref={dialog} className="panel review-dialog" aria-modal="true" aria-labelledby={id + "-title"} aria-describedby={id + "-consequence"}
    onCancel={event => { event.preventDefault(); onCancel(); }}>
    <form onSubmit={submit}>
      <h2 id={id + "-title"}>{action.title}</h2>
      <p id={id + "-consequence"}><strong>{identity}.</strong> {action.consequence}</p>
      {action.reason ? <label>Reason<textarea required value={reason} maxLength={1000} rows={3} onChange={event => setReason(event.target.value)} /></label> : null}
      <div className="button-row">
        <button ref={cancel} type="button" onClick={onCancel}>Cancel</button>
        <button type="submit" className={choice === "reject" || choice === "confirm_duplicate" ? "danger" : undefined}
          disabled={action.reason && !trimmed}>{action.title}</button>
      </div>
    </form>
  </dialog>;
}

export function ReviewActions({ detail, approved, disabled, onCommand }: {
  detail: InvoiceDetail;
  approved: boolean;
  disabled: boolean;
  onCommand(command: ReviewCommand): void;
}) {
  const [choice, setChoice] = useState<Choice | null>(null);
  const revisionId = detail.current_revision?.revision_id;
  const duplicate = detail.findings.find(finding =>
    finding.revision_id === revisionId && finding.finding_type === "possible_duplicate" && finding.disposition === "unresolved",
  );
  const actions = detail.action_eligibility;
  const approval = actions.approve;
  function control(key: Choice, eligibility: Eligibility, available = true) {
    return <button type="button" disabled={disabled || !eligibility.allowed || !available} onClick={() => setChoice(key)}>{choices[key].title}</button>;
  }

  function commit(reason: string) {
    setChoice(null);
    if (disabled || !choice) return;
    if ((choice === "confirm_duplicate" || choice === "mark_distinct") && revisionId && duplicate && actions.resolve_duplicate.allowed) {
      onCommand({
        kind: "resolve_duplicate",
        body: { revision_id: revisionId, finding_id: duplicate.finding_id, duplicate_evidence_hash: duplicate.evidence_hash, resolution: choice, ...(choice === "mark_distinct" ? { reason } : {}) },
      });
    } else if (choice === "approve" && revisionId && approval.allowed) {
      onCommand({ kind: "approve", body: { revision_id: revisionId } });
    } else if ((choice === "reject" || choice === "reopen" || choice === "reprocess") && actions[choice].allowed) {
      onCommand({ kind: choice, body: { reason } });
    }
  }

  return <section className="panel review-actions" aria-label="Review actions">
    <h2>Review actions</h2>
    {duplicate ? <div className="review-duplicate">
      <h3>Possible duplicate</h3>
      <div className="button-row">{control("confirm_duplicate", actions.resolve_duplicate)}{control("mark_distinct", actions.resolve_duplicate)}</div>
      {!actions.resolve_duplicate.allowed && actions.resolve_duplicate.reason_code ? <p>{actions.resolve_duplicate.reason_code.replaceAll("_", " ").toLowerCase()}</p> : null}
    </div> : null}
    <div className="button-row">
      {control("approve", approval, Boolean(revisionId))}
      {control("reject", actions.reject)}
      {actions.reopen.allowed || detail.state_axes.lifecycle === "rejected" ? control("reopen", actions.reopen) : null}
      {control("reprocess", actions.reprocess)}
    </div>
    {!approval.allowed && (approved ? <p>This revision has already been approved.</p>
      : approval.reason_code ? <p>Approval unavailable: {approval.reason_code.replaceAll("_", " ").toLowerCase()}.</p> : null)}
    {choice && !disabled ? <DecisionDialog choice={choice} identity={detail.display_identity} onCancel={() => setChoice(null)} onConfirm={commit} /> : null}
  </section>;
}
